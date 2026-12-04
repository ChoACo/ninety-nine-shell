from __future__ import annotations

import re
from collections import OrderedDict
from pathlib import Path

from PyQt6.QtCore import QSize, Qt, QThread, QThreadPool, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QImage, QKeySequence, QPalette, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core.models import ProductItem
from core.thumbnails import load_thumbnail
from core.workers import Worker

ROLE_PRODUCT_ID = int(Qt.ItemDataRole.UserRole)
ROLE_IMAGE_PATH = ROLE_PRODUCT_ID + 1


class ImageReviewDialog(QDialog):
    """Asynchronously review every photo and choose a representative image."""

    representativeChanged = pyqtSignal(str)

    def __init__(self, product: ProductItem, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.product = product
        self.setObjectName("imageReviewDialog")
        self.setWindowTitle(f"사진 재확인 · {product.display_name}")
        self.resize(1_050, 720)
        self._workers: set[Worker] = set()
        self._requested: set[tuple[str, int]] = set()
        self._cache: dict[str, QPixmap] = {}
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(2, min(4, QThread.idealThreadCount() or 2)))

        root = QVBoxLayout(self)
        help_label = QLabel(
            "사진을 선택해 크게 확인하고, 대표 이미지로 지정할 수 있습니다. "
            "원본 대신 축소 썸네일을 비동기로 불러옵니다."
        )
        help_label.setWordWrap(True)
        root.addWidget(help_label)

        body = QHBoxLayout()
        self.image_list = QListWidget()
        self.image_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.image_list.setIconSize(QSize(140, 140))
        self.image_list.setGridSize(QSize(170, 180))
        self.image_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.image_list.setMinimumWidth(520)
        body.addWidget(self.image_list, 1)

        preview_column = QVBoxLayout()
        self.preview = QLabel("사진을 선택하세요.")
        self.preview.setObjectName("imagePreview")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(420, 500)
        preview_column.addWidget(self.preview, 1)
        self.set_representative_button = QPushButton("대표 이미지로 지정")
        self.set_representative_button.setEnabled(False)
        preview_column.addWidget(self.set_representative_button)
        body.addLayout(preview_column, 1)
        root.addLayout(body, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        self.finished.connect(lambda _result: self._shutdown_pool())
        root.addWidget(buttons)

        self.image_list.currentItemChanged.connect(self._selection_changed)
        self.image_list.itemDoubleClicked.connect(
            lambda _item: self._set_representative()
        )
        self.set_representative_button.clicked.connect(self._set_representative)

        for image in product.images:
            label = Path(image.path).name
            if image.path == product.representative_image:
                label = f"★ {label}"
            item = QListWidgetItem(label)
            item.setData(ROLE_IMAGE_PATH, image.path)
            item.setToolTip(image.path)
            self.image_list.addItem(item)
            self._request(image.path, 180)
        if self.image_list.count():
            self.image_list.setCurrentRow(0)

    def _start_worker(self, worker: Worker) -> None:
        self._workers.add(worker)
        worker.signals.finished.connect(
            lambda current=worker: self._workers.discard(current)
        )
        self._pool.start(worker)

    def _request(self, image_path: str, size: int) -> None:
        key = (image_path, size)
        if not image_path or key in self._requested:
            return
        self._requested.add(key)
        worker = Worker(load_thumbnail, image_path, size)
        worker.signals.result.connect(
            lambda result, requested_size=size: self._thumbnail_loaded(
                result, requested_size
            )
        )
        worker.signals.error.connect(
            lambda _message, _trace, failed_key=key: self._requested.discard(failed_key)
        )
        self._start_worker(worker)

    def _thumbnail_loaded(self, result: tuple[str, QImage], size: int) -> None:
        image_path, image = result
        pixmap = QPixmap.fromImage(image)
        if size >= 700:
            self._show_preview(image_path, pixmap)
            return
        self._cache[image_path] = pixmap
        for index in range(self.image_list.count()):
            item = self.image_list.item(index)
            if item and item.data(ROLE_IMAGE_PATH) == image_path:
                item.setIcon(QIcon(pixmap))
        current = self.image_list.currentItem()
        if current and current.data(ROLE_IMAGE_PATH) == image_path:
            self._show_preview(image_path, pixmap)

    def _selection_changed(self, current: QListWidgetItem | None) -> None:
        image_path = current.data(ROLE_IMAGE_PATH) if current else ""
        self.set_representative_button.setEnabled(bool(image_path))
        if not image_path:
            return
        cached = self._cache.get(image_path)
        if cached:
            self._show_preview(image_path, cached)
        else:
            self.preview.setText("사진 불러오는 중…")
        self._request(image_path, 900)

    def _show_preview(self, image_path: str, pixmap: QPixmap) -> None:
        current = self.image_list.currentItem()
        if not current or current.data(ROLE_IMAGE_PATH) != image_path:
            return
        self.preview.setPixmap(
            pixmap.scaled(
                self.preview.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _set_representative(self) -> None:
        current = self.image_list.currentItem()
        image_path = current.data(ROLE_IMAGE_PATH) if current else ""
        if not image_path or image_path not in self.product.image_paths:
            return
        self.product.main_image = image_path
        for index in range(self.image_list.count()):
            item = self.image_list.item(index)
            if not item:
                continue
            path = item.data(ROLE_IMAGE_PATH)
            item.setText(
                f"★ {Path(path).name}" if path == image_path else Path(path).name
            )
        self.representativeChanged.emit(image_path)

    def closeEvent(self, event) -> None:
        self._shutdown_pool()
        super().closeEvent(event)

    def _shutdown_pool(self) -> None:
        self._pool.clear()
        self._pool.waitForDone(1_000)


class ProductDetailDialog(QDialog):
    """Edit the full product record outside the photo-focused workspace tab."""

    productSaved = pyqtSignal(str)
    reanalyzeRequested = pyqtSignal(object)

    def __init__(self, product: ProductItem, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.product = product
        self.setWindowTitle(f"상품 상세정보 · {product.display_name}")
        self.resize(680, 650)
        root = QVBoxLayout(self)
        form = QFormLayout()
        self.title_edit = QLineEdit(product.title)
        self.brand_edit = QLineEdit(product.brand)
        self.size_edit = QLineEdit(product.size)
        self.category_edit = QLineEdit(product.category)
        self.price_edit = QLineEdit(f"{product.sale_price:,}" if product.sale_price else "")
        self.tags_edit = QLineEdit(" ".join(f"#{tag}" for tag in product.hashtags))
        self.description_edit = QPlainTextEdit(product.description)
        self.description_edit.setMinimumHeight(180)
        for label, widget in (
            ("상품명", self.title_edit),
            ("브랜드", self.brand_edit),
            ("사이즈", self.size_edit),
            ("카테고리", self.category_edit),
            ("판매희망가", self.price_edit),
            ("태그", self.tags_edit),
            ("상세 설명", self.description_edit),
        ):
            form.addRow(label, widget)
        root.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        reanalyze = QPushButton("저장 후 이 상품만 AI 재분석")
        reanalyze.clicked.connect(self._save_and_reanalyze)
        root.addWidget(reanalyze)

    def _save_and_reanalyze(self) -> None:
        if self._save():
            self.reanalyzeRequested.emit([self.product])

    def _save(self) -> None:
        try:
            sale_price = EditorView._parse_price(self.price_edit.text())
        except ValueError as exc:
            self.price_edit.setFocus()
            self.price_edit.setToolTip(str(exc))
            return False
        self.product.title = self.title_edit.text().strip()
        self.product.seo_title = self.product.title
        self.product.brand = self.brand_edit.text().strip()
        self.product.size = self.size_edit.text().strip() or "Free"
        self.product.category = self.category_edit.text().strip() or "기타"
        self.product.sale_price = sale_price
        self.product.hashtags = EditorView._parse_tags(self.tags_edit.text())
        self.product.description = self.description_edit.toPlainText().strip()
        self.product.mark_manual(
            "title",
            "seo_title",
            "brand",
            "size",
            "category",
            "sale_price",
            "hashtags",
            "description",
        )
        self.productSaved.emit(self.product.id)
        self.accept()
        return True


class EditorView(QWidget):
    """Bulk editor backed directly by ``ProductItem`` instances."""

    productActivated = pyqtSignal(str)
    productEdited = pyqtSignal(str)
    representativeChanged = pyqtSignal(str, str)
    exportRequested = pyqtSignal(object)
    message = pyqtSignal(str)
    deleteProductsRequested = pyqtSignal(object)
    reanalyzeRequested = pyqtSignal(object)
    detailsRequested = pyqtSignal(str)

    HEADERS = (
        "선택",
        "썸네일",
        "사진수",
        "상품명",
        "브랜드",
        "카테고리",
        "사이즈(Free)",
        "연식",
        "추천가",
        "판매희망가",
        "태그",
        "상태",
    )
    (
        SELECT,
        THUMBNAIL,
        IMAGE_COUNT,
        TITLE,
        BRAND,
        CATEGORY,
        SIZE,
        VINTAGE_ERA,
        RECOMMENDED,
        SALE_PRICE,
        TAGS,
        CONDITION,
    ) = range(len(HEADERS))
    EDITABLE_COLUMNS = frozenset(
        {TITLE, BRAND, CATEGORY, SIZE, VINTAGE_ERA, TAGS, CONDITION}
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("bulkEditor")
        self._products: OrderedDict[str, ProductItem] = OrderedDict()
        self._rows: dict[str, int] = {}
        self._loading = False
        self._checked_ids: set[str] = set()
        self._workers: set[Worker] = set()
        self._requested: set[str] = set()
        self._thumbnail_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._thumbnail_overrides: dict[str, str] = {}
        self._price_editors: dict[str, QLineEdit] = {}
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(2, min(4, QThread.idealThreadCount() or 2)))

        root = QVBoxLayout(self)
        actions = QHBoxLayout()
        self.summary_label = QLabel("상품 0개 · 선택 0개")
        self.summary_label.setObjectName("sectionSummary")
        self.select_all_button = QPushButton("전체 선택")
        self.clear_selection_button = QPushButton("선택 해제")
        self.export_selected_button = QPushButton("선택 상품 엑셀")
        self.export_all_button = QPushButton("전체 상품 엑셀")
        self.delete_selected_button = QPushButton("선택 상품 삭제")
        self.reanalyze_button = QPushButton("AI 재분석")
        self.details_button = QPushButton("상품 상세정보 보기")
        self.delete_selected_button.setObjectName("dangerAction")
        self.export_selected_button.setObjectName("export_button")
        self.export_all_button.setObjectName("export_button")
        actions.addWidget(self.summary_label)
        actions.addStretch(1)
        actions.addWidget(self.select_all_button)
        actions.addWidget(self.clear_selection_button)
        actions.addWidget(self.delete_selected_button)
        actions.addWidget(self.reanalyze_button)
        actions.addWidget(self.details_button)
        actions.addWidget(self.export_selected_button)
        actions.addWidget(self.export_all_button)
        root.addLayout(actions)

        self.table = QTableWidget(0, len(self.HEADERS))
        self.table.setObjectName("bulkProductTable")
        self.table.setHorizontalHeaderLabels(self.HEADERS)
        self.table.setIconSize(QSize(76, 76))
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
            | QAbstractItemView.EditTrigger.SelectedClicked
        )
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setMinimumHeight(44)
        self.table.setColumnWidth(self.SELECT, 54)
        self.table.setColumnWidth(self.THUMBNAIL, 100)
        self.table.setColumnWidth(self.IMAGE_COUNT, 65)
        self.table.setColumnWidth(self.TITLE, 280)
        self.table.setColumnWidth(self.BRAND, 130)
        self.table.setColumnWidth(self.CATEGORY, 180)
        self.table.setColumnWidth(self.SIZE, 90)
        self.table.setColumnWidth(self.VINTAGE_ERA, 125)
        self.table.setColumnWidth(self.RECOMMENDED, 105)
        self.table.setColumnWidth(self.SALE_PRICE, 220)
        self.table.setColumnWidth(self.TAGS, 230)
        self.table.setColumnWidth(self.CONDITION, 110)
        self.table.horizontalHeader().setStretchLastSection(True)
        for hidden_column in (
            self.SELECT,
            self.IMAGE_COUNT,
            self.BRAND,
            self.VINTAGE_ERA,
            self.RECOMMENDED,
            self.CONDITION,
        ):
            self.table.setColumnHidden(hidden_column, True)
        header = self.table.horizontalHeader()
        header.moveSection(header.visualIndex(self.SIZE), header.visualIndex(self.CATEGORY))
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        root.addWidget(self.table, 1)

        self.select_all_button.clicked.connect(self.select_all)
        self.clear_selection_button.clicked.connect(self.clear_selection)
        self.export_selected_button.clicked.connect(self._request_selected_export)
        self.export_all_button.clicked.connect(
            lambda: self.exportRequested.emit(list(self._products.values()))
        )
        self.delete_selected_button.clicked.connect(self._request_delete_selected)
        self.reanalyze_button.clicked.connect(self._request_reanalysis)
        self.details_button.clicked.connect(self._open_selected_details)
        self.table.itemChanged.connect(self._item_changed)
        self.table.cellDoubleClicked.connect(self._cell_double_clicked)
        self.table.customContextMenuRequested.connect(self._open_context_menu)
        delete_shortcut = QShortcut(QKeySequence.StandardKey.Delete, self.table)
        delete_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        delete_shortcut.activated.connect(self._request_delete_selected)
        self._delete_shortcut = delete_shortcut
        self._update_actions()

    @staticmethod
    def _read_only_item(text: str = "") -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        return item

    @staticmethod
    def _price_text(value: object) -> str:
        try:
            return f"{max(0, int(value or 0)):,}"
        except (TypeError, ValueError):
            return "0"

    @staticmethod
    def _parse_price(text: str) -> int:
        cleaned = re.sub(r"[\s,원₩]", "", text)
        if not cleaned:
            return 0
        if not cleaned.isdigit():
            raise ValueError("가격은 0 이상의 숫자로 입력해 주세요.")
        value = int(cleaned)
        if value > 100_000_000:
            raise ValueError("가격은 1억원 이하로 입력해 주세요.")
        return value

    @staticmethod
    def _parse_tags(text: str) -> list[str]:
        return list(
            dict.fromkeys(
                part.lstrip("#")
                for part in re.split(r"[,\s]+", text.strip())
                if part.lstrip("#")
            )
        )

    def set_products(self, products: list[ProductItem]) -> None:
        previous_ids = set(self._products)
        self._checked_ids.intersection_update(product.id for product in products)
        for product in products:
            if product.id not in previous_ids:
                self._checked_ids.add(product.id)
        self._products = OrderedDict((product.id, product) for product in products)
        self._price_editors.clear()
        self._loading = True
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(products))
        self._rows.clear()
        for row, product in enumerate(products):
            self._rows[product.id] = row
            self._populate_row(row, product)
        self.table.setUpdatesEnabled(True)
        self._loading = False
        self._update_actions()

    def _populate_row(self, row: int, product: ProductItem) -> None:
        self.table.setRowHeight(row, 88)
        select_item = self._read_only_item()
        select_item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        select_item.setCheckState(
            Qt.CheckState.Checked
            if product.id in self._checked_ids
            else Qt.CheckState.Unchecked
        )
        select_item.setData(ROLE_PRODUCT_ID, product.id)
        self.table.setItem(row, self.SELECT, select_item)

        display_path = self._thumbnail_overrides.get(
            product.representative_image, product.representative_image
        )
        thumbnail = self._read_only_item(Path(product.representative_image).name)
        thumbnail.setData(ROLE_PRODUCT_ID, product.id)
        thumbnail.setData(ROLE_IMAGE_PATH, product.representative_image)
        thumbnail.setToolTip("더블클릭하여 모든 사진 재확인")
        cached = self._thumbnail_cache.get(display_path)
        if cached:
            thumbnail.setIcon(QIcon(cached))
        self.table.setItem(row, self.THUMBNAIL, thumbnail)
        self._request_thumbnail(product.representative_image)

        count = self._read_only_item(str(len(product.image_paths)))
        count.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        count.setToolTip("더블클릭하여 모든 사진 재확인")
        self.table.setItem(row, self.IMAGE_COUNT, count)
        values = {
            self.TITLE: product.title,
            self.BRAND: product.brand,
            self.CATEGORY: product.category,
            self.SIZE: product.size or "Free",
            self.VINTAGE_ERA: product.vintage_era,
            self.RECOMMENDED: (
                self._price_text(product.recommended_price)
                if product.recommended_price > 0
                else "[시세 없음 · 가격 입력]"
            ),
            self.TAGS: " ".join(f"#{tag.lstrip('#')}" for tag in product.hashtags),
            self.CONDITION: product.condition,
        }
        for column, value in values.items():
            item = QTableWidgetItem(str(value))
            if column not in self.EDITABLE_COLUMNS:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if column in {self.RECOMMENDED, self.SALE_PRICE}:
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
            item.setData(ROLE_PRODUCT_ID, product.id)
            if column == self.RECOMMENDED and product.recommended_price <= 0:
                item.setForeground(QColor("#f59e0b"))
                item.setBackground(QColor("#3b2a12"))
                item.setToolTip(
                    "4대 플랫폼에서 시세를 찾지 못했습니다. 판매희망가를 확인해 주세요."
                )
            self.table.setItem(row, column, item)
        sale_item = self._read_only_item()
        sale_item.setData(ROLE_PRODUCT_ID, product.id)
        self.table.setItem(row, self.SALE_PRICE, sale_item)
        self._install_sale_price_editor(row, product)

    def _install_sale_price_editor(self, row: int, product: ProductItem) -> None:
        shell = QWidget(self.table)
        layout = QHBoxLayout(shell)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        editor = QLineEdit(shell)
        editor.setObjectName("salePriceEditor")
        editor.setAlignment(Qt.AlignmentFlag.AlignRight)
        editor.setText(
            self._price_text(product.sale_price) if product.sale_price > 0 else ""
        )
        if product.ai_suggested_price > 0:
            editor.setPlaceholderText(
                f"AI 참고가: {product.ai_suggested_price:,}원"
            )
        else:
            editor.setPlaceholderText("판매희망가 입력")
        if product.recommended_price <= 0:
            palette = editor.palette()
            palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#b45309"))
            editor.setPalette(palette)
            editor.setStyleSheet(
                "background: #18181b; color: #f4f4f5; "
                "border: 1px solid #a1a1aa;"
            )
        editor.editingFinished.connect(
            lambda product_id=product.id, current=editor: self._sale_price_edited(
                product_id, current
            )
        )
        layout.addWidget(editor, 1)
        if product.sale_price <= 0 and product.ai_suggested_price > 0:
            apply_button = QToolButton(shell)
            apply_button.setText("AI가 적용")
            apply_button.setToolTip(
                f"AI 참고가 {product.ai_suggested_price:,}원을 판매희망가로 적용"
            )
            apply_button.setStyleSheet(
                "QToolButton { color: #f4f4f5; border: 1px solid #52525b; "
                "border-radius: 4px; padding: 4px; background: #242428; }"
                "QToolButton:hover { background: #2d2d33; }"
            )
            apply_button.clicked.connect(
                lambda _checked=False, product_id=product.id, current=editor: (
                    self._apply_ai_suggestion(product_id, current)
                )
            )
            layout.addWidget(apply_button)
        self._price_editors[product.id] = editor
        self.table.setCellWidget(row, self.SALE_PRICE, shell)

    def price_editor(self, product_id: str) -> QLineEdit | None:
        return self._price_editors.get(product_id)

    def _apply_ai_suggestion(self, product_id: str, editor: QLineEdit) -> None:
        product = self._products.get(product_id)
        if product is None or product.ai_suggested_price <= 0:
            return
        editor.setText(self._price_text(product.ai_suggested_price))
        self._sale_price_edited(product_id, editor)

    def _sale_price_edited(self, product_id: str, editor: QLineEdit) -> None:
        product = self._products.get(product_id)
        if product is None:
            return
        try:
            product.sale_price = self._parse_price(editor.text())
        except ValueError as exc:
            self.message.emit(str(exc))
            editor.setText(
                self._price_text(product.sale_price) if product.sale_price > 0 else ""
            )
            return
        editor.setText(
            self._price_text(product.sale_price) if product.sale_price > 0 else ""
        )
        product.mark_manual("sale_price")
        self.productEdited.emit(product_id)

    def refresh_product(self, product_id: str) -> None:
        row = self._rows.get(product_id)
        product = self._products.get(product_id)
        if row is None or product is None:
            return
        checked = product_id in self._checked_ids
        self._loading = True
        self._populate_row(row, product)
        self._loading = False
        if checked:
            self._checked_ids.add(product_id)

    def set_thumbnail_overrides(self, mapping: dict[str, str]) -> None:
        """Switch table previews to derived images without changing product data."""

        self._thumbnail_overrides = {
            str(Path(source).resolve()): str(Path(target).resolve())
            for source, target in mapping.items()
            if source and target and Path(target).is_file()
        }
        self._requested.clear()
        for product_id in list(self._products):
            self.refresh_product(product_id)

    def selected_products(self) -> list[ProductItem]:
        return [
            product
            for product_id, product in self._products.items()
            if product_id in self._checked_ids
        ]

    def select_all(self) -> None:
        self._loading = True
        self._checked_ids = set(self._products)
        for row in range(self.table.rowCount()):
            item = self.table.item(row, self.SELECT)
            if item:
                item.setCheckState(Qt.CheckState.Checked)
        self._loading = False
        self._update_actions()

    def clear_selection(self) -> None:
        self._loading = True
        self._checked_ids.clear()
        for row in range(self.table.rowCount()):
            item = self.table.item(row, self.SELECT)
            if item:
                item.setCheckState(Qt.CheckState.Unchecked)
        self._loading = False
        self._update_actions()

    def _item_changed(self, item: QTableWidgetItem) -> None:
        if self._loading:
            return
        product_id = item.data(ROLE_PRODUCT_ID)
        product = self._products.get(product_id)
        if not product:
            return
        if item.column() == self.SELECT:
            if item.checkState() == Qt.CheckState.Checked:
                self._checked_ids.add(product_id)
            else:
                self._checked_ids.discard(product_id)
            self._update_actions()
            return
        try:
            if item.column() == self.TITLE:
                product.title = item.text().strip()
                product.seo_title = product.title
                product.mark_manual("title", "seo_title")
            elif item.column() == self.BRAND:
                product.brand = item.text().strip()
                product.mark_manual("brand")
            elif item.column() == self.CATEGORY:
                product.category = item.text().strip() or "기타"
                product.mark_manual("category")
            elif item.column() == self.SIZE:
                product.size = item.text().strip() or "Free"
                product.mark_manual("size")
            elif item.column() == self.VINTAGE_ERA:
                product.vintage_era = item.text().strip()
            elif item.column() == self.TAGS:
                product.hashtags = self._parse_tags(item.text())
                product.mark_manual("hashtags")
            elif item.column() == self.CONDITION:
                product.condition = item.text().strip() or "중고"
            else:
                return
        except ValueError as exc:
            self.message.emit(str(exc))
            self.refresh_product(product_id)
            return
        self.productEdited.emit(product_id)

    def _cell_double_clicked(self, row: int, column: int) -> None:
        if column == self.SELECT:
            item = self.table.item(row, self.SELECT)
            product_id = item.data(ROLE_PRODUCT_ID) if item else ""
            if product_id:
                self.productActivated.emit(product_id)
            return
        if column not in {self.THUMBNAIL, self.IMAGE_COUNT}:
            return
        item = self.table.item(row, self.SELECT)
        product = self._products.get(item.data(ROLE_PRODUCT_ID) if item else "")
        if not product:
            return
        dialog = ImageReviewDialog(product, self)
        dialog.representativeChanged.connect(
            lambda path, current=product: self._representative_changed(current, path)
        )
        dialog.exec()

    def _request_reanalysis(self) -> None:
        row_ids = self.selected_row_product_ids()
        selected = [
            self._products[product_id]
            for product_id in row_ids
            if product_id in self._products
        ] or self.selected_products()
        if not selected:
            self.message.emit("AI로 재분석할 상품을 선택해 주세요.")
            return
        self.reanalyzeRequested.emit(selected)

    def _open_selected_details(self) -> None:
        product_ids = self.selected_row_product_ids()
        if len(product_ids) != 1:
            self.message.emit("상세정보를 볼 상품 한 개를 선택해 주세요.")
            return
        product = self._products.get(product_ids[0])
        if product is None:
            return
        dialog = ProductDetailDialog(product, self)
        dialog.productSaved.connect(self._detail_saved)
        dialog.reanalyzeRequested.connect(self.reanalyzeRequested.emit)
        dialog.exec()

    def _detail_saved(self, product_id: str) -> None:
        self.refresh_product(product_id)
        self.productEdited.emit(product_id)
        self.detailsRequested.emit(product_id)

    def _representative_changed(self, product: ProductItem, image_path: str) -> None:
        self.refresh_product(product.id)
        self.representativeChanged.emit(product.id, image_path)
        self.productEdited.emit(product.id)

    def _request_selected_export(self) -> None:
        row_ids = self.selected_row_product_ids()
        selected = [
            self._products[product_id]
            for product_id in row_ids
            if product_id in self._products
        ] or self.selected_products()
        if not selected:
            self.message.emit("엑셀로 내보낼 상품을 하나 이상 선택해 주세요.")
            return
        self.exportRequested.emit(selected)

    def selected_row_product_ids(self) -> list[str]:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        if not rows and self.table.currentRow() >= 0:
            rows = [self.table.currentRow()]
        product_ids: list[str] = []
        for row in rows:
            item = self.table.item(row, self.SELECT)
            product_id = item.data(ROLE_PRODUCT_ID) if item else ""
            if product_id and product_id not in product_ids:
                product_ids.append(product_id)
        return product_ids

    def _request_delete_selected(self) -> None:
        product_ids = self.selected_row_product_ids()
        if not product_ids:
            self.message.emit("삭제할 상품 행을 선택해 주세요.")
            return
        self.deleteProductsRequested.emit(product_ids)

    def _open_context_menu(self, position) -> None:
        item = self.table.itemAt(position)
        if item is not None and item.row() not in {
            index.row() for index in self.table.selectedIndexes()
        }:
            self.table.clearSelection()
            self.table.selectRow(item.row())
            self.table.setCurrentCell(item.row(), item.column())
        menu = QMenu(self.table)
        details_action = menu.addAction("상세 검수로 열기")
        analyze_action = menu.addAction("선택 상품 AI 재분석")
        menu.addSeparator()
        delete_action = menu.addAction("선택 상품 삭제")
        selected_ids = self.selected_row_product_ids()
        details_action.setEnabled(len(selected_ids) == 1)
        analyze_action.setEnabled(bool(selected_ids))
        delete_action.setEnabled(bool(self.selected_row_product_ids()))
        selected = menu.exec(self.table.viewport().mapToGlobal(position))
        if selected == details_action and len(selected_ids) == 1:
            self.productActivated.emit(selected_ids[0])
        elif selected == analyze_action and selected_ids:
            self.reanalyzeRequested.emit([
                self._products[product_id] for product_id in selected_ids
                if product_id in self._products
            ])
        elif selected == delete_action:
            self._request_delete_selected()

    def _update_actions(self) -> None:
        selected_count = len(self._checked_ids & set(self._products))
        total = len(self._products)
        self.summary_label.setText(f"상품 {total}개 · 선택 {selected_count}개")
        self.select_all_button.setEnabled(bool(total) and selected_count < total)
        self.clear_selection_button.setEnabled(selected_count > 0)
        self.delete_selected_button.setEnabled(total > 0)
        self.export_selected_button.setEnabled(selected_count > 0)
        self.export_all_button.setEnabled(total > 0)
        self.reanalyze_button.setEnabled(selected_count > 0 or total > 0)
        self.details_button.setEnabled(total > 0)

    def _request_thumbnail(self, image_path: str) -> None:
        display_path = self._thumbnail_overrides.get(image_path, image_path)
        request_key = f"{image_path}|{display_path}"
        if not image_path or request_key in self._requested:
            return
        cached = self._thumbnail_cache.get(display_path)
        if cached is not None:
            self._apply_thumbnail(image_path, cached)
            return
        self._requested.add(request_key)
        worker = Worker(load_thumbnail, display_path, 96)
        worker.signals.result.connect(
            lambda result, logical_path=image_path, key=request_key: self._thumbnail_loaded(
                result, logical_path, key
            )
        )
        worker.signals.error.connect(
            lambda _message, _trace, key=request_key: self._requested.discard(key)
        )
        self._workers.add(worker)
        worker.signals.finished.connect(
            lambda current=worker: self._workers.discard(current)
        )
        self._pool.start(worker)

    def _thumbnail_loaded(
        self, result: tuple[str, QImage], logical_path: str, request_key: str
    ) -> None:
        self._requested.discard(request_key)
        display_path, image = result
        pixmap = QPixmap.fromImage(image)
        self._thumbnail_cache[display_path] = pixmap
        self._thumbnail_cache.move_to_end(display_path)
        while len(self._thumbnail_cache) > 500:
            self._thumbnail_cache.popitem(last=False)
        self._apply_thumbnail(logical_path, pixmap)

    def _apply_thumbnail(self, logical_path: str, pixmap: QPixmap) -> None:
        for product_id, row in self._rows.items():
            product = self._products.get(product_id)
            item = self.table.item(row, self.THUMBNAIL)
            if product and item and product.representative_image == logical_path:
                item.setIcon(QIcon(pixmap))

    def shutdown(self) -> None:
        self._pool.clear()
        self._pool.waitForDone(1_000)
