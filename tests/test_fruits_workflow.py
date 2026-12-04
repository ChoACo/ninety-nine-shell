from pathlib import Path

import pytest

from core.fruits_jobs import FruitsJob, load_fruits_jobs, save_fruits_jobs
from core.fruits_mapper import _category, _color_id, _size, map_product_to_fruits, resolve_fruits_photos
from core.fruits_batch import FruitsBatch
from core.fruits_publisher import FruitsPublisher
from core.fruits_session import DEFAULT_FRUITS_URL, FruitsAccounts, FruitsSession
from core.models import ImageType, ProductImage, ProductItem


def product_with_photos(tmp_path, count=2, **kwargs):
    paths = []
    for index in range(count):
        path = tmp_path / f"{index}.jpg"
        path.write_bytes(b"image")
        paths.append(str(path))
    product = ProductItem(image_paths=paths, **kwargs)
    if count:
        product.set_images([
            ProductImage(path=path, image_type=ImageType.FRONT if index == 1 else ImageType.ETC)
            for index, path in enumerate(paths)
        ])
    return product


def test_mapper_converts_product_fields_and_measurements(tmp_path):
    product = product_with_photos(
        tmp_path, 2, title="빈티지 패딩", category="패딩", gender_target="MEN",
        size="Free", condition="거의 새것", color="블랙",
        estimated_measurements={"어깨너비": 46, "총장": 68},
        description="상태 좋은 상품입니다.", sale_price=12000,
    )

    mapped = map_product_to_fruits(product)

    assert mapped["gender"] == "남성"
    assert mapped["category"] == "아우터"
    assert mapped["subcategory"] == "패딩"
    assert mapped["size"] == "OS"
    assert mapped["condition"] == "아주 좋은 상태"
    assert mapped["color_id"] == 1
    assert mapped["measurements"] == {"shoulder": 46, "length": 68}
    assert mapped["price"] == 12000
    assert mapped["review_required"] is False


@pytest.mark.parametrize(("raw", "expected"), [
    ("EU 44", "XS"), ("EU 46", "S"), ("EU 48", "M"), ("EU 50", "L"),
    ("EU 52", "XL"), ("EU 54", "XXL"), ("EU 56", "3XL"),
    ("85", "S"), ("90", "S"), ("95", "M"), ("100", "L"), ("105", "XL"),
    ("110", "XXL"), ("L (100)", "L"), ("M/95", "M"), ("EU 48", "M"),
    ("95(M)", "M"),
])
def test_fruits_size_normalizes_real_world_labels(raw, expected):
    assert _size(raw, category="아우터", gender="남성")[0] == expected


def test_fruits_accessories_title_fallback_and_color_aliases(tmp_path):
    product = product_with_photos(
        tmp_path, title="", seo_title="[L/100] 버버리 노바체크 캐시미어 머플러 샌드베이지",
        category="기타", gender_target="UNISEX", size="확인 필요", color="",
        brand="버버리", condition="사용감 적음", description="캐시미어 머플러입니다.",
    )
    mapped = map_product_to_fruits(product)
    assert (mapped["category"], mapped["subcategory"]) == ("액세서리", "머플러/장갑/스카프")
    assert mapped["color_id"] == 3
    assert mapped["size"] == "L"


def test_fruits_color_masks_brand_and_keeps_trailing_dom_space():
    product = ProductItem(image_paths=[], brand="블랙야크", seo_title="스카이블루 바람막이", color="")
    assert _color_id(product)[0] == 18
    jersey = ProductItem(image_paths=[], category="아우터", title="져지")
    category, subcategory, _ = _category(jersey, "남성")
    assert category == "아우터"
    assert subcategory == "져지 "


def test_fruits_recovers_category_size_and_color_from_seo_title(tmp_path):
    product = product_with_photos(
        tmp_path, title="", seo_title="[48] 우영미 백로고 후드집업 차콜그레이",
        category="", gender_target="MEN", size="확인 필요", color="",
        condition="사용감 적음",
    )
    mapped = map_product_to_fruits(product)
    assert mapped["gender"] == "남성"
    assert (mapped["category"], mapped["subcategory"]) == ("아우터", "후드집업")
    assert mapped["size"] == "M"
    assert mapped["color_id"] == 20


def test_mapper_enforces_title_and_description_boundaries(tmp_path):
    product = product_with_photos(
        tmp_path, title="제목" * 81, category="니트", gender_target="WOMEN",
        size="2XL", condition="중고", color="네이비", description="설명" * 1300,
    )
    mapped = map_product_to_fruits(product)
    assert len(mapped["title"]) == 80
    assert len(mapped["description"]) == 2500
    assert mapped["size"] == "XXL"
    assert mapped["review_required"] is True


def test_mapper_blocks_kids_instead_of_guessing_gender(tmp_path):
    product = product_with_photos(
        tmp_path, gender_target="KIDS", category="니트", size="M",
        condition="중고", color="블랙",
    )
    mapped = map_product_to_fruits(product)
    assert mapped["gender"] == ""
    assert mapped["review_required"] is True
    assert any("아동" in reason for reason in mapped["review_reasons"])


def test_studio_photo_priority_and_original_fallback(tmp_path):
    product = product_with_photos(tmp_path, 3, category="셔츠")
    originals = product.image_paths
    studio = tmp_path / "studio-front.jpg"
    studio.write_bytes(b"studio")
    missing_studio = tmp_path / "missing-studio.jpg"
    mapping = {originals[1]: str(studio), originals[2]: str(missing_studio)}

    photos = resolve_fruits_photos(product, mapping)

    assert photos == [str(studio.resolve()), originals[0], originals[2]]


def test_mapper_limits_resolved_photos_to_ten(tmp_path):
    product = product_with_photos(tmp_path, 12, category="티셔츠")
    assert len(resolve_fruits_photos(product)) == 10
    assert map_product_to_fruits(product)["review_required"] is True


def valid_job(tmp_path):
    photo = tmp_path / "photo.jpg"
    photo.write_bytes(b"image")
    return FruitsJob(
        photos=[str(photo)], title="상품", description="설명", gender="남성",
        category="아우터", subcategory="패딩", size="M", condition="새상품", color_id=1,
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [("title", "상품" * 81, "80자"), ("description", "설명" * 1251, "2500자")],
)
def test_job_validates_text_boundaries(tmp_path, field, value, message):
    job = valid_job(tmp_path)
    setattr(job, field, value)
    with pytest.raises(ValueError, match=message):
        job.validate()


def test_job_allows_eighty_character_title_and_2500_character_description(tmp_path):
    job = valid_job(tmp_path)
    job.title = "가" * 80
    job.description = "나" * 2500
    job.validate()


def test_job_rejects_more_than_ten_photos(tmp_path):
    job = valid_job(tmp_path)
    job.photos = [job.photos[0]] * 11
    with pytest.raises(ValueError, match="1~10"):
        job.validate()


def test_job_rejects_review_required_item(tmp_path):
    job = valid_job(tmp_path)
    job.review_required = True
    job.review_reasons = ["성별 확인"]
    with pytest.raises(ValueError, match="검토 필요"):
        job.validate()


def test_job_journal_save_and_interrupted_job_recovery(tmp_path):
    job = valid_job(tmp_path)
    job.status = "저장 중"
    path = tmp_path / "fruits" / "jobs.json"

    save_fruits_jobs(path, [job])
    recovered = load_fruits_jobs(path)

    assert len(recovered) == 1
    assert recovered[0].status == "확인 필요"
    assert "중단" in recovered[0].detail
    assert not path.with_suffix(path.suffix + ".tmp").exists()


def test_job_journal_missing_file_is_empty(tmp_path):
    assert load_fruits_jobs(tmp_path / "absent.json") == []


def test_fruits_session_uses_account_specific_profile_and_reuses_owned_chrome(tmp_path, monkeypatch):
    session = FruitsSession(tmp_path / "account-id")
    assert session.profile == tmp_path / "account-id" / "chrome-profile"
    session.profile.mkdir(parents=True)
    (session.profile / "DevToolsActivePort").write_text("12345\n/devtools/browser/owned")
    monkeypatch.setattr(session, "_read", lambda port, route: {
        "webSocketDebuggerUrl": "ws://127.0.0.1:12345/devtools/browser/owned"
    } if route == "/json/version" else [
        {"type": "page", "id": "fruits", "url": DEFAULT_FRUITS_URL}
    ])
    monkeypatch.setattr(session, "chrome_path", lambda: (_ for _ in ()).throw(AssertionError("duplicate Chrome")))

    assert session.open()["target_ready"] is True


def test_fruits_accounts_store_accounts_and_isolate_sessions(tmp_path):
    accounts = FruitsAccounts(tmp_path / "fruits")
    loaded = accounts.load()
    account = accounts.add(loaded, "second")

    reloaded = accounts.load()
    assert [item.name for item in reloaded] == ["기존 계정", "second"]
    assert accounts.session(account).profile == tmp_path / "fruits" / account.id / "chrome-profile"


class FakeFruitsSession:
    def __init__(self, root):
        self.root = root
        self.open_count = 0

    def open(self):
        self.open_count += 1
        return {"connected": True}


class FakeFruitsStore:
    def __init__(self, session):
        self._session = session

    def session(self, _account):
        return self._session


def fruits_queue_jobs(tmp_path, count=2):
    jobs = []
    for index in range(count):
        image = tmp_path / f"queue-{index}.jpg"
        image.write_bytes(b"photo")
        jobs.append(FruitsJob(
            photos=[str(image)], title=f"상품 {index}", gender="남성", category="아우터",
            subcategory="패딩", size="M", condition="새상품", color_id=1,
        ))
    return jobs


class RecordingPublisher:
    order = []
    failure = False

    def __init__(self, _session):
        pass

    def run(self, jobs, *, job_ids, journal, journal_jobs, **_kwargs):
        selected = next(job for job in jobs if job.id in job_ids)
        self.order.append(selected.title)
        if self.failure:
            selected.status = "확인 필요"
            selected.detail = "제출 결과 미확인"
            save_fruits_jobs(journal, journal_jobs)
            return {"jobs": jobs, "completed": 0}
        selected.status = "완료"
        save_fruits_jobs(journal, journal_jobs)
        return {"jobs": jobs, "completed": 1}


def test_fruits_batch_runs_sequentially_delays_and_archives(tmp_path):
    from core.fruits_session import FruitsAccount

    RecordingPublisher.order = []
    session = FakeFruitsSession(tmp_path)
    jobs = fruits_queue_jobs(tmp_path)
    journal = tmp_path / "queue.json"
    sleeps = []
    batch = FruitsBatch(
        FakeFruitsStore(session), [FruitsAccount("default", "main")], journal,
        publisher=RecordingPublisher, delay_seconds=0.4, jitter=(0, 0),
        sleep=sleeps.append, random_uniform=lambda _low, _high: 0,
    )

    result = batch.run(jobs, submit=True)

    assert result["completed"] == 2
    assert RecordingPublisher.order == ["상품 0", "상품 1"]
    assert sum(sleeps) == pytest.approx(0.4)
    assert all(duration <= 0.2 for duration in sleeps)
    assert jobs == []
    import json
    assert len(json.loads((tmp_path / "completed.json").read_text(encoding="utf-8"))) == 2


def test_fruits_batch_job_id_filter_does_not_publish_unselected_queue_entries(tmp_path):
    from core.fruits_session import FruitsAccount

    RecordingPublisher.order = []
    RecordingPublisher.failure = False
    jobs = fruits_queue_jobs(tmp_path, 3)
    target = jobs[1]
    result = FruitsBatch(
        FakeFruitsStore(FakeFruitsSession(tmp_path)),
        [FruitsAccount("default", "main")],
        tmp_path / "filtered-queue.json",
        publisher=RecordingPublisher,
        delay_seconds=0,
    ).run(jobs, submit=True, job_ids={target.id})

    assert result["completed"] == 1
    assert RecordingPublisher.order == [target.title]
    assert [job.title for job in jobs] == ["상품 0", "상품 2"]


def test_fruits_batch_delay_is_cancellable_and_preserves_remaining_queue(tmp_path):
    from core.fruits_session import FruitsAccount
    from core.workers import CancellationToken

    RecordingPublisher.order = []
    session = FakeFruitsSession(tmp_path)
    jobs = fruits_queue_jobs(tmp_path)
    token = CancellationToken()
    sleeps = []

    def sleep_step(duration):
        sleeps.append(duration)
        token.cancel()

    batch = FruitsBatch(
        FakeFruitsStore(session), [FruitsAccount("default", "main")], tmp_path / "queue.json",
        publisher=RecordingPublisher, delay_seconds=2, jitter=(0, 0), sleep=sleep_step,
        random_uniform=lambda _low, _high: 0,
    )
    result = batch.run(jobs, submit=True, cancel_token=token)

    assert result["completed"] == 1
    assert len(RecordingPublisher.order) == 1
    assert len(jobs) == 1 and jobs[0].title == "상품 1"
    assert sleeps == [0.2]


def test_fruits_batch_quarantines_uncertain_publish_and_stops_queue(tmp_path):
    from core.fruits_session import FruitsAccount

    RecordingPublisher.order = []
    RecordingPublisher.failure = True
    jobs = fruits_queue_jobs(tmp_path)
    try:
        result = FruitsBatch(
            FakeFruitsStore(FakeFruitsSession(tmp_path)), [FruitsAccount("default", "main")],
            tmp_path / "queue.json", publisher=RecordingPublisher, delay_seconds=0,
        ).run(jobs, submit=True)
    finally:
        RecordingPublisher.failure = False

    assert result["completed"] == 0
    assert jobs[0].status == "확인 필요"
    assert jobs[1].status == "대기"
    assert RecordingPublisher.order == ["상품 0"]


def test_custom_radio_click_centers_label_and_retries_with_force():
    class Option:
        checked = False

        def wait_for(self, **kwargs):
            assert kwargs == {"state": "attached", "timeout": 8000}

        def is_checked(self, **kwargs):
            assert kwargs == {"timeout": 8000}
            return self.checked

    option = Option()

    class Label:
        def __init__(self):
            self.clicks = []
            self.evaluations = []

        def wait_for(self, **kwargs):
            assert kwargs == {"state": "visible", "timeout": 8000}

        def evaluate(self, expression):
            self.evaluations.append(expression)

        def click(self, **kwargs):
            self.clicks.append(kwargs)
            if not kwargs.get("force"):
                raise RuntimeError("상단 고정 헤더에 가려짐")
            option.checked = True

    label = Label()

    class Page:
        def locator(self, selector):
            return option if selector.startswith("input[") else label

    FruitsPublisher._click_radio_option(Page(), "gender", "남성")

    assert label.evaluations == ["el => el.scrollIntoView({block: 'center'})"]
    assert label.clicks == [{"timeout": 8000}, {"timeout": 8000, "force": True}]
    assert option.checked


def test_fruits_publisher_preview_never_clicks_upload_and_keeps_tab(tmp_path, monkeypatch):
    import sys
    import re
    import types

    class MockLocator:
        def __init__(self, page, selector):
            self.page, self.selector = page, selector
            self.value = ""
            self.checked = False

        def wait_for(self, **_kwargs):
            return None

        def set_input_files(self, _files):
            return None

        def fill(self, value, **_kwargs):
            self.value = str(value)
            self.page.events.append(("fill", self.selector, str(value)))

        def input_value(self, **_kwargs):
            if self.selector == 'input[name="subcategory_id"]':
                return self.page.subcategory_id
            if self.selector == 'input[name="size_value_id"]':
                return self.page.size_id
            return self.value

        def check(self):
            self.checked = True
            self._set_checked(True)

        def uncheck(self):
            self.checked = False
            self._set_checked(False)

        def is_checked(self, **_kwargs):
            key = self._selection_key()
            return self.page.checked.get(key, self.checked)

        def _selection_key(self):
            match = re.search(r'input\[name="([^"]+)"\](?:\[value="([^"]*)"\])?', self.selector)
            return (match.group(1), match.group(2) if match else None) if match else (self.selector, None)

        def _set_checked(self, checked):
            name, value = self._selection_key()
            self.page.checked[(name, value)] = checked
            if name == "subCategory":
                self.page.subcategory_id = "subcat-actual"
            if name == "size":
                self.page.size_id = "size-actual"

        def evaluate(self, expression):
            self.page.events.append(("evaluate", self.selector, expression))
            if "el.click()" in expression:
                name, value = self._selection_key()
                current = self.page.checked.get((name, value), False)
                self._set_checked(not current if name == "isNegotiable" else True)

        def dispatch_event(self, _event):
            return None

        def all(self):
            return []

        def count(self):
            return 0

        def click(self, **_kwargs):
            self.page.events.append(("click", self.selector))
            if self.selector == "button.UploadHeader-upload-button":
                self.page.upload_clicked = True
            elif self.selector.startswith("label:has(input["):
                name, value = self._selection_key()
                current = self.page.checked.get((name, value), False)
                self._set_checked(not current if name == "isNegotiable" else True)

        def is_visible(self):
            return True

    class MockPage:
        def __init__(self):
            self.url = DEFAULT_FRUITS_URL
            self.subcategory_id = ""
            self.size_id = ""
            self.upload_clicked = False
            self.screenshots = []
            self.events = []
            self.checked = {}

        def set_default_timeout(self, _timeout):
            self.default_timeout = _timeout

        def goto(self, url):
            self.url = url

        def locator(self, selector):
            return MockLocator(self, selector)

        def get_by_role(self, *_args, **_kwargs):
            return MockLocator(self, "missing-brand-option")

        def get_by_text(self, *_args, **_kwargs):
            return MockLocator(self, "missing-brand-text")

        def wait_for_function(self, *_args, **_kwargs):
            return None

        def screenshot(self, *, path):
            self.screenshots.append(path)

    page = MockPage()

    class BrowserContext:
        def new_page(self):
            return page

    class Browser:
        contexts = [BrowserContext()]

    class PlaywrightContext:
        class Chromium:
            def connect_over_cdp(self, _endpoint):
                return Browser()

        chromium = Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    playwright_package = types.ModuleType("playwright")
    playwright_sync_api = types.ModuleType("playwright.sync_api")
    playwright_sync_api.sync_playwright = PlaywrightContext
    monkeypatch.setitem(sys.modules, "playwright", playwright_package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", playwright_sync_api)

    job = fruits_queue_jobs(tmp_path, 1)[0]
    job.brand_search_query = "Kark Heymon"
    job.brand_candidates = ["Kark Heymon"]
    job.shipping_fee = 3000
    job.shipping_fee_island = 6000
    job.price = 45000
    session = FakeFruitsSession(tmp_path)
    session.status = lambda: {"connected": True, "endpoint": "http://127.0.0.1:1"}
    logs = []
    result = FruitsPublisher(session).run(
        [job], submit=False, journal=tmp_path / "journal.json", log_callback=logs.append,
    )

    assert result["completed"] == 1
    assert page.default_timeout == 8000
    assert page.upload_clicked is False
    assert len(page.screenshots) == 1
    assert Path(page.screenshots[0]).name == f"prepare-preview-{job.id}.png"
    assert job.status == "대기"
    assert "브랜드 검색 결과를 선택하지 못했습니다." in job.detail
    assert any("브랜드 선택 경고" in message for message in logs)
    assert any("성별(남성) 선택 시작" in message for message in logs)
    assert any("설명 입력 완료" in message for message in logs)
    assert any("네고(불가) 설정 완료" in message for message in logs)
    fills = [(event[1], event[2]) for event in page.events if event[0] == "fill"]
    brand_index = next(i for i, (selector, _value) in enumerate(fills)
                       if selector == ".ProductBrandInfo-searchContainer input.form-input")
    for selector, expected in (("input[name=\"shipping_fee\"]", "3000"),
                               ("input[name=\"shipping_fee_island\"]", "6000"),
                               ("#price", "45000")):
        field_index = next(i for i, (actual, value) in enumerate(fills)
                           if actual == selector and value == expected)
        assert field_index < brand_index


def test_main_window_has_two_workspaces_and_fruits_is_integrated(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication, QTreeWidgetItem
    from ui.main_window import MainWindow, ROLE_PRODUCT_ID

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_restore_workspace", lambda self: None)
    window = MainWindow()
    product = ProductItem(image_paths=[], title="후루츠 대상", analysis_source="분석 완료")
    window._products[product.id] = product
    top = QTreeWidgetItem(["상품"])
    top.setData(0, ROLE_PRODUCT_ID, product.id)
    window.product_tree.addTopLevelItem(top)
    top.setSelected(True)
    window._studio_images = {"source": "studio"}
    window._save_form_to_current = lambda: None
    imported = []
    window.fruits_view.add_products = lambda products, mapping: imported.append((products, mapping)) or 1

    window.set_program(2)
    assert window.program_stack.count() == 2
    assert window.program_stack.currentWidget() is window.bunjang_page
    assert window.windowTitle() == "Ninety-Nine Seller · 통합 마켓 등록"
    window._import_fruits_products(False)

    assert imported == [([product], {"source": "studio"})]
    window.close()
    app.processEvents()
