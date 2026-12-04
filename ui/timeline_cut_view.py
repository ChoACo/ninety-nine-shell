from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QSize, Qt, QThread, QThreadPool, pyqtSignal
from PyQt6.QtGui import QIcon, QKeySequence, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core.grouping import GroupingSession
from core.thumbnails import load_thumbnail
from core.workers import Worker


GROUP_COLORS = (
    "#52525b",
    "#71717a",
    "#a1a1aa",
    "#3f3f46",
    "#d4d4d8",
    "#2e2e35",
    "#85858e",
    "#66666f",
)


class _TimelinePhotoCard(QFrame):
    deleteRequested = pyqtSignal(str)
    selected = pyqtSignal(str)

    def __init__(self, index: int, image_path: str, shot_type: str) -> None:
        super().__init__()
        self.index = index
        self.image_path = image_path
        self.setObjectName("timelinePhotoCard")
        self.setFixedSize(166, 214)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(7, 7, 7, 7)
        layout.setSpacing(5)
        self.group_label = QLabel()
        self.group_label.setObjectName("timelineGroupLabel")
        self.thumbnail = QLabel("불러오는 중…")
        self.thumbnail.setObjectName("timelineThumbnail")
        self.thumbnail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumbnail.setFixedSize(150, 142)
        self.type_label = QLabel(shot_type)
        self.type_label.setObjectName("timelineTypeBadge")
        self.filename_label = QLabel(Path(image_path).name)
        self.filename_label.setToolTip(image_path)
        self.filename_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.filename_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self.group_label)
        layout.addWidget(self.thumbnail)
        layout.addWidget(self.type_label)
        layout.addWidget(self.filename_label)
        self.delete_button = QToolButton(self)
        self.delete_button.setObjectName("thumbnailDeleteButton")
        self.delete_button.setText("×")
        self.delete_button.setToolTip("이 사진을 목록에서 제거")
        self.delete_button.setFixedSize(24, 24)
        self.delete_button.move(self.width() - 30, 6)
        self.delete_button.hide()
        self.delete_button.clicked.connect(
            lambda: self.deleteRequested.emit(self.image_path)
        )

    def enterEvent(self, event) -> None:
        self.delete_button.show()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if not self.hasFocus():
            self.delete_button.hide()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self.delete_button.show()
        self.selected.emit(self.image_path)
        super().mousePressEvent(event)

    def set_group(self, group_index: int, color: str) -> None:
        self.group_label.setText(f"상품 {group_index + 1:03d}")
        self.setStyleSheet(
            "QFrame#timelinePhotoCard {"
            "background-color: #1e1e1e;"
            f"border: 2px solid {color};"
            "border-radius: 7px;"
            "}"
        )

    def set_pixmap(self, pixmap: QPixmap) -> None:
        self.thumbnail.setPixmap(
            pixmap.scaled(
                self.thumbnail.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )


class TimelineCutView(QWidget):
    """Fast Cut/Merge editor over the complete AI-classified photo sequence."""

    confirmRequested = pyqtSignal(object)
    photoDeleteRequested = pyqtSignal(str)
    message = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._session: GroupingSession | None = None
        self._cut_after_indices: set[int] = set()
        self._cards: list[_TimelinePhotoCard] = []
        self._cut_buttons: list[QPushButton] = []
        self._workers: set[Worker] = set()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(2, min(6, QThread.idealThreadCount() or 2)))
        self._active_boundary = 0
        self._active_image_path = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        header = QHBoxLayout()
        guide = QLabel(
            "사진 사이의 ✂ 버튼을 눌러 Cut/Merge · ←/→ 경계 이동 · Space 전환 · Ctrl+Enter 확정"
        )
        guide.setObjectName("timelineGuide")
        guide.setWordWrap(True)
        self.summary_label = QLabel("그룹핑 결과가 없습니다.")
        self.summary_label.setObjectName("timelineSummary")
        self.confirm_button = QPushButton("분할 완료 및 상품 확정")
        self.confirm_button.setObjectName("export_button")
        self.confirm_button.setEnabled(False)
        header.addWidget(guide, 1)
        header.addWidget(self.summary_label)
        header.addWidget(self.confirm_button)
        root.addLayout(header)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOn
        )
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.canvas = QWidget()
        self.timeline_layout = QHBoxLayout(self.canvas)
        self.timeline_layout.setContentsMargins(12, 12, 12, 12)
        self.timeline_layout.setSpacing(6)
        self.timeline_layout.addStretch(1)
        self.scroll.setWidget(self.canvas)
        root.addWidget(self.scroll, 1)

        self.confirm_button.clicked.connect(self._confirm)
        QShortcut(QKeySequence(Qt.Key.Key_Left), self).activated.connect(
            lambda: self._move_boundary(-1)
        )
        QShortcut(QKeySequence(Qt.Key.Key_Right), self).activated.connect(
            lambda: self._move_boundary(1)
        )
        QShortcut(QKeySequence(Qt.Key.Key_Space), self).activated.connect(
            self._toggle_active_boundary
        )
        QShortcut(QKeySequence("Ctrl+Return"), self).activated.connect(self._confirm)
        delete_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self)
        delete_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        delete_shortcut.activated.connect(self._delete_active_photo)
        self._delete_shortcut = delete_shortcut

    @property
    def cut_after_indices(self) -> set[int]:
        return set(self._cut_after_indices)

    def set_session(self, session: GroupingSession | None) -> None:
        self._session = session
        self._cut_after_indices = set(session.cut_after_indices) if session else set()
        self._active_boundary = 0
        self._active_image_path = ""
        self._clear_timeline()
        if session is None or not session.classifications:
            self.summary_label.setText("그룹핑 결과가 없습니다.")
            self.confirm_button.setEnabled(False)
            return
        for index, classification in enumerate(session.classifications):
            card = _TimelinePhotoCard(
                index,
                classification.image_path,
                classification.shot_type.value,
            )
            self._cards.append(card)
            card.selected.connect(self._card_selected)
            card.deleteRequested.connect(self.photoDeleteRequested)
            self.timeline_layout.insertWidget(self.timeline_layout.count() - 1, card)
            self._request_thumbnail(classification.image_path, card)
            if index >= len(session.classifications) - 1:
                continue
            button = QPushButton("✂")
            button.setObjectName("timelineCutButton")
            button.setCheckable(True)
            button.setChecked(index in self._cut_after_indices)
            button.setFixedSize(QSize(42, 64))
            button.setToolTip("클릭하면 이 위치에서 상품을 분할하거나 다시 합칩니다.")
            button.clicked.connect(
                lambda checked, boundary=index: self._boundary_clicked(
                    boundary, checked
                )
            )
            self._cut_buttons.append(button)
            self.timeline_layout.insertWidget(self.timeline_layout.count() - 1, button)
        self.canvas.adjustSize()
        self.confirm_button.setEnabled(True)
        if self._cards:
            self._active_image_path = self._cards[0].image_path
        self._refresh_groups()

    def _clear_timeline(self) -> None:
        while self.timeline_layout.count() > 1:
            item = self.timeline_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._cards.clear()
        self._cut_buttons.clear()

    def _request_thumbnail(self, image_path: str, card: _TimelinePhotoCard) -> None:
        worker = Worker(load_thumbnail, image_path, 150)
        self._workers.add(worker)
        worker.signals.result.connect(
            lambda result, target=card: self._thumbnail_loaded(result, target)
        )
        worker.signals.error.connect(lambda _message, _trace: None)
        worker.signals.finished.connect(
            lambda current=worker: self._workers.discard(current)
        )
        self._pool.start(worker)

    def _thumbnail_loaded(
        self, result: tuple[str, object], card: _TimelinePhotoCard
    ) -> None:
        _image_path, image = result
        if card not in self._cards:
            return
        card.set_pixmap(QPixmap.fromImage(image))

    def _boundary_clicked(self, boundary: int, checked: bool) -> None:
        self._active_boundary = boundary
        if checked:
            self._cut_after_indices.add(boundary)
            self.message.emit(f"사진 {boundary + 1} 뒤에 분할선을 추가했습니다.")
        else:
            self._cut_after_indices.discard(boundary)
            self.message.emit(f"사진 {boundary + 1} 뒤의 분할선을 제거했습니다.")
        self._refresh_groups()

    def _refresh_groups(self) -> None:
        group_index = 0
        for index, card in enumerate(self._cards):
            card.set_group(group_index, GROUP_COLORS[group_index % len(GROUP_COLORS)])
            if index in self._cut_after_indices:
                group_index += 1
        for index, button in enumerate(self._cut_buttons):
            button.setChecked(index in self._cut_after_indices)
            button.setText("✂\nCUT" if button.isChecked() else "＋\nMERGE")
        self.summary_label.setText(
            f"사진 {len(self._cards)}장 · 상품 {group_index + 1 if self._cards else 0}개"
        )

    def _move_boundary(self, offset: int) -> None:
        if not self._cut_buttons:
            return
        self._active_boundary = max(
            0, min(len(self._cut_buttons) - 1, self._active_boundary + offset)
        )
        button = self._cut_buttons[self._active_boundary]
        button.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.scroll.ensureWidgetVisible(button, 120, 20)

    def _toggle_active_boundary(self) -> None:
        if not self._cut_buttons:
            return
        self._cut_buttons[self._active_boundary].click()

    def _card_selected(self, image_path: str) -> None:
        self._active_image_path = image_path
        for card in self._cards:
            card.setProperty("selected", card.image_path == image_path)
            style = card.style()
            style.unpolish(card)
            style.polish(card)

    def _delete_active_photo(self) -> None:
        if self._active_image_path:
            self.photoDeleteRequested.emit(self._active_image_path)

    def _confirm(self) -> None:
        if self._session is None:
            return
        self.confirmRequested.emit(set(self._cut_after_indices))

    def set_confirm_enabled(self, enabled: bool) -> None:
        self.confirm_button.setEnabled(enabled and self._session is not None)

    def shutdown(self) -> None:
        self._pool.clear()
        self._pool.waitForDone(2_000)


__all__ = ["TimelineCutView"]
