from __future__ import annotations

import time
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtWidgets import QApplication

import ui.main_window as main_window_module
from core.grouping import GroupingSession
from core.image_studio import (
    StudioBatchResult,
    original_backup_path,
    render_products_studio_images,
)
from core.models import ImageType, ProductImage, ProductItem
from core.updater import UpdateManifest
from core.vision import VisionConfig
from ui.main_window import MainWindow, apply_application_style
from ui.vision_settings_dialog import VisionSettingsDialog


def test_image_type_labels_cover_the_full_lookbook_taxonomy():
    assert {
        image_type: MainWindow._image_type_label(image_type)
        for image_type in (
            "FRONT",
            "BACK",
            "UPPER",
            "DETAIL",
            "DEFECT",
            "TAG",
            "CARE_LABEL",
            "ETC",
            "UNKNOWN",
        )
    } == {
        "FRONT": "정면",
        "BACK": "후면",
        "UPPER": "상반신",
        "DETAIL": "디테일",
        "DEFECT": "하자",
        "TAG": "목택",
        "CARE_LABEL": "내부택",
        "ETC": "기타",
        "UNKNOWN": "미분류",
    }
    assert MainWindow._image_type_label("neck_tag") == "목택"


def _wait_until(app: QApplication, predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("비동기 작업이 제한 시간 안에 끝나지 않았습니다.")


def test_update_download_uses_refreshed_manifest(monkeypatch):
    monkeypatch.setenv("NINETY_NINE_DISABLE_SCRAPING", "1")
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    stale = UpdateManifest(
        version="1.1.2",
        download_url="https://example.test/NinetyNineSeller-1.1.2.exe",
        sha256="1" * 64,
        size=100,
    )
    refreshed = UpdateManifest(
        version="1.1.4",
        download_url="https://example.test/NinetyNineSeller-1.1.4.exe",
        sha256="2" * 64,
        size=200,
    )
    started: list[UpdateManifest] = []
    window._available_update = stale
    monkeypatch.setattr(window, "_start_update_download", started.append)

    window._update_manifest_refreshed(refreshed)

    assert window._available_update is refreshed
    assert started == [refreshed]
    assert "업데이트 정보 갱신: v1.1.2 → v1.1.4" in (
        window.log_console.toPlainText()
    )
    window.close()
    app.processEvents()


def test_zero_price_products_move_to_review_folder_with_original_backup(tmp_path):
    front = tmp_path / "front.jpg"
    detail = tmp_path / "detail.jpg"
    for path in (front, detail):
        image = QImage(80, 80, QImage.Format.Format_RGB32)
        image.fill(QColor("#333333"))
        assert image.save(str(path))
    product = ProductItem(image_paths=[], sale_price=0)
    product.set_images(
        [
            ProductImage(str(front), ImageType.FRONT),
            ProductImage(str(detail), ImageType.DETAIL),
        ]
    )
    backup = original_backup_path(front, tmp_path)
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_bytes(front.read_bytes())

    moved = main_window_module._quarantine_zero_price_products(
        [product], str(tmp_path)
    )

    assert len(moved[product.id]) == 3
    assert all("확인 요망 상품" in path for path in moved[product.id])
    assert all(Path(path).is_file() for path in moved[product.id])
    assert not front.exists()
    assert not detail.exists()
    assert not backup.exists()


def test_openrouter_401_is_logged_without_work_error_modal(monkeypatch):
    app = QApplication.instance() or QApplication([])
    modal_calls: list[tuple] = []
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "critical",
        lambda *args: modal_calls.append(args),
    )
    window = MainWindow()

    window._worker_error(
        "OpenRouter HTTP 오류: 401",
        "VisionClassifierError: OpenRouter HTTP 오류: 401",
    )
    app.processEvents()

    assert modal_calls == []
    assert "키 확인 필요" in window.openrouter_status_badge.text()
    assert "인증 실패" in window.progress_bar.format()
    assert "HTTP 401" in window.log_console.toPlainText()
    window.close()


def test_grouping_thumbnail_and_analysis_run_off_main_thread(tmp_path, monkeypatch):
    monkeypatch.setenv("NINETY_NINE_DISABLE_SCRAPING", "1")
    monkeypatch.setenv("NINETY_NINE_VISION_PROVIDER", "local")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    import json
    import core.vision_classifier as shot_module
    def shot_transport(_url, _headers, payload, _timeout):
        count = sum(part["type"] == "image_url" for part in payload["messages"][0]["content"])
        return {"choices": [{"message": {"content": json.dumps({"results": [
            {"index": i, "shot_type": "FRONT" if i == 0 else "DETAIL", "confidence": 0.98}
            for i in range(count)
        ]})}}]}
    monkeypatch.setattr(shot_module, "_post_json", shot_transport)
    monkeypatch.setattr(main_window_module, "_analyze_one", lambda product, *_args, **_kwargs: (product.id, {"brand": "테스트", "sale_price": 10000}))
    app = QApplication.instance() or QApplication([])
    for index in range(12):
        image = QImage(120, 90, QImage.Format.Format_RGB32)
        image.fill(QColor.fromHsv(index * 20, 180, 220))
        assert image.save(str(tmp_path / f"IMG_{1000 + index}.jpg"))

    window = MainWindow()
    window.path_label.setText(str(tmp_path))
    window.group_button.setEnabled(True)
    window._start_grouping()
    _wait_until(app, lambda: not window._grouping_running)
    _wait_until(app, lambda: not window._thumbnail_requests)

    assert window.progress_bar.value() == 100
    assert sum(len(product.image_paths) for product in window._products.values()) == 12
    assert window.editor_view.table.rowCount() == len(window._products)
    assert len(window.editor_view.selected_products()) == len(window._products)
    assert not window.representative_label.pixmap().isNull()

    window._start_analysis()
    _wait_until(
        app,
        lambda: (
            window._analysis_total > 0
            and window._analysis_finished == window._analysis_total
            and not window._post_analysis_cleanup_running
        ),
    )

    assert window._products
    assert window.analyze_button.isEnabled()
    assert not (tmp_path / "확인 요망 상품").exists()
    assert app.thread() == window.thread()
    assert window.windowModality() == Qt.WindowModality.NonModal
    window.close()


def test_openrouter_model_selector_is_forwarded_to_grouping_worker(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    app = QApplication.instance() or QApplication([])
    calls: list[str] = []

    def fake_grouping(folder, db_path, model, api_key, *, progress_callback):
        assert folder == str(tmp_path)
        assert db_path
        assert api_key == "test-openrouter-key"
        calls.append(model)
        progress_callback(100)
        return GroupingSession(
            folder=str(tmp_path),
            classifications=[],
            products=[ProductItem(image_paths=[])],
        )

    monkeypatch.setattr(main_window_module, "_group_folder_with_ai", fake_grouping)
    apply_application_style(app)
    assert all(
        color in app.styleSheet()
        for color in ("#121212", "#f4f4f5", "#10b981", "#52525b")
    )
    window = MainWindow()
    assert window.sensitivity_combo.currentText() == "자동 · 역할별 가성비 모델"
    assert window.sensitivity_combo.currentData() == "auto"
    window.path_label.setText(str(tmp_path))
    window.group_button.setEnabled(True)

    window._start_grouping()
    _wait_until(app, lambda: not window._grouping_running and len(calls) == 1)
    assert calls == ["google/gemini-2.5-flash-lite"]
    assert window.analyze_button.objectName() == "analyze_button"
    assert window.export_button.objectName() == "export_button"
    assert window.split_button.objectName() == "dangerAction"
    window.close()


def test_analysis_failure_is_logged_without_modal(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    app = QApplication.instance() or QApplication([])
    modal_calls: list[str] = []

    def fail_analysis(*_args, **_kwargs):
        raise RuntimeError("HTTP 404: model endpoint not found")

    monkeypatch.setattr(main_window_module, "_analyze_one", fail_analysis)
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "critical",
        lambda *_args, **_kwargs: modal_calls.append("critical"),
    )
    product = ProductItem(image_paths=[], title="테스트 상품")
    window = MainWindow()
    window._replace_products([product])

    window._start_analysis()
    _wait_until(app, lambda: window._analysis_finished == 1)

    assert modal_calls == []
    assert product.analysis_source == "분석 실패"
    assert "[분석 실패 · 상품 001] HTTP 404: model endpoint not found" in (
        window.log_console.toPlainText()
    )
    assert "분석 실패" in window.product_tree.topLevelItem(0).text(0)
    assert "실패 1개" in window.progress_bar.format()
    window.close()


def test_openrouter_settings_use_stable_model_presets():
    app = QApplication.instance() or QApplication([])
    dialog = VisionSettingsDialog(VisionConfig(provider="openrouter"))
    model_ids = [
        dialog.model_combo.itemData(index)
        for index in range(dialog.model_combo.count())
    ]

    assert dialog.model_combo.currentData() == "auto"
    assert model_ids == ["auto"]
    dialog.close()
    app.processEvents()


def test_zero_price_export_requires_explicit_confirmation(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    product = ProductItem(
        image_paths=[], title="가격 미입력 상품", sale_price=0
    )
    save_dialog_calls: list[str] = []
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "question",
        lambda *_args, **_kwargs: (
            main_window_module.QMessageBox.StandardButton.No
        ),
    )
    monkeypatch.setattr(
        main_window_module.QFileDialog,
        "getSaveFileName",
        lambda *_args, **_kwargs: (
            save_dialog_calls.append("called") or (str(tmp_path / "blocked.xlsx"), "")
        ),
    )
    window = MainWindow()
    window._replace_products([product])

    window._start_export([product])
    app.processEvents()

    assert save_dialog_calls == []
    assert "가격 미입력 상품 1개" in window.log_console.toPlainText()
    window.close()


def test_photo_and_product_delete_refresh_smart_header(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    first = tmp_path / "front.jpg"
    second = tmp_path / "detail.jpg"
    for path in (first, second):
        image = QImage(100, 100, QImage.Format.Format_RGB32)
        image.fill(QColor("#333333"))
        assert image.save(str(path))
    product = ProductItem(
        image_paths=[str(first), str(second)],
        title="삭제 테스트",
        sale_price=35_000,
    )
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "question",
        lambda *_args, **_kwargs: main_window_module.QMessageBox.StandardButton.Yes,
    )
    window = MainWindow()
    window._replace_products([product])

    assert "총 1벌 (2장)" in window.summary_stats_label.text()
    window._delete_photo_by_path(str(second.resolve()))
    assert len(product.image_paths) == 1
    assert "총 1벌 (1장)" in window.summary_stats_label.text()
    assert second.is_file()

    window._delete_products([product.id])
    assert not window._products
    assert "총 0벌 (0장)" in window.summary_stats_label.text()
    assert first.is_file()
    window.close()


def test_smart_header_and_productivity_controls_exist():
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    assert window.logo_label.text() == "◆  NINETY-NINE SELLER"
    assert window.version_badge.text().startswith("버전 v")
    assert window.sale_price_spin.objectName() == "heroPriceInput"
    assert window.gender_combo.count() == 4
    assert set(window.measurement_spins) == {
        "shoulder_cm",
        "chest_cm",
        "sleeve_cm",
        "length_cm",
    }
    assert "Ctrl+S" in window.shortcut_bar.text()
    assert "Space" in window.shortcut_bar.text()
    assert window.copy_diagnostics_button.text() == "📋 진단 리포트 복사"
    assert window.save_diagnostics_button.text() == "💾 진단 로그 저장"
    assert "스튜디오 룩북 모드" in window.studio_mode_checkbox.text()
    window.close()


def test_studio_mode_renders_in_worker_and_refreshes_detail_and_table_preview(
    tmp_path, monkeypatch
):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "front.jpg"
    image = QImage(100, 100, QImage.Format.Format_RGB32)
    image.fill(QColor("#333333"))
    assert image.save(str(source))
    product = ProductItem(image_paths=[])
    product.set_images([ProductImage(str(source), ImageType.FRONT)])
    calls: list[str] = []

    def fake_render(products, *, source_root, progress_callback):
        assert source_root is None
        calls.extend(item.id for item in products)
        progress_callback(100)
        return StudioBatchResult(
            mapping={str(source.resolve()): str(source.resolve())},
            mask_engines={str(source.resolve()): "rembg"},
            rendered=1,
        )

    monkeypatch.setattr(
        main_window_module, "render_products_studio_images", fake_render
    )
    window = MainWindow()
    window.studio_mode_checkbox.setChecked(False)
    window._replace_products([product])

    window.studio_mode_checkbox.setChecked(True)
    _wait_until(app, lambda: not window._studio_running and bool(calls))
    _wait_until(app, lambda: not window._thumbnail_requests)

    assert calls == [product.id]
    assert window._display_image_path(str(source.resolve())) == str(source.resolve())
    assert window.editor_view._thumbnail_overrides[str(source.resolve())] == str(
        source.resolve()
    )
    assert window.studio_progress_bar.value() == 100
    assert "스튜디오 렌더링 완료" in window.log_console.toPlainText()
    window.close()


def test_export_waits_for_all_studio_images_before_starting_excel_worker(
    tmp_path, monkeypatch
):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "front.jpg"
    image = QImage(100, 100, QImage.Format.Format_RGB32)
    image.fill(QColor("#333333"))
    assert image.save(str(source))
    product = ProductItem(image_paths=[], title="대기 검증", sale_price=35_000)
    product.set_images([ProductImage(str(source), ImageType.FRONT)])
    export_calls: list[tuple[str, bool]] = []

    def fake_export(
        all_products,
        products,
        source_root,
        *,
        output_path,
        studio_mapping,
        progress_callback,
        cancel_token=None,
    ):
        assert all_products == [product]
        assert products == [product]
        assert source_root == str(tmp_path.resolve())
        export_calls.append((str(output_path), bool(studio_mapping)))
        progress_callback(100)
        return Path(output_path)

    destination = str(tmp_path / "waited.xlsx")
    monkeypatch.setattr(main_window_module, "export_workspace_bundle", fake_export)
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "information",
        lambda *_args, **_kwargs: None,
    )

    window = MainWindow()
    window.path_label.setText(str(tmp_path.resolve()))
    window._replace_products([product])
    window.studio_mode_checkbox.blockSignals(True)
    window.studio_mode_checkbox.setChecked(True)
    window.studio_mode_checkbox.blockSignals(False)
    window._studio_running = True

    window._start_export([product])
    app.processEvents()

    assert export_calls == []
    assert window._pending_export_request is not None
    assert "스튜디오 배경 보정 완료 대기 중" in window.progress_bar.format()

    rendered = render_products_studio_images(
        [product],
        source_root=tmp_path,
        stage_only=True,
        remover=lambda value: value.convert("RGBA"),
    )
    assert rendered.rendered == 1
    window._studio_images.update(rendered.mapping)
    window._studio_running = False
    window._resume_pending_export()
    _wait_until(app, lambda: bool(export_calls))

    assert len(export_calls) == 1
    assert Path(export_calls[0][0]).parent == tmp_path.resolve()
    assert export_calls[0][1] is True
    assert window._pending_export_request is None
    window.close()


def test_diagnostic_copy_action_writes_clipboard_and_status(monkeypatch):
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    class FakeClipboard:
        value = ""

        def setText(self, value):
            self.value = value

    fake_clipboard = FakeClipboard()

    class ClipboardApplication:
        @staticmethod
        def clipboard():
            return fake_clipboard

    monkeypatch.setattr(main_window_module, "QApplication", ClipboardApplication)
    monkeypatch.setattr(
        main_window_module.diagnostics,
        "export_report",
        lambda: '{"diagnostic": true}',
    )

    window.copy_diagnostics_button.click()
    app.processEvents()

    assert fake_clipboard.value == '{"diagnostic": true}'
    assert "진단 리포트가 클립보드에 복사되었습니다. (AI 피드백용)" in (
        window.log_console.toPlainText()
    )
    window.close()
