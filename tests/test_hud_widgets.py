from __future__ import annotations

import time
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtWidgets import QApplication

from core.models import ProductItem
from ui.hud_widgets import (
    ChipButtonGroup,
    evaluate_bunjang_readiness,
    evaluate_fruits_readiness,
)
from ui.main_window import MainWindow
import ui.main_window as main_window_module


def _photo(path):
    path.write_bytes(b"test image")
    return str(path.resolve())


def test_bunjang_readiness_uses_known_workbook_limits(tmp_path):
    product = ProductItem(
        image_paths=[_photo(tmp_path / "front.jpg")],
        title="브랜드 재킷 상품",
        category="자켓",
        sale_price=500,
        description="상태와 소재를 확인할 수 있는 상품 설명입니다.",
        condition="사용감 적음",
    )
    assert evaluate_bunjang_readiness(product) == (True, [])

    product.sale_price = 499
    ready, reasons = evaluate_bunjang_readiness(product)
    assert not ready
    assert any("500원" in reason for reason in reasons)
    product.sale_price = 500
    product.title = "제목" * 41
    ready, reasons = evaluate_bunjang_readiness(product)
    assert not ready
    assert any("2~40자" in reason for reason in reasons)


def test_fruits_readiness_maps_common_price_and_fields(tmp_path):
    product = ProductItem(
        image_paths=[_photo(tmp_path / "front.jpg")],
        title="나이키 블랙 패딩",
        seo_title="나이키 블랙 패딩",
        brand="나이키",
        gender_target="MEN",
        category="패딩",
        size="M",
        condition="사용감 적음",
        color="블랙",
        sale_price=45_000,
        description="실측과 상태를 사진과 함께 확인해 주세요.",
    )
    ready, reasons, mapped = evaluate_fruits_readiness(product)
    assert mapped["price"] == product.sale_price
    assert mapped["gender"] == "남성"
    assert mapped["color_id"] == 1
    assert ready, reasons


def test_chip_group_is_mouse_operable_and_emits_one_value():
    app = QApplication.instance() or QApplication([])
    chips = ChipButtonGroup([("남성", "MEN"), ("여성", "WOMEN")], value="MEN")
    changed = []
    chips.valueChanged.connect(changed.append)

    chips.button_for("WOMEN").click()
    app.processEvents()

    assert chips.value() == "WOMEN"
    assert changed == ["WOMEN"]
    assert chips.button_for("WOMEN").isChecked()


def test_main_window_enables_bunjang_and_confirms_before_background_submit(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    photo_path = tmp_path / "front.jpg"
    image = QImage(96, 96, QImage.Format.Format_RGB32)
    image.fill(QColor("#525252"))
    assert image.save(str(photo_path))
    product = ProductItem(
        image_paths=[str(photo_path)], title="남성 패딩 상품", category="남성의류 패딩/다운",
        sale_price=15_000, condition="사용감 적음",
        description="상품의 상태와 소재를 확인할 수 있는 상세 설명입니다.",
    )
    window = MainWindow()
    window._replace_products([product])
    assert window.bunjang_publish_button.isEnabled()
    assert window.market_launch_dock.layout().indexOf(window.export_button) >= 0
    assert window.bottom_box.layout().indexOf(window.export_button) == -1

    confirmations = []
    calls = []
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "question",
        lambda *_args, **_kwargs: confirmations.append(True)
        or main_window_module.QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(window.bunjang_session, "status", lambda: {
        "connected": True, "endpoint": "http://127.0.0.1:9222"
    })

    class FakePublisher:
        def __init__(self, session):
            calls.append(("session", session))

        def run(self, products, **kwargs):
            calls.append((list(products), kwargs["submit"]))
            return {"submit": True, "completed": len(products), "excel_path": "batch.xlsx", "messages": []}

    monkeypatch.setattr(main_window_module, "BunjangPublisher", FakePublisher)
    window._run_bunjang_publish(True)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and window._bunjang_worker is not None:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()

    assert confirmations == [True]
    assert calls[0] == ("session", window.bunjang_session)
    assert calls[1] == ([product], True)
    assert window._bunjang_worker is None
    window.close()


def test_integrated_fruits_action_uses_selected_shared_product_and_price(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    image_path = tmp_path / "front.png"
    image = QImage(96, 96, QImage.Format.Format_RGB32)
    image.fill(QColor("#303030"))
    assert image.save(str(image_path))
    product = ProductItem(
        image_paths=[str(image_path)],
        title="나이키 블랙 패딩",
        seo_title="나이키 블랙 패딩",
        brand="나이키",
        gender_target="MEN",
        category="패딩",
        size="M",
        condition="사용감 적음",
        color="블랙",
        sale_price=45_000,
        description="실측과 상태를 사진과 함께 확인해 주세요.",
    )
    window = MainWindow()
    window._replace_products([product])
    calls = []
    monkeypatch.setattr(
        window.fruits_view,
        "publish_products",
        lambda products, *, submit, studio_images: calls.append(
            (list(products), submit, studio_images)
        ) or True,
    )

    window._run_fruits_publish(False)
    app.processEvents()

    assert window.program_stack.count() == 2
    assert window.program_stack.currentWidget() is window.bunjang_page
    assert calls and calls[0][0] == [product]
    assert calls[0][0][0].sale_price == 45_000
    assert calls[0][1] is False
    window.close()
