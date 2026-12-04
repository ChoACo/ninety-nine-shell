from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from functools import lru_cache
import json
from PyQt6.QtCore import QThreadPool, Qt, QDateTime, QDate, QTime, QSize, QTimer, pyqtSignal, QLockFile, QEvent
from PyQt6.QtGui import QIcon, QImageReader, QKeySequence, QPixmap, QShortcut
from PyQt6.QtWidgets import (QLabel, QPushButton, QHBoxLayout, QVBoxLayout, QWidget,
    QGroupBox, QFrame, QListWidget, QPlainTextEdit, QDateTimeEdit, QFileDialog, QMessageBox,
    QSplitter, QAbstractItemView, QComboBox, QLineEdit, QFormLayout, QInputDialog, QListWidgetItem, QScrollArea,
    QProgressBar, QApplication, QToolButton, QMenu, QDialog, QDialogButtonBox, QSpinBox, QCheckBox)

from core.band_session import BandSession, DEFAULT_BAND_URL
from core.band_jobs import (
    DEFAULT_PRICE_TABLE, BandJob, KST, band_price, earliest_schedule,
    job_price, listing_text, load_jobs, normalize_price_table, save_jobs,
)
from core.band_accounts import BandAccounts
from core.band_catalog import BandCatalog
from core.band_batch import BandBatch, archive_completed, inspect_account_reservations
from core.band_inventory import (
    ACTIVE, EXPIRED, SOLD, BandInventoryStore, RotationPlan, PlannedSlot,
    build_jobs_from_plan, select_rotation_batch,
)
from core.band_sold_scanner import BandSoldScanner
from core.catalog_normalization import DEFAULT_LUXURY_BRANDS, is_luxury_brand
from core.workers import Worker
from ui.hud_widgets import ChipButtonGroup


@lru_cache(maxsize=512)
def _thumbnail(path, modified):
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid():
        reader.setScaledSize(size.scaled(QSize(64, 64), Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    return QIcon(QPixmap.fromImage(image)) if not image.isNull() else QIcon()


def photo_icon(path):
    try:
        return _thumbnail(path, Path(path).stat().st_mtime_ns)
    except OSError:
        return QIcon()


def parse_price_text(text) -> int:
    digits = "".join(ch for ch in str(text or "") if ch.isdigit())
    return int(digits) if digits else 0


def band_view_price_text(job) -> str:
    if not job or not getattr(job, "price", 0):
        return ""
    return f"{int(job.price):,}".replace(",", ".")


class BandView(QWidget):
    importRequested = pyqtSignal()
    settingsRequested = pyqtSignal()

    def __init__(self, parent=None, *, credentials_provider=None, knowledge_provider=None):
        super().__init__(parent)
        self.accounts_store = BandAccounts()
        self.accounts = self.accounts_store.load()
        self.inventory_store = BandInventoryStore(self.accounts_store.root / "band_inventory.json")
        self.session = self.accounts_store.session(self.accounts[0])
        # Preserve the existing journal and default login profile.
        self.jobs_path = self.accounts_store.root / "default" / "jobs.json"
        self.jobs = []
        self._queue_error = False
        self._worker = None
        self._task_name = "대기 중"
        self._content_dirty = False
        self._loading_form = False
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._publish_lock = QLockFile(str(self.accounts_store.root / "default" / "publish.lock"))
        self._publish_lock.setStaleLockTime(0)
        self.catalog = BandCatalog(self.accounts_store.root / "analysis-cache",
            credentials_provider=credentials_provider, knowledge_provider=knowledge_provider)
        self.source_folder = ""
        self.source_photos = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)
        top_cards = QHBoxLayout()
        top_cards.setSpacing(10)
        card = QGroupBox("네이버밴드 · 2계정 고정 관리 & 예약 등록")
        card.setObjectName("hudCard")
        card_layout = QVBoxLayout(card)
        self.account_combo = QComboBox()
        self.account_combo.hide()
        self.slot_login_buttons = []
        self.slot_check_buttons = []
        self.slot_enabled_checks = []
        for index, title in enumerate(("계정 1", "계정 2")):
            slot_card = QFrame()
            slot_card.setObjectName("hudSubCard")
            slot_row = QHBoxLayout(slot_card)
            slot_row.addWidget(QLabel(title))
            enabled = QCheckBox("사용")
            login = QPushButton("로그인")
            inspect = QPushButton("예약글 확인")
            enabled.toggled.connect(lambda checked, slot=index: self._set_account_enabled(slot, checked))
            login.clicked.connect(lambda _checked=False, slot=index: self._open_account(slot))
            inspect.clicked.connect(lambda _checked=False, slot=index: self._inspect_account(slot))
            slot_row.addWidget(enabled)
            slot_row.addWidget(login)
            slot_row.addWidget(inspect)
            slot_row.addStretch()
            card_layout.addWidget(slot_card)
            self.slot_enabled_checks.append(enabled)
            self.slot_login_buttons.append(login)
            self.slot_check_buttons.append(inspect)
        self.open_button = self.slot_login_buttons[0]
        self.check_button = self.slot_check_buttons[0]
        self.status_label = QLabel("① 사진 폴더 선택 · 자동 준비 → ② 날짜 선택 · 예약 등록")
        self.status_label.setWordWrap(True)
        card_layout.addWidget(self.status_label)
        self.status_label.hide()
        self.fixed_price_label = QLabel(
            "고정 가격: 남성 8.000 / 여성 5.000 / 아동 5.000 / 아우터 +2.000 / 패딩 +5.000 / 명품 +15.000"
        )
        pricing_box = QGroupBox("고정 가격표 · 기본 타깃")
        pricing_box.setObjectName("hudCard")
        pricing_layout = QVBoxLayout(pricing_box)
        pricing_layout.addWidget(self.fixed_price_label)
        self.fixed_price_label.hide()
        self.default_audience_chips = []
        audience_row = QHBoxLayout()
        audience_row.addWidget(QLabel("새 상품"))
        for audience in ("남성", "여성", "아동"):
            chip = QPushButton(audience)
            chip.setObjectName("hudChip")
            chip.setCheckable(True)
            chip.clicked.connect(lambda _checked=False, value=audience: self._set_default_audience(value))
            self.default_audience_chips.append((audience, chip))
            audience_row.addWidget(chip)
        audience_row.addStretch()
        pricing_layout.addLayout(audience_row)
        policy_buttons = QHBoxLayout()
        self.edit_price_table_button = QPushButton("✏ 가격표 설정")
        self.edit_luxury_brands_button = QPushButton("💎 명품 브랜드 관리")
        self.edit_price_table_button.clicked.connect(lambda: self._guard(self._edit_price_table))
        self.edit_luxury_brands_button.clicked.connect(lambda: self._guard(self._edit_luxury_brands))
        policy_buttons.addWidget(self.edit_price_table_button)
        policy_buttons.addWidget(self.edit_luxury_brands_button)
        pricing_layout.addLayout(policy_buttons)
        top_cards.addWidget(card, 1)
        top_cards.addWidget(pricing_box, 1)
        card.hide()
        pricing_box.hide()
        ai_row = QHBoxLayout()
        self.ai_settings_button = QPushButton("OpenRouter 공용 설정")
        self.ai_status_label = QLabel()
        self.ai_status_label.hide()
        self.price_basis_label = QLabel("새 상품 기본 가격: 남성 8.000")
        self.price_basis_label.setToolTip("설정 · 추가 작업 → 새 상품 기본 가격에서 변경")
        self.price_basis_label.hide()
        toolbar = QHBoxLayout()
        self.folder_button = QPushButton("① 폴더 열기 · 자동 준비")
        self.folder_button.setObjectName("export_button")
        self.classify_button = QPushButton("상품별 AI 분류")
        self.analyze_all_button = QPushButton("전체 상품 AI 분석")
        self.add_button = QPushButton("사진으로 한 벌 추가")
        self.import_button = QPushButton("번개장터 선택 상품 가져오기")
        self.merge_button = QPushButton("선택 상품 병합")
        self.split_button = QPushButton("선택 사진으로 분할")
        self.remove_button = QPushButton("선택 작업 제거")
        self.mark_sold_button = QPushButton("판매완료")
        self.mark_expired_button = QPushButton("폐기 처리")
        for button in (self.mark_sold_button, self.mark_expired_button):
            button.setObjectName("compactRailAction")
            button.setMinimumHeight(26)
            button.setMaximumHeight(29)
        toolbar.addWidget(self.folder_button)
        self.options_button = QToolButton()
        self.options_button.setText("설정 · 추가 작업")
        self.options_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        options = QMenu(self.options_button)
        for title, button in (("AI 설정", self.ai_settings_button),
                              ("선택 폴더 다시 준비", self.classify_button), ("미완료 상품 다시 분석", self.analyze_all_button),
                              ("사진으로 한 벌 추가", self.add_button), ("번개장터 선택 상품 가져오기", self.import_button)):
            options.addAction(title, button.click)
            button.hide()
        options.addAction("선택 계정 예약 여유 확인", lambda: self._capacity())
        options.addAction("선택 계정 로그인 세션 초기화", lambda: self._guard(self._reset_selected_account))
        self.options_button.setMenu(options)
        price_menu = options.addMenu("새 상품 기본 가격")
        self.price_actions = {}
        for audience in ("남성", "여성", "아동"):
            amount = self.catalog.price_table.get(audience, DEFAULT_PRICE_TABLE[audience])
            action = price_menu.addAction(f"{audience} {amount:,}원")
            action.setCheckable(True)
            action.setChecked(audience == self.catalog.default_audience)
            action.triggered.connect(lambda checked=False, value=audience: self._set_default_audience(value))
            self.price_actions[audience] = action
        price_menu.addSeparator()
        price_menu.addAction("고정 가격표 수동 설정…", lambda: self._guard(self._edit_price_table))
        price_menu.addAction("명품 브랜드 목록 설정…", lambda: self._guard(self._edit_luxury_brands))
        self.folder_label = QLabel("폴더를 선택하면 상품 분류·간단 분석·본문 작성이 자동으로 이어집니다.")
        self.folder_label.setWordWrap(False)
        self.folder_label.hide()
        dates = QHBoxLayout()
        dates.addWidget(QLabel("예약 날짜"))
        self.schedule_edit = QDateTimeEdit()
        self.schedule_edit.setCalendarPopup(True)
        self.schedule_edit.setDisplayFormat("yyyy-MM-dd")
        self.schedule_edit.setDateTime(QDateTime(earliest_schedule().replace(tzinfo=None)))
        dates.addWidget(self.schedule_edit)
        dates.addWidget(QLabel("예약 시간"))
        self.time_combo = QComboBox()
        for h in range(24):
            for m in range(0, 60, 10):
                ampm = "오전" if h < 12 else "오후"
                display_h = h % 12 or 12
                self.time_combo.addItem(f"{ampm} {display_h}:{m:02d} ({h:02d}:{m:02d})", (h, m))
        self.time_combo.setCurrentIndex(max(0, self._time_index(10, 0)))
        dates.addWidget(self.time_combo)
        dates.addWidget(QLabel("기본 오전 10:00 (10분 단위 선택)"))
        for label, hour in (("10:00", 10), ("12:00", 12), ("18:00", 18), ("20:00", 20)):
            chip = QPushButton(label)
            chip.setObjectName("hudChip")
            chip.clicked.connect(lambda _checked=False, h=hour: self.time_combo.setCurrentIndex(self._time_index(h, 0)))
            dates.addWidget(chip)
        self.apply_date = QPushButton("미등록 상품 전체에 날짜·시간 적용")
        self.apply_date.show()
        dates.addWidget(self.apply_date)
        dates.addStretch()
        rotation_bar = QFrame()
        rotation_bar.setObjectName("hudSubCard")
        rotation_layout = QHBoxLayout(rotation_bar)
        rotation_layout.setContentsMargins(8, 3, 8, 3)
        rotation_layout.setSpacing(5)
        rotation_layout.addWidget(QLabel("로테이션"))
        rotation_layout.addWidget(QLabel("일일"))
        self.daily_target_spin = QSpinBox()
        self.daily_target_spin.setRange(1, 60)
        self.daily_target_spin.setValue(10)
        self.daily_target_spin.setFixedWidth(68)
        self.daily_target_spin.setToolTip("하루 목표 예약 수량 (1~60벌)")
        rotation_layout.addWidget(self.daily_target_spin)
        rotation_layout.addWidget(QLabel("쿨다운"))
        self.cooldown_spin = QSpinBox()
        self.cooldown_spin.setRange(2, 14)
        self.cooldown_spin.setValue(2)
        self.cooldown_spin.setSuffix("일")
        self.cooldown_spin.setFixedWidth(78)
        self.cooldown_spin.setToolTip("같은 상품의 최소 재노출 간격. 연속 날짜 방지를 위해 2일 이상")
        rotation_layout.addWidget(self.cooldown_spin)
        self.rotation_period_combo = QComboBox()
        self.rotation_period_combo.addItem("월~금 5일", 5)
        self.rotation_period_combo.addItem("선택일 1일", 1)
        self.rotation_period_combo.setFixedWidth(100)
        rotation_layout.addWidget(self.rotation_period_combo)
        self.slot_interval_combo = QComboBox()
        self.slot_interval_combo.addItem("0분 동시", 0)
        self.slot_interval_combo.addItem("10분 간격", 10)
        self.slot_interval_combo.setFixedWidth(98)
        rotation_layout.addWidget(self.slot_interval_combo)
        self.rotation_button = QPushButton("🔄 자동 배정")
        self.rotation_button.setObjectName("compactRailAction")
        self.rotation_button.setToolTip("신규·저노출 상품을 우선해 평일 예약 큐에 추가")
        self.scan_sold_button = QPushButton("💬 댓글 스캔")
        self.scan_sold_button.setObjectName("compactRailAction")
        self.scan_sold_button.setToolTip("계정별 최근 게시글의 댓글을 확인해 판매완료 처리")
        self.inventory_button = QPushButton("폐기/판매 관리")
        self.inventory_button.setObjectName("compactRailAction")
        for button in (self.rotation_button, self.scan_sold_button, self.inventory_button,
                       self.mark_sold_button, self.mark_expired_button):
            button.setMinimumHeight(26)
            button.setMaximumHeight(29)
            rotation_layout.addWidget(button)
        rotation_bar.hide()
        self.rotation_button.setParent(self)
        self.scan_sold_button.setParent(self)
        self.inventory_button.setParent(self)
        self.mark_sold_button.setParent(self)
        self.mark_expired_button.setParent(self)
        self.mark_sold_button.setText("판매완료")
        self.mark_expired_button.setText("폐기")
        self.daily_target_spin.setParent(self)
        self.cooldown_spin.setParent(self)
        self.rotation_period_combo.setParent(self)
        self.slot_interval_combo.setParent(self)
        self.apply_date.setParent(self)
        self.apply_date.setText("전체 적용")
        self.schedule_edit.setMaximumWidth(132)
        self.time_combo.setMaximumWidth(128)

        toolbar.addWidget(self.rotation_button)
        toolbar.addWidget(self.scan_sold_button)
        toolbar.addSpacing(4)
        self._account_toolbar_widgets = []
        for index, (check, login) in enumerate(zip(self.slot_enabled_checks, self.slot_login_buttons)):
            account_label = QLabel(f"계정{index + 1}")
            check.setParent(self)
            login.setParent(self)
            check.setText("사용")
            login.setText("☑ 로그인")
            self._account_toolbar_widgets.extend((account_label, check, login))
            toolbar.addWidget(account_label)
            toolbar.addWidget(check)
            toolbar.addWidget(login)
        self.edit_price_table_button.setParent(self)
        self.edit_luxury_brands_button.setParent(self)
        self.price_menu_button = QToolButton()
        self.price_menu_button.setText("가격표 · 명품")
        self.price_menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        price_menu = QMenu(self.price_menu_button)
        price_menu.addAction("고정 가격표", self.edit_price_table_button.click)
        price_menu.addAction("명품 브랜드", self.edit_luxury_brands_button.click)
        self.price_menu_button.setMenu(price_menu)
        toolbar.addWidget(self.price_menu_button)
        toolbar.addWidget(self.inventory_button)
        for index, inspect in enumerate(self.slot_check_buttons):
            inspect.setParent(self)
            inspect.hide()
            options.addAction(f"계정{index + 1} 예약글 확인", lambda _checked=False, slot=index: self._inspect_account(slot))
        toolbar.addWidget(self.options_button)
        self.options_button.setText("⚙ 추가 ▾")
        toolbar_widget = QWidget(self)
        toolbar_widget.setObjectName("bandActionToolbar")
        toolbar_widget.setFixedHeight(38)
        toolbar.setContentsMargins(6, 2, 6, 2)
        toolbar.setSpacing(4)
        toolbar_widget.setLayout(toolbar)
        layout.addWidget(toolbar_widget)

        schedule_toolbar = QHBoxLayout()
        schedule_toolbar.setContentsMargins(6, 1, 6, 1)
        schedule_toolbar.setSpacing(5)
        schedule_toolbar.addWidget(QLabel("날짜"))
        schedule_toolbar.addWidget(self.schedule_edit)
        schedule_toolbar.addWidget(QLabel("시간"))
        schedule_toolbar.addWidget(self.time_combo)
        self.schedule_preset_buttons = []
        for label, hour in (("10시", 10), ("12시", 12), ("18시", 18)):
            chip = QPushButton(label)
            chip.setObjectName("hudChip")
            chip.setToolTip(f"예약 시간을 {hour:02d}:00으로 설정")
            chip.clicked.connect(lambda _checked=False, h=hour: self.time_combo.setCurrentIndex(self._time_index(h, 0)))
            schedule_toolbar.addWidget(chip)
            self.schedule_preset_buttons.append(chip)
        schedule_toolbar.addWidget(self.apply_date)
        schedule_toolbar.addSpacing(8)
        schedule_toolbar.addWidget(QLabel("일일"))
        schedule_toolbar.addWidget(self.daily_target_spin)
        schedule_toolbar.addWidget(QLabel("쿨다운"))
        schedule_toolbar.addWidget(self.cooldown_spin)
        schedule_toolbar.addWidget(self.rotation_period_combo)
        schedule_toolbar.addWidget(self.slot_interval_combo)
        schedule_toolbar.addStretch(1)
        schedule_toolbar_widget = QWidget(self)
        schedule_toolbar_widget.setObjectName("bandScheduleToolbar")
        schedule_toolbar_widget.setFixedHeight(34)
        schedule_toolbar_widget.setLayout(schedule_toolbar)
        layout.addWidget(schedule_toolbar_widget)
        splitter = QSplitter()
        self.queue_box = QGroupBox("대기 상품")
        queue_layout = QVBoxLayout(self.queue_box)
        self.queue_list = QListWidget()
        self.queue_list.setIconSize(QSize(76, 76))
        self.queue_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.delete_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.queue_list)
        self.delete_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.delete_shortcut.activated.connect(
            lambda: self._guard(self._remove) if self.remove_button.isEnabled() else None
        )
        self.queue_list.installEventFilter(self)
        queue_layout.addWidget(self.queue_list)
        group_controls = QHBoxLayout()
        self.organize_button = QToolButton()
        self.organize_button.hide()
        for button in (self.merge_button, self.split_button, self.mark_sold_button,
                       self.mark_expired_button, self.remove_button):
            button.show()
            group_controls.addWidget(button)
        group_controls.addStretch()
        queue_layout.addLayout(group_controls)
        splitter.addWidget(self.queue_box)
        edit_box = QGroupBox("상품 확인 · 예약글 미리보기")
        edit_layout = QVBoxLayout(edit_box)
        edit_scroll = QScrollArea()
        edit_scroll.setWidgetResizable(True)
        edit_scroll.setFrameShape(QFrame.Shape.NoFrame)
        edit_scroll.setMinimumHeight(0)
        self.edit_scroll_area = edit_scroll
        edit_content = QWidget()
        form_layout = QVBoxLayout(edit_content)
        form_layout.setSpacing(4)
        self.photos_list = QListWidget()
        self.photos_list.setIconSize(QSize(68, 68))
        self.photos_list.setMinimumHeight(78)
        self.photos_list.setMaximumHeight(96)
        self.photos_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.photos_list.setFlow(QListWidget.Flow.LeftToRight)
        self.photos_list.setGridSize(QSize(90, 72))
        self.photos_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.photos_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.photos_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        form_layout.addWidget(self.photos_list)
        fields = QHBoxLayout()
        self.size_edit, self.brand_edit, self.category_edit = QLineEdit(), QLineEdit(), QLineEdit()
        self.size_edit.setPlaceholderText("사이즈")
        self.brand_edit.setPlaceholderText("브랜드")
        self.category_edit.setPlaceholderText("의류 종류")
        self.audience_edit = QComboBox()
        self.audience_edit.addItems(["대상 선택", "남성", "여성", "아동"])
        self.outerwear_edit = QComboBox()
        self.outerwear_edit.addItems(["일반 의류", "아우터", "패딩"])
        self.luxury_edit = QComboBox()
        self.luxury_edit.addItems(["일반 브랜드", "명품 브랜드"])
        self.price_edit = QLineEdit()
        self.price_edit.setPlaceholderText("개별 가격(원)")
        self.price_edit.setFixedWidth(110)
        for control in (self.size_edit, self.brand_edit, self.category_edit, self.price_edit):
            control.setMinimumHeight(32)
        for control in (
            self.size_edit, self.brand_edit, self.category_edit,
            self.audience_edit, self.outerwear_edit, self.luxury_edit, self.price_edit,
        ):
            if control not in (self.audience_edit, self.outerwear_edit, self.luxury_edit):
                fields.addWidget(control)
        form_layout.addLayout(fields)
        self.audience_edit.hide()
        self.outerwear_edit.hide()
        self.luxury_edit.hide()
        self.audience_chips = ChipButtonGroup(
            [("남성", "남성"), ("여성", "여성"), ("아동", "아동")]
        )
        self.outerwear_chips = ChipButtonGroup(
            [("일반", 0), ("아우터", 1), ("패딩", 2)]
        )
        self.luxury_chips = ChipButtonGroup(
            [("일반 브랜드", False), ("명품 브랜드", True)]
        )
        for label, chips in (("대상", self.audience_chips), ("분류", self.outerwear_chips), ("브랜드", self.luxury_chips)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(chips, 1)
            form_layout.addLayout(row)
        self.content_edit = QPlainTextEdit()
        self.content_edit.setReadOnly(True)
        self.content_edit.setFixedHeight(58)
        self.content_edit.setPlaceholderText("XL 나이키\n10.000")
        form_layout.addWidget(self.content_edit)
        controls = QHBoxLayout()
        self.analyze_button = QPushButton("이 상품만 다시 분석")
        self.analyze_button.setText("재분석")
        self.save_button = QPushButton("수정 내용 저장")
        self.save_button.setText("저장")
        self.analyze_button.setMinimumHeight(34)
        self.save_button.setMinimumHeight(34)
        controls.addWidget(self.analyze_button)
        controls.addWidget(self.save_button)
        form_layout.addLayout(controls)
        edit_content.setMinimumHeight(0)
        edit_scroll.setWidget(edit_content)
        edit_layout.addWidget(edit_scroll)
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        self.reserved_box = QGroupBox("계정별 예약된 게시글 현황")
        reserved_layout = QVBoxLayout(self.reserved_box)
        reserved_layout.setContentsMargins(8, 3, 8, 4)
        reserved_layout.setSpacing(3)
        reserved_header = QHBoxLayout()
        self.reserved_summary_label = QLabel("계정1 0/30 · 계정2 0/30")
        reserved_header.addWidget(self.reserved_summary_label)
        reserved_header.addStretch()
        self.reserved_refresh_button = QPushButton("새로고침")
        self.reserved_refresh_button.clicked.connect(self._refresh_reservations)
        reserved_header.addWidget(self.reserved_refresh_button)
        self.reserved_details_button = QToolButton()
        self.reserved_details_button.setText("상세 ▾")
        self.reserved_details_button.setCheckable(True)
        reserved_header.addWidget(self.reserved_details_button)
        reserved_layout.addLayout(reserved_header)
        self.reserved_list = QListWidget()
        reserved_layout.addWidget(self.reserved_list)
        self.reserved_list.hide()
        self.reserved_details_button.toggled.connect(self.reserved_list.setVisible)
        self.reserved_details_button.toggled.connect(
            lambda expanded: self.reserved_details_button.setText("상세 ▴" if expanded else "상세 ▾")
        )
        right_splitter = QSplitter(Qt.Orientation.Vertical)
        right_splitter.setChildrenCollapsible(False)
        right_splitter.addWidget(edit_box)
        right_splitter.addWidget(self.reserved_box)
        right_splitter.setStretchFactor(0, 1)
        right_splitter.setStretchFactor(1, 0)
        right_splitter.setSizes([640, 46])
        self.right_panel_splitter = right_splitter
        right_layout.setSpacing(4)
        right_layout.addWidget(right_splitter)
        splitter.addWidget(right_panel)
        splitter.setSizes([430, 1000])
        layout.addWidget(splitter, 1)
        footer = QHBoxLayout()
        self.prepare_button = QPushButton("선택 상품 준비 테스트 (등록 안 함)", self)
        self.prepare_button.setText("준비 테스트")
        self.start_button = QPushButton("② 예약글 등록")
        self.start_button.setObjectName("bandPrimaryButton")
        self.stop_button = QPushButton("현재 작업 후 중단")
        self.stop_button.setText("중단")
        self.stop_button.setEnabled(False)
        options.addAction("선택 상품 등록 준비 테스트", self.prepare_button.click)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("대기 중")
        self.progress_bar.setMaximumHeight(14)
        self.log_toggle_button = QToolButton()
        self.log_toggle_button.setText("로그 ▾")
        self.log_toggle_button.setCheckable(True)
        self.log_toggle_button.setToolTip("로그 패널 열기 · 복사와 저장은 로그 메뉴에서")
        self.copy_log_button = QPushButton("작업 로그 복사")
        self.save_log_button = QPushButton("작업 로그 저장")
        self.copy_log_button.hide()
        self.save_log_button.hide()
        log_menu = QMenu(self.log_toggle_button)
        log_menu.addAction("로그 복사", self.copy_log_button.click)
        log_menu.addAction("로그 저장", self.save_log_button.click)
        self.log_toggle_button.setMenu(log_menu)
        self.log_toggle_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.log_console = QPlainTextEdit()
        self.log_console.setReadOnly(True)
        self.log_console.setMaximumBlockCount(2000)
        self.log_console.setMaximumHeight(150)
        self.log_console.hide()
        footer.addWidget(self.progress_bar, 1)
        footer.addWidget(self.log_toggle_button)
        footer.addStretch(1)
        footer.addWidget(self.prepare_button)
        footer.addWidget(self.stop_button)
        footer.addWidget(self.start_button)
        layout.addLayout(footer)
        layout.addWidget(self.log_console)
        self.log_path = self.accounts_store.root / "work.log"
        self._reset_startup_logs_and_cache()
        self.log_toggle_button.toggled.connect(self.log_console.setVisible)
        self.copy_log_button.clicked.connect(lambda: QApplication.clipboard().setText(self.log_console.toPlainText()))
        self.save_log_button.clicked.connect(self._save_log)
        self._edit_controls = [self.ai_settings_button, self.folder_button, self.classify_button, self.analyze_all_button, self.add_button, self.import_button, self.remove_button,
            self.daily_target_spin, self.cooldown_spin, self.rotation_period_combo, self.slot_interval_combo,
            self.rotation_button, self.scan_sold_button, self.inventory_button,
            self.mark_sold_button, self.mark_expired_button,
            self.save_button, self.prepare_button, self.start_button, self.queue_list, self.photos_list,
            self.content_edit, self.price_edit, self.schedule_edit, self.time_combo, self.size_edit, self.brand_edit, self.category_edit,
            self.audience_edit, self.outerwear_edit, self.luxury_edit, self.account_combo,
            *self.slot_enabled_checks, *self.slot_login_buttons, *self.slot_check_buttons,
            self.reserved_refresh_button, self.reserved_list,
            self.merge_button, self.split_button, self.analyze_button, self.apply_date, self.options_button, self.organize_button]
        self.folder_button.clicked.connect(lambda checked=False: self._guard(self._prepare))
        self.ai_settings_button.clicked.connect(self.settingsRequested.emit)
        self.classify_button.clicked.connect(lambda checked=False: self._guard(self._prepare_current_folder))
        self.analyze_all_button.clicked.connect(lambda checked=False: self._guard(self._analyze_all))
        self.add_button.clicked.connect(lambda checked=False: self._guard(self._add_photos))
        self.import_button.clicked.connect(self.importRequested.emit)
        self.remove_button.clicked.connect(lambda checked=False: self._guard(self._remove))
        self.mark_sold_button.clicked.connect(lambda checked=False: self._guard(lambda: self._set_selected_inventory_status(SOLD)))
        self.mark_expired_button.clicked.connect(lambda checked=False: self._guard(lambda: self._set_selected_inventory_status(EXPIRED)))
        self.rotation_button.clicked.connect(lambda checked=False: self._guard(self._schedule_rotation))
        self.scan_sold_button.clicked.connect(lambda checked=False: self._guard(self._scan_sold))
        self.inventory_button.clicked.connect(lambda checked=False: self._guard(self._show_inventory))
        self.merge_button.clicked.connect(lambda checked=False: self._guard(self._merge))
        self.split_button.clicked.connect(lambda checked=False: self._guard(self._split))
        self.analyze_button.clicked.connect(lambda checked=False: self._guard(self._analyze))
        self.save_button.clicked.connect(self._save_selected)
        self.apply_date.clicked.connect(lambda checked=False: self._guard(self._apply_date))
        self.queue_list.currentRowChanged.connect(self._selected)
        self.prepare_button.clicked.connect(lambda: self._guard(lambda: self._publish(False)))
        self.start_button.clicked.connect(lambda: self._guard(lambda: self._publish(True)))
        self.stop_button.clicked.connect(self._stop)
        self.account_combo.currentIndexChanged.connect(self._account_selected)
        self.size_edit.textEdited.connect(self._format_content)
        self.brand_edit.textEdited.connect(self._on_brand_edited)
        self.category_edit.textEdited.connect(self._on_category_edited)
        self.audience_edit.currentIndexChanged.connect(self._on_category_or_type_changed)
        self.outerwear_edit.currentIndexChanged.connect(self._on_category_or_type_changed)
        self.luxury_edit.currentIndexChanged.connect(self._on_category_or_type_changed)
        self.price_edit.textEdited.connect(self._format_content)
        self.time_combo.currentIndexChanged.connect(lambda *_: self._refresh_date())
        self.audience_chips.valueChanged.connect(self.audience_edit.setCurrentText)
        self.outerwear_chips.valueChanged.connect(self.outerwear_edit.setCurrentIndex)
        self.luxury_chips.valueChanged.connect(lambda value: self.luxury_edit.setCurrentIndex(1 if value else 0))
        self.content_edit.textChanged.connect(self._content_changed)
        self.daily_target_spin.valueChanged.connect(lambda *_: self._save_workspace_settings())
        self.cooldown_spin.valueChanged.connect(lambda *_: self._save_workspace_settings())
        self.rotation_period_combo.currentIndexChanged.connect(lambda *_: self._save_workspace_settings())
        self.slot_interval_combo.currentIndexChanged.connect(lambda *_: self._save_workspace_settings())
        self._refresh_accounts()
        self._restore_workspace_pricing()
        try:
            self.jobs = load_jobs(self.jobs_path, price_table=self.catalog.price_table)
            self.jobs_path.parent.mkdir(parents=True, exist_ok=True)
            if self._publish_lock.tryLock(0):
                try:
                    self.jobs = archive_completed(self.jobs_path, self.jobs)
                    self.inventory_store.refresh_expirations()
                    self.inventory_store.sync_from_jobs(self.jobs, folder=self.source_folder)
                    active_uids = {item.item_uid for item in self.inventory_store.all_items()
                                   if item.status == ACTIVE}
                    self.jobs = [job for job in self.jobs if job.item_uid in active_uids]
                    save_jobs(self.jobs_path, self.jobs)
                finally:
                    self._publish_lock.unlock()
        except Exception as exc:
            self._queue_error = True
            self.status_label.setText(f"대기열 파일을 읽을 수 없습니다: {exc}")
            for control in self._edit_controls:
                control.setEnabled(False)
        self._refresh()
        self._date_timer = QTimer(self)
        self._date_timer.timeout.connect(self._refresh_date)
        self._date_timer.start(10000)
        self._refresh_date()
        self.refresh_ai_status()
        self._restore_folder()
        self._log(f"준비 완료 · 상품 {len(self.jobs)}개 · 간단 사진 분석 / 고정 가격 / 두 줄 본문")

    def _reset_startup_logs_and_cache(self):
        self.log_console.clear()
        for log_file in (self.log_path, self.log_path.with_suffix(".log.bak")):
            try:
                if log_file.is_file():
                    log_file.unlink()
            except OSError:
                pass
        if self.accounts_store.root.is_dir():
            for pattern in ("*/prepare-preview.png", "*/reservation-*.png", "*/last-error-ui.txt"):
                for cached_file in self.accounts_store.root.glob(pattern):
                    try:
                        cached_file.unlink()
                    except OSError:
                        pass

    def _log(self, message):
        line = f"[{datetime.now(KST):%Y-%m-%d %H:%M:%S}] {message}"
        self.log_console.appendPlainText(line)
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if self.log_path.exists() and self.log_path.stat().st_size > 2_000_000:
                self.log_path.replace(self.log_path.with_suffix(".log.bak"))
            with self.log_path.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
        except OSError:
            pass

    def _save_log(self):
        path, _ = QFileDialog.getSaveFileName(self, "밴드 작업 로그 저장", "네이버밴드-작업로그.txt", "텍스트 (*.txt)")
        if path:
            self._guard(lambda: Path(path).write_text(self.log_console.toPlainText(), encoding="utf-8"))

    def _save_workspace_settings(self):
        path = self.accounts_store.root / "workspace.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        payload = {
            "folder": self.source_folder,
            "price_audience": self.catalog.default_audience,
            "price_table": self.catalog.price_table,
            "luxury_brands": list(self.catalog.luxury_brands),
            "rotation_daily_target": self.daily_target_spin.value() if hasattr(self, "daily_target_spin") else 10,
            "rotation_cooldown_days": self.cooldown_spin.value() if hasattr(self, "cooldown_spin") else 2,
            "rotation_period_days": self.rotation_period_combo.currentData() if hasattr(self, "rotation_period_combo") else 5,
            "slot_interval_minutes": self.slot_interval_combo.currentData() if hasattr(self, "slot_interval_combo") else 0,
        }
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)

    def _refresh_price_labels(self):
        t = normalize_price_table(self.catalog.price_table)
        self.catalog.price_table = t
        if hasattr(self, "fixed_price_label"):
            self.fixed_price_label.setText(
                f"고정 가격: 남성 {t['남성']:,} / 여성 {t['여성']:,} / 아동 {t['아동']:,} "
                f"/ 아우터 +{t['아우터']:,} / 패딩 +{t['패딩']:,} / 명품 +{t['명품']:,}".replace(",", ".")
            )
        for name, action in self.price_actions.items():
            action.setChecked(name == self.catalog.default_audience)
            action.setText(f"{name} {t[name]:,}원")
        audience = self.catalog.default_audience
        for name, chip in getattr(self, "default_audience_chips", []):
            chip.setChecked(name == audience)
        self.price_basis_label.setText(
            f"새 상품 기본 가격: {audience} {band_price(audience, False, price_table=t):,}원"
        )

    def _restore_workspace_pricing(self):
        try:
            path = self.accounts_store.root / "workspace.json"
            if path.is_file():
                saved = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(saved.get("price_table"), dict):
                    self.catalog.price_table = normalize_price_table(saved["price_table"])
                if isinstance(saved.get("luxury_brands"), list) and saved["luxury_brands"]:
                    self.catalog.luxury_brands = [str(item).strip() for item in saved["luxury_brands"] if str(item).strip()]
                audience = saved.get("price_audience", "남성")
                self._set_default_audience(audience if audience in ("남성", "여성", "아동") else "남성", persist=False)
                self.daily_target_spin.setValue(max(1, min(60, int(saved.get("rotation_daily_target", 10)))))
                self.cooldown_spin.setValue(max(2, min(14, int(saved.get("rotation_cooldown_days", 2)))))
                self.rotation_period_combo.setCurrentIndex(1 if int(saved.get("rotation_period_days", 5)) == 1 else 0)
                self.slot_interval_combo.setCurrentIndex(1 if int(saved.get("slot_interval_minutes", 0)) == 10 else 0)
            else:
                self._refresh_price_labels()
        except (ValueError, OSError, TypeError):
            self._refresh_price_labels()

    def _restore_folder(self):
        try:
            path = self.accounts_store.root / "workspace.json"
            if path.is_file():
                saved = json.loads(path.read_text(encoding="utf-8"))
                folder = saved.get("folder", "")
                if folder and Path(folder).is_dir():
                    self._load_folder(folder, preview=not self.jobs)
        except (ValueError, OSError, TypeError):
            self._log("마지막 사진 폴더를 복원하지 못했습니다. 폴더를 다시 선택하세요.")

    def _set_default_audience(self, audience, *, persist=True):
        self.catalog.default_audience = audience
        self._refresh_price_labels()
        if persist:
            self._save_workspace_settings()

    def _edit_price_table(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("고정 가격표 수동 설정")
        form = QFormLayout(dialog)
        spins = {}
        labels = (
            ("남성", "남성 기본가 (원)"),
            ("여성", "여성 기본가 (원)"),
            ("아동", "아동 기본가 (원)"),
            ("아우터", "아우터 추가금 (원)"),
            ("패딩", "패딩 추가금 (원)"),
            ("명품", "명품 브랜드 추가금 (원)"),
        )
        for key, title in labels:
            spin = QSpinBox(dialog)
            spin.setRange(0, 1_000_000)
            spin.setSingleStep(1000)
            spin.setValue(self.catalog.price_table.get(key, DEFAULT_PRICE_TABLE[key]))
            form.addRow(title, spin)
            spins[key] = spin
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, dialog)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec():
            previous_price_table = dict(self.catalog.price_table)
            new_price_table = normalize_price_table({key: spin.value() for key, spin in spins.items()})
            updated = deepcopy(self.jobs)
            changed = False
            for job in updated:
                if job.status == "대기" and "price" not in job.manual_fields and job.audience in ("남성", "여성", "아동"):
                    job.price = job_price(job, new_price_table)
                    job.content = listing_text(job.size, job.brand, job.price)
                    changed = True
            if changed:
                self._store(updated, expected_price_table=previous_price_table)
                self.jobs = updated
            self.catalog.price_table = new_price_table
            self._refresh_price_labels()
            self._save_workspace_settings()
            if changed:
                self._refresh()
            self._log("고정 가격표 설정을 저장했습니다.")

    def _edit_luxury_brands(self):
        current = ", ".join(self.catalog.luxury_brands)
        text, ok = QInputDialog.getMultiLineText(
            self,
            "명품 브랜드 목록 설정",
            "쉼표(,) 또는 줄바꿈으로 명품 브랜드명을 입력하세요:",
            current,
        )
        if ok:
            items = [part.strip() for line in text.splitlines() for part in line.split(",") if part.strip()]
            self.catalog.luxury_brands = items or list(DEFAULT_LUXURY_BRANDS)
            self._save_workspace_settings()
            updated = deepcopy(self.jobs)
            changed = False
            for job in updated:
                if job.status == "대기" and "luxury" not in job.manual_fields:
                    detected = is_luxury_brand(job.brand, self.catalog.luxury_brands)
                    if job.luxury != detected:
                        job.luxury = detected
                        if "price" not in job.manual_fields and job.audience in ("남성", "여성", "아동"):
                            job.price = job_price(job, self.catalog.price_table)
                            job.content = listing_text(job.size, job.brand, job.price)
                        changed = True
            if changed:
                self._store(updated)
                self.jobs = updated
                self._refresh()
            self._log(f"명품 브랜드 목록 저장 완료 ({len(self.catalog.luxury_brands)}개)")

    def _stop(self):
        if self._worker:
            self._worker.cancel()
            self.stop_button.setEnabled(False)
            self._log(f"{self._task_name} 중단 요청 · 완료된 결과는 저장합니다.")

    def _content_changed(self):
        if not self._loading_form:
            self._content_dirty = True

    def refresh_ai_status(self):
        connected = bool(self.catalog.credentials()[0])
        self.ai_status_label.setText("사진 분석 연결됨" if connected else "사진 분석 키 필요 · 설정에서 입력")

    def _ensure_ai(self):
        if not self.catalog.credentials()[0]:
            self.settingsRequested.emit()
        self.refresh_ai_status()
        return bool(self.catalog.credentials()[0])

    def _selected_hour_minute(self) -> tuple[int, int]:
        data = self.time_combo.currentData() if hasattr(self, "time_combo") else None
        return data if isinstance(data, tuple) else (10, 0)

    def _time_index(self, hour: int, minute: int) -> int:
        if not hasattr(self, "time_combo"):
            return -1
        for index in range(self.time_combo.count()):
            if self.time_combo.itemData(index) == (hour, minute):
                return index
        return -1

    def _scheduled_iso_from_ui(self) -> str:
        hour, minute = self._selected_hour_minute()
        dt = self.schedule_edit.dateTime().toPyDateTime()
        return dt.replace(hour=hour, minute=minute, second=0, microsecond=0, tzinfo=KST).isoformat()

    def _earliest_for_selected_time(self):
        hour, minute = self._selected_hour_minute()
        if (hour, minute) == (10, 0):
            return earliest_schedule()
        return earliest_schedule(hour=hour, minute=minute)

    def _refresh_date(self):
        earliest = self._earliest_for_selected_time()
        self.schedule_edit.setMinimumDate(QDate(earliest.year, earliest.month, earliest.day))
        self.schedule_edit.setTime(QDateTime(earliest.replace(tzinfo=None)).time())
        default_cutoff_customized = self._selected_hour_minute() == (10, 0)
        if self._worker is None and not self._queue_error:
            updated = deepcopy(self.jobs)
            changed = False
            for job in updated:
                if job.status != "대기":
                    continue
                when = datetime.fromisoformat(job.scheduled_at).astimezone(KST)
                job_earliest = (
                    earliest_schedule()
                    if (when.hour, when.minute) == (10, 0) and default_cutoff_customized
                    else earliest_schedule(hour=when.hour, minute=when.minute)
                )
                if when < job_earliest:
                    job.scheduled_at = job_earliest.isoformat()
                    changed = True
            if changed:
                try:
                    self._store(updated)
                    self.jobs = updated
                    # Do not replace unsaved form text at the 09:20 cutoff.
                    for index, job in enumerate(self.jobs):
                        self.queue_list.item(index).setText(
                            self._job_label(job, self.inventory_store.get(job.item_uid)))
                except Exception as exc:
                    self.status_label.setText(str(exc))

    def _next_time(self):
        return self._earliest_for_selected_time().isoformat()

    def _rotation_start_datetime(self):
        hour, minute = self._selected_hour_minute()
        chosen = self.schedule_edit.dateTime().toPyDateTime().replace(
            hour=hour, minute=minute, second=0, microsecond=0, tzinfo=KST
        )
        earliest = earliest_schedule(hour=hour, minute=minute)
        return max(chosen, earliest)

    def _refresh_accounts(self):
        selected = self.account_combo.currentIndex()
        self.account_combo.blockSignals(True)
        self.account_combo.clear()
        for index, account in enumerate(self.accounts):
            remaining = "미확인" if account.remaining is None else f"{account.remaining}개"
            self.account_combo.addItem(f"{'사용' if account.enabled else '제외'} · {account.name} · 여유 {remaining}")
            if index < len(self.slot_enabled_checks):
                check = self.slot_enabled_checks[index]
                check.blockSignals(True)
                check.setChecked(account.enabled)
                check.setText("사용" if account.enabled else "제외")
                check.setToolTip("저장된 로그인 프로필 있음" if self.accounts_store.has_saved_profile(account)
                                 else "로그인 프로필 없음")
                check.blockSignals(False)
        self.account_combo.setCurrentIndex(max(0, min(selected, len(self.accounts)-1)))
        self.account_combo.blockSignals(False)
        self._account_selected(self.account_combo.currentIndex())
        if hasattr(self, "reserved_summary_label"):
            summary = []
            for index, account in enumerate(self.accounts[:2]):
                count = int(account.reserved_count or 0)
                summary.append(f"계정{index + 1} {count}/30")
            while len(summary) < 2:
                summary.append(f"계정{len(summary) + 1} 0/30")
            self.reserved_summary_label.setText(" · ".join(summary))
        if hasattr(self, "inventory_button"):
            managed = sum(item.status in {SOLD, EXPIRED} for item in self.inventory_store.all_items())
            self.inventory_button.setText(f"폐기관리({managed})")

    def _open_selected_account(self):
        self._open_account(self.account_combo.currentIndex())

    def _open_account(self, index):
        if not 0 <= index < len(self.accounts):
            return
        self.account_combo.setCurrentIndex(index)
        self._account_selected(index)
        self._run(self.session.open, f"{self.accounts[index].name} 로그인 창 열기")

    def _account_selected(self, index):
        if 0 <= index < len(self.accounts):
            account = self.accounts[index]
            self.session = self.accounts_store.session(account)
            self.open_button = self.slot_login_buttons[index]
            self.check_button = self.slot_check_buttons[index]
            self.open_button.setToolTip(str(self.session.profile))

    def _set_account_enabled(self, index: int, enabled: bool):
        if not 0 <= index < len(self.accounts):
            return
        self.accounts[index].enabled = bool(enabled)
        self.accounts_store.save(self.accounts)
        self._refresh_accounts()

    def _reset_selected_account(self):
        index = self.account_combo.currentIndex()
        if not 0 <= index < len(self.accounts):
            return
        account = self.accounts[index]
        answer = QMessageBox.question(
            self, "로그인 세션 초기화",
            f"{account.name}의 저장된 로그인 세션만 초기화하시겠습니까?\n예약 작업과 사진은 보존됩니다.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.accounts_store.reset_slot(self.accounts, account.id)
        self._refresh_accounts()
        self._render_reserved_posts([])
        self.status_label.setText(f"{account.name} 로그인 세션을 초기화했습니다. 예약 작업은 보존됩니다.")

    def _inspection_result(self, index: int):
        account = self.accounts[index]
        if not account.enabled:
            info = {"logged_in": False, "reserved_count": None, "remaining": None,
                    "reserved_posts": [], "checked_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")}
        else:
            try:
                info = inspect_account_reservations(self.accounts_store.session(account))
            except Exception as exc:
                info = {"logged_in": False, "reserved_count": None, "remaining": None,
                        "reserved_posts": [], "checked_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
                        "error": str(exc)}
        return {"account_id": account.id, "account_name": account.name, **info}

    def _inspect_account(self, index: int):
        if not 0 <= index < len(self.accounts):
            return
        self.account_combo.setCurrentIndex(index)
        self._run(lambda: {"inspection_results": [self._inspection_result(index)]},
                  f"{self.accounts[index].name} 예약글 조회")

    def _refresh_reservations(self):
        self._run(lambda: {"inspection_results": [self._inspection_result(i) for i in range(2)]},
                  "2계정 예약글 새로고침")

    def _render_reserved_posts(self, results):
        self.reserved_list.clear()
        if results:
            summaries = []
            for index, account in enumerate(self.accounts[:2]):
                result = next((item for item in results if item.get("account_id") == account.id), None)
                count = result.get("reserved_count") if result else account.reserved_count
                summaries.append(f"계정{index + 1} {int(count or 0)}/30")
            while len(summaries) < 2:
                summaries.append(f"계정{len(summaries) + 1} 0/30")
            self.reserved_summary_label.setText(" · ".join(summaries))
        for result in results:
            name = result.get("account_name", "계정")
            checked = result.get("checked_at", "")
            if not result.get("logged_in"):
                suffix = "로그인 후 예약글을 확인할 수 있습니다."
                if result.get("error"):
                    suffix += f" ({result['error']})"
                self.reserved_list.addItem(f"[{name}] {suffix}")
                continue
            count = result.get("reserved_count", 0)
            remaining = result.get("remaining", 0)
            self.reserved_list.addItem(f"[{name}] 예약 {count}/30 · 여유 {remaining} · 조회 {checked}")
            for post in result.get("reserved_posts", []):
                self.reserved_list.addItem(f"  {post.get('scheduled_at', '')} · {post.get('summary', '')}")

    def _capacity(self):
        self._inspect_account(self.account_combo.currentIndex())

    def _run(self, function, task_name="밴드 작업"):
        if self._worker is not None:
            return
        self.jobs_path.parent.mkdir(parents=True, exist_ok=True)
        if not self._publish_lock.isLocked() and not self._publish_lock.tryLock(0):
            self.status_label.setText("다른 앱 창에서 밴드 작업이 실행 중입니다.")
            return
        self.open_button.setEnabled(False)
        self.check_button.setEnabled(False)
        self.status_label.setText("작업 진행 중…")
        self._task_name = task_name
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat(task_name + " %p%")
        self._log(task_name + " 시작")
        for control in self._edit_controls:
            control.setEnabled(False)
        worker = Worker(function)
        self._worker = worker
        worker.signals.result.connect(lambda result: self._guard(lambda: self._result(result)))
        worker.signals.error.connect(self._error)
        worker.signals.cancelled.connect(self._cancelled)
        worker.signals.finished.connect(self._finished)
        worker.signals.progress.connect(self.progress_bar.setValue)
        worker.signals.log.connect(self._log)
        self._pool.start(worker)
        self.stop_button.setEnabled(True)

    def _result(self, result):
        if "inspection_results" in result:
            inspections = result["inspection_results"]
            if isinstance(inspections, dict):
                inspections = [inspections]
            inspections = inspections if isinstance(inspections, list) else []
            for inspection in inspections:
                account = next((item for item in self.accounts
                                if item.id == inspection.get("account_id")), None)
                if account is None:
                    continue
                account.logged_in = bool(inspection.get("logged_in"))
                account.reserved_count = inspection.get("reserved_count")
                account.remaining = inspection.get("remaining")
                account.reserved_posts = list(inspection.get("reserved_posts") or [])
                account.checked_at = str(inspection.get("checked_at") or "")
                account.detail = (f"예약 여유 {account.remaining}개 확인"
                                  if account.logged_in else "로그인 후 예약글 확인")
            self.accounts_store.save(self.accounts)
            self._refresh_accounts()
            self._render_reserved_posts(inspections)
            self.status_label.setText("예약글 조회 완료 · 로그인된 계정의 예약 목록을 확인하세요.")
        elif "catalog_jobs" in result:
            known = {path for job in self.jobs for path in job.photos}
            incoming = [job for job in result['catalog_jobs'] if not known.intersection(job.photos)]
            skipped = len(result['catalog_jobs']) - len(incoming)
            self._append(incoming, validate=False)
            excluded = int(result.get("excluded_sold_expired", 0))
            self.status_label.setText(f"분류 완료: 신규 {len(incoming)}벌 · 기존 상품 {skipped}벌 유지"
                                      + (f" · 판매/폐기 {excluded}벌 제외" if excluded else ""))
        elif "analyzed_jobs" in result:
            self.jobs = result["analyzed_jobs"]
            self._refresh()
            if result.get('new_count'):
                self.queue_list.setCurrentRow(len(self.jobs) - result['new_count'])
            self.status_label.setText(f"자동 준비 완료 · 분석 {result['analyzed_count']}벌 · 확인 필요 {result.get('failed_count', 0)}벌 · 날짜를 선택하고 예약 등록하세요.")
        elif "updated_job" in result:
            updated = list(self.jobs)
            row = next((i for i, job in enumerate(updated) if job.id == result['updated_job'].id), -1)
            if row >= 0:
                updated[row] = result['updated_job']
                self._store(updated)
                self.jobs = updated
                self._refresh()
                self.queue_list.setCurrentRow(row)
                self.status_label.setText("상품 분석과 고정 금액 본문을 저장했습니다.")
        elif "analysis" in result:
            row = next((i for i,j in enumerate(self.jobs) if j.id == result["job_id"]), -1)
            if row >= 0:
                updated = deepcopy(self.jobs)
                self.catalog.apply(
                    updated[row],
                    result["analysis"],
                    default_audience=self.catalog.default_audience,
                    price_table=self.catalog.price_table,
                    luxury_brands=self.catalog.luxury_brands,
                )
                self._store(updated)
                self.jobs = updated
                self._refresh()
                self.queue_list.setCurrentRow(row)
                self.status_label.setText("상품 분석 완료 · 확인 후 설정을 저장하세요.")
        elif "jobs" in result:
            self.jobs = result["jobs"]
            self._refresh()
            self._refresh_accounts()
            self.status_label.setText(f"{'예약 등록' if result['submit'] else '준비 테스트'} {result['completed']}벌 완료 · 미등록 {len(self.jobs)}벌 보관. " + " / ".join(result.get("messages", [])))
        elif "inventory_scan" in result:
            self.jobs = load_jobs(self.jobs_path, price_table=self.catalog.price_table)
            self._refresh()
            scan = result["inventory_scan"]
            self.status_label.setText(
                f"댓글 스캔 완료 · 판매완료 {len(scan.get('newly_sold_uids', []))}벌 · "
                f"14일 폐기 {len(scan.get('expired_uids', []))}벌"
            )
        elif "capacity" in result:
            self._refresh_accounts()
            self.status_label.setText(f"{result['account']} · 예약 여유 {result['capacity']}개 · 확인용 Chrome 종료")
        else:
            self.status_label.setText("전용 로그인 창을 열었습니다. 계정 로그인 후 등록을 시작하세요." if result["connected"] else "연결 없음")
        self.progress_bar.setValue(100)
        self._log(self.status_label.text())

    def _finished(self):
        self._publish_lock.unlock()
        self._worker = None
        self.open_button.setEnabled(True)
        self.check_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        for control in self._edit_controls:
            control.setEnabled(not self._queue_error)
        self._refresh_date()

    def _guard(self, action):
        try:
            return action()
        except Exception as exc:
            self.status_label.setText(str(exc))
            self._log(f"작업 오류 · {exc}")
            QMessageBox.warning(self, "밴드 작업", str(exc))

    def _error(self, message, trace):
        try:
            self.jobs = load_jobs(self.jobs_path, price_table=self.catalog.price_table)
        except Exception:
            self._queue_error = True
        self._refresh()
        self.status_label.setText(message)
        self.progress_bar.setFormat(self._task_name + " · 실패/중단")
        self._log(f"{self._task_name} · {message}")
        if trace:
            from core.diagnostics import diagnostics
            diagnostics.log_system_error("ui.band_view", trace)

    def _cancelled(self):
        self._error("중단했습니다. 저장된 상품 결과와 미등록 상품은 유지됩니다.", "")

    def _refresh(self):
        self.queue_list.clear()
        self.queue_box.setTitle(f"등록 대기 상품 {len(self.jobs)}벌")
        inventory = {item.item_uid: item for item in self.inventory_store.all_items()}
        for job in self.jobs:
            item = QListWidgetItem(self._job_label(job, inventory.get(job.item_uid)))
            if job.photos:
                item.setIcon(photo_icon(job.photos[0]))
            self.queue_list.addItem(item)
        if self.jobs:
            self.queue_list.setCurrentRow(0)
        managed = sum(item.status in {SOLD, EXPIRED} for item in inventory.values())
        self.inventory_button.setText(f"폐기/판매 관리 ({managed})")

    @staticmethod
    def _job_label(job, inventory_item=None):
        lines = job.content.splitlines()
        label = lines[0] if lines else "분석·편집 필요"
        review = " / 정보 확인" if job.analysis_required else ""
        detail = job.detail if job.analysis_required or job.status != "대기" else ((lines[1] + "원") if len(lines) > 1 else "")
        exposure = "신규 · 0회"
        if inventory_item:
            exposure = f"노출 {inventory_item.exposure_count}회"
            first = inventory_item.first_posted_date
            if first:
                remaining = max(0, 14 - (datetime.now(KST).date() - first).days)
                exposure += f" · D-{remaining}"
        return f"[{job.status}{review}] {label[:50]} · {len(job.photos)}장 · {exposure}\n{detail}"

    def _schedule_rotation(self):
        if self._worker is not None:
            return
        if not self._publish_lock.tryLock(0):
            raise RuntimeError("다른 창에서 밴드 작업이 실행 중입니다.")
        try:
            self._ensure_queue_fresh()
            row = self.queue_list.currentRow()
            if 0 <= row < len(self.jobs) and self.jobs[row].status == "대기":
                if not self._capture_selected():
                    return
            start_dt = self._rotation_start_datetime()
            plan = select_rotation_batch(
                self.inventory_store.all_items(), start_dt=start_dt,
                days_count=int(self.rotation_period_combo.currentData()),
                daily_target=self.daily_target_spin.value(), cooldown_days=self.cooldown_spin.value(),
                slot_interval_minutes=int(self.slot_interval_combo.currentData()), weekdays_only=True,
                existing_pending_jobs=self.jobs, store=self.inventory_store,
            )
            new_jobs = build_jobs_from_plan(plan)
            if not new_jobs:
                detail = " / ".join(plan.warnings)
                self.status_label.setText(
                    "로테이션 배정할 가용 상품이 없습니다. 판매/폐기/쿨다운/검수 상태를 확인하세요."
                    + (f" · {detail}" if detail else "")
                )
                self._log(self.status_label.text())
                return
            old_count = len(self.jobs)
            self._append(new_jobs, validate=True)
            added = len(self.jobs) - old_count
            daily = ", ".join(f"{day:%m/%d} {len(slots)}벌" for day, slots in plan.assignments.items())
            warning_text = " / ".join(plan.warnings)
            self.status_label.setText(f"로테이션 예약 큐 추가 {added}벌 · {daily}" + (f" · {warning_text}" if warning_text else ""))
            self._log(self.status_label.text())
            self._save_workspace_settings()
        finally:
            self._publish_lock.unlock()

    def _set_selected_inventory_status(self, status: str):
        rows = self._rows()
        if not rows:
            QMessageBox.information(self, "상품 상태", "상태를 변경할 대기 상품을 선택하세요.")
            return
        selected = [self.jobs[index] for index in rows if 0 <= index < len(self.jobs)]
        self.inventory_store.sync_from_jobs(selected, folder=self.source_folder)
        uids = [job.item_uid for job in selected]
        label = "판매완료" if status == SOLD else "폐기"
        question = QMessageBox.question(
            self, f"{label} 처리", f"선택한 {len(uids)}벌을 {label} 처리하고 미등록 예약 큐에서 제외할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if question != QMessageBox.StandardButton.Yes:
            return
        if not self._publish_lock.tryLock(0):
            raise RuntimeError("다른 창에서 밴드 작업이 실행 중입니다.")
        try:
            self._ensure_queue_fresh()
            self.inventory_store.set_status(uids, status, f"UI 수동 {label} 처리")
            remove = {job.item_uid for job in selected}
            self.jobs = [job for job in self.jobs
                         if not (job.item_uid in remove and job.status == "대기")]
            save_jobs(self.jobs_path, self.jobs)
            self._refresh()
            self._log(f"{label} 처리 · {len(uids)}벌을 로테이션/예약 대기에서 제외했습니다.")
        finally:
            self._publish_lock.unlock()

    def _scan_sold(self):
        scanner = BandSoldScanner(self.accounts_store, self.inventory_store)
        self._run(lambda cancel_token=None, progress_callback=None, log_callback=None: {
            "inventory_scan": scanner.scan(
                self.accounts, cancel_token=cancel_token, progress_callback=progress_callback,
                log_callback=log_callback, jobs_path=self.jobs_path,
            )
        }, "댓글 판매완료 스캔")

    def _show_inventory(self):
        if not self._publish_lock.tryLock(0):
            raise RuntimeError("다른 창에서 밴드 작업이 실행 중입니다. 폐기 관리는 예약 작업 후 다시 확인하세요.")
        try:
            newly_expired = self.inventory_store.refresh_expirations()
            expired_uids = {item.item_uid for item in newly_expired}
            if expired_uids:
                self.jobs = load_jobs(self.jobs_path, price_table=self.catalog.price_table)
                self.jobs = [job for job in self.jobs
                             if not (job.item_uid in expired_uids and job.status == "대기")]
                save_jobs(self.jobs_path, self.jobs)
                self._refresh()
            items = self.inventory_store.all_items()
        finally:
            self._publish_lock.unlock()
        dialog = QDialog(self)
        dialog.setWindowTitle("판매완료 · 14일 폐기 관리")
        dialog.resize(720, 460)
        layout = QVBoxLayout(dialog)
        listing = QListWidget(dialog)
        listing.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        items.sort(key=lambda item: (0 if item.status == EXPIRED else 1,
                                     item.first_posted_at or "", item.item_uid))
        for inventory_item in items:
            snap = inventory_item.snapshot
            title = " ".join(str(snap.get(key, "")) for key in ("brand", "size", "category")).strip()
            state = {ACTIVE: "활성", EXPIRED: "폐기 대상", SOLD: "판매완료"}.get(
                inventory_item.status, inventory_item.status
            )
            first = inventory_item.first_posted_at or "미노출"
            text = (f"[{state}] {title or '상품 정보 없음'} · 최초 노출 {first[:10]} · "
                    f"누적 {inventory_item.exposure_count}회 · {inventory_item.status_reason} · 사진 {len(inventory_item.photos)}장")
            row = QListWidgetItem(text)
            row.setData(Qt.ItemDataRole.UserRole, inventory_item.item_uid)
            if inventory_item.photos:
                row.setIcon(photo_icon(inventory_item.photos[0]))
            listing.addItem(row)
        layout.addWidget(listing, 1)
        controls = QHBoxLayout()
        mark_sold = QPushButton("판매완료 처리")
        mark_expired = QPushButton("폐기 처리")
        restore = QPushButton("ACTIVE 복구")
        close = QPushButton("닫기")
        for button in (mark_sold, mark_expired, restore):
            button.setObjectName("compactRailAction")
            controls.addWidget(button)
        controls.addStretch(1)
        controls.addWidget(close)
        layout.addLayout(controls)

        def change_selected(status):
            selected_rows = listing.selectedItems()
            if not selected_rows:
                return
            uids = [str(row.data(Qt.ItemDataRole.UserRole)) for row in selected_rows]
            if status != ACTIVE:
                label = "판매완료" if status == SOLD else "폐기"
                answer = QMessageBox.question(
                    dialog, f"{label} 처리", f"선택한 {len(uids)}개 상품을 {label} 처리할까요?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            if not self._publish_lock.tryLock(0):
                QMessageBox.warning(dialog, "상품 상태 변경", "다른 창에서 밴드 작업이 실행 중입니다.")
                return
            try:
                self._ensure_queue_fresh()
                restart = status == ACTIVE
                reason = ("UI에서 ACTIVE 복구 · 노출 이력 유지, 14일 시계 재시작"
                          if restart else ("UI 수동 판매완료 처리" if status == SOLD else "UI 수동 폐기 처리"))
                current = {uid: self.inventory_store.get(uid) for uid in uids}
                change = [uid for uid in uids if current[uid] and current[uid].status != status]
                if not change:
                    return
                self.inventory_store.set_status(change, status, reason, restart_expiration=restart)
                if status in {SOLD, EXPIRED}:
                    blocked = set(change)
                    self.jobs = [job for job in self.jobs
                                 if not (job.item_uid in blocked and job.status == "대기")]
                    save_jobs(self.jobs_path, self.jobs)
                else:
                    existing = {job.item_uid for job in self.jobs}
                    add = []
                    start = self._rotation_start_datetime()
                    for uid in change:
                        if uid in existing:
                            continue
                        item = self.inventory_store.get(uid)
                        if item:
                            one = RotationPlan({start.date(): [PlannedSlot(item, start.isoformat())]})
                            add.extend(build_jobs_from_plan(one))
                    if add:
                        self._append(add, validate=False)
                self._refresh()
                names = {ACTIVE: "ACTIVE 복구", SOLD: "판매완료", EXPIRED: "폐기"}
                self._log(f"{names[status]} 상태 변경 · {len(change)}벌")
                dialog.accept()
            finally:
                self._publish_lock.unlock()

        mark_sold.clicked.connect(lambda: self._guard(lambda: change_selected(SOLD)))
        mark_expired.clicked.connect(lambda: self._guard(lambda: change_selected(EXPIRED)))
        restore.clicked.connect(lambda: self._guard(lambda: change_selected(ACTIVE)))
        close.clicked.connect(dialog.reject)
        dialog.exec()

    def _add_photo_item(self, path):
        item = QListWidgetItem(photo_icon(path), Path(path).name)
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setToolTip(path)
        self.photos_list.addItem(item)

    def _parse_price_input(self) -> int:
        raw = "".join(ch for ch in self.price_edit.text() if ch.isdigit())
        return int(raw) if raw else 0

    def _selected(self, row):
        self._loading_form = True
        self._content_dirty = False
        self.photos_list.clear()
        controls = [self.audience_edit, self.outerwear_edit, self.luxury_edit, self.price_edit]
        if hasattr(self, "time_combo"):
            controls.append(self.time_combo)
        for control in controls:
            control.blockSignals(True)
        job = None
        outer_idx = 0
        try:
            job = self.jobs[row] if 0 <= row < len(self.jobs) else None
            self.content_edit.setPlainText(job.content if job else "")
            self.size_edit.setText(job.size if job else "")
            self.brand_edit.setText(job.brand if job else "")
            self.category_edit.setText(job.category if job else "")
            self.audience_edit.setCurrentIndex(max(0, self.audience_edit.findText(job.audience)) if job else 0)
            outer_idx = 2 if (job and getattr(job, "padding", False)) else (1 if (job and job.outerwear) else 0)
            self.outerwear_edit.setCurrentIndex(outer_idx)
            self.luxury_edit.setCurrentIndex(1 if (job and getattr(job, "luxury", False)) else 0)
            resolved_price = job_price(job, self.catalog.price_table) if job else 0
            self.price_edit.setText(str(resolved_price) if resolved_price > 0 else "")
            if job and hasattr(self, "time_combo"):
                try:
                    when = datetime.fromisoformat(job.scheduled_at).astimezone(KST)
                    self.schedule_edit.blockSignals(True)
                    self.schedule_edit.setDate(QDate(when.year, when.month, when.day))
                    self.schedule_edit.blockSignals(False)
                    idx = self._time_index(when.hour, when.minute - (when.minute % 10))
                    if idx >= 0:
                        self.time_combo.setCurrentIndex(idx)
                except ValueError:
                    pass
            if job:
                for path in job.photos:
                    self._add_photo_item(path)
        finally:
            self._loading_form = False
            for control in controls:
                control.blockSignals(False)
        if job:
            self.audience_chips.set_value(job.audience if job.audience in {"남성", "여성", "아동"} else None, emit=False)
            self.outerwear_chips.set_value(outer_idx, emit=False)
            self.luxury_chips.set_value(bool(getattr(job, "luxury", False)), emit=False)

    def _on_brand_edited(self, text: str):
        row = self.queue_list.currentRow()
        job = self.jobs[row] if 0 <= row < len(self.jobs) else None
        if not (job and "luxury" in job.manual_fields):
            detected = is_luxury_brand(text, self.catalog.luxury_brands)
            self.luxury_edit.blockSignals(True)
            self.luxury_edit.setCurrentIndex(1 if detected else 0)
            self.luxury_edit.blockSignals(False)
        self._on_category_or_type_changed()

    def _on_category_edited(self, text: str):
        row = self.queue_list.currentRow()
        job = self.jobs[row] if 0 <= row < len(self.jobs) else None
        if not (job and ("outerwear" in job.manual_fields or "padding" in job.manual_fields)):
            is_pad = BandCatalog.is_padding(text)
            is_out = BandCatalog.is_outerwear(text)
            self.outerwear_edit.blockSignals(True)
            self.outerwear_edit.setCurrentIndex(2 if is_pad else (1 if is_out else 0))
            self.outerwear_edit.blockSignals(False)
        self._on_category_or_type_changed()

    def _on_category_or_type_changed(self, *_):
        row = self.queue_list.currentRow()
        job = self.jobs[row] if 0 <= row < len(self.jobs) else None
        audience = self.audience_edit.currentText()
        if audience in ("남성", "여성", "아동") and not (job and "price" in job.manual_fields):
            outer_idx = self.outerwear_edit.currentIndex()
            auto_price = band_price(
                audience,
                outer_idx in (1, 2),
                padding=(outer_idx == 2),
                luxury=bool(self.luxury_edit.currentIndex()),
                price_table=self.catalog.price_table,
            )
            self.price_edit.blockSignals(True)
            self.price_edit.setText(str(auto_price))
            self.price_edit.blockSignals(False)
        self._format_content()

    def _format_content(self, *_):
        audience = self.audience_edit.currentText()
        outer_idx = self.outerwear_edit.currentIndex()
        custom_price = self._parse_price_input()
        if audience in ("남성", "여성", "아동") or custom_price > 0:
            price = custom_price or band_price(
                audience if audience in ("남성", "여성", "아동") else self.catalog.default_audience,
                outer_idx in (1, 2),
                padding=(outer_idx == 2),
                luxury=bool(self.luxury_edit.currentIndex()),
                price_table=self.catalog.price_table,
            )
            self.content_edit.blockSignals(True)
            self.content_edit.setPlainText(listing_text(self.size_edit.text(), self.brand_edit.text(), price))
            self.content_edit.blockSignals(False)

    def _append(self, jobs, *, validate=True):
        for job in jobs:
            if job.audience in ("남성", "여성", "아동") or ("price" in job.manual_fields and job.price > 0):
                resolved_price = job_price(job, self.catalog.price_table)
                job.price = resolved_price
                job.content = listing_text(job.size, job.brand, resolved_price)
        if validate:
            for job in jobs:
                job.validate()
        self.inventory_store.sync_from_jobs(jobs, folder=self.source_folder)
        inventory = {item.item_uid: item for item in self.inventory_store.all_items()}
        excluded = [job for job in jobs if inventory[job.item_uid].status in {SOLD, EXPIRED}]
        jobs = [job for job in jobs if inventory[job.item_uid].status == ACTIVE]
        if excluded:
            self._log(f"판매완료/14일 폐기 상품 {len(excluded)}벌은 대기열에 추가하지 않았습니다.")
        if not jobs:
            self._refresh()
            return
        updated = self.jobs + jobs
        self._store(updated)
        self.jobs = updated
        self._refresh()
        self.queue_list.setCurrentRow(max(0, len(self.jobs) - len(jobs)))

    def add_products(self, products):
        from core.workspace_state import _product_payload
        jobs = []
        for product in products:
            audience = {"MEN": "남성", "WOMEN": "여성", "KIDS": "아동"}.get(
                product.gender_target,
                self.catalog.default_audience if product.gender_target == "UNISEX" else "",
            )
            is_pad = BandCatalog.is_padding(product.category)
            is_outer = BandCatalog.is_outerwear(product.category)
            is_lux = is_luxury_brand(product.brand, self.catalog.luxury_brands)
            price = band_price(
                audience,
                is_outer,
                padding=is_pad,
                luxury=is_lux,
                price_table=self.catalog.price_table,
            ) if audience else 0
            job = BandJob(
                list(product.image_paths), "", self._next_time(),
                brand=product.brand, size=product.size, category=product.category,
                audience=audience, outerwear=is_outer, padding=is_pad, luxury=is_lux, price=price,
            )
            job.catalog_data = _product_payload(product)
            job.manual_fields = [name for name in ("brand", "size", "category") if name in product.manual_fields]
            if "gender_target" in product.manual_fields:
                job.manual_fields.append("audience")
            job.analysis_required = not (job.brand and job.size and job.category != "기타" and audience and 3 <= len(job.photos) <= 10)
            job.content = listing_text(job.size, job.brand, price) if audience else ""
            jobs.append(job)
        self._append(jobs, validate=False)

    def _folder(self):
        folder = QFileDialog.getExistingDirectory(self, "상품 사진 폴더 선택", self.source_folder or str(Path.home() / "Downloads"))
        if folder:
            self._load_folder(folder)
            return True
        return False

    def _prepare(self):
        row = self.queue_list.currentRow()
        if 0 <= row < len(self.jobs) and self.jobs[row].status == "대기":
            if not self._capture_selected():
                return
        if self._folder():
            self._prepare_current_folder()

    def _prepare_current_folder(self):
        if not self.source_folder:
            self._prepare()
            return
        if not self._ensure_ai():
            return
        row = self.queue_list.currentRow()
        if 0 <= row < len(self.jobs) and self.jobs[row].status == "대기":
            if not self._capture_selected():
                return
        jobs = deepcopy(self.jobs)
        folder = self.source_folder
        self._run(lambda cancel_token=None, progress_callback=None, log_callback=None: self.catalog.prepare_folder(
            folder, jobs, self.jobs_path, cancel_token=cancel_token, progress_callback=progress_callback,
            log_callback=log_callback), "사진 분류 → 간단 분석 → 본문 자동 작성")

    def _load_folder(self, folder, *, preview=True):
        from core.grouping import discover_images, sort_images_chronologically
        photos = [str(path) for path in sort_images_chronologically(discover_images(Path(folder)))]
        if not photos:
            raise ValueError("이 폴더에 지원하는 사진이 없습니다. JPG·PNG·WEBP 사진 폴더를 선택하세요.")
        self.source_folder, self.source_photos = str(Path(folder).resolve()), photos
        self._save_workspace_settings()
        self.folder_label.setText(f"사진 {len(photos)}장 불러옴 · {self.source_folder}")
        if preview:
            self.queue_list.setCurrentRow(-1)
            self.photos_list.clear()
            for path in photos:
                self._add_photo_item(path)
        self.status_label.setText(f"사진 {len(photos)}장 · 상품 분류와 간단 분석을 준비합니다.")
        self._log(f"사진 폴더 선택: {self.source_folder} · {len(photos)}장")

    def _classify(self):
        if not self.source_folder:
            self._folder()
        if not self.source_folder:
            return
        if not self._ensure_ai():
            return
        folder = self.source_folder
        self._run(lambda cancel_token=None, progress_callback=None, log_callback=None: self.catalog.classify_folder(
            folder, analyze_products=False, cancel_token=cancel_token, progress_callback=progress_callback,
            log_callback=log_callback), "사진 자동 그룹핑")

    def _analyze_all(self):
        if not any(job.status == "대기" for job in self.jobs):
            QMessageBox.information(self, "전체 상품 분석", "사진 폴더를 불러온 뒤 상품별 AI 분류를 먼저 실행하세요.")
            return
        if not self._ensure_ai():
            return
        row = self.queue_list.currentRow()
        if 0 <= row < len(self.jobs) and self.jobs[row].status == "대기":
            if not self._capture_selected():
                return
        jobs = deepcopy(self.jobs)
        self._run(lambda cancel_token=None, progress_callback=None, log_callback=None: self.catalog.analyze_queue(
            jobs, self.jobs_path, cancel_token=cancel_token, progress_callback=progress_callback,
            only_ids={job.id for job in jobs if job.analysis_required}, log_callback=log_callback), "미완료 상품 간단 분석")

    def _analyze(self):
        row = self.queue_list.currentRow()
        if not 0 <= row < len(self.jobs) or self.jobs[row].status != "대기":
            return
        job = self.jobs[row]
        if not 3 <= len(job.photos) <= 10:
            QMessageBox.warning(self, "상품 분석", "사진 그룹을 3~10장으로 병합·분할하세요.")
            return
        if not self._ensure_ai():
            return
        if not self._capture_selected():
            return
        job = deepcopy(self.jobs[row])
        self._run(lambda cancel_token=None, progress_callback=None, log_callback=None: {"updated_job": self.catalog.analyze_job(
            job, cancel_token=cancel_token, progress_callback=progress_callback, log_callback=log_callback,
            force=True)}, "선택 상품 다시 분석")

    def _add_photos(self):
        photos, _ = QFileDialog.getOpenFileNames(self, "한 벌의 사진 선택", "", "사진 (*.jpg *.jpeg *.png *.webp)")
        if photos:
            self._append([BandJob(photos, "", self._next_time(), analysis_required=True)], validate=False)

    def _save_selected(self):
        return self._capture_selected(validate=True)

    def _capture_selected(self, *, validate=False):
        row = self.queue_list.currentRow()
        if not 0 <= row < len(self.jobs):
            return False
        job = deepcopy(self.jobs[row])
        if job.status != "대기":
            QMessageBox.warning(self, "작업 수정", "실패·확인 필요 작업은 예약 목록을 먼저 확인하세요.")
            return False
        job.photos = [self.photos_list.item(i).data(Qt.ItemDataRole.UserRole) or self.photos_list.item(i).text() for i in range(self.photos_list.count())]
        job.size, job.brand, job.category = self.size_edit.text().strip(), self.brand_edit.text().strip(), self.category_edit.text().strip()
        job.audience = self.audience_edit.currentText() if self.audience_edit.currentText() in ("남성", "여성", "아동") else ""
        if not job.audience:
            job.manual_fields = [name for name in job.manual_fields if name != "audience"]
        outer_idx = self.outerwear_edit.currentIndex()
        job.outerwear = outer_idx in (1, 2)
        job.padding = (outer_idx == 2)
        job.luxury = bool(self.luxury_edit.currentIndex())

        auto_price = band_price(
            job.audience,
            job.outerwear,
            padding=job.padding,
            luxury=job.luxury,
            price_table=self.catalog.price_table,
        ) if job.audience in ("남성", "여성", "아동") else 0
        entered_price = self._parse_price_input()
        job.price = entered_price if entered_price > 0 else auto_price
        if entered_price > 0 and entered_price != auto_price:
            if "price" not in job.manual_fields:
                job.manual_fields.append("price")
        else:
            job.manual_fields = [name for name in job.manual_fields if name != "price"]

        for field in ("size", "brand", "category", "audience", "outerwear", "padding", "luxury"):
            if field == "audience" and not job.audience:
                continue
            if getattr(job, field) != getattr(self.jobs[row], field) and field not in job.manual_fields:
                job.manual_fields.append(field)
        job.analysis_required = not (job.size and job.brand and job.category and job.audience in ("남성", "여성", "아동"))
        job.content = listing_text(job.size, job.brand, job.price) if (job.audience in ("남성", "여성", "아동") and job.price > 0) else ""
        job.scheduled_at = self._scheduled_iso_from_ui()
        try:
            if validate:
                job.validate()
            updated = list(self.jobs)
            updated[row] = job
            self._store(updated)
            self.jobs = updated
            self._refresh()
            self.queue_list.setCurrentRow(row)
            self._log(f"상품 설정 저장 · {job.brand} {job.size} · 수동 수정값 유지")
            return True
        except Exception as exc:
            QMessageBox.warning(self, "상품 설정", str(exc))
            return False

    def _apply_date(self):
        when = self._scheduled_iso_from_ui()
        updated = deepcopy(self.jobs)
        changed = False
        for job in updated:
            if job.status == "대기":
                if job.scheduled_at != when:
                    job.scheduled_at = when
                    changed = True
        if changed:
            self._store(updated)
            self.jobs = updated
        self._refresh()
        self._log(f"미등록 상품 전체에 예약 일시 적용 · {when}")

    def _rows(self):
        return sorted(self.queue_list.row(item) for item in self.queue_list.selectedItems())

    def eventFilter(self, obj, event):
        if obj is self.queue_list and event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Delete:
            if self.remove_button.isEnabled():
                self._guard(self._remove)
            return True
        return super().eventFilter(obj, event)

    def _remove(self):
        rows = self._rows()
        if rows:
            updated = [job for i,job in enumerate(self.jobs) if i not in rows]
            self._store(updated)
            self.jobs = updated
            self._refresh()
            self._log(f"상품 {len(rows)}개를 작업 목록에서 제거했습니다. 원본 사진은 보존됩니다.")

    def _merge(self):
        rows = self._rows()
        if len(rows) < 2 or any(self.jobs[i].status != "대기" for i in rows):
            return
        photos = [p for i in rows for p in self.jobs[i].photos]
        job = self.catalog.grouped_job(photos, [self.jobs[i] for i in rows], self.jobs[rows[0]].scheduled_at)
        updated = [j for i,j in enumerate(self.jobs) if i not in rows]
        updated.insert(rows[0], job)
        self._store(updated)
        self.jobs = updated
        self._refresh()
        self.queue_list.setCurrentRow(rows[0])
        self._log(f"상품 {len(rows)}개 병합 · 사진 {len(job.photos)}장")

    def _split(self):
        row = self.queue_list.currentRow()
        selected = {item.data(Qt.ItemDataRole.UserRole) or item.text() for item in self.photos_list.selectedItems()}
        if not 0 <= row < len(self.jobs) or not selected or self.jobs[row].status != "대기":
            return
        original = self.jobs[row]
        ordered = [self.photos_list.item(i).data(Qt.ItemDataRole.UserRole) or self.photos_list.item(i).text() for i in range(self.photos_list.count())]
        parts = [[p for p in ordered if p in selected], [p for p in ordered if p not in selected]]
        if not all(parts):
            return
        updated = self.jobs[:row] + [self.catalog.grouped_job(p, [original], original.scheduled_at) for p in parts] + self.jobs[row+1:]
        self._store(updated)
        self.jobs = updated
        self._refresh()
        self.queue_list.setCurrentRow(row)
        self._log(f"상품 분할 · 사진 {len(parts[0])}장 / {len(parts[1])}장")

    def _publish(self, submit):
        if self._worker is not None:
            return
        self.jobs_path.parent.mkdir(parents=True, exist_ok=True)
        if not self._publish_lock.tryLock(0):
            QMessageBox.warning(self, "예약 등록", "다른 앱 창에서 밴드 작업이 실행 중입니다.")
            return
        try:
            if not self._save_selected():
                self._publish_lock.unlock()
                return
            jobs = deepcopy(self.jobs)
            row = self.queue_list.currentRow()
            selected = self.jobs[row].id if 0 <= row < len(self.jobs) else ""
            batch = BandBatch(self.accounts_store, self.accounts, self.jobs_path)
        except Exception:
            self._publish_lock.unlock()
            raise
        self._run(lambda cancel_token=None, progress_callback=None, log_callback=None: batch.run(
            jobs, submit=submit, selected_id=selected, cancel_token=cancel_token,
            progress_callback=progress_callback, log_callback=log_callback),
            "계정별 예약 등록" if submit else "선택 상품 준비 테스트")

    def _store(self, updated, *, expected_price_table=None):
        self.jobs_path.parent.mkdir(parents=True, exist_ok=True)
        owned = self._publish_lock.isLocked()
        if not owned and not self._publish_lock.tryLock(0):
            raise RuntimeError("다른 앱 창에서 밴드 작업이 실행 중입니다.")
        try:
            compare_table = self.catalog.price_table if expected_price_table is None else expected_price_table
            latest = load_jobs(self.jobs_path, price_table=compare_table)
            if latest != self.jobs:
                self.jobs = load_jobs(self.jobs_path, price_table=self.catalog.price_table)
                self._refresh()
                raise RuntimeError("다른 창에서 대기열이 변경되어 최신 내용을 불러왔습니다. 다시 시도하세요.")
            self.inventory_store.sync_from_jobs(updated, folder=self.source_folder)
            save_jobs(self.jobs_path, updated)
        finally:
            if not owned:
                self._publish_lock.unlock()

    def _ensure_queue_fresh(self):
        latest = load_jobs(self.jobs_path, price_table=self.catalog.price_table)
        if latest != self.jobs:
            self.jobs = latest
            self._refresh()
            raise RuntimeError("다른 창에서 밴드 대기열이 변경되어 최신 내용을 불러왔습니다. 다시 선택하세요.")
