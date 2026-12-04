"""Fail-closed Bunjang bulk uploader using selectors captured in DOM snapshots."""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable
from uuid import uuid4

from core.exporter import export_bunjang_excel
from core.image_studio import is_studio_derivative_path
from core.models import ProductImage, ProductItem, SHOT_TYPE_PRIORITY
from core.profile_context import app_data_root
from core.bunjang_session import BunjangSession, DEFAULT_BUNJANG_URL

IMAGE_BATCH_LIMIT = 500
IMAGE_BATCH_MAX_BYTES = 35 * 1024 * 1024
IMAGE_LIMIT_PER_PRODUCT = 12
IMAGE_MAX_BYTES = 10 * 1024 * 1024
GRID_ROWS_SELECTOR = '.ht_master table.htCore tbody tr[role="row"]'
NEXT_PAGE_SELECTOR = "button.css-o20oxp"  # Captured as the right-arrow pager in bunjang_bulk_dom.html.


@dataclass(slots=True)
class BunjangJob:
    product_id: str
    title: str
    batch_id: str
    id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "대기"
    detail: str = ""
    excel_path: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def _atomic_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def save_bunjang_jobs(path: str | Path, jobs: Iterable[BunjangJob]) -> None:
    _atomic_json(Path(path), [asdict(job) for job in jobs])


def load_bunjang_jobs(path: str | Path) -> list[BunjangJob]:
    target = Path(path)
    if not target.is_file():
        return []
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("번개장터 작업 저널 형식이 올바르지 않습니다.")
    jobs = [BunjangJob(**item) for item in raw if isinstance(item, dict)]
    recovered = False
    for job in jobs:
        if job.status == "저장 중":
            job.status = "확인 필요"
            job.detail = "이전 실행의 등록 결과를 확인할 수 없습니다. 판매자 등록 목록을 확인한 뒤 새 작업으로 진행하세요."
            recovered = True
    if recovered:
        save_bunjang_jobs(target, jobs)
    return jobs


def archive_bunjang_completed(jobs_path: str | Path, jobs: list[BunjangJob]) -> list[BunjangJob]:
    path = Path(jobs_path)
    completed = [job for job in jobs if job.status == "완료"]
    if not completed:
        return jobs
    archive_path = path.with_name("completed.json")
    try:
        archive = json.loads(archive_path.read_text(encoding="utf-8")) if archive_path.is_file() else []
    except (OSError, ValueError):
        archive = []
    if not isinstance(archive, list):
        archive = []
    seen = {str(item.get("id")) for item in archive if isinstance(item, dict)}
    archive.extend(asdict(job) for job in completed if job.id not in seen)
    _atomic_json(archive_path, archive)
    remaining = [job for job in jobs if job.status != "완료"]
    save_bunjang_jobs(path, remaining)
    return remaining


@dataclass(slots=True)
class BunjangUploadBundle:
    batch_id: str
    root: Path
    excel_path: Path
    image_paths: list[Path]
    products: list[ProductItem]


class BunjangPublisher:
    """Prepare, upload and verify a single explicit batch.

    The registered state is never inferred from the button click alone. A submit
    is archived only after the seller page reports an empty queue; uncertain
    outcomes are journaled and never retried automatically.
    """

    def __init__(self, session: BunjangSession | str | Path | None = None,
                 output_root: Path | None = None):
        # Preserve the earlier ``BunjangPublisher(output_root)`` construction.
        if isinstance(session, (str, Path)):
            output_root, session = Path(session), None
        self.session = session or BunjangSession()
        self.output_root = output_root or app_data_root() / "bunjang" / "prepared"
        self.jobs_path = self.session.root / "jobs.json"

    @staticmethod
    def _check_cancelled(cancel_token) -> None:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

    @staticmethod
    def _log(log_callback, message: str) -> None:
        if log_callback:
            log_callback(message)

    @staticmethod
    def _validate_products(products: list[ProductItem]) -> None:
        issues: list[str] = []
        allowed_conditions = {"새상품", "사용감 없음", "사용감 적음", "사용감 많음", "거의 새것", "중고"}
        for product in products:
            reasons: list[str] = []
            title = str(product.title or "").strip()
            description = str(product.description or "").strip()
            if not 2 <= len(title) <= 40:
                reasons.append("상품명 2~40자")
            if int(product.sale_price or 0) < 500:
                reasons.append("가격 500원 이상")
            if not 10 <= len(description) <= 2500:
                reasons.append("상품 설명 10~2,500자")
            if not 1 <= len(product.image_paths) <= IMAGE_LIMIT_PER_PRODUCT:
                reasons.append(f"사진 1~{IMAGE_LIMIT_PER_PRODUCT}장")
            if str(product.condition or "").strip() not in allowed_conditions:
                reasons.append("상품 상태 선택")
            if not str(product.category or "").strip() or str(product.category).strip().casefold() in {"기타", "미분류", "unknown"}:
                reasons.append("카테고리 확인")
            if reasons:
                issues.append(f"{product.display_name}: " + ", ".join(reasons))
        if issues:
            raise ValueError("번개장터 검토 필요: " + " / ".join(issues[:10]))

    @staticmethod
    def _ordered_product_images(product: ProductItem, studio_mapping=None) -> list[tuple[ProductImage, Path]]:
        mapping = studio_mapping or {}
        candidates = list(enumerate(product.images))
        main = str(Path(product.main_image).expanduser().resolve()) if product.main_image else ""
        candidates.sort(key=lambda pair: (
            0 if str(Path(pair[1].path).expanduser().resolve()) == main else 1,
            SHOT_TYPE_PRIORITY.get(pair[1].image_type.value, 99),
            pair[0],
        ))
        result: list[tuple[ProductImage, Path]] = []
        seen: set[str] = set()
        for _index, image in candidates:
            original = Path(image.path).expanduser().resolve()
            source_text = str(original)
            selected = mapping.get(image.path) or mapping.get(source_text) or image.path
            source = Path(selected).expanduser().resolve()
            if not source.is_file():
                source = original
            key = str(source).casefold()
            if key in seen:
                continue
            seen.add(key)
            result.append((image, source))
            if len(result) >= IMAGE_LIMIT_PER_PRODUCT:
                break
        return result

    @staticmethod
    def _save_as_jpeg(source: Path, destination: Path) -> None:
        try:
            from PIL import Image
        except ImportError as exc:  # pragma: no cover - packaging guard
            raise RuntimeError("이미지 변환에는 Pillow 패키지가 필요합니다.") from exc
        with Image.open(source) as opened:
            image = opened.convert("RGB")
            quality = 92
            while True:
                image.save(destination, format="JPEG", quality=quality, optimize=True)
                if destination.stat().st_size <= IMAGE_MAX_BYTES:
                    return
                if quality > 42:
                    quality -= 10
                    continue
                width, height = image.size
                if max(width, height) <= 32:
                    raise ValueError(f"제한 용량 이하 JPEG로 변환할 수 없습니다: {source.name}")
                image = image.resize((max(1, int(width * .8)), max(1, int(height * .8))))
                quality = 82

    @classmethod
    def _stage_image(cls, source: Path, destination: Path) -> Path:
        if not source.is_file():
            raise FileNotFoundError(f"업로드 사진을 찾을 수 없습니다: {source}")
        suffix = source.suffix.casefold()
        supported = suffix in {".jpg", ".jpeg", ".png"}
        too_large = source.stat().st_size > IMAGE_MAX_BYTES
        if supported and not too_large:
            shutil.copy2(source, destination)
        else:
            destination = destination.with_suffix(".jpg")
            cls._save_as_jpeg(source, destination)
        if destination.suffix.casefold() not in {".jpg", ".jpeg", ".png"}:
            raise ValueError(f"지원하지 않는 업로드 사진 형식입니다: {destination.name}")
        if destination.stat().st_size > IMAGE_MAX_BYTES:
            raise ValueError(f"사진은 10MB 이하여야 합니다: {destination.name}")
        if is_studio_derivative_path(destination):
            raise ValueError("번개장터 업로드 파일명에는 _studio 파생 접미사를 사용할 수 없습니다.")
        return destination

    def _stage_upload_bundle(self, products: Iterable[ProductItem], *, studio_mapping=None,
                             output_path: str | Path | None = None,
                             progress_callback=None, cancel_token=None) -> BunjangUploadBundle:
        source_products = list(products)
        if not source_products:
            raise ValueError("번개장터 준비를 진행할 상품이 없습니다.")
        batch_id = uuid4().hex
        batch_root = self.output_root / f"batch-{batch_id}"
        images_root = batch_root / "images"
        images_root.mkdir(parents=True, exist_ok=False)
        staged_products: list[ProductItem] = []
        staged_paths: list[Path] = []
        total = sum(min(IMAGE_LIMIT_PER_PRODUCT, len(product.images)) for product in source_products)
        completed = 0
        for product_index, product in enumerate(source_products, start=1):
            self._check_cancelled(cancel_token)
            ordered = self._ordered_product_images(product, studio_mapping)
            if not ordered:
                raise ValueError(f"상품 사진이 없습니다: {product.display_name}")
            clone = deepcopy(product)
            staged_records: list[ProductImage] = []
            original_to_staged: dict[str, str] = {}
            for photo_index, (record, source) in enumerate(ordered, start=1):
                self._check_cancelled(cancel_token)
                clean_stem = re.sub(r"(?:_studio)+$", "", source.stem, flags=re.IGNORECASE)
                clean_stem = re.sub(r"[^0-9A-Za-z가-힣_-]+", "_", clean_stem).strip("._-")[:48] or "image"
                preferred_suffix = source.suffix.casefold() if source.suffix.casefold() in {".jpg", ".jpeg", ".png"} else ".jpg"
                supported = source.suffix.casefold() in {".jpg", ".jpeg", ".png"}
                final_suffix = preferred_suffix if supported and source.stat().st_size <= IMAGE_MAX_BYTES else ".jpg"
                preferred_path = images_root / f"{clean_stem}{final_suffix}"
                candidate = preferred_path
                collision_index = 0
                while candidate.exists() or candidate in staged_paths:
                    collision_index += 1
                    prefix = f"p{product_index:03d}_{photo_index:02d}_" if collision_index == 1 else f"p{product_index:03d}_{photo_index:02d}_{collision_index}_"
                    candidate = images_root / f"{prefix}{clean_stem}{final_suffix}"
                staged = self._stage_image(source, candidate)
                staged_record = ProductImage(
                    path=str(staged), image_type=record.image_type,
                    captured_at=record.captured_at,
                    timestamp_source=record.timestamp_source,
                    text_density=record.text_density,
                    label_confidence=record.label_confidence,
                    rotation_degrees=record.rotation_degrees,
                    rotation_confidence=record.rotation_confidence,
                )
                staged_records.append(staged_record)
                staged_paths.append(staged)
                original_to_staged[str(Path(record.path).expanduser().resolve())] = str(staged.resolve())
                original_to_staged[record.path] = str(staged.resolve())
                completed += 1
                if progress_callback:
                    progress_callback(int(completed / max(1, total) * 25))
            clone.set_images(staged_records)
            selected_main = original_to_staged.get(str(Path(product.main_image).expanduser().resolve()))
            clone.representative_image = selected_main or staged_records[0].path
            staged_products.append(clone)

        excel_path = Path(output_path).expanduser().resolve() if output_path else batch_root / "bunjang-upload.xlsx"
        if excel_path.parent != batch_root:
            # Keep each batch self-contained so its workbook and referenced files
            # cannot drift apart when another batch is prepared.
            excel_path = batch_root / excel_path.name
        export_bunjang_excel(
            staged_products, excel_path,
            selected_product_ids=[product.id for product in staged_products],
            prefer_studio_images=False,
            progress_callback=(lambda value: progress_callback(25 + int(value * .15))) if progress_callback else None,
        )
        self._validate_staged_excel(excel_path, staged_products, images_root)
        return BunjangUploadBundle(batch_id, batch_root, excel_path, staged_paths, staged_products)

    @staticmethod
    def _validate_staged_excel(excel_path: Path, products: list[ProductItem], images_root: Path) -> None:
        from openpyxl import load_workbook

        workbook = load_workbook(excel_path, read_only=True, data_only=True)
        try:
            sheet = workbook.active
            expected_names = {path.name for path in images_root.iterdir() if path.is_file()}
            workbook_names: set[str] = set()
            data_rows = list(range(6, sheet.max_row + 1))
            if len(data_rows) != len(products):
                raise RuntimeError(
                    f"번개장터 엑셀 행 수 불일치: 상품 {len(products)}개 / 엑셀 {len(data_rows)}행"
                )
            for row_number, product in zip(data_rows, products):
                value = sheet.cell(row_number, 34).value
                names = [name.strip() for name in str(value or "").split(",") if name.strip()]
                product_names = {Path(image.path).name for image in product.images}
                if not names or len(names) != len(product_names) or set(names) != product_names:
                    raise RuntimeError(
                        f"번개장터 엑셀 AH{row_number} 이미지 파일명 불일치: "
                        f"엑셀 {names!r} / 스테이징 {sorted(product_names)!r}"
                    )
                workbook_names.update(names)
            if workbook_names != expected_names:
                raise RuntimeError(
                    "번개장터 엑셀 AH열과 스테이징 images 폴더의 파일명이 일치하지 않습니다: "
                    f"엑셀 {sorted(workbook_names)!r} / 스테이징 {sorted(expected_names)!r}"
                )
        finally:
            workbook.close()

    @staticmethod
    def _counter_total(page) -> int | None:
        counter = page.locator('p').filter(has=page.locator('span', has_text="중"))
        if counter.count() != 1:
            return None
        text = counter.inner_text()
        match = re.search(r"총\s*(\d+)\s*개", text)
        return int(match.group(1)) if match else None

    @staticmethod
    def _row_locators(page):
        return page.locator(GRID_ROWS_SELECTOR)

    def _wait_for_import(self, page, expected: int, *, cancel_token=None, timeout=90.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._check_cancelled(cancel_token)
            total = self._counter_total(page)
            rows = self._row_locators(page).count()
            if total == expected and rows > 0:
                return
            page.wait_for_timeout(200)
        raise TimeoutError(f"엑셀 업로드 후 대기 건수를 확인하지 못했습니다. 예상 {expected}개, 확인 {self._counter_total(page)}개")

    @staticmethod
    def _dialog_handler(log_callback, phase_ref):
        def handle(dialog):
            message = str(dialog.message or "")
            if log_callback:
                log_callback(f"번개장터 브라우저 알림({phase_ref['phase']}): {message}")
            # The only publisher-driven confirm click is the explicit submit
            # button after MainWindow's user confirmation. During file upload,
            # accept the browser's upload acknowledgement and record its text.
            dialog.accept()
        return handle

    @staticmethod
    def _existing_after_excel_popup(context, main_page):
        marker = "image-upload?from=after-excel"
        return next((candidate for candidate in context.pages
                     if candidate is not main_page
                     and not candidate.is_closed()
                     and marker in candidate.url), None)

    def _upload_image_chunks(self, page, context, image_paths: list[Path], *, cancel_token=None,
                             progress_callback=None, log_callback=None, phase_ref=None) -> None:
        chunks = self._image_chunks(image_paths)
        for chunk_index, chunk in enumerate(chunks, start=1):
            self._check_cancelled(cancel_token)
            chunk_mb = sum(path.stat().st_size for path in chunk) / (1024 * 1024)
            self._log(log_callback, f"이미지 통합 업로드 {chunk_index}/{len(chunks)} · {len(chunk)}장 ({chunk_mb:.1f}MB)")
            popup = self._existing_after_excel_popup(context, page)
            if popup is None:
                with page.expect_popup(timeout=20_000) as popup_info:
                    page.get_by_role("button", name="이미지 통합 업로드", exact=True).click()
                popup = popup_info.value
            if phase_ref is not None:
                popup.on("dialog", self._dialog_handler(log_callback, phase_ref))
            popup.get_by_role("heading", name="이미지 통합 업로드", exact=True).wait_for(state="visible")
            file_input = popup.locator('label:has-text("사진추가") input[type="file"][multiple]')
            file_input.set_input_files([str(path) for path in chunk])
            # The captured popup has no submit/close button; its file input is
            # the only observed upload control. Require the site to close it as
            # the upload completion signal rather than guessing a hidden action.
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and not popup.is_closed():
                self._check_cancelled(cancel_token)
                popup.wait_for_timeout(200)
            if not popup.is_closed():
                raise TimeoutError("이미지 통합 업로드 팝업이 닫히지 않았습니다. 업로드 상태를 확인하고 다시 시도하세요.")
            if progress_callback:
                progress_callback(40 + int(chunk_index / len(chunks) * 30))

    @staticmethod
    def _image_chunks(image_paths: list[Path]) -> list[list[Path]]:
        chunks: list[list[Path]] = []
        current: list[Path] = []
        current_bytes = 0
        for path in image_paths:
            size = path.stat().st_size
            if size > IMAGE_BATCH_MAX_BYTES:
                raise ValueError(
                    f"이미지 한 장이 청크 용량 제한 35MB를 초과합니다: {path.name} ({size / (1024 * 1024):.1f}MB)"
                )
            if current and (len(current) >= IMAGE_BATCH_LIMIT or current_bytes + size > IMAGE_BATCH_MAX_BYTES):
                chunks.append(current)
                current = []
                current_bytes = 0
            current.append(path)
            current_bytes += size
        if current:
            chunks.append(current)
        return chunks

    def _inspect_all_rows(self, page, expected: int, *, cancel_token=None) -> list[str]:
        failures: list[str] = []
        collected = 0
        seen_page_keys: set[tuple[str, ...]] = set()
        while True:
            self._check_cancelled(cancel_token)
            rows = self._row_locators(page)
            page_titles: list[str] = []
            for index in range(rows.count()):
                row = rows.nth(index)
                title = row.locator('td[role="gridcell"][aria-colindex="5"]').inner_text().strip()
                page_titles.append(title)
                collected += 1
                possible = row.locator('td[role="gridcell"][aria-colindex="2"]').inner_text().strip()
                image_unmatched = row.locator('td[role="gridcell"][aria-colindex="4"] button').filter(has_text="업로드").count() > 0
                if ("error-highlighted" in (row.get_attribute("class") or "")
                        or possible != "가능" or image_unmatched):
                    failures.append(title or f"현재 페이지 {index + 1}행")
            key = tuple(page_titles)
            if key in seen_page_keys:
                raise RuntimeError("등록 검수 페이지가 반복되어 전체 상품 확인을 중단했습니다.")
            seen_page_keys.add(key)
            next_button = page.locator(NEXT_PAGE_SELECTOR)
            if next_button.count() != 1 or next_button.is_disabled():
                break
            next_button.click()
            page.wait_for_timeout(250)
        total = self._counter_total(page)
        if total is not None and total != expected:
            failures.append(f"요청 {expected}개 / 화면 총 {total}개")
        if collected != expected and total is None:
            failures.append(f"요청 {expected}개 / 확인 행 {collected}개")
        return failures

    def _wait_for_empty_queue(self, page, *, cancel_token=None, timeout=120.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._check_cancelled(cancel_token)
            total = self._counter_total(page)
            if total == 0:
                return True
            if total is None and self._row_locators(page).count() == 0:
                return True
            page.wait_for_timeout(250)
        return False

    def run(self, products: Iterable[ProductItem], *, submit: bool = False,
            output_path: str | Path | None = None, studio_mapping=None,
            progress_callback=None, cancel_token=None, log_callback=None) -> dict:
        selected = list(products)
        if not selected:
            raise ValueError("번개장터 준비를 진행할 상품이 없습니다.")
        self._validate_products(selected)
        previous_jobs = load_bunjang_jobs(self.jobs_path)
        unresolved = [job for job in previous_jobs if job.status == "확인 필요"]
        if unresolved:
            titles = ", ".join(job.title for job in unresolved[:5])
            raise RuntimeError(
                "이전 번개장터 제출 결과가 확인 필요 상태입니다. "
                f"등록 목록을 확인하고 저널을 정리한 뒤 진행하세요: {titles}"
            )
        bundle = self._stage_upload_bundle(
            selected, studio_mapping=studio_mapping,
            output_path=output_path, progress_callback=progress_callback,
            cancel_token=cancel_token,
        )
        jobs = [BunjangJob(product.id, product.display_name, bundle.batch_id,
                           excel_path=str(bundle.excel_path)) for product in selected]
        journal_jobs = [*previous_jobs, *jobs]
        save_bunjang_jobs(self.jobs_path, journal_jobs)
        saving = False
        phase_ref = {"phase": "upload"}
        popup = None
        page = None
        try:
            self._check_cancelled(cancel_token)
            state = self.session.status()
            if not state.get("connected"):
                state = self.session.open(background=False)
            if not state.get("connected") or not state.get("endpoint"):
                raise RuntimeError("번개장터 전용 크롬 연결을 확인할 수 없습니다.")
            from playwright.sync_api import sync_playwright
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(state["endpoint"])
                context = browser.contexts[0]
                pages = list(context.pages)
                page = next((candidate for candidate in pages
                             if candidate.url.split("#", 1)[0] == DEFAULT_BUNJANG_URL), None)
                page = page or context.new_page()
                page.on("dialog", self._dialog_handler(log_callback, phase_ref))
                page.set_default_timeout(20_000)
                page.goto(DEFAULT_BUNJANG_URL)
                page.get_by_role("heading", name="상품 일괄등록", exact=True).wait_for(state="visible")
                if self._counter_total(page) not in (None, 0) or self._row_locators(page).count() > 0:
                    raise RuntimeError("기존 번개장터 등록 대기 상품이 있습니다. 기존 목록을 비운 뒤 다시 시도하세요.")
                self._check_cancelled(cancel_token)
                self._log(log_callback, f"공식 엑셀 업로드 시작 · {len(selected)}개")
                page.locator('label:has-text("엑셀 업로드") input[type="file"][accept=".xlsx"]').set_input_files(str(bundle.excel_path))
                self._wait_for_import(page, len(selected), cancel_token=cancel_token)
                if progress_callback:
                    progress_callback(40)
                self._upload_image_chunks(
                    page, context, bundle.image_paths, cancel_token=cancel_token,
                    progress_callback=progress_callback, log_callback=log_callback,
                    phase_ref=phase_ref,
                )
                failures = self._inspect_all_rows(page, len(selected), cancel_token=cancel_token)
                if failures:
                    raise RuntimeError("번개장터 등록 검수 실패: " + " / ".join(failures[:10]))
                if not submit:
                    preview = bundle.root / "prepare-preview.png"
                    page.screenshot(path=str(preview), full_page=True)
                    for job in jobs:
                        job.status = "준비 완료"
                        job.detail = "엑셀·이미지 업로드와 전체 행 검증 완료 · 실제 등록 안 함"
                    save_bunjang_jobs(self.jobs_path, journal_jobs)
                    if progress_callback:
                        progress_callback(100)
                    return {"submit": False, "prepared": len(selected), "ready_count": len(selected),
                            "excel_path": bundle.excel_path, "preview_path": preview,
                            "batch_id": bundle.batch_id, "messages": [job.detail for job in jobs]}
                self._check_cancelled(cancel_token)
                phase_ref["phase"] = "submit"
                for job in jobs:
                    job.status = "저장 중"
                    job.detail = "전체 상품 등록 제출 중"
                save_bunjang_jobs(self.jobs_path, journal_jobs)
                saving = True
                register_button = page.get_by_role("button", name="전체 상품 등록", exact=True)
                if not register_button.is_enabled():
                    raise RuntimeError("전체 상품 등록 버튼이 비활성화되어 제출하지 않았습니다.")
                register_button.click()
                if not self._wait_for_empty_queue(page, cancel_token=cancel_token):
                    raise RuntimeError("제출 후 번개장터 대기 목록이 비워지지 않았습니다. 등록 내역을 직접 확인하세요.")
                # The upload popup normally closes itself. Close any captured
                # image-upload tab left behind before shutting down our owned
                # Chrome profile after verified completion.
                for candidate in list(context.pages):
                    if candidate is page or candidate.is_closed():
                        continue
                    if "image-upload?from=after-excel" in candidate.url:
                        candidate.close()
                complete_screenshot = bundle.root / "publish-complete.png"
                page.screenshot(path=str(complete_screenshot), full_page=True)
                for job in jobs:
                    job.status = "완료"
                    job.detail = "전체 등록 후 대기 목록 비움 확인"
                remaining = archive_bunjang_completed(self.jobs_path, journal_jobs)
                if progress_callback:
                    progress_callback(100)
                self._log(log_callback, f"번개장터 등록 완료 확인 · {len(selected)}개")
                close_session = getattr(self.session, "close", None)
                if callable(close_session):
                    close_session()
                return {"submit": True, "completed": len(selected), "jobs": remaining,
                        "excel_path": bundle.excel_path, "preview_path": complete_screenshot,
                        "batch_id": bundle.batch_id, "messages": [job.detail for job in jobs]}
        except Exception as exc:
            for job in jobs:
                if job.status == "완료":
                    continue
                job.status = "확인 필요" if saving else "실패"
                job.detail = ("제출 결과가 불확실합니다. 자동 재시도하지 않았습니다. " if saving else "") + str(exc)
            save_bunjang_jobs(self.jobs_path, journal_jobs)
            raise


__all__ = [
    "BunjangJob", "BunjangPublisher", "BunjangUploadBundle",
    "IMAGE_BATCH_LIMIT", "IMAGE_BATCH_MAX_BYTES", "IMAGE_LIMIT_PER_PRODUCT", "IMAGE_MAX_BYTES",
    "archive_bunjang_completed", "load_bunjang_jobs", "save_bunjang_jobs",
]
