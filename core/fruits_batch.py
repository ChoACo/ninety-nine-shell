"""Sequential FruitsFamily queue execution and durable completion archive."""
from __future__ import annotations

import json
import random
import time
from dataclasses import asdict
from pathlib import Path

from core.fruits_jobs import save_fruits_jobs
from core.fruits_publisher import FruitsPublisher


def archive_completed(path: Path, jobs):
    completed = [job for job in jobs if job.status == "완료"]
    if not completed:
        return jobs
    archive = path.parent / "completed.json"
    old = json.loads(archive.read_text(encoding="utf-8")) if archive.exists() else []
    seen = {item.get("id") for item in old}
    old.extend(asdict(job) for job in completed if job.id not in seen)
    temporary = archive.with_suffix(archive.suffix + ".tmp")
    temporary.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(archive)
    remaining = [job for job in jobs if job.status != "완료"]
    save_fruits_jobs(path, remaining)
    return remaining


class FruitsBatch:
    def __init__(self, accounts_store, accounts, journal: Path, *, publisher=FruitsPublisher,
                 delay_seconds: float = 8, jitter=(0, 7), sleep=None, random_uniform=None):
        self.store, self.accounts, self.journal = accounts_store, accounts, Path(journal)
        self.publisher = publisher
        self.delay_seconds = max(0.0, float(delay_seconds))
        self.jitter = jitter
        self.sleep = sleep or time.sleep
        self.random_uniform = random_uniform or random.uniform

    def _wait_between_products(self, cancel_token) -> bool:
        delay = (self.delay_seconds + self.random_uniform(float(self.jitter[0]), float(self.jitter[1]))) if self.delay_seconds else 0
        elapsed = 0.0
        while elapsed < delay:
            if cancel_token and cancel_token.is_cancelled:
                return False
            step = min(0.2, delay - elapsed)
            self.sleep(step)
            elapsed += step
        return not (cancel_token and cancel_token.is_cancelled)

    def run(self, jobs, *, submit=True, selected_id=None, account_id=None,
            cancel_token=None, progress_callback=None, job_ids=None, log_callback=None):
        jobs[:] = archive_completed(self.journal, jobs)
        allowed_ids = set(job_ids) if job_ids is not None else None
        eligible = [job for job in jobs if job.status == "대기"
                    and (allowed_ids is None or job.id in allowed_ids)
                    and (submit or job.id == selected_id)]
        if not eligible:
            return {"jobs": jobs, "completed": 0, "submit": submit, "messages": []}
        if not submit:
            eligible = eligible[:1]
        account = next((item for item in self.accounts if item.id == account_id), None)
        if account is None:
            account = next((item for item in self.accounts if item.enabled), None)
        if account is None or not account.enabled:
            raise RuntimeError("사용 가능한 후루츠패밀리 계정이 없습니다.")

        session = self.store.session(account)
        completed = 0
        messages = []
        try:
            session.open()
            for index, job in enumerate(eligible):
                if cancel_token and cancel_token.is_cancelled:
                    break
                try:
                    job.validate()
                except Exception as exc:
                    job.status, job.detail = "실패", str(exc)
                    messages.append(f"{job.title}: {exc}")
                    save_fruits_jobs(self.journal, jobs)
                    if not submit or index == len(eligible) - 1:
                        break
                    if not self._wait_between_products(cancel_token):
                        break
                    continue
                # Publish one at a time so the inter-item delay is cancellable
                # and each submit boundary is journaled before the next begins.
                result = self.publisher(session).run(
                    jobs, submit=submit, journal=self.journal, journal_jobs=jobs,
                    job_ids={job.id},
                    cancel_token=cancel_token,
                    log_callback=log_callback,
                    progress_callback=(lambda pct, i=index: progress_callback(
                        int((i * 100 + pct) / max(1, len(eligible)))
                    )) if progress_callback else None,
                )
                jobs[:] = result.get("jobs", jobs)
                completed += int(result.get("completed", 0))
                if job.status in {"실패", "확인 필요"}:
                    messages.append(f"{job.title}: {job.detail}")
                    # The result of an attempted registration is ambiguous; do
                    # not touch subsequent listings after a failure.
                    break
                if job.status == "완료":
                    jobs[:] = archive_completed(self.journal, jobs)
                elif not submit:
                    break
                if submit and index < len(eligible) - 1:
                    if not self._wait_between_products(cancel_token):
                        break
        except Exception as exc:
            messages.append(str(exc))
            # Preserve the pre-submit error on the current waiting job.
            current = next((job for job in eligible if job.status == "대기"), None)
            if current:
                current.status = "실패"
                current.detail = str(exc)
        finally:
            save_fruits_jobs(self.journal, jobs)
            # Leave the dedicated browser visible for previews and failed or
            # ambiguous submissions. Close it only after every requested live
            # submission has a positively confirmed completion.
            if (submit and eligible and all(job.status == "완료" for job in eligible)
                    and not (cancel_token and cancel_token.is_cancelled)):
                close_session = getattr(session, "close", None)
                if callable(close_session):
                    try:
                        close_session()
                    except Exception as exc:
                        messages.append(f"후루츠 전용 크롬 종료 실패: {exc}")
                        if log_callback:
                            log_callback(f"[후루츠] 전용 크롬 종료 실패: {exc}")
        return {"jobs": jobs, "completed": completed, "submit": submit, "messages": messages}


__all__ = ["FruitsBatch", "archive_completed"]
