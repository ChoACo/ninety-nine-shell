# -*- mode: python ; coding: utf-8 -*-

import importlib.util
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, copy_metadata


project_root = Path(SPECPATH).resolve()


def enabled(name, default="0"):
    return os.environ.get(name, default).strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def available(module_name):
    return importlib.util.find_spec(module_name) is not None


def append_unique(target, values):
    known = {repr(value) for value in target}
    for value in values:
        marker = repr(value)
        if marker not in known:
            target.append(value)
            known.add(marker)


include_ocr = enabled("NINETY_NINE_BUILD_OCR")
include_studio = enabled("NINETY_NINE_BUILD_STUDIO")
console_mode = enabled("NINETY_NINE_BUILD_CONSOLE")
use_upx = enabled("NINETY_NINE_BUILD_UPX")
icon_candidate = Path(
    os.environ.get("NINETY_NINE_BUILD_ICON", project_root / "assets" / "app.ico")
)
icon_path = str(icon_candidate) if icon_candidate.is_file() else None

official_template = project_root / "assets" / "bunjang_template.xlsx"
app_version_asset = project_root / "assets" / "app_version.json"
update_channel_asset = project_root / "assets" / "update_channel.json"
pro_license_public_key = project_root / "assets" / "pro_license_public.pem"
release_assets = (
    official_template,
    app_version_asset,
    update_channel_asset,
    pro_license_public_key,
)
missing_release_assets = [path for path in release_assets if not path.is_file()]
if missing_release_assets:
    raise SystemExit(
        "Required release asset is missing: "
        + ", ".join(str(path) for path in missing_release_assets)
    )
datas = [(str(path), "assets") for path in release_assets]
datas.extend([
    (str(project_root / "core" / "data" / "bunjang_categories.json"), "core/data"),
    (str(project_root / "fruits_dynamic_dom.json"), "."),
])
binaries = []
hiddenimports = [
    # Explicit client/runtime imports that can be reached through factories.
    "aiohttp",
    "aiohttp.client",
    "aiohttp.client_exceptions",
    "aiohttp.connector",
    "aiohttp.resolver",
    "aiohttp._http_parser",
    "aiohttp._http_writer",
    "bs4",
    "bs4.builder._htmlparser",
    "openpyxl",
    "openpyxl.styles",
    "PIL.Image",
    "pillow_heif",
    "PyQt6.QtCore",
    "PyQt6.QtGui",
    "PyQt6.QtWidgets",
    "cryptography",
]

if available("playwright"):
    package_datas, package_binaries, package_hidden = collect_all("playwright")
    append_unique(datas, package_datas)
    append_unique(binaries, package_binaries)
    append_unique(hiddenimports, package_hidden)

# TLS CA data is included only when certifi is installed. aiohttp otherwise uses
# the Windows certificate store; SSL verification is never disabled.
if available("certifi"):
    append_unique(datas, collect_data_files("certifi"))
    append_unique(datas, copy_metadata("certifi"))

# Distribution metadata is small and prevents runtime version lookups from
# failing in packages that use importlib.metadata.
for distribution in (
    "aiohttp",
    "beautifulsoup4",
    "cryptography",
    "openpyxl",
    "pillow-heif",
    "Pillow",
):
    try:
        append_unique(datas, copy_metadata(distribution))
    except Exception:
        pass

excluded_modules = []
if include_ocr:
    missing = [name for name in ("easyocr", "torch", "torchvision", "cv2") if not available(name)]
    if missing:
        raise SystemExit(
            "OCR build requested, but packages are missing: " + ", ".join(missing)
        )

    # EasyOCR imports Torch/OpenCV dynamically. collect_all explicitly captures
    # package data, native DLLs and submodules that Analysis can otherwise miss.
    for package in ("easyocr", "torch", "torchvision", "cv2"):
        package_datas, package_binaries, package_hidden = collect_all(package)
        append_unique(datas, package_datas)
        append_unique(binaries, package_binaries)
        append_unique(hiddenimports, package_hidden)
else:
    # Keep the normal release small even when an OCR developer environment is
    # used accidentally. Local OCR gracefully falls back when these are absent.
    excluded_modules.extend(["easyocr", "torch", "torchvision"])

if include_studio:
    missing = [
        name
        for name in ("pymatting", "rembg", "onnxruntime", "numpy")
        if not available(name)
    ]
    if missing:
        raise SystemExit(
            "Studio build requested, but packages are missing: " + ", ".join(missing)
        )
    # Importing rembg is enough for Analysis to discover its session classes,
    # while PyInstaller's onnxruntime hook supplies the native inference DLLs.
    # collect_all() must not be used here: it also drags in onnxruntime's CLI,
    # conversion, quantization, benchmark and test modules. Besides bloating the
    # installer, importing those modules during dependency scanning can load the
    # native runtime repeatedly and crash the isolated analysis child process.
    append_unique(hiddenimports, ["pymatting", "rembg", "onnxruntime"])
    for package in ("pymatting", "rembg", "onnxruntime"):
        try:
            append_unique(datas, copy_metadata(package))
        except Exception:
            pass
else:
    excluded_modules.extend(["rembg", "onnxruntime"])
    if not include_ocr:
        excluded_modules.extend(["numpy", "scipy", "skimage", "pymatting"])
if not include_ocr:
    excluded_modules.append("cv2")

a = Analysis(
    [str(project_root / "main.py")],
    pathex=[str(project_root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excluded_modules,
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

# No COLLECT target means one-file mode. console=False is PyInstaller's
# windowed/noconsole behavior on Windows.
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="NinetyNineSeller",
    icon=icon_path,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=use_upx,
    console=console_mode,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
