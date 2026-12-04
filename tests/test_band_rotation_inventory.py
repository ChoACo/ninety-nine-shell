from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from core.band_accounts import BandAccount, BandAccounts
from core.band_inventory import (
    ACTIVE, EXPIRED, SOLD, BandInventoryStore, build_jobs_from_plan,
    compute_item_uid, select_rotation_batch,
)
from core.band_jobs import BandJob, KST, load_jobs, save_jobs
from core.band_session import DEFAULT_BAND_URL


def make_photos(root: Path, tag: str = "item", count: int = 3) -> list[str]:
    paths = []
    for index in range(count):
        path = root / f"{tag}-{index}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"{tag}-photo-{index}".encode())
        paths.append(str(path))
    return paths


def make_job(root: Path, tag: str = "item", *, scheduled: datetime | None = None) -> BandJob:
    return BandJob(
        make_photos(root, tag), "XL 나이키\n10.000",
        (scheduled or datetime(2026, 12, 7, 10, tzinfo=KST)).isoformat(),
        brand="나이키", size="XL", category="점퍼", audience="남성",
        outerwear=True, price=10000,
    )


def add_item(store: BandInventoryStore, root: Path, tag: str, *, exposure=0,
             first=None, last=None, status=ACTIVE):
    job = make_job(root, tag)
    store.sync_job(job)
    if status != ACTIVE:
        store.set_status([job.item_uid], status, "test")
    for index in range(exposure):
        posted = datetime.fromisoformat(last) if last else datetime(2026, 11, 25, 10, tzinfo=KST)
        store.record_posted(job, f"https://www.band.us/band/72376285/post/{tag}-{index}", posted)
    item = store.get(job.item_uid)
    if first:
        with store._lock:
            records = store._read()
            records[job.item_uid].first_posted_at = first
            if last:
                records[job.item_uid].last_posted_at = last
            store._write(records)
        item = store.get(job.item_uid)
    return item, job


def test_item_uid_is_invariant_to_photo_order_and_distinct_per_garment(tmp_path):
    first = make_photos(tmp_path, "first")
    second = make_photos(tmp_path, "second")
    assert compute_item_uid(first) == compute_item_uid(list(reversed(first)))
    assert compute_item_uid(first) != compute_item_uid(second)


def test_inventory_atomic_save_and_posted_history_accumulation(tmp_path):
    store = BandInventoryStore(tmp_path / "band_inventory.json")
    first = datetime(2026, 12, 7, 10, tzinfo=KST)
    second = datetime(2026, 12, 9, 10, tzinfo=KST)
    job = make_job(tmp_path, "history", scheduled=first)
    job2 = make_job(tmp_path, "history", scheduled=second)

    class Session:
        def open(self, *, background=False):
            assert background
        def close(self):
            pass

    class AccountStore:
        root = tmp_path
        def session(self, _account):
            return Session()
        def save(self, _accounts):
            pass

    class Publisher:
        def __init__(self, _session):
            pass
        def run(self, jobs, **kwargs):
            target = next(job for job in jobs if job.status == "대기")
            target.status = "완료"
            target.post_key = f"reserved://default/{target.scheduled_at}"
            kwargs["on_completed"](target)
            return {"completed": 1, "remaining": 30}

    from core.band_batch import BandBatch
    journal = tmp_path / "jobs.json"
    for target in (job, job2):
        batch_jobs = [target]
        save_jobs(journal, batch_jobs)
        BandBatch(AccountStore(), [BandAccount("default", "A")], journal,
                  publisher=Publisher, inventory_store=store).run(batch_jobs, submit=True)
    item = store.get(job.item_uid)
    assert item.first_posted_at == first.isoformat()
    assert item.last_posted_at == second.isoformat()
    assert item.exposure_count == 2
    assert item.post_urls == [f"reserved://default/{first.isoformat()}",
                              f"reserved://default/{second.isoformat()}"]
    payload = json.loads(store.path.read_text(encoding="utf-8"))
    assert payload["items"][job.item_uid]["exposure_count"] == 2
    assert not list(tmp_path.glob("*.tmp"))


def test_auto_expiration_marks_active_items_over_14_days_and_keeps_sold(tmp_path):
    store = BandInventoryStore(tmp_path / "band_inventory.json")
    thirteen, _ = add_item(store, tmp_path, "thirteen", exposure=1,
                           first="2026-11-16T10:00:00+09:00")
    fourteen, _ = add_item(store, tmp_path, "fourteen", exposure=1,
                           first="2026-11-15T10:00:00+09:00")
    sold, _ = add_item(store, tmp_path, "sold", exposure=1,
                       first="2026-11-01T10:00:00+09:00", status=SOLD)
    expired = store.refresh_expirations(datetime(2026, 11, 29, 10, tzinfo=KST))
    assert [item.item_uid for item in expired] == [fourteen.item_uid]
    assert store.get(thirteen.item_uid).status == ACTIVE
    assert store.get(fourteen.item_uid).status == EXPIRED
    assert store.get(sold.item_uid).status == SOLD


def test_rotation_excludes_sold_expired_and_items_expiring_mid_week(tmp_path):
    store = BandInventoryStore(tmp_path / "band_inventory.json")
    start = date(2026, 12, 7)
    first_day = date(2026, 11, 25)  # day 12 on Monday, expires on Wednesday
    edge, _ = add_item(store, tmp_path, "edge", exposure=1,
                       first=f"{first_day.isoformat()}T10:00:00+09:00",
                       last="2026-12-05T10:00:00+09:00")
    sold, _ = add_item(store, tmp_path, "excluded-sold", status=SOLD)
    expired, _ = add_item(store, tmp_path, "excluded-expired", status=EXPIRED)
    plan = select_rotation_batch([edge, sold, expired], start_dt=datetime.combine(start, datetime.min.time()).replace(hour=10, tzinfo=KST),
                                 days_count=5, daily_target=1)
    assert [len(plan.assignments[day]) for day in plan.assignments] == [1, 0, 0, 0, 0]
    assert plan.assignments[start][0].item.item_uid == edge.item_uid


def test_rotation_priority_new_then_oldest_then_expiring_soonest(tmp_path):
    store = BandInventoryStore(tmp_path / "band_inventory.json")
    start = datetime(2026, 12, 7, 10, tzinfo=KST)
    low, _ = add_item(store, tmp_path, "low", exposure=0)
    high, _ = add_item(store, tmp_path, "high", exposure=1,
                       first="2026-11-25T10:00:00+09:00", last="2026-12-05T10:00:00+09:00")
    plan = select_rotation_batch([high, low], start_dt=start, days_count=1, daily_target=1)
    assert plan.assignments[start.date()][0].item.item_uid == low.item_uid

    old, _ = add_item(store, tmp_path, "old", exposure=1,
                      first="2026-11-25T10:00:00+09:00", last="2026-12-03T10:00:00+09:00")
    recent, _ = add_item(store, tmp_path, "recent", exposure=1,
                         first="2026-11-25T10:00:00+09:00", last="2026-12-05T10:00:00+09:00")
    plan = select_rotation_batch([recent, old], start_dt=start, days_count=1, daily_target=1)
    assert plan.assignments[start.date()][0].item.item_uid == old.item_uid

    expiring, _ = add_item(store, tmp_path, "expiring", exposure=1,
                           first="2026-11-25T10:00:00+09:00", last="2026-12-05T10:00:00+09:00")
    less_urgent, _ = add_item(store, tmp_path, "less-urgent", exposure=1,
                              first="2026-12-01T10:00:00+09:00", last="2026-12-05T10:00:00+09:00")
    plan = select_rotation_batch([less_urgent, expiring], start_dt=start, days_count=1, daily_target=1)
    assert plan.assignments[start.date()][0].item.item_uid == expiring.item_uid


def test_rotation_enforces_cooldown_across_consecutive_weekdays_and_weekend_gap(tmp_path):
    store = BandInventoryStore(tmp_path / "band_inventory.json")
    first, _ = add_item(store, tmp_path, "first")
    second, _ = add_item(store, tmp_path, "second")
    monday = datetime(2026, 12, 7, 10, tzinfo=KST)
    plan = select_rotation_batch([first, second], start_dt=monday, days_count=5,
                                 daily_target=1, cooldown_days=2)
    uids = [plan.assignments[day][0].item.item_uid for day in plan.assignments if plan.assignments[day]]
    assert uids[0] == min(first.item_uid, second.item_uid)
    assert uids[1] == max(first.item_uid, second.item_uid)
    assert uids[2] == uids[0]
    assert all(a != b for a, b in zip(uids, uids[1:]))

    friday_item, _ = add_item(store, tmp_path, "friday-only")
    friday = datetime(2026, 12, 4, 10, tzinfo=KST)
    weekend_plan = select_rotation_batch([friday_item], start_dt=friday, days_count=2,
                                         daily_target=1, cooldown_days=2)
    assert [day for day, slots in weekend_plan.assignments.items() if slots] == [
        date(2026, 12, 4), date(2026, 12, 7)
    ]


def test_rotation_shortage_respects_cooldown_and_emits_warning(tmp_path):
    store = BandInventoryStore(tmp_path / "band_inventory.json")
    only, _ = add_item(store, tmp_path, "only")
    plan = select_rotation_batch([only], start_dt=datetime(2026, 12, 7, 10, tzinfo=KST),
                                 days_count=2, daily_target=2, cooldown_days=2)
    assert [len(items) for items in plan.assignments.values()] == [1, 0]
    assert any("1/2벌" in warning for warning in plan.warnings)
    jobs = build_jobs_from_plan(plan)
    assert len(jobs) == 1 and jobs[0].item_uid == only.item_uid


def test_rotation_slot_intervals_support_simultaneous_or_ten_minute_spacing(tmp_path):
    store = BandInventoryStore(tmp_path / "band_inventory.json")
    items = [add_item(store, tmp_path, f"slot-{i}")[0] for i in range(2)]
    start = datetime(2026, 12, 7, 10, tzinfo=KST)
    together = select_rotation_batch(items, start_dt=start, days_count=1, daily_target=2,
                                     slot_interval_minutes=0)
    same_day = next(iter(together.assignments.values()))
    assert [datetime.fromisoformat(slot.scheduled_at).time() for slot in same_day] == [
        datetime(2026, 12, 7, 10, tzinfo=KST).time(),
        datetime(2026, 12, 7, 10, tzinfo=KST).time(),
    ]
    spaced = select_rotation_batch(items, start_dt=start, days_count=1, daily_target=2,
                                   slot_interval_minutes=10)
    slots = next(iter(spaced.assignments.values()))
    assert [datetime.fromisoformat(slot.scheduled_at).minute for slot in slots] == [0, 10]


def _my_posts_html(posts):
    from html import escape

    rows = []
    for post_id, author, body, comment_count in posts:
        counter = (f'<button type="button" class="comment _commentCountBtn">댓글'
                   f'<span class="count">{comment_count}</span></button>'
                   if comment_count else "")
        rows.append(f'''
          <div class="cCard">
            <h1 class="feedTitBand"><a class="tit _linkBandName" href="/band/72376285/post">공동 밴드</a></h1>
            <article class="cContentsCard _postMainWrap">
              <div data-viewname="DPostListItemView">
                <div data-viewname="DPostAuthorView">
                  <div class="postWriterInfoWrap"><a class="text" href="https://band.us/band/72376285/post/{escape(post_id)}">{escape(author)}</a></div>
                </div>
                <div data-viewname="DPostTextView"><div class="postText _postText"><p class="txtBody">{escape(body).replace(chr(10), '<br/>')}</p></div></div>
              </div>
              <div data-viewname="DPostCountView">{counter}<span class="read"><span class="count">99</span></span>
                <button class="commentToggle _commentToggleBtn">댓글 보기</button>
                <button class="_commentMainBtn">댓글쓰기</button>
              </div>
              <div data-viewname="DPostCommentMainView"><div data-viewname="DCommentListCollectionView"></div></div>
            </article>
          </div>''')
    return f'''<main id="content" role="main"><div data-viewname="DMyWritingView">
      <div class="uHeaderWrap"><header class="header"><h1 class="title">내가 쓴 글</h1></header></div>
      <ul class="userPostNav"><li><a href="/my/post" class="navItem _myPostLInk active">게시글</a></li>
      <li><a href="/my/comment" class="navItem _myCommentLink">댓글</a></li></ul>
      <div class="_content"><div data-viewname="DMyPostListView">{''.join(rows)}</div></div>
    </div></main>'''


class _ScannerPage:
    def __init__(self, html):
        self.html = html
        self.url = DEFAULT_BAND_URL
        self.goto_urls = []

    def is_closed(self):
        return False

    def set_default_timeout(self, _timeout):
        pass

    def goto(self, url):
        self.url = url
        self.goto_urls.append(url)

    def content(self):
        return self.html if self.url.endswith("/my/post") else "<main>밴드 메인</main>"

    def locator(self, selector):
        from bs4 import BeautifulSoup

        page = self
        class Locator:
            def __init__(self, css):
                self.css = css
            def _node(self):
                return BeautifulSoup(page.content(), "html.parser").select_one(self.css)
            def wait_for(self, **_kwargs):
                if not self._node():
                    raise TimeoutError(self.css)
            def count(self):
                return len(BeautifulSoup(page.content(), "html.parser").select(self.css))
            def get_attribute(self, name):
                node = self._node()
                return node.get(name) if node else None
            def click(self):
                pass
        return Locator(selector)

    def evaluate(self, *_args, **_kwargs):
        pass

    def wait_for_timeout(self, _timeout):
        pass


def _install_scanner_playwright(monkeypatch, pages_by_endpoint):
    package = ModuleType("playwright")
    sync_api = ModuleType("playwright.sync_api")
    class Playwright:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        @property
        def chromium(self):
            return self
        def connect_over_cdp(self, endpoint):
            page = pages_by_endpoint[endpoint]
            return SimpleNamespace(contexts=[SimpleNamespace(pages=[page], new_page=lambda: page)])
    sync_api.sync_playwright = Playwright
    package.sync_api = sync_api
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)


def _scanner_account_store(tmp_path, monkeypatch, pages):
    sessions = {}
    class Session:
        def __init__(self, endpoint):
            self.endpoint = endpoint
            self.closed = 0
        def open(self, *, background=False):
            assert background
            return {"connected": True, "endpoint": self.endpoint}
        def close(self):
            self.closed += 1
    for endpoint in pages:
        sessions[endpoint] = Session(endpoint)
    _install_scanner_playwright(monkeypatch, pages)
    account_store = SimpleNamespace(
        root=tmp_path,
        session=lambda account: sessions[f"http://127.0.0.1/{account.id}"],
    )
    return account_store, sessions


def test_sold_scanner_marks_commented_my_post_sold_and_prunes_pending_queue(tmp_path, monkeypatch):
    from core.band_sold_scanner import BandSoldScanner, MY_POSTS_URL

    store = BandInventoryStore(tmp_path / "band_inventory.json")
    job = make_job(tmp_path, "commented")
    store.sync_job(job)
    post_url = "https://www.band.us/band/72376285/post/12345"
    store.record_posted(job, post_url, datetime(2026, 11, 28, 10, tzinfo=KST))
    queue_path = tmp_path / "default" / "jobs.json"
    save_jobs(queue_path, [job])
    page = _ScannerPage(_my_posts_html([("12345", "내 계정", job.content, 1)]))
    accounts_store, sessions = _scanner_account_store(
        tmp_path, monkeypatch, {"http://127.0.0.1/default": page}
    )

    result = BandSoldScanner(accounts_store, store).scan(
        [BandAccount("default", "계정 1")], jobs_path=queue_path, max_feed_posts=1,
    )
    assert result["newly_sold_uids"] == [job.item_uid]
    assert store.get(job.item_uid).status == SOLD
    assert load_jobs(queue_path) == []
    assert page.goto_urls[0] == MY_POSTS_URL
    assert sessions["http://127.0.0.1/default"].closed == 1


def test_band_my_posts_dom_snapshot_and_selector_contract():
    from bs4 import BeautifulSoup
    from core import band_sold_scanner as scanner

    sample_posts = [
        (f"sample-{index:03d}", "테스트 판매자", f"샘플 상품 {index}\n1.000",
         2 if index == 1 else 3 if index == 5 else 0)
        for index in range(1, 9)
    ]
    snapshot = f"<!-- URL: {scanner.MY_POSTS_URL} -->\n" + _my_posts_html(sample_posts)
    url = snapshot.splitlines()[0].removeprefix("<!-- URL: ").removesuffix(" -->")
    assert url == scanner.MY_POSTS_URL
    soup = BeautifulSoup(snapshot, "html.parser")
    assert soup.select_one(scanner.MY_WRITING_VIEW_SELECTOR)
    assert soup.select_one(scanner.MY_WRITING_TITLE_SELECTOR).get_text(strip=True) == "내가 쓴 글"
    assert "active" in soup.select_one(scanner.MY_POST_TAB_SELECTOR).get("class", [])
    assert soup.select_one(scanner.MY_POST_LIST_SELECTOR)
    assert soup.select_one(scanner.BAND_NAME_LINK_SELECTOR)
    assert soup.select_one(scanner.POST_ARTICLE_SELECTOR)
    assert soup.select_one(scanner.POST_AUTHOR_LINK_SELECTOR)
    assert soup.select_one(scanner.POST_BODY_TEXT_SELECTOR)
    assert soup.select_one(scanner.COMMENT_COUNT_BTN_SELECTOR)
    assert soup.select_one(scanner.COMMENT_COUNT_VALUE_SELECTOR)
    assert soup.select_one(scanner.COMMENT_TOGGLE_BTN_SELECTOR)
    assert soup.select_one(scanner.COMMENT_COLLECTION_SELECTOR)

    posts = scanner.BandSoldScanner.parse_my_posts_html(snapshot, target_band_id="72376285")
    assert len(posts) == 8
    assert {post.post_url.rsplit("/", 1)[-1] for post in posts} == {
        f"sample-{index:03d}" for index in range(1, 9)
    }
    by_id = {post.post_url.rsplit("/", 1)[-1]: post for post in posts}
    assert by_id["sample-001"].body_text == "샘플 상품 1\n1.000"
    assert by_id["sample-001"].comment_count == 2
    assert by_id["sample-005"].body_text == "샘플 상품 5\n1.000"
    assert by_id["sample-005"].comment_count == 3
    assert all(by_id[post_id].comment_count is None
               for post_id in set(by_id) - {"sample-001", "sample-005"})
    assert scanner.BandSoldScanner.parse_my_posts_html(
        '<article class="cContentsCard _postMainWrap">not the own-posts page</article>'
    ) == []


def test_sold_scanner_ignores_other_seller_identical_post_and_supports_both_accounts(tmp_path, monkeypatch):
    from core.band_sold_scanner import BandSoldScanner, MY_POSTS_URL

    store = BandInventoryStore(tmp_path / "band_inventory.json")
    same_job = make_job(tmp_path, "same-body")
    same_job.content = "XL 나이키\n8.000"
    substring_job = make_job(tmp_path, "substring")
    substring_job.content = "L 나이키\n8.000"
    account2_job = make_job(tmp_path, "account2")
    account2_job.content = "100 폴로\n10.000"
    jobs = [same_job, substring_job, account2_job]
    for index, job in enumerate(jobs):
        store.sync_job(job)
        store.record_posted(job, f"https://www.band.us/band/72376285/post/old{index}",
                            datetime(2026, 11, 28, 10, tzinfo=KST))
    queue_path = tmp_path / "default" / "jobs.json"
    save_jobs(queue_path, jobs)

    account1_page = _ScannerPage(_my_posts_html([
        ("10001", "계정1 닉네임", same_job.content, 0),
    ]))
    account2_page = _ScannerPage(_my_posts_html([
        ("20002", "계정2 닉네임", account2_job.content, 2),
    ]))
    pages = {
        "http://127.0.0.1/default": account1_page,
        "http://127.0.0.1/slot2": account2_page,
    }
    accounts_store, _sessions = _scanner_account_store(tmp_path, monkeypatch, pages)
    accounts = [BandAccount("default", "계정 1"), BandAccount("slot2", "계정 2")]
    scanner = BandSoldScanner(accounts_store, store)

    first = scanner.scan(accounts, jobs_path=queue_path, max_feed_posts=10)
    assert first["newly_sold_uids"] == [account2_job.item_uid]
    assert store.get(same_job.item_uid).status == ACTIVE
    assert store.get(substring_job.item_uid).status == ACTIVE
    assert store.get(account2_job.item_uid).status == SOLD
    assert account1_page.goto_urls[0] == account2_page.goto_urls[0] == MY_POSTS_URL
    # A commented identical post in the shared feed is never visited or parsed.
    assert all("/band/72376285/post/99999" not in url
               for url in account1_page.goto_urls + account2_page.goto_urls)

    account1_page.html = _my_posts_html([("10001", "계정1 닉네임", same_job.content, 1)])
    second = scanner.scan([accounts[0]], jobs_path=queue_path, max_feed_posts=10)
    assert second["newly_sold_uids"] == [same_job.item_uid]
    assert store.get(same_job.item_uid).status == SOLD
    assert store.get(substring_job.item_uid).status == ACTIVE


def test_sold_scanner_my_posts_fallback_navigation_and_unlogged_isolation():
    from core.band_sold_scanner import BandSoldScanner, MY_POSTS_URL

    class Locator:
        def __init__(self, page, selector):
            self.page, self.selector = page, selector
        def wait_for(self, **_kwargs):
            if self.selector == "my-view" and not self.page.ready:
                raise TimeoutError()
            if self.selector == "my-list" and not self.page.ready:
                raise TimeoutError()
        def count(self):
            return 0
        def click(self):
            self.page.ready = True

    class FallbackPage:
        def __init__(self, logged_in):
            self.logged_in = logged_in
            self.ready = False
            self.url = ""
        def goto(self, url):
            self.url = url
            if url == MY_POSTS_URL:
                self.ready = False
        def locator(self, selector):
            return Locator(self, "my-view" if "DMyWritingView" in selector else "my-list")
        def content(self):
            return _my_posts_html([]) if self.ready else "<main>not my posts</main>"
        def get_by_role(self, role, **_kwargs):
            page = self
            class Role:
                first = None
                def __init__(self):
                    self.first = self
                def wait_for(self, **_kwargs):
                    if not page.logged_in:
                        raise TimeoutError()
                def count(self):
                    return 1 if page.logged_in else 0
                def click(self):
                    if role == "button":
                        page.ready = True
                def get_by_role(self, nested_role, **_kwargs):
                    return RoleFor(nested_role)
            class RoleFor:
                def __init__(self, nested_role):
                    self.nested_role = nested_role
                    self.first = self
                def wait_for(self, **_kwargs):
                    if not page.logged_in:
                        raise TimeoutError()
                def count(self):
                    return 1 if page.logged_in else 0
                def click(self):
                    if self.nested_role == "button":
                        page.ready = True
            return Role()

    assert BandSoldScanner._open_my_posts_page(FallbackPage(True))
    assert not BandSoldScanner._open_my_posts_page(FallbackPage(False))


def test_ui_manual_sold_and_expired_toggle_updates_inventory_and_queue(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication, QMessageBox
    from ui.band_view import BandView

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "question", lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
    view = BandView()
    view.jobs_path = tmp_path / "jobs.json"
    view.inventory_store = BandInventoryStore(tmp_path / "band_inventory.json")
    job = make_job(tmp_path, "manual")
    view._append([job], validate=False)
    view.queue_list.setCurrentRow(0)
    view._set_selected_inventory_status(SOLD)
    assert view.jobs == []
    assert view.inventory_store.get(job.item_uid).status == SOLD

    another = make_job(tmp_path, "manual-expire")
    view._append([another], validate=False)
    view.queue_list.setCurrentRow(0)
    view._set_selected_inventory_status(EXPIRED)
    assert view.jobs == []
    assert view.inventory_store.get(another.item_uid).status == EXPIRED
    view.close()
    app.processEvents()
