from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw
from PyQt6.QtWidgets import QApplication

from core.catalog_normalization import (
    canonical_brand,
    constrain_ai_updates,
    normalize_size,
    synchronize_product_text,
)
from core.export_bundle import export_workspace_bundle
from core.grouping import GroupingSession
from core.image_studio import render_products_studio_images
from core.models import ImageType, ProductImage, ProductItem
from core.vision import prepare_vision_images
from core.workspace_state import WorkspaceState, load_workspace_state, save_workspace_state
from ui.main_window import MainWindow


def _photo(path: Path, color: str = "#7f1d1d", size=(180, 260)) -> str:
    image = Image.new("RGB", size, "#eeeeec")
    ImageDraw.Draw(image).rectangle((35, 25, size[0] - 35, size[1] - 25), fill=color)
    image.save(path, quality=95)
    return str(path.resolve())


def _remover(image: Image.Image) -> Image.Image:
    return image.convert("RGBA")


def test_brand_size_and_title_are_canonical_and_user_values_are_constraints(tmp_path):
    image = _photo(tmp_path / "I am I 2 DYNAFIT 2XL.jpg")
    product = ProductItem(
        image_paths=[image],
        title="사용자가 쓴 희소 문구",
        size="2XL",
        category="상의 > 니트",
        sale_price=48_000,
        ocr_texts=["DYNAFIT", "SIZE 2XL"],
        manual_fields={"title", "size", "category", "sale_price"},
    )
    updates = constrain_ai_updates(
        product,
        {
            "title": "AI 니트",
            "brand": "다이나피트",
            "size": "XXL",
            "category": "기타",
            "sale_price": 1,
        },
    )
    product.apply_updates(updates)
    synchronize_product_text(product)

    assert canonical_brand("HAZZYS") == "헤지스 / HAZZYS"
    assert canonical_brand("톰미 힐피거") == "타미 힐피거 / TOMMY HILFIGER"
    assert product.brand == "다이나핏 / DYNAFIT"
    assert product.size == "2XL"
    assert product.category == "상의 > 니트"
    assert product.sale_price == 48_000
    assert product.title.startswith("[2XL]")
    assert "사용자가 쓴 희소 문구" in product.title
    assert normalize_size("2", evidence=["I am I 2"]) == "Free"
    assert normalize_size("34", evidence=["LACOSTE SIZE 34"]) == "34"


def test_workspace_round_trip_restores_products_roles_rotation_and_manual_locks(tmp_path):
    source = _photo(tmp_path / "front.jpg")
    product = ProductItem(
        image_paths=[],
        title="[34] 라코스테 셔츠",
        size="34",
        manual_fields={"title", "size"},
    )
    product.set_images(
        [
            ProductImage(
                source,
                ImageType.FRONT,
                rotation_degrees=90,
                rotation_confidence=0.94,
            )
        ]
    )
    session = GroupingSession(str(tmp_path), [], products=[product])
    state_path = tmp_path / "state.json"

    save_workspace_state(
        WorkspaceState(str(tmp_path), [product], session, product.id, True),
        state_path,
    )
    restored = load_workspace_state(state_path)

    assert restored is not None
    assert restored.selected_product_id == product.id
    assert restored.products[0].manual_fields == {"title", "size"}
    assert restored.products[0].images[0].image_type == ImageType.FRONT
    assert restored.products[0].images[0].rotation_degrees == 90
    assert restored.products[0].images[0].rotation_confidence == 0.94


def test_confident_orientation_is_applied_to_ai_input(tmp_path):
    source = _photo(tmp_path / "sideways.jpg", size=(100, 220))
    product = ProductItem(image_paths=[])
    product.set_images(
        [
            ProductImage(
                source,
                ImageType.FRONT,
                rotation_degrees=90,
                rotation_confidence=0.95,
            )
        ]
    )

    prepared = prepare_vision_images(product)

    assert prepared[0].width > prepared[0].height


def test_studio_stages_without_mutating_and_export_commits_folder_layout(tmp_path):
    front = Path(_photo(tmp_path / "front.jpg"))
    detail = Path(_photo(tmp_path / "logo-detail.jpg", "#334155"))
    excluded = Path(_photo(tmp_path / "excluded.jpg", "#166534"))
    included_product = ProductItem(
        image_paths=[],
        title="[L] 테스트 재킷",
        size="L",
        sale_price=42_000,
        description="테스트 상품의 상세 설명입니다.",
    )
    included_product.set_images(
        [
            ProductImage(str(front), ImageType.FRONT),
            ProductImage(str(detail), ImageType.DETAIL),
        ]
    )
    excluded_product = ProductItem(image_paths=[], title="제외 상품", sale_price=0)
    excluded_product.set_images([ProductImage(str(excluded), ImageType.FRONT)])
    original_front_size = Image.open(front).size

    staged = render_products_studio_images(
        [included_product, excluded_product],
        source_root=tmp_path,
        stage_only=True,
        remover=_remover,
    )

    assert Image.open(front).size == original_front_size
    assert str(detail.resolve()) not in staged.mapping
    result = export_workspace_bundle(
        [included_product, excluded_product],
        [included_product],
        tmp_path,
        studio_mapping=staged.mapping,
    )

    assert result.excel_path.parent == tmp_path.resolve()
    assert result.excel_path.is_file()
    assert (tmp_path / "원본사진" / front.name).is_file()
    assert (tmp_path / "확인요망" / excluded.name).is_file()
    assert not Path(staged.mapping[str(excluded.resolve())]).exists()
    assert front.is_file() and Image.open(front).size == (1_200, 1_200)
    assert detail.is_file() and Image.open(detail).size == (180, 260)


def test_main_screen_hides_timeline_and_log_and_shows_only_six_bulk_fields(monkeypatch):
    monkeypatch.setattr("ui.main_window.ProLicenseManager.load", lambda _self: None)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    visible_headers = [
        window.editor_view.table.horizontalHeaderItem(column).text()
        for column in range(window.editor_view.table.columnCount())
        if not window.editor_view.table.isColumnHidden(column)
    ]

    assert window.workspace_tabs.count() == 2
    assert window.log_console.isHidden()
    assert not hasattr(window, "drive_import_button")
    assert set(visible_headers) == {
        "썸네일",
        "상품명",
        "사이즈(Free)",
        "카테고리",
        "판매희망가",
        "태그",
    }
    assert window.studio_progress_bar is not window.progress_bar
    assert window.studio_start_button is window.studio_stop_button
    assert window.studio_action_button.text() == "스튜디오 편집 시작"
    window._studio_running = True
    window._studio_cancel_requested = False
    window._update_studio_action_button()
    assert window.studio_action_button.text() == "스튜디오 편집 중단"
    window._studio_cancel_requested = True
    window._update_studio_action_button()
    assert window.studio_action_button.text() == "스튜디오 편집 중단 처리 중…"
    assert not window.studio_action_button.isEnabled()
    window._studio_running = False
    window._studio_cancel_requested = False
    window.close()


def test_pro_license_reveals_profile_scoped_pro_ui(monkeypatch):
    from core.pro_license import ProLicense, ProLicenseManager

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(
        ProLicenseManager,
        "load",
        lambda _self: ProLicense("junhyeok", "준혁", "test-token"),
    )
    window = MainWindow()
    assert not hasattr(window, "drive_import_button")
    assert window.pro_badge.text() == "PRO · 준혁"
    assert "준혁" in window.windowTitle()
    window.close()


def test_folder_selection_immediately_starts_grouping(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    started: list[str] = []
    monkeypatch.setattr(
        "ui.main_window.QFileDialog.getExistingDirectory",
        lambda *_args, **_kwargs: str(tmp_path),
    )
    monkeypatch.setattr(window, "_start_grouping", lambda: started.append("started"))

    window._choose_folder()

    assert window.path_label.text() == str(tmp_path.resolve())
    assert started == ["started"]
    window.close()
