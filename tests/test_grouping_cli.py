from __future__ import annotations

from PIL import Image

from core.models import ProductItem
from test_grouping_runner import format_product_line, main


def _photo(path, color: str) -> None:
    Image.new("RGB", (180, 140), color).save(path)


def test_runner_prints_human_readable_group_summary(tmp_path, capsys):
    captures = [
        ("140000", "front", "#9f1239"),
        ("140002", "defect", "#9f1239"),
        ("140004", "back", "#9f1239"),
        ("140006", "neck_tag", "white"),
        ("140008", "care_label", "white"),
    ]
    for timestamp, role, color in captures:
        _photo(tmp_path / f"IMG_20260824_{timestamp}_{role}.jpg", color)

    exit_code = main([str(tmp_path)])
    output = capsys.readouterr().out

    assert exit_code == 0
    assert "총 1개 상품 · 사진 5장" in output
    assert "상품 001: 5장" in output
    assert "정면: IMG_20260824_140000_front.jpg" in output
    assert "목택: IMG_20260824_140006_neck_tag.jpg" in output
    assert "케어택: IMG_20260824_140008_care_label.jpg" in output
    assert "하자/디테일: IMG_20260824_140002_defect.jpg" in output


def test_runner_formatter_handles_missing_tag_images():
    line = format_product_line(2, ProductItem(image_paths=[]))

    assert line == (
        "상품 002: 0장 (정면: 없음, 목택: 없음, 케어택: 없음, 하자/디테일: 없음)"
    )
