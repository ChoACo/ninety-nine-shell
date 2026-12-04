from __future__ import annotations

import traceback
from inspect import Parameter, signature
from collections.abc import Callable
from threading import Event
from typing import Any

from PyQt6.QtCore import QObject, QRunnable, pyqtSignal, pyqtSlot


class WorkerSignals(QObject):
    result = pyqtSignal(object)
    error = pyqtSignal(str, str)
    progress = pyqtSignal(int)
    log = pyqtSignal(str)
    finished = pyqtSignal()
    cancelled = pyqtSignal()


class WorkerCancelled(RuntimeError):
    """Raised cooperatively by a background operation after a stop request."""


class CancellationToken:
    """Thread-safe cooperative cancellation shared with long-running workers."""

    def __init__(self) -> None:
        self._event = Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled:
            raise WorkerCancelled("사용자가 작업을 중단했습니다.")


class Worker(QRunnable):
    """Run a callable on QThreadPool and marshal results back via signals."""

    def __init__(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.function = function
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()
        self.cancel_token = CancellationToken()
        self.setAutoDelete(True)

    def cancel(self) -> None:
        self.cancel_token.cancel()

    def _supports_argument(self, name: str, *, explicit: bool = False) -> bool:
        try:
            parameters = signature(self.function).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(
            (not explicit and parameter.kind == Parameter.VAR_KEYWORD) or parameter.name == name
            for parameter in parameters
        )

    @pyqtSlot()
    def run(self) -> None:
        try:
            call_kwargs = dict(self.kwargs)
            if self._supports_argument("progress_callback"):
                call_kwargs["progress_callback"] = self.signals.progress.emit
            if self._supports_argument("log_callback", explicit=True):
                call_kwargs["log_callback"] = self.signals.log.emit
            if self._supports_argument("cancel_token"):
                call_kwargs["cancel_token"] = self.cancel_token
            self.cancel_token.raise_if_cancelled()
            result = self.function(*self.args, **call_kwargs)
            self.cancel_token.raise_if_cancelled()
        except WorkerCancelled:
            self.signals.cancelled.emit()
        except Exception as exc:  # noqa: BLE001 - boundary reports all worker failures
            self.signals.error.emit(str(exc), traceback.format_exc())
        else:
            self.signals.result.emit(result)
        finally:
            self.signals.finished.emit()
