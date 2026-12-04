from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
import sys

import pytest
from bs4 import BeautifulSoup
from openpyxl import load_workbook
from PIL import Image

import core.bunjang_publisher as publisher_module
from core.bunjang_publisher import (
    BunjangPublisher,
    GRID_ROWS_SELECTOR,
    IMAGE_BATCH_LIMIT,
    archive_bunjang_completed,
    load_bunjang_jobs,
    save_bunjang_jobs,
)
from core.models import ImageType, ProductImage, ProductItem
from core.bunjang_session import DEFAULT_BUNJANG_URL


ROOT = Path(__file__).parents[1]


def _photo(path: Path, *, fmt: str | None = None, color=(30, 90, 150)) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (32, 24), color)
    image.save(path, format=fmt)
    return str(path.resolve())


def _product(paths: list[str], *, title="테스트 상품") -> ProductItem:
    product = ProductItem(
        image_paths=[], title=title, seo_title=title, brand="테스트 브랜드",
        category="남성의류 패딩/다운", size="L", sale_price=15_000,
        description="상품의 상태와 소재를 확인할 수 있는 테스트 설명입니다.",
        condition="사용감 적음", hashtags=["테스트", "패딩"],
    )
    product.set_images([
        ProductImage(path, ImageType.FRONT if index == 0 else ImageType.DETAIL)
        for index, path in enumerate(paths)
    ])
    product.representative_image = product.image_paths[0] if product.image_paths else ""
    return product


def test_dom_snapshot_contains_every_publisher_control_and_grid_contract():
    # Synthetic markup keeps the selector contract test independent of captured
    # seller pages, which can contain private product and account information.
    bulk = BeautifulSoup('''
        <header><h3>상품 일괄등록</h3></header>
        <label>엑셀 업로드<input type="file" accept=".xlsx"></label>
        <button>이미지 통합 업로드</button><button>전체 상품 등록</button>
        <div class="ht_master"><table class="htCore"><tbody>
          <tr role="row">
            <td aria-colindex="2">샘플 상품</td>
            <td aria-colindex="4"><button>샘플</button></td>
            <td aria-colindex="5">샘플 정보</td>
          </tr>
        </tbody></table></div>
        <button class="css-o20oxp">다음 페이지</button>
    ''', "html.parser")
    popup = BeautifulSoup('''
        <h1>이미지 통합 업로드</h1>
        <label>사진추가<input type="file" multiple accept="image/jpeg,image/png,image/gif"></label>
        <p>한 번에 500장까지 사진 첨부가 가능합니다.</p>
    ''', "html.parser")

    assert bulk.select_one("header h3").get_text(strip=True) == "상품 일괄등록"
    excel_input = bulk.select_one('label input[type="file"][accept=".xlsx"]')
    assert excel_input is not None and "엑셀 업로드" in excel_input.parent.get_text()
    assert bulk.find("button", string="이미지 통합 업로드") is not None
    assert bulk.find("button", string="전체 상품 등록") is not None
    assert bulk.select_one(GRID_ROWS_SELECTOR) is not None
    assert bulk.select_one('.ht_master table.htCore tbody tr td[aria-colindex="2"]') is not None
    assert bulk.select_one('.ht_master table.htCore tbody tr td[aria-colindex="4"] button') is not None
    assert bulk.select_one('.ht_master table.htCore tbody tr td[aria-colindex="5"]') is not None
    assert bulk.select_one(publisher_module.NEXT_PAGE_SELECTOR) is not None
    assert popup.select_one("h1").get_text(strip=True) == "이미지 통합 업로드"
    photo_input = popup.select_one('label input[type="file"][multiple]')
    assert photo_input is not None and "사진추가" in photo_input.parent.get_text()
    assert photo_input.get("accept") == "image/jpeg,image/png,image/gif"
    assert "500장" in popup.get_text()


def test_bunjang_session_uses_live_seller_upload_url():
    assert DEFAULT_BUNJANG_URL == "https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload"


def test_staging_limits_photos_converts_webp_and_matches_excel_ah_names(tmp_path):
    originals = []
    for index in range(13):
        suffix = ".webp" if index == 0 else ".jpg"
        originals.append(_photo(tmp_path / f"original-{index:02d}{suffix}", fmt="WEBP" if suffix == ".webp" else "JPEG"))
    studio = _photo(tmp_path / "front_studio.webp", fmt="WEBP", color=(200, 40, 60))
    product = _product(originals)
    publisher = BunjangPublisher(output_root=tmp_path / "prepared")

    bundle = publisher._stage_upload_bundle([product], studio_mapping={originals[0]: studio})

    assert len(bundle.image_paths) == 12  # official bulk DOM cap
    assert all(path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png"} for path in bundle.image_paths)
    assert all(not path.stem.casefold().endswith("_studio") for path in bundle.image_paths)
    assert Path(originals[0]).is_file() and Path(studio).is_file()
    assert Path(originals[0]).name == "original-00.webp"
    workbook = load_workbook(bundle.excel_path, read_only=True, data_only=True)
    try:
        value = workbook.active.cell(6, 34).value
    finally:
        workbook.close()
    assert value == ", ".join(path.name for path in bundle.image_paths)
    assert set(path.name for path in bundle.image_paths) == set(path.name for path in bundle.root.joinpath("images").iterdir())


def test_oversized_png_is_reencoded_as_jpeg_under_configured_test_limit(tmp_path, monkeypatch):
    source = tmp_path / "large.png"
    source.parent.mkdir(parents=True, exist_ok=True)
    Image.effect_noise((256, 256), 100).convert("RGB").save(source, format="PNG")
    monkeypatch.setattr(publisher_module, "IMAGE_MAX_BYTES", 900)
    output = tmp_path / "staged.png"

    result = BunjangPublisher._stage_image(source, output)

    assert result.suffix == ".jpg"
    assert result.stat().st_size <= 900


def test_image_chunks_are_exactly_500_plus_remainder(tmp_path):
    paths = [tmp_path / f"{index}.jpg" for index in range(1007)]
    for path in paths:
        path.touch()
    chunks = BunjangPublisher._image_chunks(paths)
    assert [len(chunk) for chunk in chunks] == [500, 500, 7]
    assert IMAGE_BATCH_LIMIT == 500
    assert [path for chunk in chunks for path in chunk] == paths


def test_image_chunks_split_under_500_files_by_total_size(tmp_path):
    paths = [tmp_path / f"large-{index}.jpg" for index in range(6)]
    for path in paths:
        with path.open("wb") as stream:
            stream.truncate(10 * 1024 * 1024)

    chunks = BunjangPublisher._image_chunks(paths)

    assert [len(chunk) for chunk in chunks] == [3, 3]
    assert [path for chunk in chunks for path in chunk] == paths
    assert all(sum(path.stat().st_size for path in chunk) <= 35 * 1024 * 1024 for chunk in chunks)


def test_staged_studio_products_have_exact_excel_ah_filename_sets(tmp_path):
    products = []
    studio_mapping = {}
    for product_index in range(3):
        original = _photo(tmp_path / f"product-{product_index}" / f"IMG_{1001 + product_index}.jpg")
        detail = _photo(tmp_path / f"product-{product_index}" / f"detail-{product_index}.jpg")
        studio = _photo(
            tmp_path / f"studio" / f"IMG_{1001 + product_index}_studio.jpg",
            color=(200, 40 + product_index, 60),
        )
        product = _product([original, detail], title=f"스튜디오 상품 {product_index}")
        products.append(product)
        studio_mapping[original] = studio

    bundle = BunjangPublisher(output_root=tmp_path / "prepared")._stage_upload_bundle(
        products, studio_mapping=studio_mapping,
    )

    workbook = load_workbook(bundle.excel_path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        staged_names = {path.name for path in (bundle.root / "images").iterdir() if path.is_file()}
        workbook_names = set()
        for row_number, product in enumerate(bundle.products, start=6):
            names = [name.strip() for name in sheet.cell(row_number, 34).value.split(",") if name.strip()]
            expected_names = {Path(image.path).name for image in product.images}
            assert names
            assert set(names) == expected_names
            assert product.main_image in {image.path for image in product.images}
            assert all(Path(image.path).parent == bundle.root / "images" for image in product.images)
            workbook_names.update(names)
        assert workbook_names == staged_names
        assert "IMG_1001.jpg" in staged_names
    finally:
        workbook.close()


class _FakeCell:
    def __init__(self, text="", *, upload=False):
        self.text = text
        self.upload = upload

    def inner_text(self):
        return self.text

    def locator(self, _selector):
        return _FakeUploadButtons(self.upload)

    def filter(self, **_kwargs):
        return _FakeUploadButtons(self.upload)


class _FakeUploadButtons:
    def __init__(self, exists):
        self.exists = exists

    def filter(self, has_text=None):
        return self

    def count(self):
        return int(self.exists)


class _FakeRow:
    def __init__(self, title, status="가능", *, error=False, image_upload=False):
        self.title, self.status = title, status
        self.error, self.image_upload = error, image_upload

    def locator(self, selector):
        if 'aria-colindex="5"' in selector:
            return _FakeCell(self.title)
        if 'aria-colindex="2"' in selector:
            return _FakeCell(self.status)
        if 'aria-colindex="4"' in selector:
            return _FakeCell(upload=self.image_upload)
        raise AssertionError(f"Unexpected captured-grid selector: {selector}")

    def get_attribute(self, name):
        return "error-highlighted" if name == "class" and self.error else ""


class _FakeRows:
    def __init__(self, page):
        self.page = page

    def count(self):
        return len(self.page.rows)

    def nth(self, index):
        return self.page.rows[index]


class _FakeCounter:
    def __init__(self, page):
        self.page = page

    def count(self):
        return 1

    def inner_text(self):
        return f"총 {self.page.total}개 중"


class _FakeFilteredCounter:
    def __init__(self, page):
        self.page = page

    def filter(self, **_kwargs):
        return _FakeCounter(self.page)


class _FakeDisabledPager:
    def count(self):
        return 1

    def is_disabled(self):
        return True


class _FakePopupInput:
    def __init__(self, popup):
        self.popup = popup

    def set_input_files(self, files):
        self.popup.page.uploaded_images.extend(files)
        self.popup.closed = True


class _FakePopup:
    def __init__(self, page):
        self.page = page
        self.url = "https://seller.bunjang.co.kr/proshop/feature/mass-upload/image-upload?from=after-excel"
        self.closed = False

    def on(self, *_args):
        return None

    def get_by_role(self, role, *, name=None, exact=None):
        assert role == "heading" and name == "이미지 통합 업로드" and exact is True
        return _FakeReadyLocator()

    def locator(self, selector):
        assert selector == 'label:has-text("사진추가") input[type="file"][multiple]'
        return _FakePopupInput(self)

    def is_closed(self):
        return self.closed

    def wait_for_timeout(self, _milliseconds):
        return None


class _FakePopupWait:
    def __init__(self, page):
        self.page = page
        self.value = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.value = self.page.pending_popup
        return False


class _FakeExcelInput:
    def __init__(self, page):
        self.page = page

    def set_input_files(self, path):
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            sheet = workbook.active
            titles = [sheet.cell(row, 1).value for row in range(6, sheet.max_row + 1)
                      if sheet.cell(row, 1).value]
        finally:
            workbook.close()
        self.page.rows = [
            _FakeRow(str(title), self.page.initial_row_status,
                     error=self.page.initial_error, image_upload=self.page.initial_image_unmatched)
            for title in titles
        ]
        self.page.total = len(self.page.rows)
        self.page.excel_uploaded = True
        if self.page.auto_popup_after_excel:
            self.page.pending_popup = _FakePopup(self.page)
            if self.page.context is not None:
                self.page.context.pages.append(self.page.pending_popup)


class _FakeReadyLocator:
    def wait_for(self, **_kwargs):
        return None


class _FakeAction:
    def __init__(self, page, name):
        self.page, self.name = page, name

    def wait_for(self, **_kwargs):
        return None

    def click(self):
        if self.name == "이미지 통합 업로드":
            self.page.pending_popup = _FakePopup(self.page)
            self.page.image_button_clicks += 1
            if self.page.context is not None:
                self.page.context.pages.append(self.page.pending_popup)
        elif self.name == "전체 상품 등록":
            self.page.register_clicked = True
            if self.page.clear_queue_on_register:
                self.page.rows = []
                self.page.total = 0

    def is_enabled(self):
        return True


class _FakePage:
    def __init__(self, *, existing=0, status="가능", error=False, unmatched=False,
                 clear_queue=True, auto_popup_after_excel=True):
        self.url = DEFAULT_BUNJANG_URL
        self.rows = [_FakeRow(f"기존 상품 {index + 1}") for index in range(existing)]
        self.total = existing
        self.initial_row_status = status
        self.initial_error = error
        self.initial_image_unmatched = unmatched
        self.clear_queue_on_register = clear_queue
        self.pending_popup = None
        self.auto_popup_after_excel = auto_popup_after_excel
        self.context = None
        self.image_button_clicks = 0
        self.uploaded_images = []
        self.register_clicked = False
        self.excel_uploaded = False
        self.handlers = {}

    def on(self, event, callback):
        self.handlers[event] = callback

    def set_default_timeout(self, _value):
        return None

    def goto(self, url):
        assert url == DEFAULT_BUNJANG_URL
        self.url = url

    def get_by_role(self, role, *, name=None, exact=None):
        if role == "heading":
            assert name == "상품 일괄등록" and exact is True
            return _FakeReadyLocator()
        if role == "button":
            return _FakeAction(self, name)
        raise AssertionError(f"Unexpected role query: {role} {name}")

    def locator(self, selector, **_kwargs):
        if selector == GRID_ROWS_SELECTOR:
            return _FakeRows(self)
        if selector == 'p':
            return _FakeFilteredCounter(self)
        if selector == "span":
            return _FakeReadyLocator()
        if selector == 'label:has-text("엑셀 업로드") input[type="file"][accept=".xlsx"]':
            return _FakeExcelInput(self)
        if selector == publisher_module.NEXT_PAGE_SELECTOR:
            return _FakeDisabledPager()
        raise AssertionError(f"Unexpected page selector: {selector}")

    def expect_popup(self, **_kwargs):
        return _FakePopupWait(self)

    def wait_for_timeout(self, _milliseconds):
        return None

    def screenshot(self, *, path, full_page=False):
        assert full_page
        Path(path).write_bytes(b"mock screenshot")


class _FakeContext:
    def __init__(self, page):
        self.pages = [page]
        page.context = self

    def new_page(self):
        raise AssertionError("Expected publisher to reuse the seller page")


class _FakeBrowser:
    def __init__(self, context):
        self.contexts = [context]


class _FakePlaywrightManager:
    def __init__(self, page):
        self.page = page
        self.chromium = SimpleNamespace(connect_over_cdp=lambda _endpoint: _FakeBrowser(_FakeContext(page)))

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeSession:
    def __init__(self, root, page):
        self.root = root
        self.page = page

    def status(self):
        return {"connected": True, "endpoint": "http://127.0.0.1:9222"}


@pytest.fixture
def mock_playwright(monkeypatch):
    pages = []
    sync_api = ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: _FakePlaywrightManager(pages[-1])
    package = ModuleType("playwright")
    package.__path__ = []
    package.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    return pages


def _install_page(mock_playwright, **kwargs):
    page = _FakePage(**kwargs)
    mock_playwright.append(page)
    return page


def test_submit_false_uploads_and_verifies_but_never_registers(tmp_path, monkeypatch, mock_playwright):
    photo = _photo(tmp_path / "front.jpg")
    product = _product([photo])
    page = _install_page(mock_playwright)
    publisher = BunjangPublisher(_FakeSession(tmp_path / "session", page), tmp_path / "prepared")

    result = publisher.run([product], submit=False)

    assert page.excel_uploaded
    assert len(page.uploaded_images) == 1
    assert page.image_button_clicks == 0
    assert page.register_clicked is False
    assert result["ready_count"] == 1
    assert result["preview_path"].is_file()
    assert load_bunjang_jobs(publisher.jobs_path)[0].status == "준비 완료"


def test_image_button_is_clicked_only_when_excel_did_not_open_popup(tmp_path, mock_playwright):
    page = _install_page(mock_playwright, auto_popup_after_excel=False)
    product = _product([_photo(tmp_path / "front.jpg")])
    publisher = BunjangPublisher(_FakeSession(tmp_path / "session", page), tmp_path / "prepared")

    publisher.run([product], submit=False)

    assert page.excel_uploaded
    assert page.image_button_clicks == 1
    assert len(page.uploaded_images) == 1


def test_stale_queue_is_rejected_before_excel_upload(tmp_path, mock_playwright):
    page = _install_page(mock_playwright, existing=1)
    product = _product([_photo(tmp_path / "front.jpg")])
    publisher = BunjangPublisher(_FakeSession(tmp_path / "session", page), tmp_path / "prepared")

    with pytest.raises(RuntimeError, match="기존 번개장터 등록 대기"):
        publisher.run([product], submit=True)

    assert not page.excel_uploaded
    assert not page.register_clicked


@pytest.mark.parametrize(
    ("status", "error", "unmatched"),
    [("불가능", False, False), ("가능", True, False), ("가능", False, True)],
)
def test_unready_grid_row_fails_closed_before_register(tmp_path, mock_playwright, status, error, unmatched):
    page = _install_page(mock_playwright, status=status, error=error, unmatched=unmatched)
    product = _product([_photo(tmp_path / "front.jpg")])
    publisher = BunjangPublisher(_FakeSession(tmp_path / "session", page), tmp_path / "prepared")

    with pytest.raises(RuntimeError, match="검수 실패"):
        publisher.run([product], submit=True)

    assert not page.register_clicked
    assert load_bunjang_jobs(publisher.jobs_path)[0].status == "실패"


def test_submit_true_registers_only_after_ready_and_archives_verified_empty_queue(tmp_path, mock_playwright):
    page = _install_page(mock_playwright)
    product = _product([_photo(tmp_path / "front.jpg")])
    publisher = BunjangPublisher(_FakeSession(tmp_path / "session", page), tmp_path / "prepared")

    result = publisher.run([product], submit=True)

    assert page.register_clicked
    assert result["completed"] == 1
    assert load_bunjang_jobs(publisher.jobs_path) == []
    archive = publisher.jobs_path.with_name("completed.json")
    assert archive.is_file()
    assert "완료" in archive.read_text(encoding="utf-8")


def test_submit_uncertain_outcome_is_journaled_without_retry(tmp_path, monkeypatch, mock_playwright):
    page = _install_page(mock_playwright, clear_queue=False)
    product = _product([_photo(tmp_path / "front.jpg")])
    publisher = BunjangPublisher(_FakeSession(tmp_path / "session", page), tmp_path / "prepared")
    monkeypatch.setattr(publisher, "_wait_for_empty_queue", lambda *_args, **_kwargs: False)

    with pytest.raises(RuntimeError, match="대기 목록이 비워지지 않았습니다"):
        publisher.run([product], submit=True)

    jobs = load_bunjang_jobs(publisher.jobs_path)
    assert page.register_clicked
    assert len(jobs) == 1 and jobs[0].status == "확인 필요"
    assert "자동 재시도하지 않았습니다" in jobs[0].detail


def test_interrupted_saving_job_recovers_as_review_required(tmp_path):
    path = tmp_path / "jobs.json"
    from core.bunjang_publisher import BunjangJob

    save_bunjang_jobs(path, [BunjangJob("p1", "상품", "b1", status="저장 중")])
    recovered = load_bunjang_jobs(path)

    assert recovered[0].status == "확인 필요"
    assert "확인" in recovered[0].detail


def test_unresolved_previous_submit_blocks_new_batch_before_upload(tmp_path, mock_playwright):
    from core.bunjang_publisher import BunjangJob

    page = _install_page(mock_playwright)
    session = _FakeSession(tmp_path / "session", page)
    publisher = BunjangPublisher(session, tmp_path / "prepared")
    publisher.jobs_path.parent.mkdir(parents=True, exist_ok=True)
    save_bunjang_jobs(publisher.jobs_path, [BunjangJob("old", "이전 상품", "old-batch", status="확인 필요")])
    product = _product([_photo(tmp_path / "front.jpg")])

    with pytest.raises(RuntimeError, match="이전 번개장터 제출 결과"):
        publisher.run([product], submit=True)

    assert not page.excel_uploaded
    assert not page.register_clicked


def test_completed_jobs_archive_atomically_and_keep_unresolved_jobs(tmp_path):
    from core.bunjang_publisher import BunjangJob

    path = tmp_path / "jobs.json"
    completed = BunjangJob("p1", "등록상품", "batch", status="완료")
    unresolved = BunjangJob("p2", "미확인상품", "batch", status="확인 필요")
    save_bunjang_jobs(path, [completed, unresolved])

    remaining = archive_bunjang_completed(path, [completed, unresolved])

    assert [job.id for job in remaining] == [unresolved.id]
    assert [job.id for job in load_bunjang_jobs(path)] == [unresolved.id]
    assert (tmp_path / "completed.json").is_file()
