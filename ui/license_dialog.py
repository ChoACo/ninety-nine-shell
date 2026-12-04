from __future__ import annotations

from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.pro_license import LicenseError, ProLicense, ProLicenseManager


class LicenseDialog(QDialog):
    def __init__(
        self,
        manager: ProLicenseManager,
        current: ProLicense | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.manager = manager
        self.current = current
        self.result_license = current
        self.action = "cancel"
        self.setWindowTitle("라이선스 키 관리")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        status = QLabel(
            f"현재 상태: PRO · {current.display_name}"
            if current
            else "현재 상태: 기본형"
        )
        status.setObjectName("smartStatsBadge")
        layout.addWidget(status)
        guide = QLabel(
            "발급받은 영구 라이선스 키를 붙여 넣으세요. 프로필은 키에 의해 "
            "자동 결정되며 임의로 선택할 수 없습니다."
        )
        guide.setWordWrap(True)
        layout.addWidget(guide)
        form = QFormLayout()
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.setPlaceholderText(
            "새 키를 입력하면 활성화되거나 현재 키가 교체됩니다."
        )
        form.addRow("라이선스 키", self.key_edit)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.apply_button = buttons.addButton(
            "키 변경" if current else "키 활성화",
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self.delete_button = QPushButton("키 삭제")
        self.delete_button.setObjectName("dangerAction")
        self.delete_button.setVisible(current is not None)
        buttons.addButton(self.delete_button, QDialogButtonBox.ButtonRole.DestructiveRole)
        buttons.rejected.connect(self.reject)
        self.apply_button.clicked.connect(self._activate)
        self.delete_button.clicked.connect(self._deactivate)
        layout.addWidget(buttons)

    def _activate(self) -> None:
        token = self.key_edit.text().strip()
        if not token:
            QMessageBox.warning(self, "라이선스 확인", "라이선스 키를 입력해 주세요.")
            return
        try:
            self.result_license = self.manager.activate(token)
        except LicenseError as exc:
            QMessageBox.warning(self, "라이선스 확인", str(exc))
            return
        self.action = "activate"
        self.accept()

    def _deactivate(self) -> None:
        answer = QMessageBox.question(
            self,
            "Pro 키 삭제",
            "이 PC에서 Pro 라이선스 키를 해제하시겠습니까?\n"
            "사진과 작업 데이터는 삭제되지 않습니다.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.manager.deactivate()
        self.result_license = None
        self.action = "deactivate"
        self.accept()


__all__ = ["LicenseDialog"]
