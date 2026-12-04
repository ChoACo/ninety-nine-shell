from __future__ import annotations

from PyQt6.QtWidgets import QApplication

from core.models import ProductItem
from ui.main_window import MainWindow


def test_startup_shows_only_main_window_and_keeps_band_prepare_button_embedded():
    app = QApplication.instance() or QApplication([])
    window = MainWindow(start_program=1)
    window.show()
    app.processEvents()

    visible_top_levels = [widget for widget in QApplication.topLevelWidgets() if widget.isVisible()]
    assert visible_top_levels == [window]
    assert window.band_view.prepare_button.parentWidget() is window.band_view
    assert not window.band_view.prepare_button.isWindow()

    window.close()
    app.processEvents()


def test_market_publish_controls_start_disabled_and_follow_product_count():
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    controls = (
        window.bunjang_publish_button,
        window.fruits_publish_button,
        window.fruits_test_button,
        window.bunjang_test_button,
    )
    assert all(not button.isEnabled() for button in controls)

    window._replace_products([])
    assert all(not button.isEnabled() for button in controls)

    window._replace_products([ProductItem(image_paths=[])])
    assert all(button.isEnabled() for button in controls)
    assert all(button.property("compactPriceButton") is True for button in (
        window.apply_ai_price_button, *window.price_adjust_buttons
    ))

    window.close()
    app.processEvents()
