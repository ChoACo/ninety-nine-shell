from __future__ import annotations

import json
from pathlib import Path

from core.diagnostics import DiagnosticSession, diagnostics


def test_diagnostic_session_is_singleton_and_captures_environment():
    assert DiagnosticSession() is diagnostics
    snapshot = diagnostics.snapshot()

    assert snapshot["session_id"]
    assert snapshot["environment"]["os"]
    assert snapshot["environment"]["python_version"]
    assert snapshot["environment"]["cpu_cores"] >= 1
    assert "ai_model" in snapshot["environment"]


def test_diagnostic_report_records_all_categories_and_redacts_secrets(tmp_path):
    diagnostics.clear()
    fake_secret = "sk-or-v1-TESTONLY0123456789"
    diagnostics.log_grouping("C:/photos/front.jpg", "FRONT", "session_start")
    diagnostics.log_vision_call(
        "product-001",
        3,
        "openai/gpt-4o-mini",
        {
            "Authorization": f"Bearer {fake_secret}",
            "choices": [{"message": {"content": '{"brand":"테스트"}'}}],
            "image": "data:image/jpeg;base64,QUJDREVGRw==",
        },
        0.125,
        "",
    )
    diagnostics.log_scraper(
        "product-001",
        "테스트 셔츠",
        [{"platform": "번개장터", "price": 30_000}],
        [{"price": 500, "reason": "invalid_price"}],
        30_000,
        27_000,
        [],
    )
    diagnostics.log_system_error("test.module", f"request failed: {fake_secret}")

    report_text = diagnostics.export_report(tmp_path)
    report = json.loads(report_text)
    destination = Path(diagnostics.last_export_path)

    assert destination.parent == tmp_path.resolve()
    assert destination.name.startswith("report_")
    assert destination.suffix == ".json"
    assert json.loads(destination.read_text(encoding="utf-8")) == report
    assert report["event_counts"] == {
        "grouping": 1,
        "vision_calls": 1,
        "scraper": 1,
        "system_errors": 1,
        "system_events": 0,
    }
    assert report["vision_calls"][0]["raw_json_response"]["Authorization"] == "[REDACTED]"
    assert report["vision_calls"][0]["raw_json_response"]["image"] == "[IMAGE_DATA_OMITTED]"
    assert fake_secret not in report_text

