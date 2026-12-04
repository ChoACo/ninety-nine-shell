from __future__ import annotations

from datetime import datetime
import json
import sys
from pathlib import Path

from PyQt6.QtCore import Qt, QThreadPool, pyqtSignal, QLockFile
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QSpinBox, QSplitter, QVBoxLayout, QWidget,
)

from core.fruits_batch import FruitsBatch
from core.fruits_jobs import FruitsJob, load_fruits_jobs, save_fruits_jobs
from core.fruits_mapper import FRUITS_COLORS, map_product_to_fruits
from core.fruits_session import FruitsAccounts
from core.workers import Worker


_ROOT = Path(__file__).resolve().parent.parent
_DYNAMIC_PATH = _ROOT / "fruits_dynamic_dom.json"
_GENDERS = ("남성", "여성")
_SIZES = ("OS", "1", "2", "3", "4", "5", "XXS", "XS", "S", "M", "L", "XL", "XXL", "3XL", "4XL")
_CONDITIONS = ("새상품", "아주 좋은 상태", "약간의 사용감", "사용감 있음")


def _category_options() -> dict:
    try:
        bundled = getattr(sys, "_MEIPASS", None)
        paths = ([Path(bundled) / "fruits_dynamic_dom.json"] if bundled else []) + [_DYNAMIC_PATH]
        payload = json.loads(next(path for path in paths if path.is_file()).read_text(encoding="utf-8"))
        return payload.get("genders", {})
    except (OSError, ValueError):
        return {}


class FruitsView(QWidget):
    importRequested = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.accounts_store = FruitsAccounts()
        self.accounts = self.accounts_store.load()
        self.session = self.accounts_store.session(self.accounts[0])
        self.jobs_path = self.accounts_store.root / "default" / "jobs.json"
        self.settings_path = self.accounts_store.root / "workspace.json"
        self.jobs: list[FruitsJob] = []
        self._worker = None
        self._loading = False
        self._selected_row = -1
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._publish_lock = QLockFile(str(self.accounts_store.root / "default" / "publish.lock"))
        self._publish_lock.setStaleLockTime(0)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)
        account_box = QGroupBox("후루츠패밀리 · 상품 등록")
        account_layout = QVBoxLayout(account_box)
        account_row = QHBoxLayout()
        self.account_combo = QComboBox()
        self.account_combo.setMinimumWidth(250)
        self.login_button = QPushButton("선택 계정 로그인")
        account_row.addWidget(QLabel("계정"))
        account_row.addWidget(self.account_combo)
        account_row.addWidget(self.login_button)
        account_row.addStretch()
        account_layout.addLayout(account_row)
        policy_row = QHBoxLayout()
        self.shipping_edit = self._money_spin()
        self.island_shipping_edit = self._money_spin()
        self.fee_combo = QComboBox()
        self.fee_combo.addItem("판매자 부담", "SELLER")
        self.fee_combo.addItem("구매자 부담", "BUYER")
        self.negotiable_combo = QComboBox()
        self.negotiable_combo.addItem("네고 불가", False)
        self.negotiable_combo.addItem("네고 허용", True)
        self.delay_edit = QSpinBox()
        self.delay_edit.setRange(0, 3600)
        self.delay_edit.setSuffix("초")
        self.delay_edit.setValue(8)
        for label, widget in (("기본 배송비", self.shipping_edit), ("도서산간", self.island_shipping_edit),
                              ("수수료", self.fee_combo), ("가격 제안", self.negotiable_combo),
                              ("안전 딜레이", self.delay_edit)):
            policy_row.addWidget(QLabel(label))
            policy_row.addWidget(widget)
        policy_row.addStretch()
        account_layout.addLayout(policy_row)
        root.addWidget(account_box)
        import_row = QHBoxLayout()
        self.import_selected_button = QPushButton("번개장터 선택 상품 가져오기")
        self.import_all_button = QPushButton("분석완료 상품 전체 가져오기")
        import_row.addWidget(self.import_selected_button)
        import_row.addWidget(self.import_all_button)
        import_row.addStretch()
        root.addLayout(import_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        queue_box = QGroupBox("등록 대기열")
        queue_layout = QVBoxLayout(queue_box)
        self.queue_list = QListWidget()
        self.queue_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        queue_layout.addWidget(self.queue_list)
        queue_actions = QHBoxLayout()
        self.delete_button = QPushButton("선택 상품 삭제")
        queue_actions.addWidget(self.delete_button)
        queue_actions.addStretch()
        queue_layout.addLayout(queue_actions)
        splitter.addWidget(queue_box)

        edit_box = QGroupBox("상품 검수 · 폼 입력값")
        edit_layout = QVBoxLayout(edit_box)
        form = QFormLayout()
        self.title_edit = QLineEdit()
        self.title_edit.setMaxLength(80)
        self.description_edit = QPlainTextEdit()
        self.description_edit.setMaximumHeight(105)
        self.gender_edit = QComboBox()
        self.gender_edit.addItem("선택하세요", "")
        for gender in _GENDERS:
            self.gender_edit.addItem(gender, gender)
        self.category_edit = QComboBox()
        self.subcategory_edit = QComboBox()
        self.size_edit = QComboBox()
        self.size_edit.addItem("선택하세요", "")
        for size in _SIZES:
            self.size_edit.addItem(size, size)
        self.condition_edit = QComboBox()
        self.condition_edit.addItem("선택하세요", "")
        for condition in _CONDITIONS:
            self.condition_edit.addItem(condition, condition)
        self.brand_edit = QLineEdit()
        self.color_edit = QComboBox()
        self.color_edit.addItem("선택하세요", None)
        for color_id, (label, _) in FRUITS_COLORS.items():
            self.color_edit.addItem(f"{label} ({color_id})", color_id)
        self.price_edit = self._money_spin()
        for label, widget in (("제목", self.title_edit), ("설명", self.description_edit),
                              ("성별", self.gender_edit), ("카테고리", self.category_edit),
                              ("서브카테고리", self.subcategory_edit), ("사이즈", self.size_edit),
                              ("상태", self.condition_edit), ("브랜드", self.brand_edit),
                              ("색상", self.color_edit), ("가격", self.price_edit)):
            form.addRow(label, widget)
        edit_layout.addLayout(form)
        self.review_label = QLabel("검수 항목이 없습니다.")
        self.review_label.setWordWrap(True)
        edit_layout.addWidget(self.review_label)
        self.save_edit_button = QPushButton("수정 내용 저장")
        edit_layout.addWidget(self.save_edit_button)
        splitter.addWidget(edit_box)
        splitter.setSizes([320, 850])
        root.addWidget(splitter, 1)

        actions = QHBoxLayout()
        self.preview_button = QPushButton("선택 상품 자동입력 테스트 (등록 안 함)")
        self.submit_button = QPushButton("대기 상품 자동 등록")
        self.stop_button = QPushButton("현재 작업 후 중단")
        self.stop_button.setEnabled(False)
        actions.addStretch()
        actions.addWidget(self.stop_button)
        actions.addWidget(self.preview_button)
        actions.addWidget(self.submit_button)
        root.addLayout(actions)
        self.status_label = QLabel("전용 크롬 로그인 후 상품을 가져오세요.")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setFormat("대기 중")
        root.addWidget(self.progress)
        log_header = QHBoxLayout()
        log_header.addWidget(QLabel("작업 로그"))
        log_header.addStretch()
        self.copy_log_button = QPushButton("로그 복사")
        log_header.addWidget(self.copy_log_button)
        root.addLayout(log_header)
        self.log_console = QPlainTextEdit()
        self.log_console.setReadOnly(True)
        self.log_console.setMaximumBlockCount(2000)
        self.log_console.setMaximumHeight(110)
        root.addWidget(self.log_console)

        self.delete_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.queue_list)
        self.delete_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.delete_shortcut.activated.connect(self._remove_selected)
        self.account_combo.currentIndexChanged.connect(self._account_selected)
        self.login_button.clicked.connect(self._open_login)
        self.import_selected_button.clicked.connect(lambda: self.importRequested.emit(False))
        self.import_all_button.clicked.connect(lambda: self.importRequested.emit(True))
        self.queue_list.currentRowChanged.connect(self._selected)
        self.category_edit.currentIndexChanged.connect(self._refresh_subcategories)
        self.gender_edit.currentIndexChanged.connect(self._refresh_categories)
        self.save_edit_button.clicked.connect(self._save_selected)
        self.delete_button.clicked.connect(self._remove_selected)
        self.preview_button.clicked.connect(lambda: self._start(False))
        self.submit_button.clicked.connect(lambda: self._start(True))
        self.stop_button.clicked.connect(self._stop)
        self.copy_log_button.clicked.connect(lambda: QApplication.clipboard().setText(self.log_console.toPlainText()))
        for control in (self.shipping_edit, self.island_shipping_edit, self.fee_combo,
                        self.negotiable_combo, self.delay_edit):
            if isinstance(control, QSpinBox):
                control.valueChanged.connect(self._save_settings)
            else:
                control.currentIndexChanged.connect(self._save_settings)

        self._refresh_accounts()
        self._load_settings()
        try:
            self.jobs = load_fruits_jobs(self.jobs_path)
        except Exception as exc:
            self.status_label.setText(f"대기열 파일을 읽을 수 없습니다: {exc}")
            self._set_enabled(False)
        self._refresh_queue()

    @staticmethod
    def _money_spin() -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(0, 9_999_999)
        spin.setSingleStep(500)
        spin.setSuffix("원")
        return spin

    def _log(self, message: str) -> None:
        self.log_console.appendPlainText(f"[{datetime.now():%H:%M:%S}] {message}")

    def _load_settings(self) -> None:
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.shipping_edit.setValue(max(0, int(data.get("shipping_fee", 0))))
        self.island_shipping_edit.setValue(max(0, int(data.get("shipping_fee_island", 0))))
        self.fee_combo.setCurrentIndex(max(0, self.fee_combo.findData(data.get("fee_assigned", "SELLER"))))
        self.negotiable_combo.setCurrentIndex(max(0, self.negotiable_combo.findData(bool(data.get("is_negotiable", False)))))
        self.delay_edit.setValue(max(0, int(data.get("delay_seconds", 8))))

    def _save_settings(self, *_args) -> None:
        payload = {"shipping_fee": self.shipping_edit.value(),
                   "shipping_fee_island": self.island_shipping_edit.value(),
                   "fee_assigned": self.fee_combo.currentData(),
                   "is_negotiable": bool(self.negotiable_combo.currentData()),
                   "delay_seconds": self.delay_edit.value()}
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.settings_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.settings_path)
        except OSError as exc:
            self._log(f"설정 저장 오류: {exc}")

    def _refresh_accounts(self) -> None:
        current = self.account_combo.currentIndex()
        self.account_combo.blockSignals(True)
        self.account_combo.clear()
        for account in self.accounts:
            self.account_combo.addItem(f"{'사용' if account.enabled else '제외'} · {account.name}", account.id)
        self.account_combo.setCurrentIndex(max(0, min(current, self.account_combo.count() - 1)))
        self.account_combo.blockSignals(False)
        self._account_selected(self.account_combo.currentIndex())

    def _account_selected(self, index: int) -> None:
        if 0 <= index < len(self.accounts):
            account = self.accounts[index]
            self.session = self.accounts_store.session(account)
            self.jobs_path = self.accounts_store.root / account.id / "jobs.json"
            self._selected_row = -1
            try:
                self.jobs = load_fruits_jobs(self.jobs_path)
            except Exception as exc:
                self.status_label.setText(f"대기열 파일을 읽을 수 없습니다: {exc}")
                return
            self._refresh_queue()

    def _open_login(self) -> None:
        if self._worker is not None:
            return
        self.login_button.setEnabled(False)
        worker = Worker(self.session.open)
        self._worker = worker
        worker.signals.result.connect(lambda result: self.status_label.setText(
            "전용 로그인 창을 열었습니다. 로그인 후 등록을 시작하세요." if result.get("connected") else "연결 없음"))
        worker.signals.error.connect(lambda message, _trace: self.status_label.setText(message))
        worker.signals.finished.connect(self._finished)
        self._pool.start(worker)

    def _refresh_categories(self, *_args) -> None:
        gender = self.gender_edit.currentData()
        options = list(_category_options().get(gender, {}).keys())
        current = self.category_edit.currentData()
        self.category_edit.blockSignals(True)
        self.category_edit.clear()
        self.category_edit.addItem("선택하세요", "")
        for category in options:
            self.category_edit.addItem(category, category)
        index = self.category_edit.findData(current)
        self.category_edit.setCurrentIndex(index if index >= 0 else 0)
        self.category_edit.blockSignals(False)
        self._refresh_subcategories()

    def _refresh_subcategories(self, *_args) -> None:
        gender, category = self.gender_edit.currentData(), self.category_edit.currentData()
        current = self.subcategory_edit.currentData()
        options = _category_options().get(gender, {}).get(category, {}).get("subCategories", [])
        self.subcategory_edit.blockSignals(True)
        self.subcategory_edit.clear()
        self.subcategory_edit.addItem("선택하세요", "")
        for subcategory in options:
            self.subcategory_edit.addItem(subcategory, subcategory)
        index = self.subcategory_edit.findData(current)
        self.subcategory_edit.setCurrentIndex(index if index >= 0 else 0)
        self.subcategory_edit.blockSignals(False)

    def _refresh_queue(self) -> None:
        self._loading = True
        self.queue_list.clear()
        for job in self.jobs:
            item = QListWidgetItem(f"[{job.status}] {job.title[:48]} · {len(job.photos)}장")
            if job.review_required:
                item.setToolTip("검토 필요: " + " / ".join(job.review_reasons))
            self.queue_list.addItem(item)
        self._loading = False
        self.queue_list.setCurrentRow(0 if self.jobs else -1)

    def _selected(self, row: int) -> None:
        if self._loading:
            return
        previous = self._selected_row
        if 0 <= previous < len(self.jobs) and previous != row:
            self._write_form(previous, refresh=False)
        self._selected_row = row
        job = self.jobs[row] if 0 <= row < len(self.jobs) else None
        self._loading = True
        if job:
            self.title_edit.setText(job.title)
            self.description_edit.setPlainText(job.description)
            self.gender_edit.setCurrentIndex(max(0, self.gender_edit.findData(job.gender)))
            self._refresh_categories()
            self.category_edit.setCurrentIndex(max(0, self.category_edit.findData(job.category)))
            self._refresh_subcategories()
            self.subcategory_edit.setCurrentIndex(max(0, self.subcategory_edit.findData(job.subcategory)))
            self.size_edit.setCurrentIndex(max(0, self.size_edit.findData(job.size)))
            self.condition_edit.setCurrentIndex(max(0, self.condition_edit.findData(job.condition)))
            self.brand_edit.setText(job.brand_search_query or (job.brand_candidates[0] if job.brand_candidates else ""))
            color_index = self.color_edit.findData(job.color_id)
            self.color_edit.setCurrentIndex(max(0, color_index))
            self.price_edit.setValue(job.price)
            self.review_label.setText("검토 항목: " + " / ".join(job.review_reasons) if job.review_required else "검수 항목이 없습니다.")
        else:
            self.title_edit.clear()
            self.description_edit.clear()
            self.review_label.setText("검수 항목이 없습니다.")
        self._loading = False

    def _write_form(self, row: int, *, refresh=True) -> None:
        if not 0 <= row < len(self.jobs):
            return
        job = self.jobs[row]
        job.title = self.title_edit.text().strip()
        job.description = self.description_edit.toPlainText()
        job.gender = self.gender_edit.currentData() or ""
        job.category = self.category_edit.currentData() or ""
        job.subcategory = self.subcategory_edit.currentData() or ""
        job.size = self.size_edit.currentData() or ""
        job.condition = self.condition_edit.currentData() or ""
        brand = self.brand_edit.text().strip()
        job.brand_search_query = brand
        job.brand_candidates = [brand] if brand else []
        job.brand_id = ""
        job.color_id = self.color_edit.currentData()
        job.price = self.price_edit.value()
        if job.status in {"실패", "확인 필요"}:
            job.status = "대기"
            job.detail = ""
        job.shipping_fee = self.shipping_edit.value()
        job.shipping_fee_island = self.island_shipping_edit.value()
        job.fee_assigned = self.fee_combo.currentData()
        job.is_negotiable = bool(self.negotiable_combo.currentData())
        reasons = list(job.review_reasons)
        if job.gender in _GENDERS:
            reasons = [reason for reason in reasons if "성별" not in reason and "아동" not in reason]
        if job.category and job.subcategory:
            reasons = [reason for reason in reasons if "카테고리" not in reason and "세부 카테고리" not in reason]
        if job.size:
            reasons = [reason for reason in reasons if "사이즈(" not in reason]
        if job.condition:
            reasons = [reason for reason in reasons if "상품 상태" not in reason]
        if job.color_id in range(1, 23):
            reasons = [reason for reason in reasons if "색상" not in reason]
        if len(job.title) <= 80:
            reasons = [reason for reason in reasons if "제목이 80자" not in reason and "상품 제목" not in reason]
        if len(job.description) <= 2500:
            reasons = [reason for reason in reasons if "설명이 2500자" not in reason]
        if brand:
            reasons = [reason for reason in reasons if "브랜드 검색 결과/brand_id" not in reason]
        job.review_reasons = reasons
        job.review_required = bool(reasons)
        if refresh:
            save_fruits_jobs(self.jobs_path, self.jobs)
            self._refresh_queue()
            self.queue_list.setCurrentRow(row)
            self._log(f"상품 수정 저장: {job.title}")

    def _save_selected(self) -> None:
        row = self.queue_list.currentRow()
        self._write_form(row)

    def _remove_selected(self) -> None:
        rows = sorted({self.queue_list.row(item) for item in self.queue_list.selectedItems()}, reverse=True)
        if not rows:
            return
        self.jobs = [job for index, job in enumerate(self.jobs) if index not in set(rows)]
        save_fruits_jobs(self.jobs_path, self.jobs)
        self._selected_row = -1
        self._refresh_queue()
        self._log(f"대기열 {len(rows)}개 삭제")

    def add_products(self, products, studio_images=None) -> int:
        known = {job.product_id for job in self.jobs if job.product_id}
        incoming = []
        for product in products:
            if product.id in known:
                continue
            spec = map_product_to_fruits(product, studio_images)
            spec["shipping_fee"] = self.shipping_edit.value()
            spec["shipping_fee_island"] = self.island_shipping_edit.value()
            spec["fee_assigned"] = self.fee_combo.currentData()
            spec["is_negotiable"] = bool(self.negotiable_combo.currentData())
            incoming.append(FruitsJob(**spec))
            known.add(product.id)
        if incoming:
            self.jobs.extend(incoming)
            save_fruits_jobs(self.jobs_path, self.jobs)
            self._refresh_queue()
            self.queue_list.setCurrentRow(len(self.jobs) - len(incoming))
            self._log(f"번개장터 상품 가져오기: {len(incoming)}개")
        return len(incoming)

    def publish_products(self, products, *, submit: bool, studio_images=None) -> bool:
        """Run selected shared products without publishing unrelated queue items."""
        if self._worker is not None:
            self.status_label.setText("후루츠패밀리 작업이 이미 진행 중입니다.")
            return False
        products = list(products or [])
        if not products:
            self.status_label.setText("후루츠패밀리에 보낼 상품을 선택해 주세요.")
            return False
        self.add_products(products, studio_images)
        selected_product_ids = {product.id for product in products}
        selected_jobs = [job for job in self.jobs if job.product_id in selected_product_ids and job.status == "대기"]
        if not selected_jobs:
            self.status_label.setText("선택한 상품에 등록 대기 작업이 없습니다.")
            return False
        products_by_id = {product.id: product for product in products}
        for job in selected_jobs:
            product = products_by_id.get(job.product_id)
            if product is not None:
                spec = map_product_to_fruits(product, studio_images)
                spec.update(
                    shipping_fee=self.shipping_edit.value(),
                    shipping_fee_island=self.island_shipping_edit.value(),
                    fee_assigned=self.fee_combo.currentData(),
                    is_negotiable=bool(self.negotiable_combo.currentData()),
                )
                for field_name, value in spec.items():
                    if hasattr(job, field_name):
                        setattr(job, field_name, value)
            if job.brand_search_query:
                job.review_reasons = [
                    reason for reason in job.review_reasons
                    if "브랜드 검색 결과/brand_id" not in reason
                ]
                job.review_required = bool(job.review_reasons)
        save_fruits_jobs(self.jobs_path, self.jobs)
        if not self._publish_lock.tryLock(0):
            self.status_label.setText("다른 앱 창에서 후루츠패밀리 작업이 실행 중입니다.")
            return False
        account_id = self.account_combo.currentData()
        job_ids = {job.id for job in selected_jobs}
        self._set_enabled(False)
        self.stop_button.setEnabled(True)
        self.progress.setValue(0)
        self.progress.setFormat("후루츠패밀리 등록 %p%")
        batch = FruitsBatch(self.accounts_store, self.accounts, self.jobs_path,
                            delay_seconds=self.delay_edit.value())
        worker = Worker(lambda cancel_token=None, progress_callback=None, log_callback=None: batch.run(
            self.jobs, submit=submit, account_id=account_id, job_ids=job_ids,
            cancel_token=cancel_token, progress_callback=progress_callback,
            log_callback=log_callback))
        self._worker = worker
        worker.signals.result.connect(self._result)
        worker.signals.error.connect(self._error)
        worker.signals.cancelled.connect(lambda: self._log("중단 요청을 확인했습니다."))
        worker.signals.progress.connect(self.progress.setValue)
        worker.signals.log.connect(self._log)
        worker.signals.finished.connect(self._finished)
        self._log("선택 상품 준비 테스트 시작" if not submit else "선택 상품 실제 등록 시작")
        self._pool.start(worker)
        return True

    def _set_enabled(self, enabled: bool) -> None:
        for control in (self.login_button, self.account_combo, self.import_selected_button,
                        self.import_all_button, self.delete_button, self.queue_list,
                        self.title_edit, self.description_edit, self.gender_edit, self.category_edit,
                        self.subcategory_edit, self.size_edit, self.condition_edit, self.brand_edit,
                        self.color_edit, self.price_edit, self.shipping_edit, self.island_shipping_edit,
                        self.fee_combo, self.negotiable_combo, self.delay_edit,
                        self.save_edit_button, self.preview_button, self.submit_button):
            control.setEnabled(enabled)

    def _start(self, submit: bool) -> None:
        if self._worker is not None:
            return
        if not self._publish_lock.tryLock(0):
            self.status_label.setText("다른 앱 창에서 후루츠패밀리 작업이 실행 중입니다.")
            return
        row = self.queue_list.currentRow()
        self._write_form(row)
        account_id = self.account_combo.currentData()
        selected_id = self.jobs[row].id if 0 <= row < len(self.jobs) else None
        self._save_settings()
        self._set_enabled(False)
        self.stop_button.setEnabled(True)
        self.progress.setValue(0)
        self.progress.setFormat("후루츠패밀리 등록 %p%")
        batch = FruitsBatch(self.accounts_store, self.accounts, self.jobs_path,
                            delay_seconds=self.delay_edit.value())
        worker = Worker(lambda cancel_token=None, progress_callback=None, log_callback=None: batch.run(
            self.jobs, submit=submit, selected_id=selected_id, account_id=account_id,
            cancel_token=cancel_token, progress_callback=progress_callback,
            log_callback=log_callback))
        self._worker = worker
        worker.signals.result.connect(self._result)
        worker.signals.error.connect(self._error)
        worker.signals.cancelled.connect(lambda: self._log("중단 요청을 확인했습니다."))
        worker.signals.progress.connect(self.progress.setValue)
        worker.signals.log.connect(self._log)
        worker.signals.finished.connect(self._finished)
        self._log("안전 입력 테스트 시작" if not submit else "실제 등록 시작")
        self._pool.start(worker)

    def _stop(self) -> None:
        if self._worker:
            self._worker.cancel()
            self.stop_button.setEnabled(False)
            self._log("현재 작업 후 중단을 요청했습니다.")

    def _result(self, result) -> None:
        self.jobs = result.get("jobs", self.jobs)
        self._refresh_queue()
        self.status_label.setText(
            f"{'등록' if result.get('submit') else '입력 테스트'} 완료 {result.get('completed', 0)}개 · 대기 {len(self.jobs)}개"
        )
        for message in result.get("messages", []):
            self._log(message)
        self._log(self.status_label.text())

    def _error(self, message: str, _trace: str) -> None:
        try:
            self.jobs = load_fruits_jobs(self.jobs_path)
            self._refresh_queue()
        except Exception:
            pass
        self.status_label.setText(message)
        self._log("작업 오류: " + message)

    def _finished(self) -> None:
        if self._publish_lock.isLocked():
            self._publish_lock.unlock()
        self._worker = None
        self.stop_button.setEnabled(False)
        self._set_enabled(True)


__all__ = ["FruitsView"]
