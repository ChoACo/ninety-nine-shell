from __future__ import annotations

import json
import os
import platform
import re
import sys
import threading
import traceback
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4


_SECRET_KEY_MARKERS = (
    "authorization",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "secret",
    "password",
)
_SECRET_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)\bsk-or-v1-[A-Za-z0-9_-]+"),
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{12,}"),
)
_DATA_URL_PATTERN = re.compile(
    r"data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+",
    re.IGNORECASE,
)
_MAX_TEXT_LENGTH = 2_000_000
_MAX_EVENTS_PER_CATEGORY = 20_000


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _redact_text(value: object) -> str:
    text = str(value or "")
    text = _DATA_URL_PATTERN.sub("[IMAGE_DATA_OMITTED]", text)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    if len(text) > _MAX_TEXT_LENGTH:
        return text[:_MAX_TEXT_LENGTH] + "\n[TRUNCATED]"
    return text


def _safe_value(value: Any, *, key: str = "") -> Any:
    if any(marker in key.casefold() for marker in _SECRET_KEY_MARKERS):
        return "[REDACTED]"
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str | Path):
        return _redact_text(value)
    if isinstance(value, Mapping):
        return {
            str(child_key): _safe_value(child_value, key=str(child_key))
            for child_key, child_value in value.items()
        }
    if isinstance(value, Sequence) and not isinstance(value, bytes | bytearray):
        return [_safe_value(item) for item in value]
    if isinstance(value, bytes | bytearray):
        return f"[BINARY_DATA_OMITTED:{len(value)} bytes]"
    return _redact_text(repr(value))


def _configured_model_name() -> str:
    for variable in (
        "OPENROUTER_VISION_MODEL",
        "OPENAI_VISION_MODEL",
        "GEMINI_VISION_MODEL",
    ):
        value = os.getenv(variable, "").strip()
        if value:
            return value
    config_path = Path(__file__).resolve().parents[1] / "data" / "config.json"
    if config_path.is_file():
        try:
            value = json.loads(config_path.read_text(encoding="utf-8"))
            vision = value.get("vision", value) if isinstance(value, Mapping) else {}
            if isinstance(vision, Mapping):
                model = str(vision.get("model") or "").strip()
                if model:
                    return model
        except (OSError, UnicodeError, json.JSONDecodeError):
            pass
    return "미설정"


class DiagnosticSession:
    """Thread-safe process-wide structured diagnostic event store."""

    _instance: DiagnosticSession | None = None
    _instance_lock = threading.Lock()

    def __new__(cls) -> DiagnosticSession:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self) -> None:
        if getattr(self, "_initialized", False):
            return
        self._initialized = True
        self._lock = threading.RLock()
        self.session_id = uuid4().hex
        self.started_at = _utc_now()
        self.environment: dict[str, Any] = {
            "os": platform.platform(),
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "cpu_cores": os.cpu_count() or 1,
            "ai_model": _configured_model_name(),
            "frozen_executable": bool(getattr(sys, "frozen", False)),
        }
        self._events: dict[str, list[dict[str, Any]]] = {
            "grouping": [],
            "vision_calls": [],
            "scraper": [],
            "system_errors": [],
            "system_events": [],
        }
        self._sequence = 0
        self.last_export_path = ""
        self.latest_text = ""
        self._hooks_installed = False

    @classmethod
    def instance(cls) -> DiagnosticSession:
        return cls()

    def set_ai_model(self, model: object) -> None:
        with self._lock:
            self.environment["ai_model"] = _redact_text(model) or "미설정"

    def _append(self, category: str, payload: Mapping[str, Any]) -> None:
        with self._lock:
            events = self._events.setdefault(category, [])
            if len(events) >= _MAX_EVENTS_PER_CATEGORY:
                events.pop(0)
            self._sequence += 1
            events.append(
                {
                    "sequence": self._sequence,
                    "timestamp": _utc_now(),
                    **_safe_value(dict(payload)),
                }
            )

    def log_grouping(
        self,
        image_path: object,
        detected_shot_type: object,
        split_reason: object,
    ) -> None:
        self._append(
            "grouping",
            {
                "image_path": image_path,
                "detected_shot_type": detected_shot_type,
                "split_reason": split_reason,
            },
        )

    def log_vision_call(
        self,
        product_id: object,
        request_images_count: object,
        model: object,
        raw_json_response: Any,
        latency: object,
        error: object = "",
    ) -> None:
        self._append(
            "vision_calls",
            {
                "product_id": product_id,
                "request_images_count": request_images_count,
                "model": model,
                "raw_json_response": raw_json_response,
                "latency_seconds": latency,
                "error": error,
            },
        )

    def log_scraper(
        self,
        product_id: object,
        query: object,
        raw_prices: Any,
        filtered_outliers: Any,
        density_avg: object,
        final_price: object,
        errors: Any,
        *, stages: Any = None, decision: Any = None,
    ) -> None:
        self._append(
            "scraper",
            {
                "product_id": product_id,
                "query": query,
                "raw_prices": raw_prices,
                "filtered_outliers": filtered_outliers,
                "density_avg": density_avg,
                "final_price": final_price,
                "errors": errors,
                "stages": stages or [],
                "decision": decision or {},
            },
        )

    def log_system_error(self, module_name: object, exception_traceback: object) -> None:
        self._append(
            "system_errors",
            {
                "module_name": module_name,
                "exception_traceback": exception_traceback,
            },
        )

    def log_system_event(self, module_name: object, message: object) -> None:
        self._append(
            "system_events",
            {"module_name": module_name, "message": message},
        )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            categories = {
                name: [dict(event) for event in events]
                for name, events in self._events.items()
            }
            counts = Counter(
                {name: len(events) for name, events in categories.items()}
            )
            return {
                "schema_version": 1,
                "session_id": self.session_id,
                "started_at": self.started_at,
                "generated_at": _utc_now(),
                "environment": _safe_value(dict(self.environment)),
                "event_counts": dict(counts),
                **categories,
            }

    def report_text(self) -> str:
        text = json.dumps(
            self.snapshot(), ensure_ascii=False, indent=2, default=str
        )
        with self._lock:
            self.latest_text = text
        return text

    @staticmethod
    def _report_directory(output_dir: str | Path) -> Path:
        candidate = Path(output_dir).expanduser()
        if candidate.is_absolute():
            return candidate.resolve()
        base = (
            Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parents[1]
        )
        return (base / candidate).resolve()

    def export_report(self, output_dir: str | Path = "logs") -> str:
        directory = self._report_directory(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        destination = directory / f"report_{timestamp}.json"
        text = self.report_text()
        temporary = destination.with_suffix(".json.tmp")
        temporary.write_text(text + "\n", encoding="utf-8")
        temporary.replace(destination)
        with self._lock:
            self.last_export_path = str(destination)
            self.latest_text = text
        return text

    def install_exception_hooks(self) -> None:
        with self._lock:
            if self._hooks_installed:
                return
            self._hooks_installed = True
        previous_sys_hook = sys.excepthook

        def sys_hook(exc_type, exc_value, exc_traceback) -> None:
            self.log_system_error(
                "sys.excepthook",
                "".join(
                    traceback.format_exception(exc_type, exc_value, exc_traceback)
                ),
            )
            previous_sys_hook(exc_type, exc_value, exc_traceback)

        sys.excepthook = sys_hook
        if hasattr(threading, "excepthook"):
            previous_thread_hook = threading.excepthook

            def thread_hook(args) -> None:
                self.log_system_error(
                    f"threading.{getattr(args.thread, 'name', 'unknown')}",
                    "".join(
                        traceback.format_exception(
                            args.exc_type, args.exc_value, args.exc_traceback
                        )
                    ),
                )
                previous_thread_hook(args)

            threading.excepthook = thread_hook

    def clear(self) -> None:
        with self._lock:
            for events in self._events.values():
                events.clear()
            self._sequence = 0
            self.last_export_path = ""
            self.latest_text = ""


diagnostics = DiagnosticSession.instance()


__all__ = ["DiagnosticSession", "diagnostics"]
