import json
import time
from types import SimpleNamespace

from PIL import Image
from PyQt6.QtWidgets import QApplication, QPushButton

from core.band_catalog import BandCatalog
from core.band_jobs import BandJob, earliest_schedule, load_jobs, listing_text
from core.models import ProductItem, ImageType
from core.workspace_state import _product_payload


def sample(tmp_path):
    paths = []
    for index in range(3):
        path = tmp_path / f'photo-{index}.jpg'
        Image.new('RGB', (40,40)).save(path)
        paths.append(str(path))
    product = ProductItem(paths)
    product.images[0].image_type = ImageType.FRONT
    product.images[2].image_type = ImageType.TAG
    return product


def test_light_analysis_makes_one_fact_call_and_never_uses_market_or_full_analysis(tmp_path, monkeypatch):
    from core.ai_routing import RoutedOpenRouterProvider
    from core.scraper import MarketPriceScraper
    import pytest
    monkeypatch.setattr(MarketPriceScraper, 'estimate', lambda *a,**k: pytest.fail('No market search in BAND'))
    monkeypatch.setattr(RoutedOpenRouterProvider, 'analyze', lambda *a,**k: pytest.fail('No full analysis in BAND'))
    requests = []
    def transport(url, headers, payload, timeout):
        requests.append(payload)
        return {'choices':[{'message':{'content':json.dumps(dict(brand='나이키',size='XL',category='점퍼',audience='남성',outerwear=True))}}]}
    product = sample(tmp_path)
    job = BandJob(product.image_paths, '', earliest_schedule().isoformat(), analysis_required=True,
                  size='수동 XL',manual_fields=['size'],catalog_data=_product_payload(product))
    catalog = BandCatalog(tmp_path/'cache',transport=transport,credentials_provider=lambda:('test-key','auto'))
    catalog.analyze_job(job)
    assert len(requests) == 1 and requests[0]['max_tokens'] == 350
    assert set(requests[0]['response_format']['json_schema']['schema']['properties']) == {'brand', 'size', 'size_evidence', 'category'}
    assert job.size == '수동 XL' and job.content == '수동 XL 나이키\n10.000'
    assert 'recommended_price' not in job.catalog_data['fields']
    assert job.catalog_data['images'][2]['image_type'] == 'TAG'
    catalog.analyze_job(job)
    assert len(requests) == 1
    catalog.analyze_job(job,force=True)
    assert len(requests) == 2


def test_folder_preparation_groups_analyzes_writes_copy_and_checkpoints_without_duplicates(tmp_path, monkeypatch):
    product = sample(tmp_path)
    observed = []
    catalog = BandCatalog(tmp_path/'cache',credentials_provider=lambda:('test-key','auto'),
        grouping=lambda *a,**k: SimpleNamespace(products=[product],classifications=[]))
    def analyze(photos, **kwargs):
        observed.append(photos)
        return dict(brand='나이키',size='XL',category='점퍼',audience='남성',outerwear=True)
    monkeypatch.setattr(catalog,'analyze',analyze)
    messages = []
    journal = tmp_path/'jobs.json'
    result = catalog.prepare_folder(tmp_path,[],journal,log_callback=messages.append)
    assert result['analyzed_count'] == 1 and result['new_count'] == 1
    saved = load_jobs(journal)
    assert saved[0].content == 'XL 나이키\n10.000' and not saved[0].analysis_required
    assert any('그룹핑 완료' in message for message in messages)
    again = catalog.prepare_folder(tmp_path,saved,journal)
    assert again['new_count'] == 0 and len(again['analyzed_jobs']) == 1
    assert len(observed) == 1


def test_cancellation_keeps_grouped_queue_and_finished_analysis(tmp_path, monkeypatch):
    from core.workers import CancellationToken
    product = sample(tmp_path)
    token = CancellationToken()
    catalog = BandCatalog(tmp_path/'cache')
    jobs = [BandJob(product.image_paths,'',earliest_schedule().isoformat(),analysis_required=True) for _ in range(2)]
    def analyze(*args,**kwargs):
        token.cancel()
        return dict(brand='나이키',size='XL',category='점퍼',audience='남성',outerwear=True)
    monkeypatch.setattr(catalog,'analyze',analyze)
    result = catalog.analyze_queue(jobs,tmp_path/'jobs.json',cancel_token=token)
    saved = load_jobs(tmp_path/'jobs.json')
    assert result['analyzed_count'] == 1 and len(saved) == 2
    assert saved[0].content == 'XL 나이키\n10.000' and saved[1].analysis_required


def test_two_line_copy_sanitizes_multiline_identity():
    assert listing_text(' XL\n', '나이키\nNIKE',10000) == 'XL 나이키 NIKE\n10.000'


def test_placeholder_audience_is_not_a_protected_price_category(tmp_path):
    product = sample(tmp_path)
    job = BandJob(product.image_paths,'',earliest_schedule().isoformat(),audience='대상 선택',manual_fields=['audience'])
    BandCatalog.apply(job,dict(brand='나이키',size='XL',category='점퍼',audience='남성',outerwear=True))
    assert job.audience == '남성' and 'audience' not in job.manual_fields
    assert job.content == 'XL 나이키\n10.000' and not job.analysis_required


def test_preset_price_applies_without_model_gender_or_price(tmp_path):
    product = sample(tmp_path)
    job = BandJob(product.image_paths,'',earliest_schedule().isoformat())
    BandCatalog.apply(job,dict(brand='나이키',size='L',category='코트'),default_audience='여성')
    assert job.content == 'L 나이키\n7.000' and job.outerwear
    assert not job.analysis_required


def test_band_ui_is_all_in_one_with_read_only_copy_and_no_search(tmp_path, monkeypatch):
    from ui import main_window
    from core.vision import VisionConfig
    import pytest
    monkeypatch.setattr(main_window.MainWindow,'_restore_workspace',lambda self:None)
    monkeypatch.setattr(main_window,'_analyze_one',lambda *a,**k: pytest.fail('Heavy engine must not be called'))
    monkeypatch.setattr('ui.band_view.QMessageBox.warning',lambda *a,**k: pytest.fail(str(a[2])))
    app = QApplication.instance() or QApplication([])
    window = main_window.MainWindow(start_program=1)
    window.vision_config = VisionConfig(api_key='test-key')
    view = window.band_view
    app.processEvents()
    assert '자동 준비' in view.folder_button.text()
    assert view.content_edit.isReadOnly()
    assert not hasattr(view,'search_button')
    assert view.classify_button.isHidden() and view.analyze_all_button.isHidden()
    assert not view.folder_button.isHidden()
    assert all('시세' not in button.text() for button in view.findChildren(QPushButton))
    product = sample(tmp_path)
    job = BandJob(product.image_paths,'',earliest_schedule().isoformat(),brand='나이키',size='XL',
                  category='점퍼',audience='남성',outerwear=True,catalog_data=_product_payload(product))
    view._append([job],validate=False)
    view.size_edit.setText('수동 XL')
    def analyze(photos,**kwargs):
        assert kwargs['force'] is True and kwargs['user_saved_reference']['size'] == '수동 XL'
        return dict(brand='나이키',size='M',category='점퍼',audience='남성',outerwear=True)
    monkeypatch.setattr(view.catalog,'analyze',analyze)
    view._analyze()
    deadline = time.monotonic()+5
    while view._worker is not None and time.monotonic()<deadline:
        app.processEvents()
        time.sleep(.01)
    assert view._worker is None
    assert view.jobs[0].content == '수동 XL 나이키\n10.000'
    assert load_jobs(view.jobs_path)[0].size == '수동 XL'
    assert '선택 상품 다시 분석' in view.log_console.toPlainText()
    window.close()
    app.processEvents()


def test_worker_progress_and_log_are_visible(tmp_path):
    from ui.band_view import BandView
    app = QApplication.instance() or QApplication([])
    view = BandView()
    def task(*,log_callback=None,progress_callback=None):
        log_callback('사진 준비 완료')
        progress_callback(75)
        return {'analyzed_jobs':[],'analyzed_count':0,'failed_count':0}
    view._run(task,'자동 준비')
    deadline = time.monotonic()+5
    while view._worker is not None and time.monotonic()<deadline:
        app.processEvents()
        time.sleep(.01)
    assert view._worker is None and view.progress_bar.value() == 100
    assert '사진 준비 완료' in view.log_console.toPlainText()
    assert '사진 준비 완료' in view.log_path.read_text(encoding='utf-8')
    view.close()
    app.processEvents()
