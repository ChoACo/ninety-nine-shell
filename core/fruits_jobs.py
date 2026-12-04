"""Crash-safe local journal for FruitsFamily listing jobs."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4


@dataclass
class FruitsJob:
    photos: list[str]
    title: str
    description: str = ""
    gender: str = ""
    category: str = ""
    subcategory: str = ""
    size: str = ""
    condition: str = ""
    color_id: int | None = None
    brand_candidates: list[str] = field(default_factory=list)
    brand_search_query: str = ""
    brand_id: str = ""
    measurements: dict[str, Any] = field(default_factory=dict)
    price: int = 0
    shipping_fee: int = 0
    shipping_fee_island: int = 0
    fee_assigned: str = "SELLER"
    is_negotiable: bool = False
    product_id: str = ""
    id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "대기"
    detail: str = ""
    review_required: bool = False
    review_reasons: list[str] = field(default_factory=list)

    def validate(self) -> None:
        if not self.title.strip():
            raise ValueError("상품 제목을 입력하세요.")
        if len(self.title) > 80:
            raise ValueError("상품 제목은 80자 이하여야 합니다.")
        if len(self.description) > 2500:
            raise ValueError("상품 설명은 2500자 이하여야 합니다.")
        if not 1 <= len(self.photos) <= 10:
            raise ValueError("사진은 1~10장이어야 합니다.")
        if len(set(self.photos)) != len(self.photos):
            raise ValueError("같은 사진을 중복 첨부할 수 없습니다.")
        if self.review_required:
            raise ValueError("검토 필요 항목을 확인한 뒤 등록하세요.")
        if self.gender not in {"남성", "여성"}:
            raise ValueError("성별 항목을 확인하세요.")
        if not self.category or not self.subcategory or not self.size or not self.condition:
            raise ValueError("카테고리, 사이즈, 상태를 확인하세요.")
        if self.color_id not in range(1, 23):
            raise ValueError("색상 옵션을 확인하세요.")
        if self.fee_assigned not in {"SELLER", "BUYER"}:
            raise ValueError("배송비 부담 주체를 확인하세요.")
        for photo in self.photos:
            path = Path(photo)
            if path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
                raise ValueError(f"지원하지 않는 사진 형식입니다: {path.name}")
            if not path.is_file():
                raise ValueError(f"사진을 찾을 수 없습니다: {path.name}")


def save_fruits_jobs(path: Path, jobs: list[FruitsJob]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps([asdict(job) for job in jobs], ensure_ascii=False, indent=2),
                         encoding="utf-8")
    os.replace(temporary, path)


def load_fruits_jobs(path: Path) -> list[FruitsJob]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    jobs = [FruitsJob(**item) for item in data]
    for job in jobs:
        if job.status in {"작성 중", "저장 중"}:
            job.status = "확인 필요"
            job.detail = "이전 실행이 중단됐습니다. 후루츠패밀리 등록 내역을 확인한 뒤 새 작업으로 추가하세요."
    return jobs


__all__ = ["FruitsJob", "load_fruits_jobs", "save_fruits_jobs"]
