from __future__ import annotations

from pathlib import Path

from PIL import Image

from build import (
    INSTALLER_SCRIPT,
    MSVC_RUNTIME_NAMES,
    OFFICIAL_TEMPLATE,
    STUDIO_MODEL,
    VENV_PYTHON,
    STUDIO_HIDDENIMPORTS,
    create_default_icon,
    parse_args,
    validate_release_configuration,
)
from core.vision import easyocr_model_directory


def test_generated_windows_icon_contains_multiple_sizes(tmp_path):
    icon_path = create_default_icon(tmp_path / "app.ico")
    with Image.open(icon_path) as image:
        assert image.format == "ICO"
        assert {(16, 16), (32, 32), (48, 48), (256, 256)}.issubset(image.ico.sizes())


def test_easyocr_model_directory_can_be_externalized(tmp_path, monkeypatch):
    configured = tmp_path / "shared-models"
    monkeypatch.setenv("NINETY_NINE_EASYOCR_MODEL_DIR", str(configured))
    assert easyocr_model_directory() == configured.resolve()


def test_spec_declares_windowed_icon_and_runtime_dependencies():
    spec = (Path(__file__).parents[1] / "ninety-nine-seller.spec").read_text(
        encoding="utf-8"
    )
    assert 'name="NinetyNineSeller"' in spec
    assert "icon=icon_path" in spec
    assert "console=console_mode" in spec
    for package in ("easyocr", "torch", "torchvision", "cv2"):
        assert f'"{package}"' in spec
    for package in STUDIO_HIDDENIMPORTS:
        assert f'"{package}"' in spec
    assert "bunjang_template.xlsx" in spec
    assert '"core" / "data" / "bunjang_categories.json"' in spec
    assert "fruits_dynamic_dom.json" in spec
    assert "NINETY_NINE_BUILD_STUDIO" in spec
    for hidden_import in (
        "aiohttp.client",
        "bs4.builder._htmlparser",
        "PyQt6.QtWidgets",
    ):
        assert f'"{hidden_import}"' in spec


def test_bundled_bunjang_tree_keeps_all_leaf_nodes_without_heavy_metadata():
    import json

    path = Path(__file__).parents[1] / "core" / "data" / "bunjang_categories.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    leaves = []

    def walk(node):
        assert set(node) <= {"id", "name", "seq", "categories"}
        children = node.get("categories", [])
        if children:
            for child in children:
                walk(child)
        else:
            leaves.append(node["id"])

    for root in payload["data"]:
        walk(root)
    assert len(leaves) == 668


def test_release_configuration_keeps_neutral_charcoal_theme():
    assert OFFICIAL_TEMPLATE.is_file()
    validate_release_configuration()


def test_builder_exposes_dropbox_release_option(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "sys.argv", ["build.py", "--dropbox-path", str(tmp_path), "--skip-tests"]
    )
    args = parse_args()
    assert args.dropbox_path == tmp_path
    assert args.app_version


def test_builder_exposes_optional_rembg_studio_bundle(monkeypatch):
    monkeypatch.setattr("sys.argv", ["build.py", "--include-studio", "--skip-tests"])
    args = parse_args()
    assert args.include_studio is True


def test_installer_is_per_user_and_supports_shortcuts():
    script = INSTALLER_SCRIPT.read_text(encoding="utf-8")
    assert "PrivilegesRequired=lowest" in script
    assert "{localappdata}\\Programs\\NinetyNineSeller" in script
    assert "NinetyNineSeller.exe" in script
    assert "u2net\\u2net.onnx" in script
    assert "{app}\\models\\rembg\\models\\u2net" in script
    assert "[Icons]" in script
    assert "[Run]" in script


def test_builder_exposes_installer_option(monkeypatch):
    monkeypatch.setattr("sys.argv", ["build.py", "--build-installer", "--skip-tests"])
    args = parse_args()
    assert args.build_installer is True


def test_installer_smoke_never_runs_production_setup_or_uninstaller(tmp_path, monkeypatch):
    import build
    import pytest
    from types import SimpleNamespace

    production = tmp_path / "NinetyNineSeller-Setup-1.1.9.exe"
    production.write_bytes(b"release")
    isolated = tmp_path / "isolated.exe"
    isolated.write_bytes(b"isolated")
    compiled = []
    executed = []

    def compile_variant(version, *, smoke=False):
        compiled.append((version, smoke))
        return isolated

    def execute(args, **kwargs):
        executed.append(args)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(build, "build_windows_installer", compile_variant)
    monkeypatch.setattr(build.subprocess, "run", execute)
    with pytest.raises(RuntimeError, match="격리 설치 검증 실패"):
        build.smoke_test_installer(production)
    assert compiled == [("1.1.9", True)]
    assert len(executed) == 1
    assert executed[0][0] == str(isolated)
    assert str(production) not in executed[0]


def test_smoke_installer_preprocessor_excludes_shared_state():
    # Inspect each preprocessor branch independently, including the icon section.
    source = INSTALLER_SCRIPT.read_text(encoding="utf-8")
    active = True
    selected = []
    for line in source.splitlines():
        if line == "#ifdef SmokeTest":
            active = True
        elif line == "#ifndef SmokeTest":
            active = False
        elif line == "#else":
            active = not active
        elif line == "#endif":
            active = True
        elif active:
            selected.append(line)
    isolated = "\n".join(selected)
    assert "Uninstallable=no" in isolated
    assert "CreateUninstallRegKey=no" in isolated
    assert "UsePreviousAppDir=no" in isolated
    assert "CloseApplications=no" in isolated
    assert "{autodesktop}" not in isolated
    assert 'Name: "{group}' not in isolated
    assert "AppId={{9C29BC00" not in isolated
    assert "postinstall" not in isolated


def test_executable_smoke_uses_temporary_profile(tmp_path, monkeypatch):
    import build
    import os

    executable = tmp_path / "app.exe"
    executable.write_bytes(b"test")
    actual_local = os.environ.get("LOCALAPPDATA")
    profiles = []

    class Process:
        def wait(self, *, timeout):
            return 0

    def launch(args, *, cwd, env):
        assert args == [str(executable), "--smoke-test"]
        assert env["LOCALAPPDATA"] != actual_local
        assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
        profile = Path(env["LOCALAPPDATA"]).parent
        assert profile.is_dir()
        profiles.append(profile)
        return Process()

    monkeypatch.setattr(build.subprocess, "Popen", launch)
    build.smoke_test_executable(executable)
    assert profiles and not profiles[0].exists()
    assert os.environ.get("LOCALAPPDATA") == actual_local


def test_release_build_uses_isolated_environment_and_real_qt_smoke():
    assert VENV_PYTHON.parts[-3:] == (".release-venv", "Scripts", "python.exe")
    requirements = (Path(__file__).parents[1] / "requirements.txt").read_text(
        encoding="utf-8"
    )
    assert "PyQt6==6.8.1" in requirements
    assert "PyQt6-Qt6==6.8.2" in requirements
    main_source = (Path(__file__).parents[1] / "main.py").read_text(encoding="utf-8")
    assert '"--smoke-test" in sys.argv' in main_source
    assert '"--studio-smoke-test" in sys.argv' in main_source
    assert "QTimer.singleShot" in main_source
    assert {
        "msvcp140.dll",
        "msvcp140_1.dll",
        "msvcp140_2.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
    }.issubset(MSVC_RUNTIME_NAMES)
    build_source = (Path(__file__).parents[1] / "build.py").read_text(encoding="utf-8")
    assert "prepare_studio_native_runtime()" in build_source
    assert "smoke_test_installer(installer)" in build_source
    assert STUDIO_MODEL.is_file()
