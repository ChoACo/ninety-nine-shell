from datetime import datetime, timedelta
import pytest
from core.band_jobs import BandJob, KST, load_jobs, save_jobs, product_content


def make_job(tmp_path, count=3):
    photos = []
    for i in range(count):
        path = tmp_path / f"{i}.jpg"
        path.write_bytes(b"test")
        photos.append(str(path))
    when = (datetime.now(KST) + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    return BandJob(photos, "XL 나이키 10.000", when.isoformat())


@pytest.mark.parametrize("count", [2, 11])
def test_reject_invalid_photo_count(tmp_path, count):
    with pytest.raises(ValueError, match="3~10"):
        make_job(tmp_path, count).validate()


def test_reject_past_and_off_grid_times(tmp_path):
    job = make_job(tmp_path)
    job.scheduled_at = (datetime.now(KST) - timedelta(days=1)).replace(minute=0, second=0, microsecond=0).isoformat()
    with pytest.raises(ValueError, match="미래"):
        job.validate()
    job = make_job(tmp_path)
    for minute in (3, 5):
        job = make_job(tmp_path)
        job.scheduled_at = datetime.fromisoformat(job.scheduled_at).replace(minute=minute).isoformat()
        with pytest.raises(ValueError, match="10분"):
            job.validate()


def test_default_schedule_time_is_ten_am_and_selectable(tmp_path):
    from core.band_jobs import earliest_schedule
    default = earliest_schedule(datetime(2026, 10, 10, 9, 19, 59, tzinfo=KST))
    assert (default.hour, default.minute) == (10, 0)
    later = earliest_schedule(datetime(2026, 10, 10, 9, 0, tzinfo=KST), hour=14, minute=30)
    assert (later.hour, later.minute) == (14, 30)
    job = make_job(tmp_path)
    job.scheduled_at = datetime.fromisoformat(job.scheduled_at).replace(hour=14, minute=30).isoformat()
    job.validate()


def test_legacy_five_minute_pending_job_is_rounded_down_on_load(tmp_path):
    job = make_job(tmp_path)
    job.scheduled_at = datetime.fromisoformat(job.scheduled_at).replace(minute=15).isoformat()
    path = tmp_path / "jobs.json"
    save_jobs(path, [job])

    loaded = load_jobs(path)

    assert datetime.fromisoformat(loaded[0].scheduled_at).minute == 10
    assert datetime.fromisoformat(loaded[0].scheduled_at).second == 0


def test_uncertain_saved_job_never_restores_as_pending(tmp_path):
    job = make_job(tmp_path)
    job.status = "저장 중"
    path = tmp_path / "jobs.json"
    save_jobs(path, [job])
    loaded = load_jobs(path)
    assert loaded[0].status == "확인 필요"
    assert loaded[0].photos == job.photos


def test_missing_and_duplicate_photos_block_publish(tmp_path):
    job = make_job(tmp_path)
    job.photos[1] = job.photos[0]
    with pytest.raises(ValueError, match="중복"):
        job.validate()
    job = make_job(tmp_path)
    __import__('pathlib').Path(job.photos[0]).unlink()
    with pytest.raises(ValueError, match="사진을 찾을"):
        job.validate()


def test_product_transfer_keeps_source_intact(tmp_path):
    from core.models import ProductItem
    product = ProductItem(make_job(tmp_path).photos, brand="나이키", size="XL", sale_price=10000)
    assert product_content(product) == "XL 나이키\n10.000"
    assert product.sale_price == 10000
    assert product.brand == "나이키"


def test_queue_capacity_and_other_window_lock(tmp_path):
    from PyQt6.QtWidgets import QApplication
    from ui.band_view import BandView
    app = QApplication.instance() or QApplication([])
    first, second = BandView(), BandView()
    first.session.root.mkdir(parents=True, exist_ok=True)
    assert first._publish_lock.tryLock(0)
    try:
        with pytest.raises(RuntimeError, match="다른 앱 창"):
            second._append([make_job(tmp_path)])
    finally:
        first._publish_lock.unlock()
    first._append([make_job(tmp_path) for _ in range(30)])
    first._append([make_job(tmp_path) for _ in range(35)])
    assert len(load_jobs(first.jobs_path)) == 65
    first.close()
    second.close()
    app.processEvents()
