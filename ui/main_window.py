from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import traceback
from dataclasses import replace
from shutil import copy2
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QEvent, QSize, Qt, QThread, QThreadPool, QLockFile, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QIcon, QImage, QKeySequence, QPixmap, QPixmapCache, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QApplication,
    QDoubleSpinBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QStackedWidget,
    QButtonGroup,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.diagnostics import diagnostics
from core.bunjang_publisher import BunjangPublisher
from core.bunjang_session import BunjangSession
from core.catalog_normalization import (
    constrain_ai_updates,
    synchronize_product_text,
)
from core.export_bundle import (
    ExportBundleResult,
    default_export_path,
    export_workspace_bundle,
)
from core.grouping import (
    GroupingSession,
    build_grouping_session,
    confirm_grouping_boundaries,
    merge_products,
    move_image_between_products,
    split_product,
)
from core.image_studio import (
    StudioBatchResult,
    is_studio_eligible,
    original_backup_path,
    render_products_studio_images,
    staged_studio_path,
    studio_render_status,
)
from core.knowledge_base import KnowledgeBase
from core.models import ImageType, ProductImage, ProductItem, normalize_shot_type
from core.pro_license import ProLicense, ProLicenseManager
from core.profile_context import pro_knowledge_db_path, pro_workspace_path
from core.scraper import MarketPriceScraper
from core.thumbnails import load_thumbnail
from core.updater import (
    APP_VERSION,
    UpdateManifest,
    check_for_update,
    configured_update_source,
    download_update,
    schedule_update_replacement,
)
from core.vision import (
    VisionAnalyzer,
    VisionConfig,
    load_openrouter_settings,
)
from core.vision_classifier import VisionClassifierConfig, VisionShotClassifier
from core.workers import Worker
from core.workspace_state import WorkspaceState, load_workspace_state, save_workspace_state
from ui.editor_view import EditorView
from ui.band_view import BandView
from ui.fruits_view import FruitsView
from ui.license_dialog import LicenseDialog
from ui.timeline_cut_view import TimelineCutView
from ui.theme import apply_application_style
from ui.hud_widgets import ChipButtonGroup, ColorSwatchBar, DualMarketBadgeBar
from ui.vision_settings_dialog import VisionSettingsDialog

ROLE_PRODUCT_ID = int(Qt.ItemDataRole.UserRole)
ROLE_IMAGE_PATH = ROLE_PRODUCT_ID + 1



class FilmstripWidget(QListWidget):
    orderChanged = pyqtSignal()
    filesDropped = pyqtSignal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() or event.source() is self:
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def wheelEvent(self, event) -> None:
        delta = event.pixelDelta().x() or event.pixelDelta().y()
        if not delta:
            delta = event.angleDelta().x() or event.angleDelta().y()
        if delta:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - delta)
            event.accept()
        else:
            super().wheelEvent(event)

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls() or event.source() is self:
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        if event.mimeData().hasUrls() and event.source() is not self:
            paths = [
                url.toLocalFile()
                for url in event.mimeData().urls()
                if url.isLocalFile()
            ]
            if paths:
                self.filesDropped.emit(paths)
            event.acceptProposedAction()
            return
        super().dropEvent(event)
        self.orderChanged.emit()


_PhotoListWidget = FilmstripWidget  # compatibility for existing drag/drop integrations


class _ProductTreeWidget(QTreeWidget):
    photoMoveRequested = pyqtSignal(str, str)

    def dragEnterEvent(self, event) -> None:
        if isinstance(event.source(), _PhotoListWidget):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if isinstance(event.source(), _PhotoListWidget):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:
        source = event.source()
        target = self.itemAt(event.position().toPoint())
        if isinstance(source, _PhotoListWidget) and target is not None:
            top = target if target.parent() is None else target.parent()
            product_id = str(top.data(0, ROLE_PRODUCT_ID) or "")
            current = source.currentItem()
            image_path = str(current.data(ROLE_IMAGE_PATH) or "") if current else ""
            if product_id and image_path:
                self.photoMoveRequested.emit(image_path, product_id)
                event.acceptProposedAction()
                return
        super().dropEvent(event)


class _PhotoThumbnailWidget(QFrame):
    deleteRequested = pyqtSignal(str)

    def __init__(self, image_path: str, shot_type: object = "ETC", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.image_path = image_path
        self.setObjectName("photoThumbnailCard")
        self.setFixedSize(126, 126)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)
        self.preview = QLabel("불러오는 중…")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setFixedSize(116, 90)
        self.preview.setObjectName("thumbnailPreview")
        self.filename = QLabel(Path(image_path).name)
        self.filename.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.filename.setToolTip(image_path)
        layout.addWidget(self.preview)
        layout.addWidget(self.filename)
        self.shot_badge = QLabel(self)
        self.shot_badge.setObjectName("shotTypeBadge")
        self.shot_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_shot_type(shot_type)
        self.delete_button = QToolButton(self)
        self.delete_button.setObjectName("thumbnailDeleteButton")
        self.delete_button.setText("×")
        self.delete_button.setToolTip("사진 목록에서 제거")
        self.delete_button.setFixedSize(24, 24)
        self.delete_button.move(self.width() - 29, 6)
        self.delete_button.hide()
        self.delete_button.clicked.connect(
            lambda: self.deleteRequested.emit(self.image_path)
        )

    def set_shot_type(self, shot_type: object) -> None:
        value = normalize_shot_type(shot_type)
        labels = {"FRONT": "정면", "BACK": "후면", "UPPER": "상반신", "DETAIL": "디테일", "DEFECT": "하자", "TAG": "목택", "CARE_LABEL": "케어택", "ETC": "기타"}
        self.shot_badge.setText(labels.get(value, "기타"))
        self.shot_badge.setProperty("shotType", value)
        self.shot_badge.style().unpolish(self.shot_badge)
        self.shot_badge.style().polish(self.shot_badge)
        self.shot_badge.adjustSize()
        self.shot_badge.move(7, 7)

    def set_pixmap(self, pixmap: QPixmap) -> None:
        self.preview.setPixmap(
            pixmap.scaled(
                self.preview.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def enterEvent(self, event) -> None:
        self.delete_button.show()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.delete_button.hide()
        super().leaveEvent(event)


def _export_with_auto_condition(all_products, products, source_root, *, vision_config, progress_callback=None, cancel_token=None, **kwargs):
    from core.ai_routing import RoutedOpenRouterProvider
    from core.condition_assessment import assess_pending_conditions
    pending = [p for p in products if p.condition == "확인 필요" or not p.condition.strip()]
    if pending:
        key = vision_config.resolved_api_key() if vision_config.provider == "openrouter" else load_openrouter_settings()[0]
        provider = RoutedOpenRouterProvider(key, timeout=vision_config.request_timeout_seconds, cancel_token=cancel_token)
        assess_pending_conditions(pending, provider, cancel_token=cancel_token,
                                  progress_callback=lambda value: progress_callback(int(value * .4)) if progress_callback else None)
    return export_workspace_bundle(all_products, products, source_root, cancel_token=cancel_token,
                                   progress_callback=lambda value: progress_callback(40 + int(value * .6)) if progress_callback else None, **kwargs)


_ANALYSIS_RATE_LOCK = threading.Lock()
_LAST_ANALYSIS_START_MONOTONIC = 0.0
ANALYSIS_INTER_PRODUCT_DELAY_SECONDS = 1.2


def _pace_analysis_start(
    cancel_token: Any = None,
    delay_seconds: float = ANALYSIS_INTER_PRODUCT_DELAY_SECONDS,
) -> None:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    global _LAST_ANALYSIS_START_MONOTONIC
    with _ANALYSIS_RATE_LOCK:
        now = time.monotonic()
        wait_seconds = max(0.0, (_LAST_ANALYSIS_START_MONOTONIC + delay_seconds) - now)
        _LAST_ANALYSIS_START_MONOTONIC = max(now, _LAST_ANALYSIS_START_MONOTONIC + delay_seconds)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if cancel_token is not None:
            try:
                cancel_token.raise_if_cancelled()
            except Exception:
                with _ANALYSIS_RATE_LOCK:
                    _LAST_ANALYSIS_START_MONOTONIC = time.monotonic()
                raise
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))


def _analyze_one(
    product: ProductItem,
    db_path: str,
    vision_config: VisionConfig,
    *,
    progress_callback: Any = None,
    cancel_token: Any = None,
    log_callback: Any = None,
) -> tuple[str, dict[str, Any]]:
    progress = progress_callback or (lambda _value: None)
    log = log_callback or (lambda _message: None)
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    _pace_analysis_start(cancel_token=cancel_token, delay_seconds=1.2)
    knowledge = KnowledgeBase(db_path)
    key = vision_config.resolved_api_key() if vision_config.provider == "openrouter" else load_openrouter_settings()[0]
    if not key:
        raise ValueError("OpenRouter API 키가 필요합니다. AI 설정에서 입력해 주세요.")
    vision_config = replace(vision_config, provider="openrouter", model="auto", api_key=key)
    analyzer = VisionAnalyzer.from_config(
        knowledge,
        vision_config,
        cancel_token=cancel_token,
    )
    log(f"상품 정보 분석 시작 · {product.display_name} · 사진 {len(product.image_paths)}장")
    updates = analyzer.analyze_product(
        product, progress_callback=lambda value: progress(int(value * 0.6))
    )
    updates = constrain_ai_updates(product, updates)
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    probe_brand = updates.get("brand") or product.brand
    probe_category = updates.get("category") or product.category
    probe_style = updates.get("style_code") or product.style_code
    log(f"시세 검색 시작 · {probe_brand} {probe_category}")
    _pace_analysis_start(cancel_token=cancel_token, delay_seconds=0.8)
    market = MarketPriceScraper(knowledge, research_provider=getattr(analyzer.provider, "research_listings", None)).estimate(
        probe_brand,
        probe_category,
        probe_style,
        search_keywords=(
            updates.get("clean_search_query")
            or product.clean_search_query
            or updates.get("search_keywords")
            or product.search_keywords
        ),
        size=updates.get("size") or product.size,
        color=updates.get("color") or product.color,
        condition=updates.get("condition") or product.condition,
        condition_notes=updates.get("condition_notes") or product.condition_notes,
        features=updates.get("features") or product.features,
        estimated_measurements=(
            updates.get("estimated_measurements") or product.estimated_measurements
        ),
        ai_suggested_price=(
            updates.get("ai_suggested_price") or product.ai_suggested_price
        ),
        gender_target=updates.get("gender_target") or product.gender_target,
        product_id=product.id,
        progress_callback=lambda value: progress(60 + int(value * 0.4)),
        cancel_token=cancel_token,
    )
    if cancel_token is not None:
        cancel_token.raise_if_cancelled()
    updates.update(
        market_price_min=market["market_price_min"],
        market_price_max=market["market_price_max"],
        recommended_price=market["recommended_price"],
        ai_suggested_price=market["ai_suggested_price"],
        pricing_details=market.get('pricing_details', {}),
    )
    if market["seo_title"] and not updates.get("seo_title"):
        updates["seo_title"] = market["seo_title"]
        updates["title"] = market["seo_title"]
    if market["description"] and not updates.get("description"):
        updates["description"] = market["description"]
    if market["hashtags"] and not updates.get("hashtags"):
        updates["hashtags"] = market["hashtags"]
    # 시장 데이터가 있으면 계산값을, 없으면 0원을 매번 명시적으로 반영한다.
    # 이전 분석의 수동/캐시 가격이 새 시세 결과에 잔존하지 않게 한다.
    updates["sale_price"] = int(market["recommended_price"] or 0)
    if not market['recommended_price'] and product.recommended_price > 0:
        updates.update(sale_price=product.sale_price, recommended_price=product.recommended_price,
                       market_price_min=product.market_price_min, market_price_max=product.market_price_max)
        updates['pricing_details'] = dict(product.pricing_details,
            refresh_failed=True, refresh_attempt=market.get('pricing_details', {}),
            reason='새 검색에서 유효 표본을 확보하지 못하여 이전에 산출된 가격과 범위를 유지했습니다.')
        updates['pricing_details'].setdefault('basis', 'previous')
    if 'sale_price' in product.manual_fields:
        updates['pricing_details'] = dict(updates['pricing_details'], manual_price_preserved=True, manual_sale_price=product.sale_price)
    updates["analysis_source"] = (
        f"{updates.get('analysis_source', '분석')} / {market['source']}"
        f" ({market['source_summary']})"
    )
    updates = constrain_ai_updates(product, updates)
    log(f"시세 검색 완료 · {market['source_summary']} · 참고가 {int(updates.get('recommended_price') or 0):,}원")
    return product.id, updates


def _quarantine_zero_price_products(
    products: list[ProductItem],
    source_root: str,
    *,
    progress_callback: Any = None,
) -> dict[str, list[str]]:
    """Move review-required products transactionally under the selected folder."""

    progress = progress_callback or (lambda _value: None)
    root = Path(source_root).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"선택 폴더를 찾을 수 없습니다: {root}")
    review_root = (root / "확인 요망 상품").resolve()
    review_root.relative_to(root)
    move_plan: list[tuple[str, Path, Path]] = []
    seen_sources: set[str] = set()
    for product in products:
        product_dir = (review_root / product.id).resolve()
        product_dir.relative_to(review_root)
        for image in product.images:
            source = Path(image.path).expanduser().resolve()
            source.relative_to(root)
            candidates = [(source, product_dir / source.name)]
            backup = original_backup_path(source, root)
            if backup.is_file():
                candidates.append((backup, product_dir / "원본사진" / backup.name))
            for candidate, requested_target in candidates:
                key = str(candidate).casefold()
                if key in seen_sources:
                    continue
                if not candidate.is_file():
                    raise FileNotFoundError(
                        f"검토 폴더로 이동할 사진을 찾을 수 없습니다: {candidate}"
                    )
                target = requested_target
                suffix = 1
                while target.exists():
                    target = requested_target.with_name(
                        f"{requested_target.stem}_{suffix}{requested_target.suffix}"
                    )
                    suffix += 1
                move_plan.append((product.id, candidate, target))
                seen_sources.add(key)

    moved: list[tuple[Path, Path]] = []
    result: dict[str, list[str]] = {product.id: [] for product in products}
    try:
        total = len(move_plan)
        for index, (product_id, source, target) in enumerate(move_plan, start=1):
            target.parent.mkdir(parents=True, exist_ok=True)
            source.replace(target)
            moved.append((source, target))
            result[product_id].append(str(target))
            progress(round(index / max(1, total) * 100))
    except Exception:
        for source, target in reversed(moved):
            source.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file():
                target.replace(source)
        raise
    progress(100)
    return result


def _learn_product(
    product: ProductItem,
    db_path: str,
    *,
    progress_callback: Any = None,
) -> str:
    if progress_callback:
        progress_callback(20)
    key = KnowledgeBase(db_path).learn_user_feedback(product)
    if progress_callback:
        progress_callback(100)
    return key


def _group_folder_with_ai(
    folder: str,
    db_path: str,
    model: str,
    api_key: str,
    *,
    progress_callback: Any = None,
    cancel_token: Any = None,
) -> GroupingSession:
    if not api_key.strip():
        raise ValueError("OpenRouter API 키가 필요합니다. AI 설정에서 입력해 주세요.")
    knowledge = KnowledgeBase(db_path)
    config = VisionClassifierConfig(
        api_key=api_key,
        model=model,
        fallback_model=(
            "openai/gpt-4o-mini"
            if model != "openai/gpt-4o-mini"
            else ""
        ),
    )
    return build_grouping_session(
        folder,
        knowledge_base=knowledge,
        classifier_config=config,
        progress_callback=progress_callback,
        cancel_token=cancel_token,
    )


def _render_studio_stage(
    products: list[ProductItem],
    source_root: str | None,
    *,
    progress_callback: Any = None,
    cancel_token: Any = None,
) -> StudioBatchResult:
    import inspect

    kwargs: dict[str, Any] = {
        "source_root": source_root,
        "progress_callback": progress_callback,
    }
    try:
        parameters = inspect.signature(render_products_studio_images).parameters
    except (TypeError, ValueError):
        parameters = {}
    supports_kwargs = any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    if supports_kwargs or "stage_only" in parameters:
        kwargs["stage_only"] = True
    if cancel_token is not None and (supports_kwargs or "cancel_token" in parameters):
        kwargs["cancel_token"] = cancel_token
    return render_products_studio_images(products, **kwargs)


def _confirm_timeline_boundaries(
    session: GroupingSession,
    cuts: set[int],
    db_path: str,
    *,
    progress_callback: Any = None,
) -> GroupingSession:
    if progress_callback:
        progress_callback(15)
    confirmed = confirm_grouping_boundaries(
        session,
        cuts,
        KnowledgeBase(db_path),
    )
    if progress_callback:
        progress_callback(100)
    return confirmed


class MainWindow(QMainWindow):
    def __init__(self, *, start_program: int = 0) -> None:
        super().__init__()
        self._market_start_pending = start_program == 1
        self.setWindowTitle("Ninety-Nine 중고 의류 대량 등록")
        self.resize(1500, 920)
        self.setMinimumSize(1100, 720)

        self.thread_pool = QThreadPool(self)
        ideal_threads = QThread.idealThreadCount()
        self.thread_pool.setMaxThreadCount(max(4, min(8, ideal_threads or 4)))
        self.preview_pool = QThreadPool(self)
        self.preview_pool.setMaxThreadCount(2)
        self.analysis_pool = QThreadPool(self)
        self.analysis_pool.setMaxThreadCount(2)
        self.shot_cache_pool = QThreadPool(self)
        self.shot_cache_pool.setMaxThreadCount(1)
        self.license_manager = ProLicenseManager()
        self.pro_license: ProLicense | None = self.license_manager.load()
        self.knowledge_base = self._create_knowledge_base()
        self.vision_config = VisionConfig.from_environment()
        diagnostics.set_ai_model(self.vision_config.resolved_model())
        diagnostics.install_exception_hooks()
        self._products: OrderedDict[str, ProductItem] = OrderedDict()
        self._tree_items: dict[str, QTreeWidgetItem] = {}
        self._thumbnail_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._thumbnail_cache_bytes = 0
        QPixmapCache.setCacheLimit(24 * 1024)
        self._thumbnail_requests: set[str] = set()
        self._workers: set[Worker] = set()
        self._current_product_id: str | None = None
        self._current_image_path: str = ""
        self._loading_form = False
        self._analysis_total = 0
        self._analysis_finished = 0
        self._analysis_failures = 0
        self._analysis_cancelled = False
        self._analysis_workers: set[Worker] = set()
        self._post_analysis_cleanup_running = False
        self._grouping_running = False
        self._grouping_session: GroupingSession | None = None
        self._thumbnail_widgets: dict[str, _PhotoThumbnailWidget] = {}
        self._available_update: UpdateManifest | None = None
        self._update_source = configured_update_source()
        self._studio_images: dict[str, str] = {}
        self._studio_running = False
        self._studio_pending = False
        self._studio_cancel_requested = False
        self._studio_worker: Worker | None = None
        self._grouping_worker: Worker | None = None
        self._export_worker: Worker | None = None
        self._export_selected_ids: set[str] = set()
        self._pending_export_request: tuple[list[ProductItem], str] | None = None
        self.bunjang_session = BunjangSession()
        self._bunjang_worker: Worker | None = None
        self._bunjang_publish_lock = QLockFile(str(self.bunjang_session.root / "publish.lock"))
        self._bunjang_publish_lock.setStaleLockTime(0)

        self._build_ui()
        self.studio_mode_checkbox.setChecked(getattr(self.vision_config, "studio_enabled", True))
        self._connect_signals()
        self._apply_license_ui()
        self._refresh_openrouter_badge()
        self._set_detail_enabled(False)
        self._log(
            f"준비 완료 · 백그라운드 작업 스레드 {self.thread_pool.maxThreadCount()}개"
        )
        self._start_update_check()
        if self._market_start_pending:
            self.set_program(1)
        else:
            self._restore_workspace()

    def _build_ui(self) -> None:
        root = QWidget(self)
        root.setObjectName("applicationRoot")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(5)

        top_bar = QFrame()
        self.smart_header = top_bar
        top_bar.setObjectName("smartHeader")
        top_bar.setFixedHeight(58)
        top = QHBoxLayout(top_bar)
        top.setContentsMargins(12, 3, 12, 3)
        top.setSpacing(10)
        self.program_identity = QWidget()
        self.program_identity.setFixedWidth(348)
        identity = QHBoxLayout(self.program_identity)
        identity.setContentsMargins(0, 0, 0, 0)
        identity.setSpacing(12)
        self.logo_label = QLabel("◆  NINETY-NINE SELLER")
        self.logo_label.setObjectName("logoBadge")
        self.logo_label.hide()  # legacy text attribute retained for integrations/tests.
        self.logo_visual_label = QLabel("◆ 99 SELLER")
        self.logo_visual_label.setObjectName("logoBadge")
        self.path_label = QLabel("선택된 폴더가 없습니다.")
        self.path_label.setObjectName("pathPill")
        self.path_label.hide()
        self.path_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.path_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        identity.addWidget(self.logo_visual_label)
        program_buttons = QHBoxLayout()
        program_buttons.setContentsMargins(0, 0, 0, 0)
        program_buttons.setSpacing(2)
        self.program_button_group = QButtonGroup(self)
        self.bunjang_program_button = QPushButton("통합 마켓")
        self.band_program_button = QPushButton("네이버밴드")
        self.fruits_program_button = QPushButton("후루츠패밀리")
        for index, button in enumerate((self.bunjang_program_button, self.band_program_button)):
            button.setObjectName("programSwitch")
            button.setCheckable(True)
            self.program_button_group.addButton(button, index)
            program_buttons.addWidget(button)
        self.fruits_program_button = self.bunjang_program_button  # legacy alias; Fruits is integrated below.
        self.bunjang_program_button.setChecked(True)
        identity.addLayout(program_buttons)
        top.addWidget(self.program_identity)
        top.setAlignment(self.program_identity, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.market_header = QWidget()
        market_policy = self.market_header.sizePolicy()
        market_policy.setRetainSizeWhenHidden(True)
        self.market_header.setSizePolicy(market_policy)
        path_policy = self.path_label.sizePolicy()
        path_policy.setRetainSizeWhenHidden(True)
        self.path_label.setSizePolicy(path_policy)
        market_header_layout = QHBoxLayout(self.market_header)
        market_header_layout.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self.market_header, 6)
        top = market_header_layout

        self.summary_stats_label = QLabel("총 0벌 (0장) · 완료 0 · 예상 0원")
        self.summary_stats_label.setObjectName("smartStatsBadge")
        self.summary_stats_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top.addWidget(self.summary_stats_label, 1)

        self.openrouter_status_badge = QLabel()
        self.openrouter_status_badge.setObjectName("openRouterStatusBadge")
        self.ai_mini_badge = QLabel("● AI")
        self.ai_mini_badge.setObjectName("aiMiniBadge")
        self.pro_badge = QLabel()
        self.pro_badge.setObjectName("smartStatsBadge")
        self.pro_badge.hide()
        self.version_badge = QLabel(f"버전 v{APP_VERSION}")
        self.version_badge.setObjectName("versionBadge")
        self.update_badge = QPushButton()
        self.update_badge.setObjectName("updateBadge")
        self.update_badge.hide()
        self.settings_button = QPushButton("⚙")
        self.settings_button.setToolTip("옵션 · AI 설정 · 라이선스 · 로그")
        self.analyze_button = QPushButton("전체 AI 분석")
        self.analyze_button.setObjectName("analyze_button")
        self.analyze_button.setEnabled(False)
        top.addWidget(self.ai_mini_badge)
        top.addWidget(self.update_badge)
        top.addWidget(self.analyze_button)
        self.analyze_stop_button = QPushButton("AI 분석 중단")
        self.analyze_stop_button.setObjectName("dangerAction")
        self.analyze_stop_button.setEnabled(False)
        self.analyze_stop_button.setText("중단")
        top.addWidget(self.analyze_stop_button)
        top.addWidget(self.settings_button)
        outer.addWidget(top_bar)

        # Keep the mature Fruits queue/publisher as a hidden controller while
        # routing its jobs through the integrated market launch dock.
        self.fruits_view = FruitsView(self)
        self.fruits_view.hide()
        self.fruits_view.importRequested.connect(self._import_fruits_products)

        action_bar = QFrame()
        action_bar.setObjectName("actionToolbar")
        actions = QHBoxLayout(action_bar)
        actions.setContentsMargins(8, 2, 8, 2)
        actions.setSpacing(5)
        action_bar.setFixedHeight(38)
        self.folder_button = QPushButton("폴더 선택")
        self.group_button = QPushButton("사진 자동 그룹핑")
        self.group_button.setEnabled(False)
        self.group_button.hide()
        self.studio_mode_checkbox = QCheckBox("스튜디오 룩북 모드")
        self.studio_mode_checkbox.setObjectName("studioModeCheckbox")
        self.studio_mode_checkbox.setToolTip(
            "정면·후면 전신 사진만 1200×1200 스튜디오 이미지로 비동기 변환합니다. "
            "디테일·목택·케어라벨은 원본을 유지합니다."
        )
        sensitivity_label = QLabel("샷 분류 모델")
        sensitivity_label.setObjectName("toolbarLabel")
        self.sensitivity_combo = QComboBox()
        self.sensitivity_combo.setObjectName("sensitivityCombo")
        self.sensitivity_combo.addItem(
            "자동 · 역할별 가성비 모델", "auto"
        )
        self.sensitivity_combo.setCurrentIndex(0)
        self.sensitivity_combo.setToolTip(
            "OpenRouter Vision AI로 FRONT / BACK / UPPER / DETAIL / DEFECT / "
            "TAG / CARE_LABEL / ETC를 배치 분류합니다."
        )
        actions.addWidget(self.folder_button)
        self.repair_photos_button = QPushButton("사진 분류·순서 복구")
        self.repair_photos_button.setText("사진 복구")
        self.repair_photos_button.setToolTip("기존 상품 정보와 묶음을 유지하며 전체 사진을 다시 판별합니다. 정면을 대표로 두고 나머지는 촬영 순서로 복구합니다.")
        actions.addWidget(self.repair_photos_button)
        self.studio_action_button = QPushButton("스튜디오 편집 시작")
        self.studio_action_button.setObjectName("studioActionButton")
        self.studio_action_button.setEnabled(False)
        self.studio_action_button.hide()  # retain the verbose legacy control and API.
        self.studio_toolbar_button = QPushButton("스튜디오")
        self.studio_toolbar_button.setToolTip("스튜디오 편집 시작 / 중단")
        self.studio_toolbar_button.setEnabled(False)
        self.studio_toolbar_button.clicked.connect(
            lambda: self.studio_action_button.click() if self.studio_action_button.isEnabled() else None
        )
        # Compatibility aliases for existing integrations; both refer to the
        # same visible toggle button.
        self.studio_start_button = self.studio_action_button
        self.studio_stop_button = self.studio_action_button
        actions.addWidget(self.studio_toolbar_button)
        self.bunjang_login_button = QPushButton("⚡ 번개장터 로그인")
        self.bunjang_login_button.setText("번개 로그인")
        self.bunjang_login_button.setToolTip("전용 크롬 프로필에서 판매자 센터를 엽니다.")
        self.fruits_account_combo = QComboBox()
        self.fruits_account_combo.setMinimumWidth(125)
        for account in self.fruits_view.accounts if hasattr(self, "fruits_view") else []:
            self.fruits_account_combo.addItem(account.name, account.id)
        self.fruits_login_button = QPushButton("🍒 후루츠 로그인")
        self.fruits_login_button.setText("후루츠 로그인")
        self.fruits_account_combo.currentIndexChanged.connect(self._fruits_account_changed)
        self.bunjang_login_button.clicked.connect(self._open_bunjang_session)
        self.fruits_login_button.clicked.connect(self._open_fruits_session)
        actions.addWidget(self.bunjang_login_button)
        self.fruits_account_combo.hide()
        actions.addWidget(self.fruits_login_button)
        self.toolbar_options_button = QToolButton()
        self.toolbar_options_button.setText("옵션 ▾")
        self.toolbar_options_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        toolbar_options = QMenu(self.toolbar_options_button)
        toolbar_options.addAction("스튜디오 룩북 모드", lambda: self.studio_mode_checkbox.toggle())
        toolbar_options.addAction("AI 샷 분류 모델", lambda: self._show_options_menu())
        toolbar_options.addAction("사진 자동 그룹핑", lambda: self._start_grouping())
        self.toolbar_options_button.setMenu(toolbar_options)
        actions.addWidget(self.toolbar_options_button)
        actions.addStretch(1)
        self.program_stack = QStackedWidget()
        self.bunjang_page = QWidget()
        market_layout = QVBoxLayout(self.bunjang_page)
        market_layout.setContentsMargins(0, 0, 0, 0)
        market_layout.addWidget(action_bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._build_product_panel())
        splitter.addWidget(self._build_detail_panel())
        splitter.setSizes([175, 1260])
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        self.workspace_splitter = splitter
        self.editor_view = EditorView()
        self.timeline_cut_view = TimelineCutView()
        self.workspace_tabs = QTabWidget()
        self.workspace_tabs.addTab(splitter, "상품별 상세 편집")
        self.workspace_tabs.addTab(self.editor_view, "전체 상품 일괄 편집")
        self.band_view = BandView(credentials_provider=self._shared_openrouter_credentials,
                                  knowledge_provider=lambda: self.knowledge_base)
        self.band_view.importRequested.connect(self._import_band_products)
        self.band_view.settingsRequested.connect(lambda: self._open_vision_settings(force_openrouter=True))
        market_layout.addWidget(self.workspace_tabs, 1)
        self.program_stack.addWidget(self.bunjang_page)
        self.program_stack.addWidget(self.band_view)
        outer.addWidget(self.program_stack, 1)

        launch_dock = QFrame()
        self.market_launch_dock = launch_dock
        launch_dock.setObjectName("marketLaunchDock")
        dock_layout = QHBoxLayout(launch_dock)
        dock_layout.setContentsMargins(10, 8, 10, 8)
        dock_layout.setSpacing(7)
        self.export_button = QPushButton("📥 엑셀만 저장")
        self.export_button.setObjectName("export_button")
        self.export_button.setEnabled(False)
        self.bunjang_test_button = QPushButton("⚡ 번개 준비 테스트")
        self.bunjang_test_button.setObjectName("bunjangTestButton")
        self.bunjang_publish_button = QPushButton("⚡ 번개 실제 등록")
        self.bunjang_publish_button.setObjectName("bunjangPrimaryButton")
        self.bunjang_publish_button.setEnabled(False)
        self.bunjang_publish_button.setToolTip("전체 행 검증 및 최종 확인 후 선택 상품을 등록합니다.")
        self.fruits_test_button = QPushButton("🍒 후루츠 준비 테스트")
        self.fruits_test_button.setObjectName("fruitsTestButton")
        self.fruits_publish_button = QPushButton("🍒 후루츠 실제 등록")
        self.fruits_publish_button.setObjectName("fruitsPrimaryButton")
        for button in (
            self.bunjang_test_button,
            self.bunjang_publish_button,
            self.fruits_test_button,
            self.fruits_publish_button,
        ):
            button.setEnabled(False)
        self.market_stop_button = QPushButton("⏹ 자동등록 중단")
        self.market_stop_button.setObjectName("dangerAction")
        self.market_stop_button.setEnabled(False)
        for button in (self.export_button, self.bunjang_test_button, self.bunjang_publish_button,
                       self.fruits_test_button, self.fruits_publish_button, self.market_stop_button):
            dock_layout.addWidget(button)
        market_layout.addWidget(launch_dock)

        bottom_box = QFrame()
        bottom_box.setObjectName("bottomStatusBar")
        bottom_box.setAccessibleName("작업 상태")
        self.bottom_box = bottom_box
        bottom = QVBoxLayout(bottom_box)
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(0)
        status_row = QWidget(bottom_box)
        status_row.setObjectName("bottomStatusRow")
        status = QHBoxLayout(status_row)
        status.setContentsMargins(4, 2, 4, 2)
        status.setSpacing(6)
        status_row.setFixedHeight(32)
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("workProgressBar")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("대기 중")
        self.progress_bar.setMaximumHeight(16)
        self.studio_progress_bar = QProgressBar()
        self.studio_progress_bar.setObjectName("studioProgressBar")
        self.studio_progress_bar.setRange(0, 100)
        self.studio_progress_bar.setValue(0)
        self.studio_progress_bar.setFormat("사진 스튜디오 대기 중")
        self.studio_progress_bar.setMaximumHeight(16)
        self.studio_progress_bar.hide()
        self.log_console = QPlainTextEdit()
        self.log_console.setObjectName("logConsole")
        self.log_console.setReadOnly(True)
        self.log_console.setMaximumBlockCount(2_000)
        self.log_console.setMaximumHeight(150)
        self.copy_diagnostics_button = QPushButton("📋 진단 리포트 복사")
        self.copy_diagnostics_button.setObjectName("diagnosticAction")
        self.save_diagnostics_button = QPushButton("💾 진단 로그 저장")
        self.save_diagnostics_button.setObjectName("diagnosticAction")
        self.copy_diagnostics_button.hide()
        self.save_diagnostics_button.hide()
        self.log_toggle_button = QToolButton()
        self.log_toggle_button.setObjectName("logToggleButton")
        self.log_toggle_button.setCheckable(True)
        self.log_toggle_button.setChecked(False)
        self.log_toggle_button.setText("로그 ▾")
        self.log_toggle_button.setToolTip("작업 로그 열기/닫기")
        self.log_toggle_button.setFixedSize(60, 24)
        self.log_console.hide()
        status.addWidget(self.progress_bar, 1)
        status.addWidget(self.studio_progress_bar, 1)
        status.addWidget(self.log_toggle_button, 0)
        bottom.addWidget(status_row)
        bottom.addWidget(self.log_console)
        market_layout.addWidget(bottom_box)
        self.shortcut_bar = QLabel(
            "⌨  J/K 이전·다음 상품   ·   Space 대표 이미지 지정   ·   Del 삭제   ·   "
            "Ctrl+S 저장/학습   ·   Ctrl+E 엑셀 내보내기"
        )
        self.shortcut_bar.setObjectName("shortcutBar")
        self.shortcut_bar.hide()
        market_layout.addWidget(self.shortcut_bar)
        self.program_button_group.idClicked.connect(self.set_program)
        self.bunjang_test_button.clicked.connect(lambda: self._run_bunjang_publish(False))
        self.bunjang_publish_button.clicked.connect(lambda: self._run_bunjang_publish(True))
        self.fruits_test_button.clicked.connect(lambda: self._run_fruits_publish(False))
        self.fruits_publish_button.clicked.connect(lambda: self._run_fruits_publish(True))
        self.market_stop_button.clicked.connect(self._stop_market_publish)

    def set_program(self, index: int) -> None:
        # ``2`` was the legacy Fruits page. Route callers to the integrated market.
        if index == 2:
            index = 0
        if index not in (0, 1):
            return
        self.program_stack.setCurrentIndex(index)
        self.program_button_group.button(index).setChecked(True)
        self.market_header.setVisible(index == 0)
        self.path_label.hide()
        self.smart_header.setFixedHeight(58)
        for widget in (self.market_header, self.path_label):
            policy = widget.sizePolicy()
            policy.setRetainSizeWhenHidden(index == 0)
            widget.setSizePolicy(policy)
        title = ("통합 마켓 등록" if index == 0 else "네이버밴드 자동 예약")
        self.setWindowTitle("Ninety-Nine Seller · " + title)
        for shortcut in self.findChildren(QShortcut):
            shortcut.setEnabled(index == 0)
        for control in (self.bunjang_login_button, self.fruits_login_button, self.fruits_account_combo,
                        self.bunjang_test_button, self.bunjang_publish_button,
                        self.fruits_test_button, self.fruits_publish_button):
            control.setVisible(index == 0)
        if index == 0 and self._market_start_pending:
            self._market_start_pending = False
            self._restore_workspace()

    def _import_band_products(self) -> None:
        self._save_form_to_current()
        ids = [item.data(0, ROLE_PRODUCT_ID) for item in self.product_tree.selectedItems()]
        products = [self._products[product_id] for product_id in dict.fromkeys(ids) if product_id in self._products]
        if not products:
            QMessageBox.information(self, "상품 가져오기", "번개장터 화면에서 가져올 상품을 먼저 선택하세요.")
            return
        self.band_view.add_products(products)

    def _import_fruits_products(self, all_analyzed: bool = False) -> None:
        self._save_form_to_current()
        if all_analyzed:
            products = [product for product in self._products.values()
                        if product.analysis_source not in {"", "미분석", "분석 실패"}]
            if not products:
                QMessageBox.information(self, "상품 가져오기", "분석이 완료된 상품이 없습니다.")
                return
        else:
            ids = [item.data(0, ROLE_PRODUCT_ID) for item in self.product_tree.selectedItems()]
            products = [self._products[product_id] for product_id in dict.fromkeys(ids)
                        if product_id in self._products]
            if not products:
                QMessageBox.information(self, "상품 가져오기", "번개장터 화면에서 가져올 상품을 먼저 선택하세요.")
                return
        self.fruits_view.add_products(products, self._studio_images)
        self.set_program(0)

    def _build_product_panel(self) -> QWidget:
        panel = QGroupBox("그룹핑된 상품")
        panel.setObjectName("productRail")
        layout = QVBoxLayout(panel)
        self.product_tree = _ProductTreeWidget()
        self.product_tree.setAcceptDrops(True)
        self.product_tree.setHeaderLabels(["상품 / 사진"])
        self.product_tree.setIconSize(QSize(112, 112))
        self.product_tree.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.product_tree.setAlternatingRowColors(True)
        self.product_tree.setMinimumWidth(145)
        self.product_tree.setIndentation(8)
        self.product_tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.product_tree.header().hide()
        layout.setContentsMargins(6, 12, 6, 6)
        layout.addWidget(self.product_tree, 1)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(4)
        self.merge_button = QPushButton("선택 그룹 병합")
        self.merge_button.setObjectName("compactRailAction")
        self.split_button = QPushButton("선택 사진 분할")
        self.split_button.setObjectName("dangerAction")
        self.split_button.setProperty("compactRailAction", True)
        self.merge_button.setEnabled(False)
        self.split_button.setEnabled(False)
        actions.addWidget(self.merge_button)
        actions.addWidget(self.split_button)
        layout.addLayout(actions)
        return panel

    def _build_detail_panel(self) -> QWidget:
        self.detail_panel = QGroupBox("상품 사진 상세보기")
        self.detail_panel.setObjectName("detailPanel")
        shell = QVBoxLayout(self.detail_panel)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        content.setObjectName("mainReviewContent")
        layout = QHBoxLayout(content)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(8)

        media_card = QFrame()
        media_card.setObjectName("detailCard")
        media = QVBoxLayout(media_card)
        media.setContentsMargins(8, 6, 8, 6)
        media.setSpacing(5)
        media_title = QLabel("MEDIA")
        media_title.setObjectName("sectionEyebrow")
        media.addWidget(media_title)
        self.representative_label = QLabel("대표 이미지")
        self.representative_label.setObjectName("imagePreview")
        self.representative_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.representative_label.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.representative_label.installEventFilter(self)
        self._hover_preview_state: bool | None = None
        self.representative_label.setMinimumSize(320, 280)
        self.representative_label.setFrameShape(QFrame.Shape.StyledPanel)
        media.addWidget(self.representative_label, 1)
        self.studio_view_toggle = QPushButton("스튜디오 미작업")
        self.studio_view_toggle.setCheckable(True)
        self.studio_view_toggle.setEnabled(False)
        self.studio_view_toggle.setToolTip("Tab: 원본 사진과 누끼/스튜디오 보정본 전환")
        media.insertWidget(1, self.studio_view_toggle, 0, Qt.AlignmentFlag.AlignRight)
        media_actions = QHBoxLayout()
        media_actions.setContentsMargins(0, 0, 0, 0)
        media_actions.setSpacing(4)
        self.change_representative_button = QPushButton("대표 이미지 변경")
        self.change_representative_button.setObjectName("compactMediaAction")
        self.add_photo_button = QPushButton("사진 추가")
        self.add_photo_button.setObjectName("compactMediaAction")
        self.move_photo_button = QPushButton("다른 상품으로 이동")
        self.move_photo_button.setObjectName("compactMediaAction")
        self.delete_photo_button = QPushButton("사진 삭제")
        self.delete_photo_button.setObjectName("dangerAction")
        self.delete_photo_button.setProperty("compactMediaAction", True)
        media_actions.addWidget(self.change_representative_button)
        media_actions.addWidget(self.add_photo_button)
        media_actions.addWidget(self.move_photo_button)
        media_actions.addWidget(self.delete_photo_button)
        media.addLayout(media_actions)
        ribbon_title = QLabel("사진 필름스트립 · 더블클릭: 대표 지정 · 1~8: 샷 타입 · 드래그: 순서/다른 상품 이동")
        ribbon_title.setObjectName("mutedLabel")
        media.addWidget(ribbon_title)
        self.thumbnail_list = _PhotoListWidget()
        self.thumbnail_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.thumbnail_list.setFlow(QListWidget.Flow.LeftToRight)
        self.thumbnail_list.setWrapping(False)
        self.thumbnail_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.thumbnail_list.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.thumbnail_list.setGridSize(QSize(126, 130))
        self.thumbnail_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.thumbnail_list.setMovement(QListWidget.Movement.Snap)
        self.thumbnail_list.setFixedHeight(138)
        media.addWidget(self.thumbnail_list)
        shot_actions = QHBoxLayout()
        shot_actions.addWidget(QLabel("선택 사진 분류"))
        self.shot_type_chips = ChipButtonGroup(
            [("정면★", "FRONT"), ("후면", "BACK"), ("상반신", "UPPER"),
             ("디테일", "DETAIL"), ("하자", "DEFECT"), ("목택", "TAG"),
             ("케어택", "CARE_LABEL"), ("기타", "ETC")]
        )
        shot_actions.addWidget(self.shot_type_chips, 1)
        media.addLayout(shot_actions)
        layout.addWidget(media_card, 6)

        spec_card = QFrame()
        spec_card.setObjectName("detailCard")
        spec = QVBoxLayout(spec_card)
        spec.setContentsMargins(8, 6, 8, 6)
        spec.setSpacing(5)

        self.market_readiness = DualMarketBadgeBar()
        self.market_readiness.reviewRequested.connect(self._show_market_review_reasons)
        spec.addWidget(self.market_readiness)

        price_section = QFrame()
        price_section.setObjectName("priceSection")
        price_layout = QGridLayout(price_section)
        price_layout.addWidget(QLabel("1. PRICE"), 0, 0)
        self.sale_price_spin = self._price_spin()
        self.sale_price_spin.setObjectName("heroPriceInput")
        price_layout.addWidget(self.sale_price_spin, 1, 0, 1, 2)
        self.apply_ai_price_button = QPushButton("AI 추천")
        self.apply_ai_price_button.setProperty("compactPriceButton", True)
        quick_prices = QHBoxLayout()
        quick_prices.addWidget(self.apply_ai_price_button)
        self.price_adjust_buttons: list[QPushButton] = []
        for amount in (-5_000, -1_000, 1_000, 5_000):
            sign = "+" if amount > 0 else "−"
            button = QPushButton(f"{sign}{abs(amount) // 1000}천")
            button.setObjectName("hudChip")
            button.setProperty("compactPriceButton", True)
            button.clicked.connect(lambda _checked=False, delta=amount: self.sale_price_spin.setValue(
                max(0, self.sale_price_spin.value() + delta)))
            quick_prices.addWidget(button)
            self.price_adjust_buttons.append(button)
        price_layout.addLayout(quick_prices, 2, 0, 1, 2)
        self.recommended_price_label = QLabel("추천가 0원")
        self.recommended_price_label.setObjectName("recommendedPriceBadge")
        self.market_range_badge = QLabel("시세 범위 0원 ~ 0원")
        self.market_range_badge.setObjectName("marketRangeBadge")
        price_layout.addWidget(self.recommended_price_label, 3, 0)
        price_layout.addWidget(self.market_range_badge, 3, 1)
        self.price_evidence_label = QLabel('가격 근거: 미분석')
        self.price_evidence_label.setWordWrap(True)
        self.price_evidence_button = QPushButton('가격 산정 근거')
        self.price_evidence_button.clicked.connect(self._show_price_evidence)
        self.market_min_spin = self._price_spin()
        self.market_max_spin = self._price_spin()
        self.market_min_spin.hide()
        self.market_max_spin.hide()
        spec.addWidget(price_section)

        basic_title = QLabel("상품 정보")
        basic_title.setObjectName("sectionEyebrow")
        spec.addWidget(basic_title)
        form = QGridLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(6)
        form.setVerticalSpacing(3)
        self.title_edit = QLineEdit()
        self.brand_edit = QLineEdit()
        self.size_edit = QLineEdit()
        self.size_edit.setPlaceholderText("미표기 시 Free")
        self.category_combo = QComboBox()
        self.category_combo.setEditable(True)
        self.category_combo.addItems(
            ["패딩/다운", "코트", "자켓", "점퍼/바람막이", "가디건", "후드/집업", "맨투맨", "니트/스웨터", "셔츠/남방", "반팔 티셔츠", "긴팔 티셔츠", "데님/청바지", "슬랙스/팬츠", "반바지", "롱 원피스", "미디 원피스", "미니 원피스", "롱 스커트", "미디 스커트", "미니 스커트", "백팩", "크로스백", "숄더백", "토트백", "가방", "볼캡", "비니", "버킷햇", "모자", "목도리", "장갑", "스카프", "넥타이", "기타"]
        )
        from core.catalog_categories import KIDS_CATEGORY_ID_MAP
        self.category_combo.addItems(list(KIDS_CATEGORY_ID_MAP))
        self.condition_combo = QComboBox()
        self.condition_combo.addItems(
            [
                "확인 필요",
                "새상품",
                "사용감 없음",
                "사용감 적음",
                "사용감 많음",
                "거의 새것",
                "중고",
            ]
        )
        self.gender_combo = QComboBox()
        self.gender_combo.addItem("남성", "MEN")
        self.gender_combo.addItem("여성", "WOMEN")
        self.gender_combo.addItem("아동", "KIDS")
        self.gender_combo.addItem("공용", "UNISEX")
        self.color_edit = QLineEdit()
        self.material_edit = QLineEdit()
        self.vintage_era_edit = QLineEdit()
        self.vintage_era_edit.setPlaceholderText("예: 90s 빈티지 / 00s Y2K / 현행 정품")
        self.features_edit = QLineEdit()
        self.features_edit.setPlaceholderText("자수 로고, 오버핏, 기모 안감")
        self.condition_notes_edit = QLineEdit()
        self.description_edit = QPlainTextEdit()
        self.description_edit.setPlaceholderText(
            "소재, 실측, 하자 등 구매자에게 필요한 정보를 입력하세요."
        )
        self.description_edit.setMinimumHeight(72)
        self.hashtags_edit = QLineEdit()
        self.hashtags_edit.setPlaceholderText("#빈티지 #브랜드 (공백 또는 쉼표 구분)")
        self.style_code_edit = QLineEdit()
        self.analysis_source_label = QLabel("미분석")
        self.analysis_source_label.setWordWrap(True)
        form.addWidget(QLabel("상품명"), 0, 0)
        form.addWidget(self.title_edit, 0, 1, 1, 3)
        form.addWidget(QLabel("브랜드"), 1, 0)
        form.addWidget(self.brand_edit, 1, 1)
        form.addWidget(QLabel("카테고리"), 1, 2)
        form.addWidget(self.category_combo, 1, 3)
        form.setColumnStretch(1, 1)
        form.setColumnStretch(3, 1)
        spec.addLayout(form)

        self.gender_chips = ChipButtonGroup(
            [("남성", "MEN"), ("여성", "WOMEN"), ("아동", "KIDS"), ("공용", "UNISEX")]
        )
        self.size_chips = ChipButtonGroup(
            [(value, value) for value in ("XS", "S", "M", "L", "XL", "2XL", "Free")]
        )
        self.condition_chips = ChipButtonGroup(
            [(value, value) for value in ("새상품", "사용감 없음", "사용감 적음", "사용감 많음")]
        )
        self.color_swatches = ColorSwatchBar()
        self.gender_combo.hide()
        self.condition_combo.hide()
        quick_rows = (
            ("성별", self.gender_chips),
            ("사이즈", self.size_chips),
            ("상태", self.condition_chips),
            ("색상", self.color_swatches),
        )
        for title, widget in quick_rows:
            row = QHBoxLayout()
            row.addWidget(QLabel(title))
            row.addWidget(widget, 1)
            spec.addLayout(row)
        size_row = QHBoxLayout()
        self.size_edit.setPlaceholderText("직접 입력")
        self.size_edit.setMaximumWidth(120)
        size_row.addWidget(self.size_edit)
        size_row.addStretch(1)
        spec.addLayout(size_row)

        self.extra_details_toggle = QToolButton()
        self.extra_details_toggle.setObjectName("detailsToggle")
        self.extra_details_toggle.setText("▸ 세부 정보 · 실측 · 태그 펼치기")
        self.extra_details_toggle.setCheckable(True)
        self.extra_details_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        spec.addWidget(self.extra_details_toggle)
        self.extra_details_panel = QWidget()
        self.extra_details_panel.setObjectName("extraDetailsPanel")
        extra_layout = QVBoxLayout(self.extra_details_panel)
        extra_layout.setContentsMargins(0, 2, 0, 2)
        extra_layout.setSpacing(4)
        details_form = QGridLayout()
        details_form.setContentsMargins(0, 0, 0, 0)
        details_form.setHorizontalSpacing(6)
        details_form.setVerticalSpacing(3)
        details = (
            ("소재", self.material_edit, "연식", self.vintage_era_edit),
            ("품번", self.style_code_edit, "주요 특징", self.features_edit),
            ("상태 메모", self.condition_notes_edit, "색상 직접 입력", self.color_edit),
        )
        for row, (left_label, left_widget, right_label, right_widget) in enumerate(details):
            details_form.addWidget(QLabel(left_label), row, 0)
            details_form.addWidget(left_widget, row, 1)
            details_form.addWidget(QLabel(right_label), row, 2)
            details_form.addWidget(right_widget, row, 3)
        details_form.setColumnStretch(1, 1)
        details_form.setColumnStretch(3, 1)
        extra_layout.addLayout(details_form)
        extra_layout.addWidget(self.market_range_badge)
        extra_layout.addWidget(self.price_evidence_label)
        extra_layout.addWidget(self.price_evidence_button)
        measurement_title = QLabel("실측 (cm)")
        measurement_title.setObjectName("sectionEyebrow")
        extra_layout.addWidget(measurement_title)
        measurement_grid = QGridLayout()
        self.measurement_spins: dict[str, QDoubleSpinBox] = {}
        for column, (key, label) in enumerate(
            (
                ("shoulder_cm", "어깨"),
                ("chest_cm", "가슴"),
                ("sleeve_cm", "소매"),
                ("length_cm", "총장"),
            )
        ):
            spin = QDoubleSpinBox()
            spin.setRange(0, 300)
            spin.setDecimals(1)
            spin.setSingleStep(0.5)
            spin.setSpecialValueText("—")
            spin.setSuffix(" cm")
            self.measurement_spins[key] = spin
            measurement_grid.addWidget(QLabel(label), 0, column)
            measurement_grid.addWidget(spin, 1, column)
        extra_layout.addLayout(measurement_grid)

        description_title = QLabel("상세 설명")
        description_title.setObjectName("sectionEyebrow")
        spec.addWidget(description_title)
        self.description_edit.setMinimumHeight(76)
        self.description_edit.setMaximumHeight(96)
        spec.addWidget(self.description_edit)
        extra_layout.addWidget(self.hashtags_edit)
        self.hashtag_chip_preview = QLabel("태그 없음")
        self.hashtag_chip_preview.setObjectName("hashtagChips")
        self.hashtag_chip_preview.setWordWrap(True)
        extra_layout.addWidget(self.hashtag_chip_preview)
        self.extra_details_panel.hide()
        spec.addWidget(self.extra_details_panel)
        self.extra_details_toggle.toggled.connect(self.extra_details_panel.setVisible)
        self.extra_details_toggle.toggled.connect(
            lambda expanded: self.extra_details_toggle.setText(
                "▾ 세부 정보 · 실측 · 태그 접기" if expanded else "▸ 세부 정보 · 실측 · 태그 펼치기"
            )
        )
        source_row = QHBoxLayout()
        source_row.addWidget(QLabel("분석 출처"))
        source_row.addWidget(self.analysis_source_label, 1)
        source_row_widget = QWidget()
        source_row_widget.setLayout(source_row)
        extra_layout.addWidget(source_row_widget)

        save_row = QHBoxLayout()
        save_row.addStretch(1)
        self.save_learn_button = QPushButton("수정 내용 저장 · 로컬 학습")
        self.save_learn_button.setObjectName("saveAction")
        save_row.addWidget(self.save_learn_button)
        spec.addLayout(save_row)
        spec.addStretch(1)
        layout.addWidget(spec_card, 7)
        scroll.setWidget(content)
        shell.addWidget(scroll)
        return self.detail_panel

    @staticmethod
    def _price_spin() -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(0, 100_000_000)
        spin.setSingleStep(1_000)
        spin.setSuffix(" 원")
        spin.setGroupSeparatorShown(True)
        return spin

    @staticmethod
    def _image_type_label(image_type: object) -> str:
        labels = {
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
        return labels.get(normalize_shot_type(image_type), "미분류")

    def _connect_signals(self) -> None:
        self.folder_button.clicked.connect(self._choose_folder)
        self.settings_button.clicked.connect(self._show_options_menu)
        self.group_button.clicked.connect(self._start_grouping)
        self.studio_mode_checkbox.stateChanged.connect(
            self._studio_mode_changed
        )
        self.sensitivity_combo.currentIndexChanged.connect(
            self._grouping_sensitivity_changed
        )
        self.repair_photos_button.clicked.connect(self._repair_photo_roles)
        self.analyze_button.clicked.connect(self._start_analysis)
        self.analyze_stop_button.clicked.connect(self._stop_analysis)
        self.studio_action_button.clicked.connect(self._toggle_studio_rendering)
        self.export_button.clicked.connect(self._start_export)
        self.copy_diagnostics_button.clicked.connect(
            self._copy_diagnostic_report
        )
        self.save_diagnostics_button.clicked.connect(
            self._save_diagnostic_report
        )
        self.product_tree.currentItemChanged.connect(self._current_tree_item_changed)
        self.product_tree.itemSelectionChanged.connect(self._tree_selection_changed)
        self.thumbnail_list.itemDoubleClicked.connect(
            self._set_representative_from_item
        )
        self.thumbnail_list.itemSelectionChanged.connect(self._filmstrip_selection_changed)
        self.studio_view_toggle.toggled.connect(self._toggle_studio_preview)
        self.change_representative_button.clicked.connect(
            self._set_representative_from_selection
        )
        self.delete_photo_button.clicked.connect(self._delete_selected_thumbnails)
        self.add_photo_button.clicked.connect(self._choose_photos_to_add)
        self.move_photo_button.clicked.connect(self._show_move_photo_menu)
        self.thumbnail_list.orderChanged.connect(self._thumbnail_order_changed)
        self.thumbnail_list.filesDropped.connect(self._add_photo_paths)
        self.product_tree.photoMoveRequested.connect(self._move_photo_to_product)
        self.merge_button.clicked.connect(self._merge_selected_groups)
        self.split_button.clicked.connect(self._split_selected_images)
        self.save_learn_button.clicked.connect(self._save_and_learn)
        self.editor_view.productActivated.connect(self._open_product_from_editor)
        self.editor_view.productEdited.connect(self._editor_product_edited)
        self.editor_view.representativeChanged.connect(
            self._editor_representative_changed
        )
        self.editor_view.exportRequested.connect(self._start_export)
        self.editor_view.deleteProductsRequested.connect(self._delete_products)
        self.editor_view.reanalyzeRequested.connect(self._start_analysis)
        self.editor_view.message.connect(self._show_error)
        self.timeline_cut_view.confirmRequested.connect(
            self._confirm_timeline_cuts
        )
        self.timeline_cut_view.message.connect(self._log)
        self.timeline_cut_view.photoDeleteRequested.connect(self._delete_photo_by_path)
        self.update_badge.clicked.connect(self._install_available_update)
        self.log_toggle_button.toggled.connect(self._toggle_work_log)
        self.hashtags_edit.textChanged.connect(self._refresh_hashtag_chips)
        self.shot_type_chips.valueChanged.connect(self._set_selected_shot_type)
        self.gender_chips.valueChanged.connect(self._gender_chip_selected)
        self.size_chips.valueChanged.connect(self.size_edit.setText)
        self.condition_chips.valueChanged.connect(self.condition_combo.setCurrentText)
        self.color_swatches.colorChanged.connect(self._color_chip_selected)
        self.gender_combo.currentIndexChanged.connect(self._sync_chips_from_form)
        self.condition_combo.currentIndexChanged.connect(self._sync_chips_from_form)
        self.size_edit.editingFinished.connect(self._sync_chips_from_form)
        self.color_edit.editingFinished.connect(self._sync_chips_from_form)
        self.apply_ai_price_button.clicked.connect(self._apply_recommended_price)
        for control in (self.title_edit, self.brand_edit, self.size_edit, self.color_edit,
                        self.description_edit, self.category_combo, self.condition_combo,
                        self.gender_combo, self.sale_price_spin):
            signal = getattr(control, "textChanged", None) or getattr(control, "currentTextChanged", None) or getattr(control, "valueChanged", None)
            if signal is not None:
                signal.connect(self._refresh_form_readiness)
        self.product_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.product_tree.customContextMenuRequested.connect(
            self._open_product_tree_menu
        )
        tree_delete = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.product_tree)
        tree_delete.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        tree_delete.activated.connect(self._delete_tree_selection)
        thumbnail_delete = QShortcut(
            QKeySequence(Qt.Key.Key_Delete), self.thumbnail_list
        )
        thumbnail_delete.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        thumbnail_delete.activated.connect(self._delete_selected_thumbnails)
        save_shortcut = QShortcut(QKeySequence.StandardKey.Save, self)
        save_shortcut.activated.connect(self._save_and_learn)
        export_shortcut = QShortcut(QKeySequence("Ctrl+E"), self)
        export_shortcut.activated.connect(self._start_export)
        previous_shortcut = QShortcut(QKeySequence("K"), self.product_tree)
        previous_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        previous_shortcut.activated.connect(lambda: self._select_relative_product(-1))
        next_shortcut = QShortcut(QKeySequence("J"), self.product_tree)
        next_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        next_shortcut.activated.connect(lambda: self._select_relative_product(1))
        representative_shortcut = QShortcut(
            QKeySequence(Qt.Key.Key_Space), self.thumbnail_list
        )
        representative_shortcut.setContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        representative_shortcut.activated.connect(
            self._set_representative_from_selection
        )
        shot_shortcuts = []
        for number, shot_type in enumerate(("FRONT", "BACK", "UPPER", "DETAIL", "DEFECT", "TAG", "CARE_LABEL", "ETC"), 1):
            shortcut = QShortcut(QKeySequence(str(number)), self.thumbnail_list)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda value=shot_type: self._set_selected_shot_type(value))
            shot_shortcuts.append(shortcut)
            viewer_shortcut = QShortcut(QKeySequence(str(number)), self.representative_label)
            viewer_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            viewer_shortcut.activated.connect(lambda value=shot_type: self._set_selected_shot_type(value))
            shot_shortcuts.append(viewer_shortcut)
        for surface in (self.thumbnail_list, self.representative_label):
            for key, offset in (("J", 1), ("K", -1)):
                shortcut = QShortcut(QKeySequence(key), surface)
                shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
                shortcut.activated.connect(lambda step=offset: self._select_relative_product(step))
                shot_shortcuts.append(shortcut)
        studio_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Tab), self.representative_label)
        studio_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        studio_shortcut.activated.connect(self._toggle_studio_preview_shortcut)
        self._shortcuts = (
            tree_delete,
            thumbnail_delete,
            save_shortcut,
            export_shortcut,
            previous_shortcut,
            next_shortcut,
            representative_shortcut, studio_shortcut, *shot_shortcuts,
        )

    def _toggle_work_log(self, opened: bool) -> None:
        self.log_console.setVisible(opened)
        self.log_toggle_button.setText("로그 ▴" if opened else "로그 ▾")

    def _show_options_menu(self) -> None:
        menu = QMenu(self)
        license_action = menu.addAction(
            "Pro 라이선스 관리" if self.pro_license else "라이선스 키 입력"
        )
        license_action.triggered.connect(self._open_license_dialog)
        menu.addSeparator()
        ai_settings = menu.addAction("AI 설정")
        ai_settings.triggered.connect(lambda _checked=False: self._open_vision_settings())
        studio_mode = menu.addAction("스튜디오 룩북 모드")
        studio_mode.setCheckable(True)
        studio_mode.setChecked(self.studio_mode_checkbox.isChecked())
        studio_mode.toggled.connect(self.studio_mode_checkbox.setChecked)
        model_menu = menu.addMenu("샷 분류 모델")
        for index in range(self.sensitivity_combo.count()):
            action = model_menu.addAction(self.sensitivity_combo.itemText(index))
            action.setCheckable(True)
            action.setChecked(index == self.sensitivity_combo.currentIndex())
            action.triggered.connect(
                lambda _checked=False, selected=index: self.sensitivity_combo.setCurrentIndex(
                    selected
                )
            )
        menu.addSeparator()
        timeline = menu.addAction("사진 빠른 분할 뷰(타임라인 컷)")
        timeline.triggered.connect(self._open_timeline_dialog)
        copy_diagnostics = menu.addAction("진단 리포트 복사")
        copy_diagnostics.triggered.connect(self._copy_diagnostic_report)
        save_diagnostics = menu.addAction("진단 로그 저장")
        save_diagnostics.triggered.connect(self._save_diagnostic_report)
        menu.exec(self.settings_button.mapToGlobal(self.settings_button.rect().bottomLeft()))

    def _create_knowledge_base(self) -> KnowledgeBase:
        if self.pro_license is None:
            return KnowledgeBase()
        return KnowledgeBase(pro_knowledge_db_path(self.pro_license))

    def _workspace_state_path(self) -> Path | None:
        return pro_workspace_path(self.pro_license) if self.pro_license else None

    def _apply_license_ui(self) -> None:
        is_pro = self.pro_license is not None
        self.pro_badge.setVisible(is_pro)
        if self.pro_license is None:
            self.setWindowTitle("Ninety-Nine 중고 의류 대량 등록")
            self.pro_badge.clear()
            self.settings_button.setToolTip(f"옵션 · AI 설정 · 라이선스 · 로그 · {self.version_badge.text()}")
            return
        self.pro_badge.setText(f"PRO · {self.pro_license.display_name}")
        self.settings_button.setToolTip(
            f"PRO · {self.pro_license.display_name} · {self.version_badge.text()} · 옵션 / AI 설정 / 로그"
        )
        self.setWindowTitle(
            f"Ninety-Nine Seller PRO · {self.pro_license.display_name}"
        )

    def _open_license_dialog(self) -> None:
        if self._workers:
            self._show_error("진행 중인 작업을 중단하거나 완료한 뒤 키를 변경해 주세요.")
            return
        dialog = LicenseDialog(self.license_manager, self.pro_license, self)
        if not dialog.exec() or dialog.action == "cancel":
            return
        self._save_form_to_current()
        self._save_workspace()
        previous = self.pro_license
        self.pro_license = dialog.result_license
        self.knowledge_base = self._create_knowledge_base()
        self._products.clear()
        self._grouping_session = None
        self.timeline_cut_view.set_session(None)
        self.path_label.setText("선택된 폴더가 없습니다.")
        self.path_label.setToolTip("")
        self._replace_products([])
        self._apply_license_ui()
        self._restore_workspace()
        before = previous.display_name if previous else "기본형"
        after = self.pro_license.display_name if self.pro_license else "기본형"
        self._log(f"라이선스 환경 전환: {before} → {after}")

    def _open_timeline_dialog(self) -> None:
        dialog = getattr(self, "_timeline_dialog", None)
        if dialog is None:
            dialog = QDialog(self)
            dialog.setWindowTitle("사진 빠른 분할 뷰(타임라인 컷)")
            dialog.resize(1_250, 760)
            layout = QVBoxLayout(dialog)
            layout.addWidget(self.timeline_cut_view)
            self._timeline_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _start_worker(self, worker: Worker, pool: QThreadPool | None = None) -> None:
        self._workers.add(worker)
        worker.signals.log.connect(self._log)
        worker.signals.finished.connect(
            lambda current=worker: self._workers.discard(current)
        )
        (pool if pool is not None else self.thread_pool).start(worker)

    def _start_update_check(self) -> None:
        if not self._update_source:
            self._log("자동 업데이트 소스가 설정되지 않았습니다.")
            return
        worker = Worker(check_for_update, self._update_source, APP_VERSION)
        worker.signals.result.connect(self._update_check_complete)
        worker.signals.error.connect(
            lambda message, _trace: self._log(f"업데이트 확인 건너뜀: {message}")
        )
        self._start_worker(worker)

    def _update_check_complete(self, manifest: UpdateManifest | None) -> None:
        if manifest is None:
            self._log(f"현재 최신 버전입니다. · v{APP_VERSION}")
            return
        self._available_update = manifest
        self.update_badge.setText(
            f"🚀 새 버전 v{manifest.version} 업데이트 가능"
        )
        self.update_badge.setToolTip(
            manifest.release_notes or "클릭하여 다운로드하고 앱을 다시 시작합니다."
        )
        self.update_badge.show()
        self._log(f"새 버전 발견: v{manifest.version}")

    def _install_available_update(self) -> None:
        manifest = self._available_update
        if manifest is None:
            return
        note = f"\n\n{manifest.release_notes}" if manifest.release_notes else ""
        answer = QMessageBox.question(
            self,
            "프로그램 업데이트",
            f"v{manifest.version}을 다운로드한 뒤 프로그램을 재시작합니다.{note}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.update_badge.setEnabled(False)
        self.update_badge.setText("최신 업데이트 정보 확인 중…")
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("업데이트 정보 확인 중…")
        self._log(f"업데이트 정보 재확인: v{manifest.version}")
        worker = Worker(check_for_update, self._update_source, APP_VERSION)
        worker.signals.result.connect(self._update_manifest_refreshed)
        worker.signals.error.connect(self._update_refresh_failed)
        self._start_worker(worker)

    def _update_manifest_refreshed(
        self, manifest: UpdateManifest | None
    ) -> None:
        previous = self._available_update
        if manifest is None:
            self._available_update = None
            self.update_badge.hide()
            self.update_badge.setEnabled(True)
            self.progress_bar.setValue(100)
            self.progress_bar.setFormat("현재 최신 버전")
            self._log(f"업데이트 정보 갱신 완료 · 현재 최신 버전 v{APP_VERSION}")
            return
        self._available_update = manifest
        if previous is not None and previous.version != manifest.version:
            self._log(
                f"업데이트 정보 갱신: v{previous.version} → v{manifest.version}"
            )
        self._start_update_download(manifest)

    def _start_update_download(self, manifest: UpdateManifest) -> None:
        self.update_badge.setText(f"v{manifest.version} 다운로드 중…")
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("업데이트 다운로드 %p%")
        self._log(f"업데이트 다운로드 시작: v{manifest.version}")
        worker = Worker(download_update, manifest)
        worker.signals.progress.connect(self.progress_bar.setValue)
        worker.signals.result.connect(self._update_download_complete)
        worker.signals.error.connect(self._update_download_failed)
        self._start_worker(worker)

    def _update_refresh_failed(self, message: str, trace: str) -> None:
        self.update_badge.setEnabled(True)
        self.progress_bar.setFormat("업데이트 정보 확인 실패")
        if self._available_update:
            self.update_badge.setText(
                f"🚀 새 버전 v{self._available_update.version} 업데이트 가능"
            )
        self._log(f"업데이트 정보 재확인 실패: {message}")
        diagnostics.log_system_error("core.updater", trace or message)
        if os.environ.get("NINETY_NINE_DEBUG"):
            self._log(trace)

    def _update_download_failed(self, message: str, trace: str) -> None:
        self.update_badge.setEnabled(True)
        self.progress_bar.setFormat("업데이트 다운로드 실패")
        if self._available_update:
            self.update_badge.setText(
                f"🚀 새 버전 v{self._available_update.version} 업데이트 가능"
            )
        self._log(f"업데이트 다운로드 실패: {message}")
        diagnostics.log_system_error("core.updater", trace or message)
        if os.environ.get("NINETY_NINE_DEBUG"):
            self._log(trace)

    def _update_download_complete(self, executable: Path) -> None:
        try:
            schedule_update_replacement(
                executable,
                version=(
                    self._available_update.version
                    if self._available_update is not None
                    else ""
                ),
            )
        except Exception as exc:  # noqa: BLE001 - UI boundary
            diagnostics.log_system_error("core.updater", traceback.format_exc())
            self.update_badge.setEnabled(True)
            self._log(f"업데이트 적용 실패: {exc}")
            QMessageBox.warning(self, "업데이트 적용 실패", str(exc))
            return
        self._log("업데이트 교체 예약 완료 · 프로그램을 종료합니다.")
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("업데이트 적용 준비 완료")
        QApplication.instance().quit()

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "분석할 사진 폴더 선택")
        if not folder:
            return
        self.path_label.setText(str(Path(folder).resolve()))
        self.path_label.setToolTip(self.path_label.text())
        self.group_button.setEnabled(True)
        self._log(f"사진 폴더 선택: {folder}")
        self._start_grouping()

    def _open_vision_settings(self, force_openrouter: bool = False) -> bool:
        dialog_config = self.vision_config
        if force_openrouter or self.vision_config.provider != "openrouter":
            key, model = load_openrouter_settings()
            dialog_config = VisionConfig(
                provider="openrouter",
                model=model,
                api_key=(
                    self.vision_config.api_key
                    if self.vision_config.provider == "openrouter"
                    else key if not os.getenv("OPENROUTER_API_KEY") else ""
                ),
                enable_easyocr=self.vision_config.enable_easyocr,
                easyocr_gpu=self.vision_config.easyocr_gpu,
                studio_enabled=self.vision_config.studio_enabled,
                max_image_dimension=self.vision_config.max_image_dimension,
                jpeg_quality=self.vision_config.jpeg_quality,
                request_timeout_seconds=self.vision_config.request_timeout_seconds,
                max_retries=self.vision_config.max_retries,
            )
        dialog = VisionSettingsDialog(dialog_config, self)
        if not dialog.exec():
            self._refresh_openrouter_badge()
            return False
        self.vision_config = dialog.vision_config()
        if self.studio_mode_checkbox.isChecked() != getattr(self.vision_config, "studio_enabled", True):
            self.studio_mode_checkbox.setChecked(self.vision_config.studio_enabled)
        diagnostics.set_ai_model(self.vision_config.resolved_model())
        self.sensitivity_combo.setCurrentIndex(0)
        self._refresh_openrouter_badge()
        self._log(
            "AI 설정 변경: "
            f"{self.vision_config.provider} / {self.vision_config.resolved_model()} / "
            f"EasyOCR {'사용' if self.vision_config.enable_easyocr else '미사용'}"
        )
        return True

    def _shared_openrouter_credentials(self) -> tuple[str, str]:
        key, model = load_openrouter_settings()
        if self.vision_config.provider == "openrouter":
            key = self.vision_config.resolved_api_key() or key
            model = self.vision_config.resolved_model() or model
        return key, model

    def _openrouter_credentials(self) -> tuple[str, str]:
        key, model = self._shared_openrouter_credentials()
        selected_model = str(self.sensitivity_combo.currentData() or "").strip()
        return key, selected_model or model

    def _refresh_openrouter_badge(self) -> None:
        key, _model = self._openrouter_credentials()
        connected = bool(key)
        self.openrouter_status_badge.setText(
            "● OpenRouter: 연동됨" if connected else "● OpenRouter: 키 필요"
        )
        self.ai_mini_badge.setText("● AI")
        self.ai_mini_badge.setToolTip(
            "OpenRouter 연동됨" if connected else "AI 설정에서 OpenRouter 키 확인 필요"
        )
        self.openrouter_status_badge.setProperty(
            "connectionState", "connected" if connected else "missing"
        )
        self.ai_mini_badge.setProperty(
            "connectionState", "connected" if connected else "missing"
        )
        style = self.openrouter_status_badge.style()
        style.unpolish(self.openrouter_status_badge)
        style.polish(self.openrouter_status_badge)
        self.ai_mini_badge.style().unpolish(self.ai_mini_badge)
        self.ai_mini_badge.style().polish(self.ai_mini_badge)
        if hasattr(self, "band_view"):
            self.band_view.refresh_ai_status()

    def _ensure_openrouter_key(self) -> bool:
        key, _model = self._openrouter_credentials()
        if key:
            return True
        self._log("OpenRouter API 키가 없어 AI 설정 창을 엽니다.")
        if not self._open_vision_settings(force_openrouter=True):
            return False
        key, _model = self._openrouter_credentials()
        return bool(key)

    def _start_grouping(self) -> None:
        if self._grouping_running:
            return
        if not self._ensure_openrouter_key():
            return
        folder = self.path_label.text()
        if not Path(folder).is_dir():
            self._show_error("사진 폴더를 다시 선택해 주세요.")
            return
        self._save_form_to_current()
        self._grouping_running = True
        self.group_button.setEnabled(False)
        self.sensitivity_combo.setEnabled(False)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("사진 경로 검색 및 그룹핑 %p%")
        api_key, model = self._openrouter_credentials()
        from core.ai_routing import ROLE_MODELS
        model = ROLE_MODELS["grouping"]
        self._log(
            "사진 자동 그룹핑을 시작합니다. · "
            + (
                f"Vision AI {self.sensitivity_combo.currentText()}"
                if api_key
                else "API 키 없음 · 로컬 안전 그룹핑"
            )
        )
        worker = Worker(
            _group_folder_with_ai,
            folder,
            str(self.knowledge_base.db_path),
            model,
            api_key,
        )
        worker.signals.progress.connect(self.progress_bar.setValue)
        worker.signals.result.connect(self._grouping_complete)
        worker.signals.error.connect(self._worker_error)
        worker.signals.finished.connect(self._grouping_finished)
        self._grouping_worker = worker
        self._start_worker(worker)

    def _repair_photo_roles(self) -> None:
        if not self._products or self._grouping_running or not self._ensure_openrouter_key():
            return
        self._save_form_to_current()
        from core.grouping import sort_images_chronologically
        from core.ai_routing import ROLE_MODELS
        key, _ = self._openrouter_credentials()
        snapshots = {p.id: [(i.path, i.image_type) for i in p.images] for p in self._products.values()}
        paths = sort_images_chronologically(dict.fromkeys(path for items in snapshots.values() for path, _ in items))
        classifier = VisionShotClassifier(self.knowledge_base, VisionClassifierConfig(api_key=key, model=ROLE_MODELS["grouping"]))
        worker = Worker(classifier.classify_paths, paths)
        worker.signals.result.connect(lambda results: self._photo_roles_repaired(results, snapshots))
        worker.signals.error.connect(self._worker_error)
        worker.signals.progress.connect(self.progress_bar.setValue)
        worker.signals.finished.connect(lambda: self.repair_photos_button.setEnabled(True))
        self.repair_photos_button.setEnabled(False)
        self._log(f"사진 분류·순서 복구 시작: {len(paths)}장 · 상품 정보와 묶음 유지")
        self._start_worker(worker)

    def _photo_roles_repaired(self, results, snapshots) -> None:
        from core.grouping import repair_product_photo_roles
        eligible = [p for p in self._products.values() if snapshots.get(p.id) == [(i.path, i.image_type) for i in p.images]]
        repair_product_photo_roles(eligible, results)
        if self._grouping_session is not None:
            by_path = {r.image_path: r for r in results if any(r.image_path in p.image_paths for p in eligible)}
            self._grouping_session.classifications = [by_path.get(r.image_path, r) for r in self._grouping_session.classifications]
            self.timeline_cut_view.set_session(self._grouping_session)
        current = self._current_product_id
        self._replace_products(list(self._products.values()))
        if current in self._tree_items:
            self.product_tree.setCurrentItem(self._tree_items[current])
        self._save_workspace()
        self._log(f"사진 분류·순서 복구 완료: 상품 {len(eligible)}개 · 정면 대표 / 나머지 촬영 순서")

    def _grouping_sensitivity_changed(self) -> None:
        if self._grouping_running:
            return
        self._log(f"샷 분류 모델 변경: {self.sensitivity_combo.currentText()}")

    def _grouping_finished(self) -> None:
        self._grouping_running = False
        self._grouping_worker = None
        self.sensitivity_combo.setEnabled(True)
        self.group_button.setEnabled(Path(self.path_label.text()).is_dir())

    def _grouping_complete(self, session: GroupingSession) -> None:
        self._grouping_session = session
        products = session.products
        image_errors = [
            item
            for item in session.classifications
            if item.source == "image_error_fallback"
        ]
        if image_errors:
            self._log(
                f"개별 사진 {len(image_errors)}장 처리 실패 · ETC로 격리하고 "
                "나머지 사진 그룹핑을 계속했습니다."
            )
        self.timeline_cut_view.set_session(session)
        self._replace_products(products)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat(f"그룹핑 완료 · 상품 {len(products)}개")
        self._log(
            f"그룹핑 완료: 상품 {len(products)}개, 사진 {sum(len(p.image_paths) for p in products)}장"
        )
        if not products:
            self._show_error("지원되는 사진 파일을 찾지 못했습니다.")
        elif self.studio_mode_checkbox.isChecked():
            self._start_studio_rendering()
        self._save_workspace()

    def _confirm_timeline_cuts(self, cuts: set[int]) -> None:
        if self._grouping_session is None:
            return
        self.timeline_cut_view.set_confirm_enabled(False)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("분할선 학습 및 상품 동기화 %p%")
        worker = Worker(
            _confirm_timeline_boundaries,
            self._grouping_session,
            set(cuts),
            str(self.knowledge_base.db_path),
        )
        worker.signals.progress.connect(self.progress_bar.setValue)
        worker.signals.result.connect(self._timeline_confirmation_complete)
        worker.signals.error.connect(self._worker_error)
        worker.signals.finished.connect(
            lambda: self.timeline_cut_view.set_confirm_enabled(True)
        )
        self._start_worker(worker)

    def _timeline_confirmation_complete(self, session: GroupingSession) -> None:
        self._grouping_session = session
        self.timeline_cut_view.set_session(session)
        self._replace_products(session.products)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat(
            f"분할 확정 완료 · 상품 {len(session.products)}개"
        )
        self._log(
            "타임라인 분할을 확정하고 경계 학습 이력을 저장했습니다. · "
            f"상품 {len(session.products)}개"
        )
        if session.products and self.studio_mode_checkbox.isChecked():
            self._start_studio_rendering()
        self.workspace_tabs.setCurrentIndex(0)

    def _replace_products(self, products: list[ProductItem]) -> None:
        self._products = OrderedDict((product.id, product) for product in products)
        self._current_product_id = None
        self.product_tree.clear()
        self._tree_items.clear()
        self.thumbnail_list.clear()
        self._thumbnail_widgets.clear()
        self.editor_view.set_products(products)
        for index, product in enumerate(products, start=1):
            item = QTreeWidgetItem([f"상품 {index:03d}"])
            item.setData(0, ROLE_PRODUCT_ID, product.id)
            self.product_tree.addTopLevelItem(item)
            self._tree_items[product.id] = item
            for image in product.images:
                image_path = image.path
                child = QTreeWidgetItem(
                    [
                        f"[{self._image_type_label(image.image_type)}] {Path(image_path).name}"
                    ]
                )
                child.setData(0, ROLE_PRODUCT_ID, product.id)
                child.setData(0, ROLE_IMAGE_PATH, image_path)
                item.addChild(child)
            self._request_thumbnail(product.representative_image, 128)
            self._refresh_tree_label(product.id)
        self._studio_images = self._existing_studio_images(products)
        self.editor_view.set_thumbnail_overrides(
            self._studio_images if self.studio_mode_checkbox.isChecked() else {}
        )
        enabled = bool(products)
        self.analyze_button.setEnabled(enabled)
        self.export_button.setEnabled(enabled)
        self.bunjang_test_button.setEnabled(enabled and self._bunjang_worker is None)
        self.bunjang_publish_button.setEnabled(enabled and self._bunjang_worker is None)
        self.fruits_test_button.setEnabled(enabled and self.fruits_view._worker is None)
        self.fruits_publish_button.setEnabled(enabled and self.fruits_view._worker is None)
        self._set_detail_enabled(enabled)
        self._refresh_statistics()
        if products:
            first_item = self.product_tree.topLevelItem(0)
            self.product_tree.setCurrentItem(first_item)
        self._update_studio_action_button()
        self._save_workspace()

    def _existing_studio_images(self, products: list[ProductItem]) -> dict[str, str]:
        mapping: dict[str, str] = {}
        source_root = self._studio_source_root()
        if source_root is None:
            return mapping
        for product in products:
            for image in product.images:
                if not is_studio_eligible(image.image_type):
                    continue
                preferred = str(staged_studio_path(image.path, source_root))
                if Path(preferred).is_file():
                    mapping[image.path] = preferred
                else:
                    source = Path(image.path)
                    for suffix in ("_studio.png", "_studio.jpg"):
                        sibling = source.with_name(source.stem + suffix)
                        if sibling.is_file():
                            mapping[image.path] = str(sibling)
                            break
        return mapping

    def _studio_source_root(self) -> str | None:
        candidate = Path(self.path_label.text()).expanduser()
        return str(candidate.resolve()) if candidate.is_dir() else None

    def _display_image_path(self, image_path: str) -> str:
        if not self.studio_mode_checkbox.isChecked():
            return image_path
        candidate = self._studio_images.get(image_path, "")
        return candidate if candidate and Path(candidate).is_file() else image_path

    def _filmstrip_selection_changed(self) -> None:
        item = self.thumbnail_list.currentItem()
        self._current_image_path = str(item.data(ROLE_IMAGE_PATH) or "") if item else ""
        self._update_studio_view_toggle()
        if self._current_image_path:
            self._request_thumbnail(self._current_image_path, 420)

    def _update_studio_view_toggle(self) -> None:
        source = self._current_image_path
        studio = self._studio_images.get(source, "")
        available = bool(studio and Path(studio).is_file())
        self.studio_view_toggle.blockSignals(True)
        if not available:
            self.studio_view_toggle.setChecked(False)
        self.studio_view_toggle.setEnabled(available)
        self.studio_view_toggle.setText(
            ("누끼 → 원래 사진 (Tab)" if self.studio_view_toggle.isChecked()
             else "원래 사진 → 누끼 (Tab)") if available else "스튜디오 미작업")
        self.studio_view_toggle.blockSignals(False)

    def _toggle_studio_preview_shortcut(self) -> None:
        if self.studio_view_toggle.isEnabled():
            self.studio_view_toggle.toggle()

    def _toggle_studio_preview(self, _checked: bool) -> None:
        self._update_studio_view_toggle()
        if self._current_image_path:
            self._request_thumbnail(self._current_image_path, 420)

    def eventFilter(self, watched, event) -> bool:
        if watched is getattr(self, 'representative_label', None):
            if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Tab:
                if event.modifiers() == Qt.KeyboardModifier.NoModifier and self.studio_view_toggle.isEnabled():
                    self._toggle_studio_preview_shortcut()
                    return True
            if event.type() == QEvent.Type.Enter and self.studio_view_toggle.isEnabled():
                self._hover_preview_state = self.studio_view_toggle.isChecked()
                self.studio_view_toggle.toggle()
            elif event.type() == QEvent.Type.Leave and self._hover_preview_state is not None:
                self.studio_view_toggle.setChecked(self._hover_preview_state)
                self._hover_preview_state = None
        return super().eventFilter(watched, event)

    def _studio_mode_changed(self, state: int) -> None:
        enabled = state == int(Qt.CheckState.Checked.value)
        if getattr(self.vision_config, "studio_enabled", True) != enabled:
            from dataclasses import replace
            from core.vision import save_vision_config
            self.vision_config = replace(self.vision_config, studio_enabled=enabled)
            try:
                save_vision_config(self.vision_config)
            except OSError:
                pass
        if enabled:
            self._update_studio_action_button()
            self._studio_images.update(
                self._existing_studio_images(list(self._products.values()))
            )
            self._refresh_studio_previews()
            if self._products:
                self._start_studio_rendering()
            else:
                self._log("스튜디오 룩북 모드 활성화 · 그룹핑 후 자동 렌더링합니다.")
            return
        self._studio_pending = False
        if self._studio_running:
            self._stop_studio_rendering()
        self._update_studio_action_button()
        self._refresh_studio_previews()
        self._log("스튜디오 룩북 모드 해제 · 원본 사진 미리보기로 전환했습니다.")

    def _toggle_studio_rendering(self) -> None:
        if self._studio_running:
            self._stop_studio_rendering()
        else:
            self._start_studio_rendering()

    def _update_studio_action_button(self) -> None:
        if self._studio_running:
            self.studio_action_button.setText(
                "스튜디오 편집 중단 처리 중…"
                if self._studio_cancel_requested
                else "스튜디오 편집 중단"
            )
            self.studio_action_button.setEnabled(not self._studio_cancel_requested)
            self.studio_action_button.setProperty("running", True)
        else:
            self.studio_action_button.setText("스튜디오 편집 시작")
            self.studio_action_button.setEnabled(
                bool(self._products) and self.studio_mode_checkbox.isChecked()
            )
            self.studio_action_button.setProperty("running", False)
        self.studio_toolbar_button.setText("중단" if self._studio_running else "스튜디오")
        self.studio_toolbar_button.setEnabled(self.studio_action_button.isEnabled())
        self.studio_toolbar_button.setProperty("running", self._studio_running)
        style = self.studio_action_button.style()
        style.unpolish(self.studio_action_button)
        style.polish(self.studio_action_button)

    def _start_studio_rendering(self) -> None:
        if not self._products or not self.studio_mode_checkbox.isChecked():
            return
        if self._studio_running:
            self._studio_pending = True
            return
        self._studio_running = True
        self._studio_pending = False
        self._studio_cancel_requested = False
        self._update_studio_action_button()
        products = list(self._products.values())
        source_root = self._studio_source_root()
        eligible_count = sum(
            is_studio_eligible(image.image_type)
            for product in products
            for image in product.images
        )
        status = studio_render_status(products, source_root=source_root, stage_only=True)
        self.studio_progress_bar.setValue(status.percent)
        self.studio_progress_bar.setFormat("사진 스튜디오 %p%")
        self._log(f"스튜디오 룩북 렌더링 시작: 대상 사진 {eligible_count}장")
        worker = Worker(
            _render_studio_stage,
            products,
            source_root,
        )
        worker.signals.progress.connect(self._studio_render_progress)
        worker.signals.result.connect(self._studio_render_complete)
        worker.signals.error.connect(self._studio_render_failed)
        worker.signals.finished.connect(self._studio_render_finished)
        self._studio_worker = worker
        self._start_worker(worker)

    def _studio_render_progress(self, value: int) -> None:
        self.studio_progress_bar.setValue(value)
        self.studio_progress_bar.setFormat("사진 스튜디오 %p%")

    def _studio_render_complete(self, result: StudioBatchResult) -> None:
        active_paths = {
            str(Path(image.path).expanduser().resolve())
            for product in self._products.values()
            for image in product.images
            if is_studio_eligible(image.image_type)
        }
        valid_mapping = {
            str(Path(source).expanduser().resolve()): str(
                Path(target).expanduser().resolve()
            )
            for source, target in result.mapping.items()
            if str(Path(source).expanduser().resolve()) in active_paths
            and Path(target).is_file()
        }
        self._studio_images.update(valid_mapping)
        self._refresh_studio_previews()
        self.studio_progress_bar.setValue(100)
        self.studio_progress_bar.setFormat("사진 스튜디오 완료")
        message = (
            f"스튜디오 렌더링 완료: 신규 {result.rendered}장 · "
            f"캐시 {result.reused}장 · 태그/제외 {result.skipped}장"
        )
        if result.failures:
            detail = result.failures[0].get("error", "알 수 없는 오류")
            message += f" · 실패 {len(result.failures)}장 · {detail}"
            QMessageBox.warning(
                self,
                "스튜디오 고품질 처리 실패",
                "저품질 대체 처리는 저장하지 않았습니다.\n\n" + detail,
            )
        self._log(message)

    def _studio_render_failed(self, message: str, trace: str) -> None:
        diagnostics.log_system_error("core.image_studio", trace or message)
        self.studio_progress_bar.setFormat("사진 스튜디오 실패")
        self._log(f"스튜디오 렌더링 실패: {message}")

    def _studio_render_finished(self) -> None:
        self._studio_running = False
        self._studio_worker = None
        self._studio_cancel_requested = False
        self._update_studio_action_button()
        if self._studio_pending and self.studio_mode_checkbox.isChecked():
            self._studio_pending = False
            self._start_studio_rendering()
            return
        self._resume_pending_export()

    def _stop_studio_rendering(self) -> None:
        self._studio_pending = False
        self._studio_cancel_requested = True
        if self._studio_worker is not None:
            self._studio_worker.cancel()
        self._update_studio_action_button()
        self.studio_progress_bar.setFormat("사진 스튜디오 중단 요청됨")
        self._log("사진 스튜디오 작업을 중단했습니다. 완료된 준비본은 유지합니다.")

    def _refresh_studio_previews(self) -> None:
        overrides = (
            dict(self._studio_images)
            if self.studio_mode_checkbox.isChecked()
            else {}
        )
        self.editor_view.set_thumbnail_overrides(overrides)
        for product in self._products.values():
            self._request_thumbnail(product.representative_image, 96)
        # Completion must not reload the form and erase edits in progress or
        # jump from the selected detail photo back to the first frame.
        for path in self._thumbnail_widgets:
            self._request_thumbnail(path, 128)
        self._update_studio_view_toggle()
        if self._current_image_path:
            self._request_thumbnail(self._current_image_path, 420)

    def _request_thumbnail(self, image_path: str, size: int = 180) -> None:
        if not image_path:
            return
        display_path = self._display_image_path(image_path)
        if size >= 420:
            display_path = self._studio_images.get(image_path, image_path) if self.studio_view_toggle.isChecked() else image_path
        cache_key = f"{display_path}|{size}"
        qt_key = f"nns:{id(self)}:{cache_key}"
        cached = QPixmapCache.find(qt_key) if size >= 420 else self._thumbnail_cache.get(cache_key)
        if cached is not None:
            if size < 420:
                self._thumbnail_cache.move_to_end(cache_key)
            self._apply_thumbnail(image_path, cached, preview=size >= 420)
            return
        request_key = f"{image_path}|{display_path}|{size}"
        if request_key in self._thumbnail_requests:
            return
        self._thumbnail_requests.add(request_key)
        worker = Worker(load_thumbnail, display_path, size)
        worker.signals.result.connect(
            lambda result, key=request_key, logical_path=image_path: self._thumbnail_loaded(
                result, key, logical_path
            )
        )
        worker.signals.error.connect(
            lambda message, _trace, key=request_key: self._thumbnail_failed(
                message, key
            )
        )
        self._start_worker(worker, self.preview_pool)

    def _thumbnail_loaded(
        self,
        result: tuple[str, QImage],
        request_key: str,
        logical_path: str,
    ) -> None:
        self._thumbnail_requests.discard(request_key)
        display_path, image = result
        size = int(request_key.rsplit('|', 1)[-1])
        pixmap = QPixmap.fromImage(image)
        cache_key = f"{display_path}|{size}"
        if size >= 420:
            QPixmapCache.insert(f"nns:{id(self)}:{cache_key}", pixmap)
        else:
            previous = self._thumbnail_cache.get(cache_key)
            if previous is not None:
                self._thumbnail_cache_bytes -= previous.width() * previous.height() * 4
            self._thumbnail_cache[cache_key] = pixmap
            self._thumbnail_cache_bytes += pixmap.width() * pixmap.height() * 4
            self._thumbnail_cache.move_to_end(cache_key)
        while self._thumbnail_cache_bytes > 24 * 1024 * 1024:
            _, evicted = self._thumbnail_cache.popitem(last=False)
            self._thumbnail_cache_bytes -= evicted.width() * evicted.height() * 4
        expected = self._display_image_path(logical_path)
        if size >= 420:
            expected = self._studio_images.get(logical_path, logical_path) if self.studio_view_toggle.isChecked() else logical_path
        if display_path == expected:
            self._apply_thumbnail(logical_path, pixmap, preview=size >= 420)

    def _thumbnail_failed(self, message: str, request_key: str) -> None:
        self._thumbnail_requests.discard(request_key)
        self._log(f"썸네일 건너뜀: {message}")

    def _apply_thumbnail(self, image_path: str, pixmap: QPixmap, *, preview: bool = False) -> None:
        if preview:
            if self._current_image_path == image_path:
                self.representative_label.setPixmap(pixmap.scaled(
                    self.representative_label.size(), Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation))
            return
        icon = QIcon(pixmap)
        for product_id, product in self._products.items():
            if (
                product.representative_image == image_path
                and product_id in self._tree_items
            ):
                self._tree_items[product_id].setIcon(0, icon)
        for index in range(self.thumbnail_list.count()):
            item = self.thumbnail_list.item(index)
            if item is not None and item.data(ROLE_IMAGE_PATH) == image_path:
                item.setIcon(icon)
                widget = self.thumbnail_list.itemWidget(item)
                if isinstance(widget, _PhotoThumbnailWidget):
                    widget.set_pixmap(pixmap)

    @staticmethod
    def _top_level_item(item: QTreeWidgetItem | None) -> QTreeWidgetItem | None:
        if item is None:
            return None
        return item.parent() or item

    def _current_tree_item_changed(
        self, current: QTreeWidgetItem | None, previous: QTreeWidgetItem | None
    ) -> None:
        current_top = self._top_level_item(current)
        previous_top = self._top_level_item(previous)
        current_id = current_top.data(0, ROLE_PRODUCT_ID) if current_top else None
        previous_id = previous_top.data(0, ROLE_PRODUCT_ID) if previous_top else None
        if previous_id and previous_id != current_id:
            self._save_form_to_product(previous_id)
        if current_id and current_id != self._current_product_id:
            self._load_product(current_id)

    def _tree_selection_changed(self) -> None:
        selected_top_ids = {
            top.data(0, ROLE_PRODUCT_ID)
            for item in self.product_tree.selectedItems()
            if (top := self._top_level_item(item)) is not None
        }
        selected_children = [
            item for item in self.product_tree.selectedItems() if item.parent()
        ]
        self.merge_button.setEnabled(len(selected_top_ids) >= 2)
        self.split_button.setEnabled(bool(selected_children))

    def _load_product(self, product_id: str) -> None:
        product = self._products.get(product_id)
        if product is None:
            return
        self._loading_form = True
        self._current_product_id = product_id
        self.title_edit.setText(product.title)
        self.brand_edit.setText(product.brand)
        self.size_edit.setText(product.size or "Free")
        self.category_combo.setCurrentText(product.category)
        gender_index = self.gender_combo.findData(product.gender_target)
        self.gender_combo.setCurrentIndex(max(0, gender_index))
        self.condition_combo.setCurrentText(product.condition)
        self.color_edit.setText(product.color)
        self.material_edit.setText(product.material)
        self.vintage_era_edit.setText(product.vintage_era)
        for key, spin in self.measurement_spins.items():
            value = product.estimated_measurements.get(key)
            spin.setValue(float(value) if isinstance(value, int | float) else 0.0)
        self.features_edit.setText(", ".join(product.features))
        self.condition_notes_edit.setText(product.condition_notes)
        self.sale_price_spin.setValue(product.sale_price)
        self.market_min_spin.setValue(product.market_price_min)
        self.market_max_spin.setValue(product.market_price_max)
        self.recommended_price_label.setText(
            f"추천가 {product.recommended_price:,}원"
        )
        self.market_range_badge.setText(
            f"시세 범위 {product.market_price_min:,}원 ~ {product.market_price_max:,}원"
        )
        evidence = product.pricing_details
        basis = {'same_model': '동일 품번 시세', 'similar': '유사 상품 참고가', 'previous': '이전 산출 가격 유지', 'ai_estimate': '근거 부족 AI 추정값(참고용)',
                 'search_failed': '검색 실패', 'insufficient_evidence': '비교 근거 부족'}.get(evidence.get('basis'), '미분석')
        confidence = {'high': '높음', 'medium': '보통', 'low': '낮음', 'none': '없음'}.get(evidence.get('confidence'), '미확인')
        self.price_evidence_label.setText(f"{basis} · 표본 {evidence.get('sample_count', 0)}개 · 신뢰도 {confidence}\n{evidence.get('reason', '')}")
        self.description_edit.setPlainText(product.description)
        self.hashtags_edit.setText(
            " ".join(f"#{tag.lstrip('#')}" for tag in product.hashtags)
        )
        self.style_code_edit.setText(product.style_code)
        self.analysis_source_label.setText(product.analysis_source)
        self.thumbnail_list.clear()
        self._thumbnail_widgets.clear()
        for image in product.images:
            image_path = image.path
            item = QListWidgetItem()
            item.setData(ROLE_IMAGE_PATH, image_path)
            item.setToolTip(image_path)
            item.setSizeHint(QSize(126, 130))
            self.thumbnail_list.addItem(item)
            widget = _PhotoThumbnailWidget(image_path, image.image_type, self.thumbnail_list)
            widget.deleteRequested.connect(self._delete_photo_by_path)
            self.thumbnail_list.setItemWidget(item, widget)
            self._thumbnail_widgets[image_path] = widget
            self._request_thumbnail(image_path, 128)
        if self.thumbnail_list.count():
            self.thumbnail_list.setCurrentRow(0)
            self._current_image_path = str(self.thumbnail_list.currentItem().data(ROLE_IMAGE_PATH) or "")
        self.representative_label.clear()
        self.representative_label.setText("썸네일 불러오는 중…")
        self._update_studio_view_toggle()
        self._request_thumbnail(self._current_image_path or product.representative_image, 420)
        cached = self._thumbnail_cache.get(self._display_image_path(self._current_image_path or product.representative_image))
        if cached:
            self._apply_thumbnail(self._current_image_path or product.representative_image, cached)
        self._refresh_hashtag_chips()
        self._sync_chips_from_form()
        self.market_readiness.set_product(product, self._studio_images)
        self._loading_form = False

    def _sync_chips_from_form(self, *_args) -> None:
        if not hasattr(self, "gender_chips"):
            return
        gender = self.gender_combo.currentData()
        if gender in {"MEN", "WOMEN", "KIDS", "UNISEX"}:
            self.gender_chips.set_value(gender, emit=False)
        size = self.size_edit.text().strip()
        self.size_chips.set_value(size if size in {"XS", "S", "M", "L", "XL", "2XL", "Free"} else "Free", emit=False)
        condition = self.condition_combo.currentText()
        if condition in {"새상품", "사용감 없음", "사용감 적음", "사용감 많음"}:
            self.condition_chips.set_value(condition, emit=False)
        from core.fruits_mapper import FRUITS_COLORS
        color_text = self.color_edit.text().strip().casefold()
        color_id = next((key for key, (label, _rgb) in FRUITS_COLORS.items()
                         if label.casefold() == color_text), None)
        if color_id:
            self.color_swatches.set_color(color_id, emit=False)

    def _refresh_form_readiness(self, *_args) -> None:
        if self._loading_form:
            return
        product = self._save_form_to_current()
        if product is not None:
            self.market_readiness.set_product(product, self._studio_images)

    def _gender_chip_selected(self, value: str) -> None:
        index = self.gender_combo.findData(value)
        if index >= 0:
            self.gender_combo.setCurrentIndex(index)

    def _color_chip_selected(self, color: str, _color_id: int) -> None:
        self.color_edit.setText(color)

    def _apply_recommended_price(self) -> None:
        product = self._current_product()
        if product is not None and product.recommended_price > 0:
            self.sale_price_spin.setValue(product.recommended_price)

    def _show_market_review_reasons(self, platform: str, reasons: object) -> None:
        messages = list(reasons) if isinstance(reasons, (list, tuple)) else []
        if messages:
            joined = "\n".join(f"• {reason}" for reason in messages)
            self.market_readiness.setToolTip(joined)
            first = str(messages[0]).casefold()
            target = (self.sale_price_spin if "가격" in first else
                      self.condition_combo if "상태" in first else
                      self.color_edit if "색상" in first else
                      self.size_edit if "사이즈" in first else
                      self.category_combo if "카테고리" in first else self.title_edit)
            target.setFocus(Qt.FocusReason.OtherFocusReason)
            self._log(f"{'번개장터' if platform == 'bunjang' else '후루츠패밀리'} 검토 필요: {messages[0]}")
        else:
            self._log("선택한 플랫폼 필수 입력값이 준비되었습니다.")

    def _selected_market_products(self) -> list[ProductItem]:
        self._save_form_to_current()
        ids = [item.data(0, ROLE_PRODUCT_ID) for item in self.product_tree.selectedItems()]
        ids = [product_id for product_id in dict.fromkeys(ids) if product_id in self._products]
        if not ids and self._current_product_id in self._products:
            ids = [self._current_product_id]
        return [self._products[product_id] for product_id in ids]

    def _fruits_account_changed(self, index: int) -> None:
        if not hasattr(self, "fruits_view") or index < 0:
            return
        account_id = self.fruits_account_combo.itemData(index)
        view_index = self.fruits_view.account_combo.findData(account_id)
        if view_index >= 0:
            self.fruits_view.account_combo.setCurrentIndex(view_index)

    def _open_fruits_session(self) -> None:
        self.fruits_view._open_login()

    def _open_bunjang_session(self) -> None:
        self.bunjang_login_button.setEnabled(False)
        worker = Worker(self.bunjang_session.open)
        worker.signals.result.connect(lambda _result: self._log("번개장터 전용 크롬을 열었습니다. 판매자 센터 로그인 상태를 확인하세요."))
        worker.signals.error.connect(lambda message, _trace: self._worker_error(message, _trace))
        worker.signals.finished.connect(lambda: self.bunjang_login_button.setEnabled(True))
        self._start_worker(worker)

    def _run_bunjang_publish(self, submit: bool) -> None:
        if self._bunjang_worker is not None or self.fruits_view._worker is not None:
            self._log("다른 마켓 등록 작업이 진행 중입니다. 완료 또는 중단 후 다시 시도해 주세요.")
            return
        products = self._selected_market_products()
        if not products:
            self._show_error("번개장터에 보낼 상품을 선택해 주세요.")
            return
        from ui.hud_widgets import evaluate_bunjang_readiness
        blocked = [
            f"{product.display_name}: " + " / ".join(reasons)
            for product in products
            for ready, reasons in (evaluate_bunjang_readiness(product),)
            if not ready
        ]
        if blocked:
            self._show_error("번개장터 검토 필요:\n" + "\n".join(blocked[:8]))
            return
        if submit:
            answer = QMessageBox.question(
                self,
                "번개장터 실제 등록",
                f"선택한 상품 {len(products)}개를 번개장터에 실제 등록합니다.\n"
                "기존 등록 대기 목록이 비어 있고, 가격·사진·상태를 확인하셨습니까?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.bunjang_session.root.mkdir(parents=True, exist_ok=True)
        if not self._bunjang_publish_lock.tryLock(0):
            self._show_error("다른 앱 창에서 번개장터 등록 작업이 실행 중입니다.")
            return
        publisher = BunjangPublisher(self.bunjang_session)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat(
            "번개장터 전체 상품 등록 %p%" if submit else "번개장터 준비 테스트 %p%"
        )

        def execute(cancel_token=None, progress_callback=None, log_callback=None):
            if not self.bunjang_session.status().get("connected"):
                self.bunjang_session.open()
            return publisher.run(
                products,
                submit=submit,
                studio_mapping=self._studio_images,
                progress_callback=progress_callback,
                cancel_token=cancel_token,
                log_callback=log_callback,
            )

        worker = Worker(execute)
        self._bunjang_worker = worker
        worker.signals.progress.connect(self.progress_bar.setValue)
        worker.signals.log.connect(self._log)
        worker.signals.result.connect(self._bunjang_publish_result)
        worker.signals.error.connect(self._worker_error)
        worker.signals.cancelled.connect(lambda: self._log("번개장터 작업을 중단했습니다."))
        worker.signals.finished.connect(self._bunjang_publish_finished)
        self._set_bunjang_controls_enabled(False)
        self.market_stop_button.setEnabled(True)
        self._log(f"번개장터 {'실제 등록' if submit else '준비 테스트'} 시작 · {len(products)}개")
        self.thread_pool.start(worker)

    def _set_bunjang_controls_enabled(self, enabled: bool) -> None:
        has_products = bool(self._products)
        self.bunjang_test_button.setEnabled(enabled and has_products)
        self.bunjang_publish_button.setEnabled(enabled and has_products)

    def _bunjang_publish_result(self, result: dict) -> None:
        if result.get("submit"):
            self.progress_bar.setValue(100)
            self.progress_bar.setFormat("번개장터 등록 완료 확인")
            self._log(f"번개장터 등록 완료 확인: {result.get('completed', 0)}개 · {result.get('excel_path', '')}")
        else:
            self.progress_bar.setValue(100)
            self.progress_bar.setFormat("번개장터 준비 테스트 완료")
            self._log(f"번개장터 준비 완료: {result.get('ready_count', 0)}개 · {result.get('excel_path', '')}")
        for message in result.get("messages", []):
            self._log(str(message))

    def _bunjang_publish_finished(self) -> None:
        if self._bunjang_publish_lock.isLocked():
            self._bunjang_publish_lock.unlock()
        self._bunjang_worker = None
        self._set_bunjang_controls_enabled(True)
        self.market_stop_button.setEnabled(self.fruits_view._worker is not None)

    def _stop_market_publish(self) -> None:
        if self._bunjang_worker is not None:
            self._bunjang_worker.cancel()
            self._log("번개장터 중단 요청을 보냈습니다. 등록 요청 이후에는 결과가 확인될 때까지 재시도하지 않습니다.")
        if self.fruits_view._worker is not None:
            self.fruits_view._stop()
        self.market_stop_button.setEnabled(False)

    def _run_fruits_publish(self, submit: bool) -> None:
        products = self._selected_market_products()
        if not products:
            self._show_error("후루츠패밀리에 보낼 상품을 선택해 주세요.")
            return
        from ui.hud_widgets import evaluate_fruits_readiness
        blocked = []
        for product in products:
            ready, reasons, _mapped = evaluate_fruits_readiness(product, self._studio_images)
            # Shared-market publishing must use the exact common sale price.
            if int(product.sale_price or 0) <= 0:
                ready = False
                reasons = [*reasons, "공통 판매 가격을 입력해야 합니다."]
            if not ready:
                blocked.append(f"{product.display_name}: " + " / ".join(reasons))
        if blocked:
            self._show_error("후루츠패밀리 검토 필요:\n" + "\n".join(blocked[:5]))
            return
        if submit:
            answer = QMessageBox.question(
                self, "후루츠패밀리 실제 등록",
                f"선택한 상품 {len(products)}개를 후루츠패밀리에 실제 등록합니다. 계속할까요?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        started = self.fruits_view.publish_products(
            products, submit=submit, studio_images=self._studio_images)
        worker = self.fruits_view._worker
        if started and worker is not None:
            self.market_stop_button.setEnabled(True)
            worker.signals.finished.connect(lambda: self.market_stop_button.setEnabled(False))

    def _stop_fruits_publish(self) -> None:
        self.fruits_view._stop()

    @staticmethod
    def _parse_hashtags(text: str) -> list[str]:
        return list(
            dict.fromkeys(
                part.lstrip("#")
                for part in re.split(r"[,\s]+", text.strip())
                if part.lstrip("#")
            )
        )

    @staticmethod
    def _format_measurements(measurements: Mapping[str, object]) -> str:
        labels = {
            "shoulder_cm": "어깨",
            "chest_cm": "가슴",
            "sleeve_cm": "소매",
            "length_cm": "총장",
            "waist_cm": "허리",
            "rise_cm": "밑위",
            "inseam_cm": "인심",
        }
        parts = [
            f"{label} {measurements[key]:g}"
            for key, label in labels.items()
            if isinstance(measurements.get(key), int | float)
        ]
        confidence = measurements.get("confidence")
        if confidence:
            parts.append(f"신뢰도 {confidence}")
        return " / ".join(parts)

    @staticmethod
    def _parse_measurements(text: str) -> dict[str, float | None | str]:
        labels = {
            "어깨": "shoulder_cm",
            "가슴": "chest_cm",
            "소매": "sleeve_cm",
            "총장": "length_cm",
            "허리": "waist_cm",
            "밑위": "rise_cm",
            "인심": "inseam_cm",
        }
        result: dict[str, float | None | str] = {}
        for label, key in labels.items():
            match = re.search(rf"{label}\s*[:=]?\s*(\d+(?:\.\d+)?)", text)
            if match:
                result[key] = float(match.group(1))
        confidence = re.search(r"신뢰도\s*(high|medium|low)", text, re.IGNORECASE)
        if confidence:
            result["confidence"] = confidence.group(1).lower()
        return result

    def _save_form_to_product(self, product_id: str) -> ProductItem | None:
        if self._loading_form:
            return None
        product = self._products.get(product_id)
        if product is None:
            return None
        tracked_fields = (
            "title",
            "brand",
            "size",
            "category",
            "gender_target",
            "condition",
            "color",
            "material",
            "vintage_era",
            "estimated_measurements",
            "features",
            "condition_notes",
            "sale_price",
            "description",
            "hashtags",
            "style_code",
        )
        before = {field_name: getattr(product, field_name) for field_name in tracked_fields}
        product.title = self.title_edit.text().strip()
        product.seo_title = product.title
        product.brand = self.brand_edit.text().strip()
        product.size = self.size_edit.text().strip() or "Free"
        product.category = self.category_combo.currentText().strip() or "기타"
        product.gender_target = str(self.gender_combo.currentData() or "MEN")
        product.condition = self.condition_combo.currentText()
        product.color = self.color_edit.text().strip()
        product.material = self.material_edit.text().strip()
        product.vintage_era = self.vintage_era_edit.text().strip()
        measurements = dict(product.estimated_measurements)
        for key, spin in self.measurement_spins.items():
            if spin.value() > 0:
                measurements[key] = spin.value()
            else:
                measurements.pop(key, None)
        product.estimated_measurements = measurements
        product.features = [
            part.strip()
            for part in self.features_edit.text().split(",")
            if part.strip()
        ]
        product.condition_notes = self.condition_notes_edit.text().strip()
        product.sale_price = self.sale_price_spin.value()
        product.market_price_min = self.market_min_spin.value()
        product.market_price_max = self.market_max_spin.value()
        product.description = self.description_edit.toPlainText().strip()
        product.hashtags = self._parse_hashtags(self.hashtags_edit.text())
        product.style_code = self.style_code_edit.text().strip()
        for field_name in tracked_fields:
            if before[field_name] != getattr(product, field_name):
                product.mark_manual(field_name)
        if "title" in product.manual_fields:
            product.mark_manual("seo_title")
        synchronize_product_text(product)
        self._refresh_tree_label(product_id)
        self.editor_view.refresh_product(product_id)
        self._refresh_statistics()
        self.market_readiness.set_product(product, self._studio_images)
        return product

    def _open_product_from_editor(self, product_id: str) -> None:
        item = self._tree_items.get(product_id)
        if item:
            self.product_tree.setCurrentItem(item)
        self.workspace_tabs.setCurrentIndex(0)

    def _select_relative_product(self, offset: int) -> None:
        product_ids = list(self._products)
        if not product_ids:
            return
        try:
            current_index = product_ids.index(self._current_product_id or "")
        except ValueError:
            current_index = 0
        target_id = product_ids[(current_index + int(offset)) % len(product_ids)]
        item = self._tree_items.get(target_id)
        if item is not None:
            self.product_tree.setCurrentItem(item)
            self.product_tree.scrollToItem(item)

    def _editor_product_edited(self, product_id: str) -> None:
        product = self._products.get(product_id)
        if product is not None:
            synchronize_product_text(product)
            self.editor_view.refresh_product(product_id)
        self._refresh_tree_label(product_id)
        self._refresh_statistics()
        if product_id == self._current_product_id:
            self._load_product(product_id)
        self._save_workspace()

    def _editor_representative_changed(self, product_id: str, image_path: str) -> None:
        self._request_thumbnail(image_path, 420)
        if product_id == self._current_product_id:
            self._load_product(product_id)
        self._log(f"대표 이미지 변경: {Path(image_path).name}")

    def _save_form_to_current(self) -> ProductItem | None:
        if not self._current_product_id:
            return None
        return self._save_form_to_product(self._current_product_id)

    def _refresh_tree_label(self, product_id: str) -> None:
        product = self._products.get(product_id)
        item = self._tree_items.get(product_id)
        if product and item:
            index = list(self._products).index(product_id) + 1
            name = product.title or f"상품 {index:03d}"
            failure = " · 분석 실패" if product.analysis_source == "분석 실패" else ""
            defects = sum(image.image_type == ImageType.DEFECT for image in product.images)
            photo_count = len(product.image_paths)
            item.setText(0, f"{product.sale_price:,}원 · {photo_count}장{failure}")
            tooltip = f"{name}\n판매가 {product.sale_price:,}원 · 사진 {photo_count}장"
            if defects:
                tooltip += f"\n하자 사진 {defects}장"
            if failure:
                tooltip += "\n분석 실패"
            item.setToolTip(0, tooltip)

    def _set_representative_from_item(self, item: QListWidgetItem) -> None:
        product = self._current_product()
        image_path = item.data(ROLE_IMAGE_PATH)
        if not product or image_path not in product.image_paths:
            return
        self.thumbnail_list.setCurrentItem(item)
        self._set_selected_shot_type("FRONT")

    def _set_representative_from_selection(self) -> None:
        item = self.thumbnail_list.currentItem()
        if item is not None:
            self._set_representative_from_item(item)

    def _set_selected_shot_type(self, shot_type: str) -> None:
        """Persist a one-key shot correction without retaining image bytes in UI."""
        product = self._current_product()
        item = self.thumbnail_list.currentItem()
        path = str(item.data(ROLE_IMAGE_PATH) or "") if item else ""
        if product is None or not path:
            return
        image = next((candidate for candidate in product.images if candidate.path == path), None)
        if image is None:
            return
        changed = product.correct_shot_type(path, shot_type)
        for img in product.images:
            if not is_studio_eligible(img.image_type):
                self._studio_images.pop(img.path, None)
                self._studio_images.pop(str(Path(img.path).expanduser().resolve()), None)
        for record in changed:
            worker = Worker(self._cache_manual_shot, record.path, record.image_type, record.rotation_degrees, record.rotation_confidence)
            worker.signals.error.connect(lambda message, _trace: self._log(f"샷 타입 캐시 저장 실패: {message}"))
            self._start_worker(worker, self.shot_cache_pool)
            widget = self._thumbnail_widgets.get(record.path)
            if widget is not None:
                widget.set_shot_type(record.image_type)
            if self._grouping_session is not None:
                from core.vision_classifier import ShotType
                for index, classification in enumerate(self._grouping_session.classifications):
                    if classification.image_path == record.path:
                        self._grouping_session.classifications[index] = replace(
                            classification, shot_type=ShotType(record.image_type.value),
                            confidence=1.0, source="manual", model="manual-hotkey")
        self.editor_view.refresh_product(product.id)
        self._rebuild_product_tree_children(product.id)
        self._refresh_tree_label(product.id)
        self._request_thumbnail(product.representative_image, 96)
        self._save_workspace()
        self._log(f"샷 타입 변경: {Path(path).name} → {self._image_type_label(image.image_type)}")

    def _cache_manual_shot(self, path: str, shot_type: ImageType, rotation: int, rotation_confidence: float) -> None:
        """Runs in the worker pool: SQLite and file reads never block the GUI."""
        file_path = Path(path)
        stat = file_path.stat()
        digest = hashlib.sha256()
        with file_path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        self.knowledge_base.cache_image_classification(
            image_hash=digest.hexdigest().upper(), image_path=file_path,
            file_size=stat.st_size, file_mtime_ns=stat.st_mtime_ns,
            shot_type=shot_type, confidence=1.0, model="manual-hotkey",
            rotation_degrees=rotation, rotation_confidence=rotation_confidence,
        )

    def _thumbnail_order_changed(self) -> None:
        product = self._current_product()
        if product is None:
            return
        by_path = {image.path: image for image in product.images}
        ordered_paths = [
            str(self.thumbnail_list.item(index).data(ROLE_IMAGE_PATH) or "")
            for index in range(self.thumbnail_list.count())
        ]
        ordered = [by_path[path] for path in ordered_paths if path in by_path]
        if len(ordered) != len(by_path):
            return
        product.set_images(ordered)
        self._rebuild_product_tree_children(product.id)
        self._save_workspace()
        self._log(f"사진 순서 변경: {product.display_name}")

    def _choose_photos_to_add(self) -> None:
        paths, _filter = QFileDialog.getOpenFileNames(
            self,
            "상품 사진 추가",
            self._studio_source_root() or "",
            "이미지 (*.jpg *.jpeg *.png *.webp *.bmp *.tif *.tiff)",
        )
        if paths:
            self._add_photo_paths(paths)

    def _add_photo_paths(self, paths: object) -> None:
        product = self._current_product()
        if product is None or not isinstance(paths, list):
            return
        added = 0
        root_text = self._studio_source_root()
        source_root = (
            Path(root_text).resolve()
            if root_text
            else Path(product.image_paths[0]).resolve().parent
        )
        for path_text in paths:
            path = Path(str(path_text)).expanduser().resolve()
            if not path.is_file():
                continue
            try:
                path.relative_to(source_root)
            except ValueError:
                destination = source_root / path.name
                suffix = 2
                while destination.exists():
                    destination = source_root / f"{path.stem}_{suffix}{path.suffix}"
                    suffix += 1
                copy2(path, destination)
                path = destination.resolve()
            if str(path) in product.image_paths:
                continue
            product.add_image(ProductImage(str(path)))
            added += 1
        if not added:
            return
        self._replace_products(list(self._products.values()))
        current = self._tree_items.get(product.id)
        if current is not None:
            self.product_tree.setCurrentItem(current)
        self._log(f"사진 추가: {product.display_name} · {added}장")
        if self.studio_mode_checkbox.isChecked():
            self._start_studio_rendering()

    def _show_move_photo_menu(self) -> None:
        product = self._current_product()
        item = self.thumbnail_list.currentItem()
        image_path = str(item.data(ROLE_IMAGE_PATH) or "") if item else ""
        if product is None or not image_path:
            return
        menu = QMenu(self.move_photo_button)
        for target in self._products.values():
            if target.id == product.id:
                continue
            action = menu.addAction(target.display_name)
            action.triggered.connect(
                lambda _checked=False, target_id=target.id: self._move_photo_to_product(
                    image_path, target_id
                )
            )
        if menu.actions():
            menu.exec(
                self.move_photo_button.mapToGlobal(
                    self.move_photo_button.rect().bottomLeft()
                )
            )

    def _move_photo_to_product(self, image_path: str, target_product_id: str) -> None:
        source = self._current_product()
        target = self._products.get(target_product_id)
        if source is None or target is None or source.id == target.id:
            return
        try:
            move_image_between_products(source, target, image_path)
        except (ValueError, KeyError) as exc:
            self._show_error(str(exc))
            return
        self._replace_products(list(self._products.values()))
        target_item = self._tree_items.get(target.id)
        if target_item is not None:
            self.product_tree.setCurrentItem(target_item)
        self._log(
            f"사진 이동: {Path(image_path).name} → {target.display_name}"
        )
        if self.studio_mode_checkbox.isChecked():
            self._start_studio_rendering()

    def _rebuild_product_tree_children(self, product_id: str) -> None:
        product = self._products.get(product_id)
        parent = self._tree_items.get(product_id)
        if product is None or parent is None:
            return
        parent.takeChildren()
        for image in product.images:
            child = QTreeWidgetItem(
                [f"[{self._image_type_label(image.image_type)}] {Path(image.path).name}"]
            )
            child.setData(0, ROLE_PRODUCT_ID, product.id)
            child.setData(0, ROLE_IMAGE_PATH, image.path)
            parent.addChild(child)

    def _refresh_hashtag_chips(self) -> None:
        tags = self._parse_hashtags(self.hashtags_edit.text())[:10]
        self.hashtag_chip_preview.setText(
            "   ".join(f"#{tag}" for tag in tags) if tags else "태그 없음"
        )

    def _refresh_statistics(self) -> None:
        products = list(self._products.values())
        photo_count = sum(len(product.image_paths) for product in products)
        analyzed = sum(
            product.analysis_source not in {"", "미분석", "분석 실패"}
            for product in products
        )
        total_price = sum(max(0, int(product.sale_price or 0)) for product in products)
        self.summary_stats_label.setText(
            f"총 {len(products)}벌 ({photo_count}장) · 완료 {analyzed} · 예상 {total_price:,}원"
        )

    def _open_product_tree_menu(self, position) -> None:
        item = self.product_tree.itemAt(position)
        if item is not None and not item.isSelected():
            self.product_tree.clearSelection()
            item.setSelected(True)
            self.product_tree.setCurrentItem(item)
        menu = QMenu(self.product_tree)
        has_photo = any(item.parent() for item in self.product_tree.selectedItems())
        action = menu.addAction(
            "선택 사진 삭제" if has_photo else "선택 상품 삭제"
        )
        action.setEnabled(bool(self.product_tree.selectedItems()))
        selected = menu.exec(self.product_tree.viewport().mapToGlobal(position))
        if selected == action:
            self._delete_tree_selection()

    def _delete_tree_selection(self) -> None:
        selected = self.product_tree.selectedItems()
        photo_paths = [
            str(item.data(0, ROLE_IMAGE_PATH) or "")
            for item in selected
            if item.parent() and item.data(0, ROLE_IMAGE_PATH)
        ]
        if photo_paths:
            self._delete_photo_paths(photo_paths)
            return
        self._delete_products(self._selected_top_ids())

    def _delete_selected_thumbnails(self) -> None:
        paths = [
            str(item.data(ROLE_IMAGE_PATH) or "")
            for item in self.thumbnail_list.selectedItems()
            if item.data(ROLE_IMAGE_PATH)
        ]
        if not paths and self.thumbnail_list.currentItem() is not None:
            paths = [
                str(self.thumbnail_list.currentItem().data(ROLE_IMAGE_PATH) or "")
            ]
        self._delete_photo_paths(paths)

    def _delete_photo_by_path(self, image_path: str) -> None:
        self._delete_photo_paths([image_path])

    def _delete_photo_paths(self, image_paths: list[str]) -> None:
        normalized = {str(Path(path).resolve()) for path in image_paths if path}
        if not normalized:
            return
        self._save_form_to_current()
        targets: dict[str, list[str]] = {}
        for product_id, product in self._products.items():
            matches = [path for path in product.image_paths if path in normalized]
            if matches:
                targets[product_id] = matches
        if not targets:
            return
        emptied = [
            product_id
            for product_id, paths in targets.items()
            if len(paths) >= len(self._products[product_id].image_paths)
        ]
        if emptied:
            answer = QMessageBox.question(
                self,
                "마지막 사진 삭제",
                "마지막 사진까지 제거되는 상품이 "
                f"{len(emptied)}개입니다. 해당 상품도 함께 삭제하시겠습니까?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        removed_count = 0
        for product_id, paths in targets.items():
            product = self._products.get(product_id)
            if product_id in emptied:
                removed_count += len(product.image_paths) if product else 0
                self._products.pop(product_id, None)
                continue
            if product is None:
                continue
            for path in paths:
                product.remove_image(path)
                removed_count += 1
        self._collection_changed_after_delete()
        self._log(
            f"사진 {removed_count}장을 작업 목록에서 제거했습니다. 원본 파일은 유지됩니다."
        )

    def _delete_products(self, product_ids: object) -> None:
        ids = [
            str(product_id)
            for product_id in (product_ids if isinstance(product_ids, list) else [])
            if str(product_id) in self._products
        ]
        ids = list(dict.fromkeys(ids))
        if not ids:
            return
        answer = QMessageBox.question(
            self,
            "상품 삭제",
            f"선택한 상품 {len(ids)}개를 작업 목록에서 삭제하시겠습니까?\n"
            "원본 사진 파일은 삭제되지 않습니다.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._save_form_to_current()
        photo_count = sum(len(self._products[item].image_paths) for item in ids)
        for product_id in ids:
            self._products.pop(product_id, None)
        self._collection_changed_after_delete()
        self._log(
            f"상품 {len(ids)}개({photo_count}장)를 작업 목록에서 제거했습니다."
        )

    def _collection_changed_after_delete(self) -> None:
        products = list(self._products.values())
        self._sync_grouping_session(products)
        self._replace_products(products)

    def _sync_grouping_session(self, products: list[ProductItem]) -> None:
        session = self._grouping_session
        if session is None:
            return
        classification_by_path = {
            item.image_path: item for item in session.classifications
        }
        ordered_paths = [path for product in products for path in product.image_paths]
        session.classifications = [
            classification_by_path[path]
            for path in ordered_paths
            if path in classification_by_path
        ]
        cuts: set[int] = set()
        cursor = -1
        for product in products[:-1]:
            cursor += len(product.image_paths)
            if cursor >= 0:
                cuts.add(cursor)
        session.cut_after_indices = cuts
        session.boundary_sources = {index: "user_delete" for index in cuts}
        session.products = products
        self.timeline_cut_view.set_session(session if products else None)

    def _selected_top_ids(self) -> list[str]:
        ids: list[str] = []
        for item in self.product_tree.selectedItems():
            top = self._top_level_item(item)
            product_id = top.data(0, ROLE_PRODUCT_ID) if top else None
            if product_id and product_id not in ids:
                ids.append(product_id)
        return ids

    def _merge_selected_groups(self) -> None:
        product_ids = self._selected_top_ids()
        if len(product_ids) < 2:
            return
        self._save_form_to_current()
        target = self._products[product_ids[0]]
        sources: list[ProductItem] = []
        for product_id in product_ids[1:]:
            source = self._products.pop(product_id, None)
            if source:
                sources.append(source)
        merge_products(target, sources)
        self._replace_products(list(self._products.values()))
        target_item = self._tree_items.get(target.id)
        if target_item:
            self.product_tree.setCurrentItem(target_item)
        self._log(f"{len(product_ids)}개 그룹을 하나로 병합했습니다.")
        if self.studio_mode_checkbox.isChecked():
            self._start_studio_rendering()

    def _split_selected_images(self) -> None:
        selected = [item for item in self.product_tree.selectedItems() if item.parent()]
        if not selected:
            return
        parent_ids = {item.data(0, ROLE_PRODUCT_ID) for item in selected}
        if len(parent_ids) != 1:
            self._show_error("한 상품 그룹 안의 사진만 선택해 분할해 주세요.")
            return
        product_id = next(iter(parent_ids))
        source = self._products.get(product_id)
        split_paths = [item.data(0, ROLE_IMAGE_PATH) for item in selected]
        split_paths = (
            [path for path in split_paths if path in source.image_paths]
            if source
            else []
        )
        if not source or not split_paths:
            return
        if len(split_paths) >= len(source.image_paths):
            self._show_error("원본 그룹에는 사진을 한 장 이상 남겨야 합니다.")
            return
        try:
            new_product = split_product(source, split_paths)
        except ValueError as exc:
            self._show_error(str(exc))
            return
        products = list(self._products.values())
        insert_at = list(self._products).index(product_id) + 1
        products.insert(insert_at, new_product)
        self._replace_products(products)
        new_item = self._tree_items.get(new_product.id)
        if new_item:
            self.product_tree.setCurrentItem(new_item)
        self._log(f"사진 {len(split_paths)}장을 새 상품 그룹으로 분할했습니다.")
        if self.studio_mode_checkbox.isChecked():
            self._start_studio_rendering()

    def _start_analysis(self, requested_products: object = None) -> None:
        if self._analysis_workers:
            return
        if not self._ensure_openrouter_key():
            return
        self._save_form_to_current()
        if not self._products:
            return
        if isinstance(requested_products, ProductItem):
            requested_products = [requested_products]
        products = (
            [
                product
                for product in requested_products
                if isinstance(product, ProductItem) and product.id in self._products
            ]
            if isinstance(requested_products, list)
            else list(self._products.values())
        )
        if not products:
            return
        self._analysis_cancelled = False
        self.analyze_button.setEnabled(False)
        self.analyze_stop_button.setEnabled(True)
        self.group_button.setEnabled(False)
        self.sensitivity_combo.setEnabled(False)
        self.export_button.setEnabled(False)
        self.product_tree.setEnabled(False)
        self.detail_panel.setEnabled(False)
        self.editor_view.setEnabled(False)
        self._analysis_total = len(products)
        self._analysis_finished = 0
        self._analysis_failures = 0
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("전체 AI 분석 %p%")
        label = "선택 상품 AI 재분석" if len(products) != len(self._products) else "전체 AI 분석"
        self._log(f"{label} 시작: 상품 {self._analysis_total}개")
        # Studio rendering is independent of market/vision analysis and shares
        # only the bounded worker pool, so users can review it immediately.
        if self.studio_mode_checkbox.isChecked():
            self._start_studio_rendering()
        for product in products:
            worker = Worker(
                _analyze_one,
                product,
                str(self.knowledge_base.db_path),
                self.vision_config,
            )
            worker.signals.result.connect(self._analysis_result)
            worker.signals.error.connect(
                lambda message, trace, product_id=product.id: self._analysis_error(
                    product_id, message, trace
                )
            )
            worker.signals.finished.connect(self._analysis_job_finished)
            worker.signals.finished.connect(
                lambda current=worker: self._analysis_workers.discard(current)
            )
            self._analysis_workers.add(worker)
            self._start_worker(worker, self.analysis_pool)

    def _stop_analysis(self) -> None:
        if not self._analysis_workers:
            return
        self._analysis_cancelled = True
        for worker in tuple(self._analysis_workers):
            worker.cancel()
        self.analyze_stop_button.setEnabled(False)
        self.analyze_button.setEnabled(bool(self._products))
        self.export_button.setEnabled(bool(self._products))
        self.product_tree.setEnabled(True)
        self.detail_panel.setEnabled(bool(self._products))
        self.editor_view.setEnabled(True)
        self.progress_bar.setFormat("AI 분석 중단 요청됨")
        self._log("AI 검색/분석을 중단했습니다. 완료된 상품 결과만 유지합니다.")

    def _analysis_result(self, result: tuple[str, dict[str, Any]]) -> None:
        if self._analysis_cancelled:
            return
        product_id, updates = result
        product = self._products.get(product_id)
        if not product:
            return
        updates = constrain_ai_updates(product, updates)
        product.apply_updates(updates)
        synchronize_product_text(product)
        self._refresh_statistics()
        self._refresh_tree_label(product_id)
        self.editor_view.refresh_product(product_id)
        if product_id == self._current_product_id:
            self._load_product(product_id)
        self._log(f"분석 완료: {product.display_name} ({product.analysis_source})")
        self.progress_bar.setFormat(
            f"[{self._analysis_finished + 1}/{self._analysis_total}] {product.display_name} 시세 조회 완료 · 번개/당근/후루츠"
        )
        self._save_workspace()

    def _analysis_error(self, product_id: str, message: str, trace: str) -> None:
        """Record one product failure without interrupting the batch with a modal."""

        if self._analysis_cancelled:
            return
        product = self._products.get(product_id)
        if product is None:
            return
        self._analysis_failures += 1
        diagnostics.log_system_error(
            f"core.vision.product.{product_id}", trace or message
        )
        product.analysis_source = "재분석 실패 · 기존 정보 유지" if product.sale_price or product.recommended_price else "분석 실패"
        product.pricing_details = dict(product.pricing_details,
            refresh_failed=True, refresh_error="상품 분석 실패: 기존 정보와 수동 수정값 유지")
        index = list(self._products).index(product_id) + 1
        normalized_message = re.sub(
            r"^Vision API HTTP 오류:\s*(\d+)",
            r"HTTP \1",
            message.strip(),
        )
        self._log(
            f"[분석 실패 · 상품 {index:03d}] "
            f"{normalized_message or '원인을 확인할 수 없습니다.'}"
        )
        if os.environ.get("NINETY_NINE_DEBUG"):
            self._log(trace)
        self._refresh_tree_label(product_id)
        self.editor_view.refresh_product(product_id)
        if product_id == self._current_product_id:
            self.analysis_source_label.setText(product.analysis_source)

    def _analysis_job_finished(self) -> None:
        self._analysis_finished += 1
        percent = int(self._analysis_finished / max(1, self._analysis_total) * 100)
        self.progress_bar.setValue(percent)
        if self._analysis_finished >= self._analysis_total and not self._analysis_cancelled:
            self._start_post_analysis_cleanup()
        elif self._analysis_finished >= self._analysis_total:
            self._analysis_workers.clear()

    def _start_post_analysis_cleanup(self) -> None:
        self._finish_analysis_batch(0)

    def _post_analysis_cleanup_complete(
        self, moved: dict[str, list[str]]
    ) -> None:
        self._post_analysis_cleanup_running = False
        removed_ids = set(moved)
        remaining = [
            product
            for product_id, product in self._products.items()
            if product_id not in removed_ids
        ]
        moved_photos = sum(len(paths) for paths in moved.values())
        self._sync_grouping_session(remaining)
        self._log(
            f"확인 요망 상품 이동 완료: {len(removed_ids)}개 상품 · "
            f"파일 {moved_photos}개 · UI 목록에서 제외"
        )
        self._finish_analysis_batch(len(removed_ids))
        self._replace_products(remaining)

    def _post_analysis_cleanup_failed(self, message: str, trace: str) -> None:
        self._post_analysis_cleanup_running = False
        diagnostics.log_system_error("ui.analysis_file_cleanup", trace or message)
        self._log(
            f"분석 후 파일 정리 실패 · 모든 이동을 원복하고 상품을 유지했습니다: {message}"
        )
        self._finish_analysis_batch(0)

    def _finish_analysis_batch(self, review_count: int) -> None:
        enabled = bool(self._products)
        self.analyze_button.setEnabled(enabled)
        self.analyze_stop_button.setEnabled(False)
        self._analysis_workers.clear()
        self.group_button.setEnabled(Path(self.path_label.text()).is_dir())
        self.sensitivity_combo.setEnabled(True)
        self.export_button.setEnabled(enabled)
        self.product_tree.setEnabled(True)
        self.detail_panel.setEnabled(enabled)
        self.editor_view.setEnabled(enabled)
        parts: list[str] = []
        if self._analysis_failures:
            parts.append(f"분석 실패 {self._analysis_failures}개")
        if review_count:
            parts.append(f"확인 요망 이동 {review_count}개")
        suffix = f" · {' · '.join(parts)}" if parts else ""
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat(f"전체 분석 완료{suffix}")
        self._log(f"전체 상품 분석 작업이 끝났습니다.{suffix}")

    def _save_and_learn(self) -> None:
        product = self._save_form_to_current()
        if product is None:
            return
        if not product.brand:
            self._show_error("로컬 학습 전에 브랜드를 입력해 주세요.")
            return
        self.save_learn_button.setEnabled(False)
        worker = Worker(_learn_product, product, str(self.knowledge_base.db_path))
        worker.signals.progress.connect(self.progress_bar.setValue)
        worker.signals.result.connect(
            lambda _key: self._log(f"로컬 학습 저장: {product.display_name}")
        )
        worker.signals.error.connect(self._worker_error)
        worker.signals.finished.connect(lambda: self.save_learn_button.setEnabled(True))
        self._start_worker(worker)

    def _show_price_evidence(self) -> None:
        product = self._products.get(self._current_product_id)
        if product is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('가격 산정 근거 · ' + product.title)
        dialog.resize(850, 650)
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(json.dumps(product.pricing_details, ensure_ascii=False, indent=2))
        layout.addWidget(text)
        close = QPushButton('닫기')
        close.clicked.connect(dialog.accept)
        layout.addWidget(close)
        dialog.exec()

    def _start_export(self, requested_products: object = None) -> None:
        self._save_form_to_current()
        if not self._products:
            return
        if isinstance(requested_products, list):
            products = [
                product
                for product in requested_products
                if isinstance(product, ProductItem) and product.id in self._products
            ]
        else:
            products = list(self._products.values())
        if not products:
            self._show_error("엑셀로 내보낼 상품을 하나 이상 선택해 주세요.")
            return
        zero_price_count = sum(product.sale_price <= 0 for product in products)
        if zero_price_count:
            answer = QMessageBox.question(
                self,
                "0원 상품 확인",
                "가격이 미입력(0원)된 상품이 "
                f"{zero_price_count}개 있습니다. 그대로 내보내시겠습니까?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._log(
                    f"엑셀 내보내기 취소: 가격 미입력 상품 {zero_price_count}개"
                )
                return
        source_root = self._studio_source_root()
        if source_root is None:
            self._show_error("사진 폴더를 다시 선택해 주세요.")
            return
        destination = str(default_export_path(source_root))
        if self.studio_mode_checkbox.isChecked():
            self._pending_export_request = (products, destination)
            self.export_button.setEnabled(False)
            self.studio_mode_checkbox.setEnabled(False)
            self._wait_for_studio_export()
            return
        self._launch_export(products, destination, prefer_studio_images=False)

    def _wait_for_studio_export(self) -> None:
        request = self._pending_export_request
        if request is None:
            return
        products, _destination = request
        status = studio_render_status(
            products, source_root=self._studio_source_root(), stage_only=True
        )
        self.progress_bar.setValue(status.percent)
        self.progress_bar.setFormat("스튜디오 배경 보정 완료 대기 중... (%p%)")
        if status.complete and not self._studio_running and not self._studio_pending:
            self._resume_pending_export()
            return
        self._log(
            "엑셀 내보내기 대기: 스튜디오 이미지 "
            f"{status.completed}/{status.total}장 완료"
        )
        if not self._studio_running:
            self._start_studio_rendering()

    def _resume_pending_export(self) -> None:
        request = self._pending_export_request
        if request is None or self._studio_running or self._studio_pending:
            return
        products, destination = request
        status = studio_render_status(
            products, source_root=self._studio_source_root(), stage_only=True
        )
        if not status.complete:
            self._pending_export_request = None
            self.export_button.setEnabled(bool(self._products))
            self.studio_mode_checkbox.setEnabled(True)
            self.progress_bar.setValue(status.percent)
            self.progress_bar.setFormat("스튜디오 배경 보정 실패 · 엑셀 저장 중단")
            missing_names = ", ".join(
                Path(path).name for path in status.missing_paths[:5]
            )
            if len(status.missing_paths) > 5:
                missing_names += f" 외 {len(status.missing_paths) - 5}장"
            self._log(
                "엑셀 저장 중단: 스튜디오 보정본이 완성되지 않은 사진 "
                f"{len(status.missing_paths)}장 · {missing_names}"
            )
            return
        self._pending_export_request = None
        self._launch_export(products, destination, prefer_studio_images=True)

    def _launch_export(
        self,
        products: list[ProductItem],
        destination: str,
        *,
        prefer_studio_images: bool,
    ) -> None:
        self.export_button.setEnabled(False)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("엑셀 생성 %p%")
        self._log(f"엑셀 내보내기 시작: 상품 {len(products)}개")
        source_root = self._studio_source_root()
        if source_root is None:
            self._show_error("사진 폴더를 다시 선택해 주세요.")
            self._export_finished()
            return
        self._export_selected_ids = {product.id for product in products}
        pending_count = sum(p.condition == "확인 필요" or not p.condition.strip() for p in products)
        if pending_count:
            self._log(f"미평가 상품 상태 자동 분석: {pending_count}개 · 완료 후 엑셀 생성")
        worker = Worker(
            _export_with_auto_condition,
            list(self._products.values()),
            products,
            source_root,
            output_path=destination,
            vision_config=self.vision_config,
            studio_mapping=(self._studio_images if prefer_studio_images else {}),
        )
        worker.signals.progress.connect(self.progress_bar.setValue)
        worker.signals.result.connect(self._export_complete)
        worker.signals.error.connect(self._worker_error)
        worker.signals.finished.connect(self._export_finished)
        self._export_worker = worker
        self._start_worker(worker)

    def _export_finished(self) -> None:
        self._export_worker = None
        current = self._products.get(self._current_product_id)
        if current is not None:
            self.condition_combo.setCurrentText(current.condition)
            self.condition_notes_edit.setText(current.condition_notes)
            self.description_edit.setPlainText(current.description)
        self._save_workspace()
        self.export_button.setEnabled(bool(self._products))
        self.studio_mode_checkbox.setEnabled(True)

    def _export_complete(self, result: ExportBundleResult | Path) -> None:
        path = result.excel_path if isinstance(result, ExportBundleResult) else result
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("엑셀 내보내기 완료")
        self._log(f"엑셀 저장 완료: {path}")
        if isinstance(result, ExportBundleResult):
            self._log(
                "폴더 정리 완료: "
                f"원본 {len(result.originals_moved)}장 · "
                f"확인요망 {len(result.review_moved)}장"
            )
            remaining = [
                product
                for product in self._products.values()
                if product.id in self._export_selected_ids
            ]
            self._update_studio_action_button()
            self._sync_grouping_session(remaining)
            self._replace_products(remaining)
            self._studio_images.clear()
            self._save_workspace()
        QMessageBox.information(self, "내보내기 완료", f"파일을 저장했습니다.\n{path}")

    def _copy_diagnostic_report(self) -> None:
        try:
            report_text = diagnostics.export_report()
            clipboard = QApplication.clipboard()
            clipboard.setText(report_text)
        except Exception:  # noqa: BLE001 - UI/report boundary
            diagnostic_trace = traceback.format_exc()
            diagnostics.log_system_error("ui.main_window.diagnostics", diagnostic_trace)
            self._log("진단 리포트를 만들지 못했습니다. 하단 오류 로그를 확인해 주세요.")
            return
        self._log(
            "진단 리포트가 클립보드에 복사되었습니다. (AI 피드백용)"
        )
        self._log(f"진단 로그 저장: {diagnostics.last_export_path}")

    def _save_diagnostic_report(self) -> None:
        try:
            diagnostics.export_report()
        except Exception:  # noqa: BLE001 - UI/report boundary
            diagnostic_trace = traceback.format_exc()
            diagnostics.log_system_error("ui.main_window.diagnostics", diagnostic_trace)
            self._log("진단 로그를 저장하지 못했습니다. 저장 경로를 확인해 주세요.")
            return
        self._log(f"진단 로그 저장 완료: {diagnostics.last_export_path}")

    def _current_product(self) -> ProductItem | None:
        return self._products.get(self._current_product_id or "")

    def _set_detail_enabled(self, enabled: bool) -> None:
        self.detail_panel.setEnabled(enabled)
        self.merge_button.setEnabled(False)
        self.split_button.setEnabled(False)

    def _worker_error(self, message: str, trace: str) -> None:
        diagnostics.log_system_error("ui.main_window.worker", trace or message)
        auth_error = bool(
            re.search(
                r"(?:HTTP\s*(?:오류\s*:\s*)?401|\b401\b|unauthorized|invalid.*api.*key)",
                message,
                re.IGNORECASE,
            )
        )
        if auth_error:
            self.openrouter_status_badge.setText("● OpenRouter: 키 확인 필요")
            self.openrouter_status_badge.setProperty("connectionState", "missing")
            style = self.openrouter_status_badge.style()
            style.unpolish(self.openrouter_status_badge)
            style.polish(self.openrouter_status_badge)
            self.progress_bar.setFormat("OpenRouter 인증 실패 · AI 설정에서 키 확인")
            self._log(
                "OpenRouter 인증 실패(HTTP 401) · 팝업 없이 작업을 중단했습니다. "
                "AI 설정에서 API 키를 다시 저장하고 연동 테스트를 실행해 주세요."
            )
        else:
            self.progress_bar.setFormat("작업 실패 · 진단 로그 확인")
            self._log(f"작업 오류: {message}")
        if os.environ.get("NINETY_NINE_DEBUG"):
            self._log(trace)

    def _show_error(self, message: str) -> None:
        self._log(message)
        QMessageBox.warning(self, "확인 필요", message)

    def _log(self, message: str) -> None:
        from datetime import datetime, timezone

        timestamp = datetime.now(timezone.utc).astimezone().strftime("%H:%M:%S")
        self.log_console.appendPlainText(f"[{timestamp}] {message}")
        diagnostics.log_system_event("ui.main_window", message)

    def _save_workspace(self) -> None:
        folder = self.path_label.text().strip()
        if not folder or folder == "선택된 폴더가 없습니다.":
            return
        try:
            save_workspace_state(
                WorkspaceState(
                    folder=folder,
                    products=list(self._products.values()),
                    grouping_session=self._grouping_session,
                    selected_product_id=self._current_product_id or "",
                    studio_enabled=self.studio_mode_checkbox.isChecked(),
                ),
                path=self._workspace_state_path(),
            )
        except Exception:  # noqa: BLE001 - recovery failure must not close the app
            diagnostics.log_system_error(
                "ui.main_window.workspace_save", traceback.format_exc()
            )

    def _restore_workspace(self) -> None:
        """프로그램 재시작 시 이전 작업 자동 복구를 수행하지 않는다."""
        return

    def closeEvent(self, event: QCloseEvent | None) -> None:
        if event is not None and self._bunjang_worker is not None:
            self._bunjang_worker.cancel()
            self.progress_bar.setFormat("번개장터 작업을 안전하게 중단하는 중…")
            self._log("창을 닫기 위해 번개장터 작업 중단을 요청했습니다. 제출 후 결과가 불확실하면 저널에 확인 필요로 보존합니다.")
            event.ignore()
            return
        if event is not None and self.fruits_view._worker is not None:
            self.fruits_view._worker.cancel()
            self.fruits_view.status_label.setText("현재 후루츠패밀리 작업을 마무리하고 중단합니다. 완료 후 창을 닫아 주세요.")
            event.ignore()
            return
        if event is not None and self.band_view._worker is not None:
            self.band_view._worker.cancel()
            self.band_view.status_label.setText("현재 밴드 작업을 마무리하고 중단합니다. 완료 후 창을 닫아 주세요.")
            event.ignore()
            return
        self._save_form_to_current()
        self._save_workspace()
        for worker in tuple(self._workers):
            worker.cancel()
        self.editor_view.shutdown()
        self.timeline_cut_view.shutdown()
        self.thread_pool.clear()
        self.thread_pool.waitForDone(10_000)
        self.preview_pool.clear()
        self.preview_pool.waitForDone(10_000)
        self.analysis_pool.clear()
        self.analysis_pool.waitForDone(10_000)
        self.shot_cache_pool.waitForDone(10_000)
        if event is not None:
            event.accept()


__all__ = ["MainWindow", "apply_application_style"]
