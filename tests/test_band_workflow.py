from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import json

import pytest
from PIL import Image

from core.band_jobs import BandJob, KST, earliest_schedule, band_price, listing_text, save_jobs, load_jobs
from core.band_accounts import BandAccounts, BandAccount
from core.band_batch import BandBatch, archive_completed
from core.band_catalog import BandCatalog


@pytest.mark.parametrize("hour,minute,second,day", [(9,19,59,10),(9,20,0,10),(9,20,1,11),(10,0,0,11),(23,59,59,11)])
def test_schedule_cutoff(hour, minute, second, day):
    now = datetime(2026,10,10,hour,minute,second,tzinfo=KST)
    assert earliest_schedule(now) == datetime(2026,10,day,10,tzinfo=KST)


@pytest.mark.parametrize("audience,outer,price", [("남성",False,8000),("남성",True,10000),
    ("여성",False,5000),("여성",True,7000),("아동",False,5000),("아동",True,7000)])
def test_prices_and_two_line_copy(audience, outer, price):
    assert band_price(audience,outer) == price
    assert listing_text("XL", "나이키", price) == f"XL 나이키\n{price//1000}.000"


def photos(tmp_path):
    paths = []
    for index in range(3):
        path = tmp_path / f"{index}.jpg"
        Image.new("RGB", (50,50), (index*50,120,20)).save(path)
        paths.append(str(path))
    return paths


def jobs(tmp_path, count):
    images = photos(tmp_path)
    return [BandJob(images[:], f"XL 나이키\n10.000", earliest_schedule().isoformat()) for _ in range(count)]


def test_small_analysis_uses_cache_and_preset_price_without_gender_analysis(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only-secret")
    calls = []
    def transport(url, headers, payload, timeout):
        calls.append(payload)
        return {"choices":[{"message":{"content": json.dumps({"brand":"나이키", "size":"XL",
            "category":"점퍼", "audience":"공용", "outerwear":True})}}]}
    catalog = BandCatalog(tmp_path / "cache", transport=transport)
    images = photos(tmp_path)
    result = catalog.analyze(images)
    assert catalog.analyze(images) == result
    assert len(calls) == 1
    assert calls[0]["max_tokens"] == 350
    assert 'audience' not in result
    assert set(calls[0]['response_format']['json_schema']['schema']['properties']) == {'brand', 'size', 'size_evidence', 'category'}
    job = jobs(tmp_path,1)[0]
    catalog.apply(job,result)
    assert not job.analysis_required
    assert job.content == 'XL 나이키\n10.000'
    assert "확인 필요" not in job.content


def test_folder_over_30_keeps_every_group_including_bad_photo_count(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only-secret")
    images = photos(tmp_path)
    products = [SimpleNamespace(image_paths=images[:]) for _ in range(36)]
    products.append(SimpleNamespace(image_paths=images[:2]))
    catalog = BandCatalog(tmp_path / "cache", grouping=lambda *a,**kw: SimpleNamespace(products=products))
    monkeypatch.setattr(catalog, "analyze", lambda *a,**kw: {"brand":"나이키", "size":"XL", "category":"티셔츠", "audience":"남성", "outerwear":False})
    result = catalog.classify_folder(tmp_path)
    assert len(result["catalog_jobs"]) == 37
    assert result["catalog_jobs"][0].content == "XL 나이키\n8.000"
    assert result["catalog_jobs"][-1].analysis_required
    assert len(result["catalog_jobs"][-1].photos) == 2


class FakeSession:
    def __init__(self, root, capacity):
        self.root, self.capacity = root, capacity
        self.opened = self.closed = 0
    def open(self, *, background=False):
        assert background
        self.opened += 1
    def close(self):
        self.closed += 1


def test_account_rotation_removes_completed_one_by_one_and_keeps_overflow(tmp_path, monkeypatch):
    store = BandAccounts(tmp_path / "profiles")
    accounts = [BandAccount("default", "A"), BandAccount("a"*32,"B")]
    sessions = [FakeSession(tmp_path/"a",2), FakeSession(tmp_path/"b",3)]
    monkeypatch.setattr(store,"session",lambda account: sessions[accounts.index(account)])
    journal = tmp_path / "queue.json"
    items = jobs(tmp_path, 38)
    source = items[0].photos[:]
    save_jobs(journal,items)
    observed = []
    class Publisher:
        def __init__(self,session): self.session=session
        def run(self, queue, **kwargs):
            selected = [j for j in queue if j.status == "대기"]
            assert len(selected) <= 30
            for job in selected[:self.session.capacity]:
                job.status = "완료"
                save_jobs(journal,queue)
                kwargs["on_completed"](job)
                observed.append(len(load_jobs(journal)))
            return {"completed":self.session.capacity,"capacity_full":True,"remaining":0}
    result = BandBatch(store,accounts,journal,publisher=Publisher).run(items)
    assert result["completed"] == 5
    assert len(items) == 33
    assert observed == [37,36,35,34,33]
    assert all(j.status == "대기" for j in items)
    assert len(json.loads((tmp_path/"completed.json").read_text(encoding="utf-8"))) == 5
    assert all(Path(path).exists() for path in source)
    assert all(s.opened == s.closed == 1 for s in sessions)


def test_uncertain_submit_stops_all_accounts_and_closes_browser(tmp_path, monkeypatch):
    store = BandAccounts(tmp_path/"profiles")
    accounts = [BandAccount("default","A"),BandAccount("a"*32,"B")]
    sessions = [FakeSession(tmp_path/"a",30), FakeSession(tmp_path/"b",30)]
    monkeypatch.setattr(store,"session",lambda account: sessions[accounts.index(account)])
    journal = tmp_path/"jobs.json"
    items = jobs(tmp_path,31)
    class Publisher:
        def __init__(self,session): pass
        def run(self,queue,**kwargs):
            queue[0].status="확인 필요"
            return {"completed":0}
    result = BandBatch(store,accounts,journal,publisher=Publisher).run(items)
    assert result["completed"] == 0
    assert items[0].status == "확인 필요"
    assert sessions[0].closed == 1
    assert sessions[1].opened == 0
    assert len(load_jobs(journal)) == 31


def test_crash_recovery_restores_excluded_and_archives_verified_only(tmp_path):
    items = jobs(tmp_path,4)
    for job,status in zip(items,["완료","이번 계정 제외","저장 중","대기"]): job.status=status
    journal = tmp_path/"jobs.json"
    save_jobs(journal,items)
    restored = archive_completed(journal,load_jobs(journal))
    assert [j.status for j in restored] == ["대기","확인 필요","대기"]
    assert len(archive_completed(journal,restored)) == 3
    assert len(json.loads((tmp_path/"completed.json").read_text(encoding="utf-8"))) == 1


def test_account_profiles_are_stable_and_distinct(tmp_path):
    store = BandAccounts(tmp_path)
    accounts = store.load()
    assert [account.id for account in accounts] == ["default", "slot2"]
    assert [account.name for account in accounts] == ["계정 1", "계정 2"]
    assert store.session(accounts[0]).profile != store.session(accounts[1]).profile

    legacy_id = "a" * 32
    store.path.write_text(json.dumps([
        {"id": "default", "name": "기존 계정"},
        {"id": legacy_id, "name": "보조 계정"},
        {"id": "another-old-id", "name": "무시 계정"},
    ]), encoding="utf-8")
    loaded = store.load()
    assert [account.id for account in loaded] == ["default", legacy_id]
    assert loaded[0].name == "계정 1"
    assert store.session(loaded[1]).profile == store.root / legacy_id / "chrome-profile"


def test_date_rollover_keeps_unsaved_form_edits(tmp_path, monkeypatch):
    from datetime import timedelta
    from PyQt6.QtWidgets import QApplication
    from ui import band_view
    app = QApplication.instance() or QApplication([])
    view = band_view.BandView()
    item = jobs(tmp_path,1)[0]
    view._append([item])
    view.brand_edit.setText("아직 저장하지 않은 브랜드")
    view.content_edit.setPlainText("작성 중인 문구")
    later = datetime.fromisoformat(item.scheduled_at) + timedelta(days=1)
    monkeypatch.setattr(band_view,"earliest_schedule",lambda: later)
    view._refresh_date()
    assert view.jobs[0].scheduled_at == later.isoformat()
    assert view.brand_edit.text() == "아직 저장하지 않은 브랜드"
    assert view.content_edit.toPlainText() == "작성 중인 문구"
    assert load_jobs(view.jobs_path)[0].scheduled_at == later.isoformat()
    view.close()
    app.processEvents()


def test_folder_load_shows_photos_without_ai_and_bulk_button_exists(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from ui.band_view import BandView
    app = QApplication.instance() or QApplication([])
    view = BandView()
    images = photos(tmp_path)
    monkeypatch.setattr(view.catalog, "classify_folder", lambda *a,**kw: pytest.fail("Loading should not call AI"))
    view._load_folder(tmp_path)
    assert len(view.source_photos) == 3
    assert view.photos_list.count() == 3
    assert "3장" in view.folder_label.text()
    assert view.analyze_all_button.text() == "전체 상품 AI 분석"
    restored = BandView()
    assert restored.source_folder == str(tmp_path.resolve())
    assert restored.photos_list.count() == 3
    view.close()
    restored.close()
    app.processEvents()


def test_classification_can_finish_before_product_analysis(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only-secret")
    catalog = BandCatalog(tmp_path / "cache", grouping=lambda *a,**kw: SimpleNamespace(products=[SimpleNamespace(image_paths=photos(tmp_path))]))
    monkeypatch.setattr(catalog, "analyze", lambda *a,**kw: pytest.fail("Classification must not analyze products"))
    result = catalog.classify_folder(tmp_path, analyze_products=False)
    assert len(result["catalog_jobs"]) == 1
    assert result["catalog_jobs"][0].analysis_required


def test_bulk_analysis_persists_each_product_and_preserves_manual_values(tmp_path, monkeypatch):
    catalog = BandCatalog(tmp_path / "cache")
    items = jobs(tmp_path, 3)
    items[0].size = "수동 XL"
    items[0].manual_fields = ["size"]
    calls = []
    def analyze(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("test API failure")
        return {"brand":"나이키","size":"M","category":"점퍼","audience":"남성","outerwear":True}
    monkeypatch.setattr(catalog, "analyze", analyze)
    journal = tmp_path / "jobs.json"
    result = catalog.analyze_queue(items, journal)
    saved = load_jobs(journal)
    assert result["analyzed_count"] == 2
    assert saved[0].size == "수동 XL"
    assert saved[0].content == "수동 XL 나이키\n10.000"
    assert "test API failure" in saved[1].detail
    assert saved[2].brand == "나이키"


def test_padding_luxury_custom_price_and_account_removal(tmp_path):
    from core.catalog_normalization import is_luxury_brand
    from core.band_jobs import job_price

    # 1. 명품 브랜드 판별 및 패딩/명품 가격 합산 검증
    assert is_luxury_brand("버버리 / BURBERRY")
    assert is_luxury_brand("몽클레르")
    assert not is_luxury_brand("나이키")
    assert band_price("남성", True, padding=True, luxury=False) == 13000
    assert band_price("여성", True, padding=True, luxury=True) == 25000

    # 2. 개별 수동 가격 보호 검증
    images = photos(tmp_path)
    job = BandJob(images[:], "", earliest_schedule().isoformat(), brand="버버리", size="L", category="패딩", audience="남성", price=35000, manual_fields=["price"])
    BandCatalog.apply(job, {"brand": "버버리", "size": "L", "category": "패딩"})
    assert job.price == 35000
    assert job_price(job) == 35000
    assert job.content == "L 버버리\n35.000"

    # 3. 슬롯 초기화는 예약 작업을 보존하고 Chrome 로그인 프로필만 삭제한다.
    store = BandAccounts(tmp_path / "accounts")
    accounts = store.load()
    profile_dir = store.session(accounts[0]).profile
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "Local State").write_text("profile", encoding="utf-8")
    jobs_path = store.root / "default" / "jobs.json"
    jobs_path.parent.mkdir(parents=True, exist_ok=True)
    jobs_path.write_text("[]", encoding="utf-8")
    store.reset_slot(accounts, "default")
    assert [a.id for a in store.load()] == ["default", "slot2"]
    assert jobs_path.is_file()
    assert not profile_dir.exists()


def test_band_view_exposes_merge_split_delete_and_time_selection(tmp_path):
    from PyQt6.QtWidgets import QApplication
    from ui.band_view import BandView

    app = QApplication.instance() or QApplication([])
    view = BandView()
    assert not view.merge_button.isHidden()
    assert not view.split_button.isHidden()
    assert not view.remove_button.isHidden()
    assert hasattr(view, "delete_shortcut")
    assert hasattr(view, "time_combo")
    assert view.time_combo.count() == 144
    assert {view.time_combo.itemData(i)[1] for i in range(view.time_combo.count())} == {0, 10, 20, 30, 40, 50}
    assert view._selected_hour_minute() == (10, 0)
    assert view.account_combo.count() == 2
    assert [account.id for account in view.accounts] == ["default", "slot2"]
    assert hasattr(view, "reserved_box") and hasattr(view, "reserved_list")
    assert not view.prepare_button.isHidden()
    assert view.audience_chips.button_for("남성") is not None
    assert view.default_audience_chips
    view.accounts_store.save = lambda _accounts: None
    view._result({"inspection_results": [{
        "account_id": "default", "account_name": "계정 1", "logged_in": True,
        "reserved_count": 1, "remaining": 29,
        "reserved_posts": [{"scheduled_at": "11월 28일 오전 12:00 예약", "summary": "나이키 상품"}],
        "checked_at": "2026-11-27 10:30",
    }]})
    rendered = [view.reserved_list.item(i).text() for i in range(view.reserved_list.count())]
    assert any("예약 1/30" in line for line in rendered)
    assert any("나이키 상품" in line for line in rendered)
    view.close()
    app.processEvents()


def test_price_table_edit_updates_waiting_jobs_and_persists(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication, QDialog, QSpinBox
    from ui import band_view

    app = QApplication.instance() or QApplication([])
    view = band_view.BandView()
    item = jobs(tmp_path, 1)[0]
    item.audience = "남성"
    item.size = "XL"
    item.brand = "나이키"
    view._append([item])
    assert view.jobs[0].price == 8_000

    def accept_with_new_prices(dialog):
        for spin in dialog.findChildren(QSpinBox):
            spin.setValue(spin.value() + 1_000)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", accept_with_new_prices)
    view._edit_price_table()

    saved = load_jobs(view.jobs_path, price_table=view.catalog.price_table)
    assert view.catalog.price_table["남성"] == 9_000
    assert saved[0].price == 9_000
    assert saved[0].content == "XL 나이키\n9.000"
    view.close()
    app.processEvents()


def test_individual_schedule_times_survive_refresh_and_publish(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from ui import band_view

    app = QApplication.instance() or QApplication([])
    view = band_view.BandView()
    items = jobs(tmp_path, 2)
    base = datetime.fromisoformat(items[0].scheduled_at).astimezone(KST)
    items[0].scheduled_at = base.isoformat()
    items[1].scheduled_at = (base + timedelta(hours=6)).isoformat()
    expected = [items[0].scheduled_at, items[1].scheduled_at]
    view._append(items)

    view.time_combo.setCurrentIndex(view._time_index(11, 0))
    app.processEvents()
    assert [job.scheduled_at for job in view.jobs] == expected

    monkeypatch.setattr(
        view, "_apply_date", lambda: pytest.fail("publish must not bulk-apply the UI date")
    )
    monkeypatch.setattr(view, "_save_selected", lambda: True)
    started: list[str] = []

    def fake_run(function, task_name="밴드 작업"):
        started.append(task_name)
        view._publish_lock.unlock()

    monkeypatch.setattr(view, "_run", fake_run)
    view._publish(True)

    assert started == ["계정별 예약 등록"]
    assert [job.scheduled_at for job in view.jobs] == expected
    view.close()
    app.processEvents()


def test_earliest_schedule_skips_midnight_inside_the_40_minute_buffer():
    now = datetime(2026, 10, 10, 23, 30, tzinfo=KST)
    assert earliest_schedule(now, hour=0, minute=0) == datetime(
        2026, 10, 12, 0, 0, tzinfo=KST
    )
