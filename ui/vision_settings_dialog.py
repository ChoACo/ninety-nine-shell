from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar

from PyQt6.QtCore import QThread, QThreadPool
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.vision import (
    VisionConfig,
    save_vision_config,
    test_openrouter_connection,
)
from core.workers import Worker


class VisionSettingsDialog(QDialog):
    """Persistent provider/model/key settings with an async connection test."""

    _DEFAULT_MODELS: ClassVar[dict[str, str]] = {
        "openrouter": "openai/gpt-4o-mini",
        "local": "local-rules",
        "openai": "gpt-4o-mini",
        "gemini": "gemini-3.6-flash",
    }
    _CUSTOM_MODEL = "__custom__"

    def __init__(
        self,
        config: VisionConfig,
        parent: QWidget | None = None,
        *,
        config_path: str | Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("AI 분석 설정")
        self.setObjectName("visionSettingsDialog")
        self.setMinimumWidth(590)
        self._original = config
        self._config_path = config_path
        self._last_provider = config.provider
        self._provider_keys: dict[str, str] = {config.provider: config.api_key}
        self._provider_models: dict[str, str] = {
            config.provider: config.resolved_model()
        }
        self._workers: set[Worker] = set()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(1, min(2, QThread.idealThreadCount() or 1)))

        layout = QVBoxLayout(self)
        notice = QLabel(
            "OpenRouter 키 하나로 역할별 모델을 자동 배정합니다. "
            "Flash Lite: 사진 분류·기초 판독 / Flash: 로고·라벨 교차검증·시세 검색 / "
            "GPT-4o mini: 판매문 작성. 키는 Windows 보안 저장소에 저장됩니다."
        )
        notice.setObjectName("settingsNotice")
        notice.setWordWrap(True)
        layout.addWidget(notice)

        form = QFormLayout()
        self.form = form
        self.provider_combo = QComboBox()
        self.provider_combo.addItem(
            "OpenRouter (통합 API - 권장)", "openrouter"
        )
        self.provider_combo.setCurrentIndex(0)

        self.model_combo = QComboBox()
        self.model_combo.addItem("자동 · 사진/라벨/브랜드/판매문/시세 역할 분담", "auto")
        self.model_edit = QLineEdit()
        self.model_edit.setPlaceholderText("예: google/gemini-2.5-flash")

        self.api_key_edit = QLineEdit(config.api_key)
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText(self._key_placeholder(config.provider))
        self.toggle_key_button = QPushButton("보기")
        self.toggle_key_button.setCheckable(True)
        self.toggle_key_button.setFixedWidth(64)
        key_row = QWidget()
        key_layout = QHBoxLayout(key_row)
        key_layout.setContentsMargins(0, 0, 0, 0)
        key_layout.setSpacing(6)
        key_layout.addWidget(self.api_key_edit, 1)
        key_layout.addWidget(self.toggle_key_button)

        self.easyocr_checkbox = QCheckBox("EasyOCR 사용")
        self.easyocr_checkbox.setChecked(config.enable_easyocr)
        self.gpu_checkbox = QCheckBox("EasyOCR GPU 사용")
        self.gpu_checkbox.setChecked(config.easyocr_gpu)
        self.studio_checkbox = QCheckBox("스튜디오 룩북 모드 사용 (정면·후면만 배경 보정)")
        self.studio_checkbox.setChecked(getattr(config, "studio_enabled", True))
        form.addRow("공급자", self.provider_combo)
        form.addRow("분류 모델", self.model_combo)
        form.addRow("직접 입력", self.model_edit)
        form.addRow("API 키", key_row)
        form.addRow("로컬 OCR", self.easyocr_checkbox)
        form.addRow("가속", self.gpu_checkbox)
        form.addRow("스튜디오", self.studio_checkbox)
        layout.addLayout(form)

        test_row = QHBoxLayout()
        self.integration_test_button = QPushButton("OpenRouter 연동 테스트")
        self.integration_test_button.setObjectName("integrationTestButton")
        self.status_label = QLabel()
        self.status_label.setObjectName("settingsStatus")
        self.status_label.setWordWrap(True)
        test_row.addWidget(self.integration_test_button)
        test_row.addWidget(self.status_label, 1)
        layout.addLayout(test_row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.provider_combo.currentIndexChanged.connect(self._provider_changed)
        self.model_combo.currentIndexChanged.connect(self._model_changed)
        self.api_key_edit.textChanged.connect(lambda _text: self._update_status())
        self.toggle_key_button.toggled.connect(self._toggle_key_visibility)
        self.integration_test_button.clicked.connect(self._test_connection)
        self.finished.connect(lambda _result: self._shutdown_pool())
        self._set_model("auto")
        self._provider_changed(initial=True)

    @staticmethod
    def _environment_key(provider: str) -> str:
        variable = {
            "openrouter": "OPENROUTER_API_KEY",
            "openai": "OPENAI_API_KEY",
            "gemini": "GEMINI_API_KEY",
        }.get(provider, "")
        return os.getenv(variable, "").strip() if variable else ""

    def _key_placeholder(self, provider: str) -> str:
        if provider == "local":
            return "로컬 모드에서는 필요하지 않습니다."
        if provider == "openrouter":
            return (
                "환경변수 OPENROUTER_API_KEY에 설정됨"
                if self._environment_key(provider)
                else "sk-or-v1-..."
            )
        if self._environment_key(provider):
            return "환경변수에 설정됨"
        return "API 키 입력"

    def _stored_key(self, provider: str) -> str:
        if provider == str(self.provider_combo.currentData()):
            return self.api_key_edit.text().strip()
        return self._provider_keys.get(provider, "").strip()

    def _effective_key(self, provider: str) -> str:
        return self._stored_key(provider) or self._environment_key(provider)

    def _model_from_widgets(self, provider: str) -> str:
        if provider == "openrouter":
            selected = str(self.model_combo.currentData())
            if selected != self._CUSTOM_MODEL:
                return selected
        return (
            self.model_edit.text().strip()
            or self._DEFAULT_MODELS.get(provider, "local-rules")
        )

    def _current_model(self) -> str:
        return self._model_from_widgets(str(self.provider_combo.currentData()))

    def _set_model(self, model: str) -> None:
        index = self.model_combo.findData(model)
        if index >= 0:
            self.model_combo.setCurrentIndex(index)
            self.model_edit.clear()
        else:
            self.model_combo.setCurrentIndex(
                self.model_combo.findData(self._CUSTOM_MODEL)
            )
            self.model_edit.setText(model)

    def _provider_changed(self, _index: int = -1, *, initial: bool = False) -> None:
        provider = str(self.provider_combo.currentData())
        if not initial:
            self._provider_keys[self._last_provider] = self.api_key_edit.text().strip()
            self._provider_models[self._last_provider] = self._model_from_widgets(
                self._last_provider
            )
            self.api_key_edit.setText(self._provider_keys.get(provider, ""))
            target_model = self._provider_models.get(
                provider, self._DEFAULT_MODELS[provider]
            )
            if provider == "openrouter":
                self._set_model(target_model)
            else:
                self.model_edit.setText(target_model)
        self._last_provider = provider
        is_openrouter = provider == "openrouter"
        self.model_combo.setVisible(is_openrouter)
        self.model_edit.setVisible(
            not is_openrouter
            or self.model_combo.currentData() == self._CUSTOM_MODEL
        )
        label = self.form.labelForField(self.model_combo)
        if label:
            label.setVisible(is_openrouter)
        custom_label = self.form.labelForField(self.model_edit)
        if custom_label:
            custom_label.setVisible(self.model_edit.isVisible())
        self.integration_test_button.setVisible(is_openrouter)
        self.api_key_edit.setEnabled(provider != "local")
        self.toggle_key_button.setEnabled(provider != "local")
        self.api_key_edit.setPlaceholderText(self._key_placeholder(provider))
        self._update_status()

    def _model_changed(self) -> None:
        provider = str(self.provider_combo.currentData())
        self.model_edit.setVisible(
            provider != "openrouter"
            or self.model_combo.currentData() == self._CUSTOM_MODEL
        )
        custom_label = self.form.labelForField(self.model_edit)
        if custom_label:
            custom_label.setVisible(self.model_edit.isVisible())

    def _toggle_key_visibility(self, visible: bool) -> None:
        self.api_key_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        )
        self.toggle_key_button.setText("숨기기" if visible else "보기")

    def _set_status(self, message: str, color: str) -> None:
        self.status_label.setText(message)
        if color == "#10b981":
            tone = "connected"
        elif color == "#f59e0b":
            tone = "warn"
        else:
            tone = "neutral"
        self.status_label.setProperty("statusTone", tone)
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

    def _update_status(self) -> None:
        provider = str(self.provider_combo.currentData())
        if provider == "local":
            self._set_status("로컬 OCR 모드입니다.", "#a1a1aa")
        elif self._effective_key(provider):
            self._set_status("API 키가 설정되어 있습니다.", "#10b981")
        else:
            self._set_status("API 키가 필요합니다.", "#f59e0b")

    def _test_connection(self) -> None:
        key = self._effective_key("openrouter")
        if not key:
            self._set_status("OpenRouter API 키를 먼저 입력해 주세요.", "#f59e0b")
            return
        self.integration_test_button.setEnabled(False)
        self._set_status("OpenRouter 연결을 확인하는 중…", "#a1a1aa")
        worker = Worker(test_openrouter_connection, key)
        self._workers.add(worker)
        worker.signals.result.connect(
            lambda message: self._set_status(f"✓ {message}", "#10b981")
        )
        worker.signals.error.connect(
            lambda message, _trace: self._set_status(
                f"연동 실패: {message}", "#ef4444"
            )
        )
        worker.signals.finished.connect(
            lambda current=worker: self._connection_test_finished(current)
        )
        self._pool.start(worker)

    def _connection_test_finished(self, worker: Worker) -> None:
        self._workers.discard(worker)
        self.integration_test_button.setEnabled(True)

    def vision_config(self) -> VisionConfig:
        provider = str(self.provider_combo.currentData())
        return VisionConfig(
            provider=provider,
            model=self._current_model(),
            api_key=self._stored_key(provider),
            enable_easyocr=self.easyocr_checkbox.isChecked(),
            easyocr_gpu=self.gpu_checkbox.isChecked(),
            studio_enabled=self.studio_checkbox.isChecked(),
            max_image_dimension=self._original.max_image_dimension,
            jpeg_quality=self._original.jpeg_quality,
            request_timeout_seconds=self._original.request_timeout_seconds,
            max_retries=self._original.max_retries,
        )

    def accept(self) -> None:
        provider = str(self.provider_combo.currentData())
        if provider != "local" and not self._effective_key(provider):
            QMessageBox.warning(
                self, "API 키 필요", "선택한 공급자의 API 키를 입력해 주세요."
            )
            return
        config = self.vision_config()
        try:
            save_vision_config(config, self._config_path)
        except OSError as exc:
            QMessageBox.critical(
                self,
                "설정 저장 실패",
                f"data/config.json을 저장하지 못했습니다.\n{exc}",
            )
            return
        super().accept()

    def _shutdown_pool(self) -> None:
        self._pool.clear()
        self._pool.waitForDone(2_000)

    def closeEvent(self, event: QCloseEvent | None) -> None:
        self._shutdown_pool()
        if event is not None:
            event.accept()


__all__ = ["VisionSettingsDialog"]
