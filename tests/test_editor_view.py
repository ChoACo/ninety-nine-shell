from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtWidgets import QApplication, QToolButton

from core.models import ProductItem
from ui.editor_view import EditorView, ImageReviewDialog, ProductDetailDialog


def _image(path, hue: int) -> str:
    image = QImage(120, 90, QImage.Format.Format_RGB32)
    image.fill(QColor.fromHsv(hue, 180, 220))
    assert image.save(str(path))
    return str(path)


def _products(tmp_path) -> list[ProductItem]:
    return [
        ProductItem(
            image_paths=[
                _image(tmp_path / "first-front.jpg", 20),
                _image(tmp_path / "first-back.jpg", 40),
            ],
            title="첫 상품",
            brand="나이키",
            category="상의 > 맨투맨",
            size="L",
            vintage_era="00s Y2K",
            recommended_price=42_000,
            sale_price=40_000,
            hashtags=["나이키", "맨투맨"],
            condition="사용감 적음",
        ),
        ProductItem(
            image_paths=[_image(tmp_path / "second-front.jpg", 80)],
            title="둘째 상품",
            sale_price=25_000,
        ),
    ]


def test_editor_grid_selection_and_inline_edit(tmp_path):
    app = QApplication.instance() or QApplication([])
    products = _products(tmp_path)
    view = EditorView()
    view.set_products(products)

    assert view.table.columnCount() == 12
    assert view.table.rowCount() == 2
    assert view.table.horizontalHeaderItem(view.SALE_PRICE).text() == "판매희망가"
    assert view.table.item(0, view.IMAGE_COUNT).text() == "2"
    assert view.table.item(0, view.RECOMMENDED).text() == "42,000"
    assert len(view.selected_products()) == 2

    view.table.item(0, view.TITLE).setText("수정 상품명")
    sale_editor = view.price_editor(products[0].id)
    assert sale_editor is not None
    sale_editor.setText("55,000원")
    sale_editor.editingFinished.emit()
    view.table.item(0, view.TAGS).setText("#빈티지, #스우시")
    app.processEvents()

    assert products[0].title == "수정 상품명"
    assert products[0].sale_price == 55_000
    assert products[0].hashtags == ["빈티지", "스우시"]

    view.table.item(0, view.SELECT).setCheckState(Qt.CheckState.Unchecked)
    assert view.selected_products() == [products[1]]
    view.clear_selection()
    assert view.selected_products() == []
    view.select_all()
    assert view.selected_products() == products
    view.shutdown()


def test_invalid_inline_price_is_reverted(tmp_path):
    app = QApplication.instance() or QApplication([])
    product = _products(tmp_path)[0]
    view = EditorView()
    messages: list[str] = []
    view.message.connect(messages.append)
    view.set_products([product])

    sale_editor = view.price_editor(product.id)
    assert sale_editor is not None
    sale_editor.setText("가격미정")
    sale_editor.editingFinished.emit()
    app.processEvents()

    assert product.sale_price == 40_000
    assert sale_editor.text() == "40,000"
    assert messages and "숫자" in messages[-1]
    view.shutdown()


def test_missing_market_row_has_orange_badge_and_one_click_ai_hint(tmp_path):
    app = QApplication.instance() or QApplication([])
    product = ProductItem(
        image_paths=[_image(tmp_path / "rare-front.jpg", 160)],
        title="희소 상품",
        size="",
        recommended_price=0,
        sale_price=0,
        ai_suggested_price=73_000,
    )
    view = EditorView()
    view.set_products([product])

    badge = view.table.item(0, view.RECOMMENDED)
    assert badge.text() == "[시세 없음 · 가격 입력]"
    assert badge.foreground().color() == QColor("#f59e0b")
    assert view.table.item(0, view.SIZE).text() == "Free"
    editor = view.price_editor(product.id)
    assert editor is not None
    assert editor.placeholderText() == "AI 참고가: 73,000원"
    apply_button = view.table.cellWidget(0, view.SALE_PRICE).findChild(QToolButton)
    assert apply_button is not None

    apply_button.click()
    app.processEvents()

    assert product.sale_price == 73_000
    assert editor.text() == "73,000"
    view.shutdown()


def test_photo_review_can_change_representative(tmp_path):
    app = QApplication.instance() or QApplication([])
    product = _products(tmp_path)[0]
    original = product.representative_image
    dialog = ImageReviewDialog(product)
    changed: list[str] = []
    dialog.representativeChanged.connect(changed.append)

    dialog.image_list.setCurrentRow(1)
    dialog._set_representative()
    app.processEvents()

    assert product.representative_image != original
    assert changed == [product.representative_image]
    dialog.close()


def test_editor_delete_signal_uses_selected_rows(tmp_path):
    app = QApplication.instance() or QApplication([])
    products = _products(tmp_path)
    view = EditorView()
    requested: list[list[str]] = []
    view.deleteProductsRequested.connect(requested.append)
    view.set_products(products)
    view.table.clearSelection()
    view.table.selectRow(1)

    view._request_delete_selected()
    app.processEvents()

    assert requested == [[products[1].id]]
    assert view.delete_selected_button.objectName() == "dangerAction"
    view.shutdown()


def test_detail_reanalyze_emits_only_the_current_product(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    product = _products(tmp_path)[0]
    dialog = ProductDetailDialog(product)
    emitted: list[object] = []
    dialog.reanalyzeRequested.connect(emitted.append)
    monkeypatch.setattr(dialog, "_save", lambda: True)

    dialog._save_and_reanalyze()
    app.processEvents()

    assert emitted == [[product]]
    dialog.close()
