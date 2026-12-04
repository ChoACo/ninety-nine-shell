"""Reusable, mouse-first HUD widgets for the integrated market workspace."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMenu, QPushButton, QWidget

from core.fruits_mapper import FRUITS_COLORS, map_product_to_fruits
from core.models import ProductItem


class ChipButtonGroup(QWidget):
    """A compact exclusive-choice chip group with a stable public value."""

    valueChanged = pyqtSignal(object)

    def __init__(self, options, *, value=None, parent=None):
        super().__init__(parent)
        self._group_value = value
        self._buttons: dict[object, QPushButton] = {}
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(5)
        for label, option_value in options:
            button = QPushButton(str(label), self)
            button.setObjectName("hudChip")
            button.setMinimumHeight(28)
            button.setCheckable(True)
            button.clicked.connect(lambda _checked=False, v=option_value: self.set_value(v))
            self._buttons[option_value] = button
            self._layout.addWidget(button)
        self._layout.addStretch(1)
        if value in self._buttons:
            self.set_value(value, emit=False)

    def value(self):
        return self._group_value

    def set_value(self, value, *, emit=True):
        if value is not None and value not in self._buttons:
            return
        changed = value != self._group_value
        self._group_value = value
        for option, button in self._buttons.items():
            button.setChecked(value is not None and option == value)
        if emit and changed:
            self.valueChanged.emit(value)

    def button_for(self, value) -> QPushButton | None:
        return self._buttons.get(value)


class ColorSwatchBar(QWidget):
    """Frequently used Fruits colors plus an explicit full-palette menu."""

    colorChanged = pyqtSignal(str, int)
    _FEATURED = (1, 2, 3, 4, 7, 8, 9, 10)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._buttons: dict[int, QPushButton] = {}
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        for color_id in self._FEATURED:
            label, rgb = FRUITS_COLORS[color_id]
            button = QPushButton("", self)
            button.setObjectName("hudChip")
            button.setProperty("colorSwatch", "true")
            button.setCheckable(True)
            button.setToolTip(label)
            if rgb:
                button.setStyleSheet(
                    f"QPushButton#hudChip {{ background-color: rgb{rgb}; }}"
                    "QPushButton#hudChip:checked { border: 2px solid #f4f4f5; }"
                )
            else:
                button.setText(label[:1])
            button.clicked.connect(lambda _checked=False, cid=color_id: self.set_color(cid))
            self._buttons[color_id] = button
            layout.addWidget(button)
        self.more_button = QPushButton("전체 22색 ▾", self)
        self.more_button.setObjectName("hudChip")
        self.more_button.clicked.connect(self._show_palette)
        layout.addWidget(self.more_button)
        layout.addStretch(1)
        self._selected_id: int | None = None

    def _show_palette(self):
        menu = QMenu(self)
        for color_id, (label, _rgb) in FRUITS_COLORS.items():
            action = menu.addAction(f"{label}  ·  {color_id}")
            action.setData(color_id)
        action = menu.exec(self.more_button.mapToGlobal(self.more_button.rect().bottomLeft()))
        if action is not None:
            self.set_color(int(action.data()))

    def set_color(self, color_id: int, *, emit=True):
        if color_id not in FRUITS_COLORS:
            return
        changed = color_id != self._selected_id
        self._selected_id = color_id
        for key, button in self._buttons.items():
            button.setChecked(key == color_id)
        self.more_button.setText(f"{FRUITS_COLORS[color_id][0]} ▾")
        if emit and changed:
            self.colorChanged.emit(FRUITS_COLORS[color_id][0], color_id)

    def selected_color_id(self) -> int | None:
        return self._selected_id


def evaluate_bunjang_readiness(product: ProductItem) -> tuple[bool, list[str]]:
    """Validate against known official workbook constraints; do not guess UI state."""
    reasons: list[str] = []
    photos = len(product.image_paths)
    title = str(product.title or "").strip()
    description = str(product.description or "").strip()
    category = str(product.category or "").strip()
    if not 1 <= photos <= 12:
        reasons.append("사진은 1~12장이어야 합니다.")
    if not 2 <= len(title) <= 40:
        reasons.append("번개장터 공식 엑셀 기준 상품명은 2~40자여야 합니다.")
    if int(product.sale_price or 0) < 500:
        reasons.append("가격은 500원 이상이어야 합니다.")
    if len(description) < 10:
        reasons.append("상품 설명은 10자 이상 입력해야 합니다.")
    if len(description) > 2500:
        reasons.append("상품 설명은 2,500자 이하여야 합니다.")
    if not category or category.casefold() in {"기타", "미분류", "unknown"}:
        reasons.append("카테고리를 확인해야 합니다.")
    if str(product.condition or "").strip() not in {
        "새상품", "사용감 없음", "사용감 적음", "사용감 많음", "거의 새것", "중고"
    }:
        reasons.append("상품 상태를 확인해야 합니다.")
    return not reasons, reasons


def evaluate_fruits_readiness(
    product: ProductItem, studio_images: Mapping[str, str] | None = None
) -> tuple[bool, list[str], dict[str, Any]]:
    """Map the shared product to Fruits fields and preserve explicit review reasons."""
    try:
        mapped = map_product_to_fruits(product, studio_images)
    except Exception as exc:  # Mapping failures are a review state, never a UI crash.
        return False, [f"후루츠 필드 변환을 확인해야 합니다: {exc}"], {}
    reasons = list(mapped.get("review_reasons") or [])
    # The mapper intentionally warns that the dynamic brand result is not captured.
    # Keep that as a live-preview check, but do not block the local form test when
    # a query exists; FruitsPublisher verifies the selected hidden brand id.
    brand_notice = "브랜드 검색 결과/brand_id 옵션이 캡처되지 않아 선택 여부를 확인해야 합니다."
    if mapped.get("brand_search_query"):
        reasons = [reason for reason in reasons if reason != brand_notice]
    if int(mapped.get("price") or 0) <= 0:
        reasons.append("판매 가격을 입력해야 합니다.")
    reasons = list(dict.fromkeys(reasons))
    return not reasons, reasons, mapped


class DualMarketBadgeBar(QFrame):
    """Live readiness badges and a concise cross-market mapping summary."""

    reviewRequested = pyqtSignal(str, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("hudSubCard")
        self._product: ProductItem | None = None
        self._studio_images: Mapping[str, str] | None = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(9, 7, 9, 7)
        self.bunjang_badge = self._badge("⚡ 번개장터 · 상품 선택", "idle")
        self.fruits_badge = self._badge("🍒 후루츠패밀리 · 상품 선택", "idle")
        self.mapping_label = QLabel("공통 상품 정보가 플랫폼별 입력값으로 연결됩니다.")
        self.mapping_label.setObjectName("hudMuted")
        self.mapping_label.setWordWrap(True)
        layout.addWidget(self.bunjang_badge)
        layout.addWidget(self.fruits_badge)
        layout.addWidget(self.mapping_label, 1)
        self.bunjang_badge.clicked.connect(lambda: self._request("bunjang"))
        self.fruits_badge.clicked.connect(lambda: self._request("fruits"))

    @staticmethod
    def _badge(text: str, status: str) -> QPushButton:
        badge = QPushButton(text)
        badge.setObjectName("marketStatusBadge")
        badge.setProperty("status", status)
        badge.setToolTip("클릭하여 미비 항목 확인")
        return badge

    @staticmethod
    def _set_badge(button: QPushButton, platform: str, ready: bool, reasons: list[str]):
        button.setText(f"{'⚡ 번개장터' if platform == 'bunjang' else '🍒 후루츠패밀리'} · {'준비 완료' if ready else '검토 필요'}")
        button.setProperty("status", "ready" if ready else "warn")
        button.setToolTip("준비 완료" if ready else "검토 필요:\n• " + "\n• ".join(reasons))
        button.style().unpolish(button)
        button.style().polish(button)

    def set_product(self, product: ProductItem | None, studio_images=None):
        self._product = product
        self._studio_images = studio_images
        if product is None:
            self.bunjang_badge.setText("⚡ 번개장터 · 상품 선택")
            self.fruits_badge.setText("🍒 후루츠패밀리 · 상품 선택")
            self.mapping_label.setText("공통 상품 정보가 플랫폼별 입력값으로 연결됩니다.")
            for button in (self.bunjang_badge, self.fruits_badge):
                button.setProperty("status", "idle")
                button.style().unpolish(button)
                button.style().polish(button)
            return
        b_ready, b_reasons = evaluate_bunjang_readiness(product)
        f_ready, f_reasons, mapped = evaluate_fruits_readiness(product, studio_images)
        self._set_badge(self.bunjang_badge, "bunjang", b_ready, b_reasons)
        self._set_badge(self.fruits_badge, "fruits", f_ready, f_reasons)
        category_id = "확인 필요"
        try:
            from core.exporter import resolve_category_id
            category_id = str(resolve_category_id(product.category, product.gender_target))
        except Exception:
            pass
        fruits_path = " > ".join(str(mapped.get(key) or "확인 필요") for key in ("gender", "category", "subcategory"))
        self.mapping_label.setText(f"⚡ {category_id}  ·  🍒 {fruits_path}  ·  사이즈 {mapped.get('size') or '확인 필요'}")

    def _request(self, platform: str):
        product = self._product
        if product is None:
            return
        if platform == "bunjang":
            _ready, reasons = evaluate_bunjang_readiness(product)
        else:
            _ready, reasons, _mapped = evaluate_fruits_readiness(product, self._studio_images)
        self.reviewRequested.emit(platform, reasons)


__all__ = [
    "ChipButtonGroup", "ColorSwatchBar", "DualMarketBadgeBar",
    "evaluate_bunjang_readiness", "evaluate_fruits_readiness",
]
