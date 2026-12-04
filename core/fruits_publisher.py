"""Fill and, only when explicitly requested, submit the FruitsFamily upload form."""
from __future__ import annotations

import logging
import json
from pathlib import Path
from typing import Callable

from core.fruits_jobs import FruitsJob, save_fruits_jobs
from core.fruits_session import DEFAULT_FRUITS_URL, FruitsSession

_LOG = logging.getLogger(__name__)


class FruitsPublisher:
    def __init__(self, session: FruitsSession) -> None:
        self.session = session

    @staticmethod
    def _cancelled(cancel_token) -> bool:
        return bool(cancel_token and cancel_token.is_cancelled)

    @staticmethod
    def _log(log_callback, message: str) -> None:
        if log_callback:
            log_callback(f"[후루츠] {message}")

    @staticmethod
    def _step(log_callback, label: str, action):
        FruitsPublisher._log(log_callback, f"{label} 시작")
        try:
            result = action()
        except Exception as exc:
            FruitsPublisher._log(log_callback, f"{label} 실패: {type(exc).__name__}: {exc}")
            raise RuntimeError(f"{label} 실패: {exc}") from exc
        FruitsPublisher._log(log_callback, f"{label} 완료")
        return result

    @staticmethod
    def _fill_text(page, selector: str, value: str, field: str) -> None:
        locator = page.locator(selector)
        locator.wait_for(state="visible", timeout=8000)
        locator.click(timeout=8000)
        expected = str(value)
        locator.fill(expected, timeout=8000)
        actual = locator.input_value(timeout=8000)
        if actual != expected:
            raise RuntimeError(f"입력값 불일치 (기대 {expected!r}, 실제 {actual!r})")

    @staticmethod
    def _click_radio_option(page, name: str, value: str | bool) -> None:
        """Scroll a custom option label into view, click it, and verify its input."""
        is_toggle = isinstance(value, bool)
        if is_toggle:
            input_selector = f'input[name="{name}"]'
            label_selector = f'label:has(input[name="{name}"])'
            expected_checked = value
            option_name = "켜기" if value else "끄기"
        else:
            value = str(value)
            quoted_value = json.dumps(value, ensure_ascii=False)
            input_selector = f'input[name="{name}"][value={quoted_value}]'
            label_selector = f'label:has(input[name="{name}"][value={quoted_value}])'
            expected_checked = True
            option_name = value

        option = page.locator(input_selector)
        option.wait_for(state="attached", timeout=8000)
        label = page.locator(label_selector)
        label.wait_for(state="visible", timeout=8000)
        label.evaluate("el => el.scrollIntoView({block: 'center'})")

        def is_selected() -> bool:
            return option.is_checked(timeout=8000) == expected_checked

        if is_selected():
            return
        errors = []
        for click_kwargs in ({"timeout": 8000}, {"timeout": 8000, "force": True}):
            try:
                label.click(**click_kwargs)
            except Exception as exc:
                errors.append(exc)
            try:
                if is_selected():
                    return
            except Exception as exc:
                errors.append(exc)
        try:
            label.evaluate("el => el.click()")
        except Exception as exc:
            errors.append(exc)
        if is_selected():
            return
        detail = f": {errors[-1]}" if errors else ""
        raise RuntimeError(f"{name} 항목 선택을 확인하지 못했습니다: {option_name}{detail}")

    @staticmethod
    def _hidden_value(page, name: str, *, previous: str = "") -> str:
        locator = page.locator(f'input[name="{name}"]')
        locator.wait_for(state="attached", timeout=8000)
        page.wait_for_function(
            "args => { const el = document.querySelector(`input[name=\"${args.name}\"]`); "
            "return !!el && !!el.value && el.value !== args.previous; }",
            {"name": name, "previous": previous}, timeout=8000,
        )
        return locator.input_value(timeout=8000)

    @staticmethod
    def _select_brand(page, job: FruitsJob) -> bool:
        query = (job.brand_search_query or (job.brand_candidates[0] if job.brand_candidates else "")).strip()
        if not query:
            return True
        brand_input = page.locator(".ProductBrandInfo-searchContainer input.form-input")
        brand_input.wait_for(state="visible", timeout=8000)
        brand_input.fill(query, timeout=8000)
        hidden_brand_id = page.locator('input[name="brand_id"]')
        original_id = hidden_brand_id.input_value(timeout=8000)
        candidates = list(dict.fromkeys([query, *job.brand_candidates]))
        for candidate in candidates:
            # Each candidate must trigger a fresh React search request; merely
            # checking alternate visible labels after the first query is stale.
            brand_input.click(timeout=8000)
            brand_input.fill(candidate, timeout=8000)
            try:
                brand_input.dispatch_event("input")
            except Exception:
                pass
            # The snapshot confirms the search input and hidden id, but contains
            # no brand-result markup. Use only visible, exact accessible text if
            # the live page exposes it; otherwise fail closed for real submits.
            option = page.get_by_role("option", name=candidate, exact=True)
            if option.count() == 1 and option.is_visible():
                option.click(timeout=8000)
            else:
                exact_text = page.get_by_text(candidate, exact=True)
                if exact_text.count() != 1 or not exact_text.is_visible():
                    continue
                exact_text.click(timeout=8000)
            try:
                value = FruitsPublisher._hidden_value(page, "brand_id", previous=original_id)
            except Exception:
                continue
            if value:
                return True
        return bool(hidden_brand_id.input_value(timeout=8000))

    @staticmethod
    def _form_errors(page) -> list[str]:
        errors = []
        for item in page.locator("p.error-message").all():
            text = item.inner_text().strip()
            if text:
                errors.append(text)
        return errors

    def run(self, jobs: list[FruitsJob], *, submit: bool = False,
            progress_callback=None, cancel_token=None, journal: Path | None = None,
            journal_jobs: list[FruitsJob] | None = None,
            job_ids: set[str] | None = None, on_completed: Callable | None = None,
            log_callback=None) -> dict:
        from playwright.sync_api import sync_playwright

        pending = [job for job in jobs if job.status == "대기" and
                   (job_ids is None or job.id in job_ids)]
        if not pending:
            raise ValueError("등록 대기 중인 상품이 없습니다.")
        selected = pending[:1] if not submit else pending
        for job in selected:
            job.validate()
        state = self.session.status()
        if not state["connected"]:
            raise RuntimeError("후루츠패밀리 전용 크롬을 먼저 열고 로그인하세요.")
        journal = journal or self.session.root / "jobs.json"
        completed = 0
        stop_batch = False

        def record(job: FruitsJob, status: str, detail: str = "") -> None:
            job.status, job.detail = status, detail
            save_fruits_jobs(journal, journal_jobs if journal_jobs is not None else jobs)

        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            context = browser.contexts[0]
            # Keep the tab in the account-owned Chrome, including safe preview mode.
            existing_pages = getattr(context, "pages", [])
            page = next((item for item in existing_pages
                         if item.url.split("#", 1)[0] == DEFAULT_FRUITS_URL), None)
            page = page or context.new_page()
            page.set_default_timeout(8000)
            for index, job in enumerate(selected):
                if self._cancelled(cancel_token):
                    break
                saving = False
                try:
                    job.validate()
                    page.goto(DEFAULT_FRUITS_URL)
                    file_input = page.locator("#image-upload")
                    def upload_photos():
                        file_input.set_input_files(job.photos)
                        page.locator(".ImageUpload-dropzone").wait_for(state="visible")
                        # Some app builds remove aria-busy after completion
                        # instead of setting it to "false". Only "true" means
                        # the asynchronous photo processing is still active.
                        page.wait_for_function(
                            "() => { const el = document.querySelector('.ImageUpload-dropzone'); "
                            "return !!el && el.getAttribute('aria-busy') !== 'true'; }",
                            timeout=90000,
                        )
                    self._step(log_callback, "사진 입력", upload_photos)

                    self._step(log_callback, "제목 입력", lambda: self._fill_text(page, "#title", job.title, "제목"))
                    self._step(log_callback, "설명 입력", lambda: self._fill_text(
                        page, "#description", job.description, "설명"))

                    self._step(log_callback, f"성별({job.gender}) 선택",
                               lambda: self._click_radio_option(page, "gender", job.gender))

                    def select_category():
                        category_selector = f'input[name="category"][value={json.dumps(job.category, ensure_ascii=False)}]'
                        category = page.locator(category_selector)
                        category.wait_for(state="attached", timeout=8000)
                        # Gender selection enables the dependent category
                        # options asynchronously; wait for that exact option.
                        page.wait_for_function(
                            "selector => { const el = document.querySelector(selector); return !!el && !el.disabled; }",
                            category_selector, timeout=8000,
                        )
                        self._click_radio_option(page, "category", job.category)
                    self._step(log_callback, f"카테고리({job.category}) 선택", select_category)

                    def select_subcategory():
                        previous = page.locator('input[name="subcategory_id"]').input_value(timeout=8000)
                        self._click_radio_option(page, "subCategory", job.subcategory)
                        self._hidden_value(page, "subcategory_id", previous=previous)
                    self._step(log_callback, f"서브카테고리({job.subcategory}) 선택", select_subcategory)

                    def select_size():
                        previous = page.locator('input[name="size_value_id"]').input_value(timeout=8000)
                        self._click_radio_option(page, "size", job.size)
                        self._hidden_value(page, "size_value_id", previous=previous)
                    self._step(log_callback, f"사이즈({job.size}) 선택", select_size)
                    self._step(log_callback, f"상태({job.condition}) 선택",
                               lambda: self._click_radio_option(page, "condition", job.condition))
                    self._step(log_callback, f"색상({job.color_id}) 선택",
                               lambda: self._click_radio_option(page, "color_id", str(job.color_id)))

                    self._step(log_callback, "배송비 입력", lambda: self._fill_text(
                        page, 'input[name="shipping_fee"]', job.shipping_fee, "배송비"))
                    self._step(log_callback, "도서산간 배송비 입력", lambda: self._fill_text(
                        page, 'input[name="shipping_fee_island"]', job.shipping_fee_island, "도서산간 배송비"))
                    self._step(log_callback, "가격 입력", lambda: self._fill_text(
                        page, "#price", job.price, "가격"))
                    self._step(log_callback, f"배송비 부담({job.fee_assigned}) 선택",
                               lambda: self._click_radio_option(page, "fee_assigned", job.fee_assigned))
                    negotiation_label = "가능" if job.is_negotiable else "불가"
                    self._step(log_callback, f"네고({negotiation_label}) 설정",
                               lambda: self._click_radio_option(page, "isNegotiable", job.is_negotiable))

                    brand_selected = self._step(log_callback, "브랜드 선택",
                                                lambda: self._select_brand(page, job))
                    if not brand_selected:
                        message = "브랜드 검색 결과를 선택하지 못했습니다."
                        _LOG.warning("FruitsFamily brand selection: %s (%s)", message, job.brand_search_query)
                        self._log(log_callback, f"브랜드 선택 경고: {message}")
                        if submit:
                            raise RuntimeError(message + " 등록을 중단했습니다.")
                        # Preview remains available, but the warning is persisted.
                        job.detail = message

                    errors = self._form_errors(page)
                    if errors:
                        raise RuntimeError("폼 입력 오류: " + " / ".join(errors))
                    if not submit:
                        self.session.root.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(self.session.root / f"prepare-preview-{job.id}.png"))
                        if job.detail:
                            record(job, "대기", job.detail)
                        else:
                            record(job, "대기", "폼 입력 확인 완료 · 등록하지 않음")
                        completed += 1
                        break

                    if self._cancelled(cancel_token):
                        record(job, "대기", "등록 전 중단 요청")
                        break
                    job.validate()
                    record(job, "저장 중")
                    saving = True
                    previous_url = page.url
                    self._step(log_callback, "업로드 제출",
                               lambda: page.locator("button.UploadHeader-upload-button").click(timeout=8000))
                    try:
                        page.wait_for_function("url => location.href !== url", previous_url, timeout=8000)
                    except Exception as exc:
                        raise RuntimeError("제출 후 완료 URL 변경을 확인하지 못했습니다. 등록 내역을 직접 확인하세요.") from exc
                    record(job, "완료", "업로드 후 URL 변경을 확인했습니다.")
                    self._log(log_callback, f"등록 완료 확인 · {job.title}")
                    if on_completed:
                        on_completed(job)
                    completed += 1
                except Exception as exc:
                    self._log(log_callback, f"상품 처리 중단 · {job.title}: {type(exc).__name__}: {exc}")
                    if submit and saving:
                        record(job, "확인 필요", f"제출 결과를 확인할 수 없습니다. 자동 재시도하지 않았습니다. {exc}")
                    else:
                        record(job, "실패", str(exc))
                    stop_batch = True
                    break
                finally:
                    if progress_callback:
                        progress_callback(int((index + 1) * 100 / len(selected)))
                if stop_batch:
                    break
        return {"completed": completed, "jobs": jobs, "submit": submit}


__all__ = ["FruitsPublisher"]
