from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from openpyxl import load_workbook

from core.export_bundle import export_workspace_bundle
from core.exporter import export_bunjang_excel
from core.models import ProductItem
from core.workspace_state import WorkspaceState, load_workspace_state, save_workspace_state
from ui.main_window import MainWindow


def test_analysis_exception_preserves_successful_and_manual_price():
    product = ProductItem(image_paths=[], sale_price=47000, recommended_price=45000,
                          manual_fields={'sale_price'}, pricing_details={'basis': 'similar'})
    window = SimpleNamespace(
        _products={product.id: product}, _analysis_failures=0, _analysis_cancelled=False,
        _current_product_id='', _log=Mock(), _refresh_tree_label=Mock(),
        editor_view=SimpleNamespace(refresh_product=Mock()),
    )
    MainWindow._analysis_error(window, product.id, 'timeout', 'timeout')
    assert product.sale_price == 47000
    assert product.recommended_price == 45000
    assert product.pricing_details['basis'] == 'similar'


def test_workspace_preserves_offline_photo_and_manual_values(tmp_path):
    photo = tmp_path / 'temporarily-unavailable.jpg'
    photo.write_bytes(b'original')
    product = ProductItem(image_paths=[str(photo)], sale_price=47000, manual_fields={'sale_price'})
    state = tmp_path / 'state.json'
    save_workspace_state(WorkspaceState(str(tmp_path), [product]), state)
    photo.unlink()
    restored = load_workspace_state(state)
    assert restored and len(restored.products) == 1
    assert restored.products[0].sale_price == 47000
    assert restored.products[0].image_paths == [str(photo.resolve())]


@pytest.mark.parametrize('damage', ['encoding', 'number', 'structure'])
def test_workspace_corrupt_primary_recovers_backup(tmp_path, damage):
    photo = tmp_path / 'photo.jpg'
    photo.write_bytes(b'photo')
    product = ProductItem(image_paths=[str(photo)], sale_price=47000)
    state = tmp_path / 'state.json'
    save_workspace_state(WorkspaceState(str(tmp_path), [product]), state)
    save_workspace_state(WorkspaceState(str(tmp_path), [product]), state)
    payload = json.loads(state.read_text(encoding='utf-8'))
    if damage == 'encoding':
        state.write_bytes(b'\xff\xfe\xff')
    else:
        if damage == 'number':
            payload['products'][0]['images'][0]['text_density'] = 'broken'
        else:
            payload['products'] = 7
        state.write_text(json.dumps(payload), encoding='utf-8')
    restored = load_workspace_state(state)
    assert restored and restored.products[0].sale_price == 47000


def test_excel_description_is_literal_text_not_formula(tmp_path):
    product = ProductItem(image_paths=[], title='테스트', description='="Free product text"', sale_price=10000)
    target = export_bunjang_excel([product], tmp_path / 'export.xlsx')
    book = load_workbook(target)
    try:
        assert book.active['X6'].value == '\'="Free product text"'
        assert book.active['X6'].data_type == 's'
    finally:
        book.close()


def test_export_rejects_studio_source_outside_workspace_before_moving(tmp_path):
    root = tmp_path / 'workspace'
    root.mkdir()
    source = root / 'source.jpg'
    source.write_bytes(b'original')
    outside = tmp_path / 'unrelated.jpg'
    outside.write_bytes(b'other-user-file')
    product = ProductItem(image_paths=[str(source)], title='테스트', sale_price=10000)
    with pytest.raises(ValueError):
        export_workspace_bundle([product], [product], root, studio_mapping={str(source): str(outside)})
    assert source.read_bytes() == b'original'
    assert outside.read_bytes() == b'other-user-file'
    assert not list(root.glob('*.xlsx'))


@pytest.mark.parametrize('name', ['../escape', '..\\escape', 'C:\\outside', '..', 'CON', 'nul.jpg', 'trailing.', 'bad:name', 'a/b'])
def test_external_names_cannot_escape_workspace(name):
    from core.path_safety import safe_path_component
    with pytest.raises(ValueError):
        safe_path_component(name)


def test_secure_store_concurrent_instances_preserve_all_keys(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from core import secure_store
    monkeypatch.setattr(secure_store, '_crypt_protect', lambda value, **_: value)
    monkeypatch.setattr(secure_store, '_crypt_unprotect', lambda value, **_: value)
    path = tmp_path / 'isolated-secrets.json'
    stores = [secure_store.SecureStore(path) for _ in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: stores[i % 8].set(str(i), f'test-{i}'), range(80)))
    assert all(stores[0].get(str(i)) == f'test-{i}' for i in range(80))


@pytest.mark.parametrize('raw', ['{broken', '{"version":1,"values":42}'])
def test_secure_store_corruption_cannot_destroy_previous_file(tmp_path, raw):
    from core.secure_store import SecureStore, SecureStoreError
    path = tmp_path / 'isolated-secrets.json'
    path.write_text(raw, encoding='utf-8')
    store = SecureStore(path)
    assert store.get('missing') == ''
    with pytest.raises(SecureStoreError):
        store.set('key', 'test-only')
    assert path.read_text(encoding='utf-8') == raw


def test_export_already_committed_studio_image_is_not_moved(tmp_path):
    source = tmp_path / 'source.jpg'
    source.write_bytes(b'unchanged')
    product = ProductItem(image_paths=[str(source)], title='테스트', sale_price=10000)
    result = export_workspace_bundle([product], [product], tmp_path, studio_mapping={str(source): str(source)})
    assert result.excel_path.exists()
    assert source.read_bytes() == b'unchanged'
    assert result.originals_moved == []


def test_export_failure_rolls_back_moves_and_keeps_originals(tmp_path, monkeypatch):
    from core import export_bundle
    source = tmp_path / 'source.jpg'
    source.write_bytes(b'original')
    staged = tmp_path / '.ninety-nine-studio' / 'source.jpg'
    staged.parent.mkdir()
    staged.write_bytes(b'processed')
    product = ProductItem(image_paths=[str(source)], title='테스트', sale_price=10000)
    original_replace = export_bundle.os.replace
    def fail_commit(src, dest):
        if Path(src).name.startswith('.nn-export-'):
            raise OSError('simulated workbook commit failure')
        return original_replace(src, dest)
    monkeypatch.setattr(export_bundle.os, 'replace', fail_commit)
    with pytest.raises(OSError):
        export_workspace_bundle([product], [product], tmp_path, studio_mapping={str(source): str(staged)})
    assert source.read_bytes() == b'original'
    assert staged.read_bytes() == b'processed'
    assert not list(tmp_path.glob('*.xlsx'))


def test_thumbnail_cache_budget_counts_replacements_and_evictions():
    from collections import OrderedDict
    from PyQt6.QtGui import QImage
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    window = SimpleNamespace(_thumbnail_requests=set(), _thumbnail_cache=OrderedDict(),
        _thumbnail_cache_bytes=0, _display_image_path=lambda p: p, _apply_thumbnail=Mock())
    picture = QImage(512, 512, QImage.Format.Format_RGB32)
    picture.fill(0)
    for i in [*range(40), 39, 39, 38]:
        MainWindow._thumbnail_loaded(window, (str(i), picture), f'{i}|{i}|128', str(i))
        assert window._thumbnail_cache_bytes == sum(p.width()*p.height()*4 for p in window._thumbnail_cache.values())
        assert window._thumbnail_cache_bytes <= 24 * 1024 * 1024
    assert len(window._thumbnail_cache) == 24
    app.processEvents()


def test_unconfirmed_defect_is_never_cached_and_cache_failure_does_not_retry_api(tmp_path, monkeypatch):
    from PIL import Image
    from core.knowledge_base import KnowledgeBase
    from core.vision_classifier import VisionClassifierConfig, VisionShotClassifier, ShotType
    photo = tmp_path / 'photo.jpg'
    Image.new('RGB', (30, 30), 'gray').save(photo)
    knowledge = KnowledgeBase(tmp_path / 'cache.db')
    writes = []
    def failed_cache(**values):
        writes.append(values['shot_type'])
        raise OSError('simulated disk error')
    monkeypatch.setattr(knowledge, 'cache_image_classification', failed_cache)
    calls = []
    def transport(*args):
        calls.append(1)
        result = {'index': 0, 'shot_type': 'DEFECT' if len(calls) == 1 else 'DETAIL',
                  'confidence': .98, 'defect_kind': 'TEAR', 'defect_evidence': '허리 오른쪽 원단 찢김이 보입니다'}
        return {'choices': [{'message': {'content': json.dumps({'results': [result]})}}]}
    classifier = VisionShotClassifier(knowledge, VisionClassifierConfig(api_key='test'), transport=transport)
    assert classifier.classify_paths([photo])[0].shot_type == ShotType.DETAIL
    assert 'DEFECT' not in writes
    assert len(calls) == 2


def test_vision_cache_cannot_be_mutated_by_product_edits():
    from core.vision import VisionAnalyzer
    original = {'features': ['cotton'], 'estimated_measurements': {'chest': 50}}
    key = 'forensic-isolated-cache'
    try:
        VisionAnalyzer._remember(key, original)
        original['features'].append('edited input')
        cached = VisionAnalyzer._cached(key)
        cached['features'].append('edited product')
        cached['estimated_measurements']['chest'] = 999
        assert VisionAnalyzer._cached(key) == {'features': ['cotton'], 'estimated_measurements': {'chest': 50}}
    finally:
        VisionAnalyzer._session_cache.pop(key, None)


def test_vision_cache_changes_when_photo_role_changes():
    from core.vision import VisionAnalyzer, PreparedImage
    provider = SimpleNamespace(name='test', model='test')
    front = PreparedImage('photo', 'front', 'image/jpeg', b'same-photo', 1, 1)
    tag = PreparedImage('photo', 'tag', 'image/jpeg', b'same-photo', 1, 1)
    assert VisionAnalyzer._cache_key(provider, [front], []) != VisionAnalyzer._cache_key(provider, [tag], [])


def test_export_finished_notification_cannot_undo_committed_files(tmp_path):
    source = tmp_path / 'source.jpg'
    source.write_bytes(b'original')
    staged = tmp_path / '.ninety-nine-studio' / 'source.jpg'
    staged.parent.mkdir()
    staged.write_bytes(b'processed')
    product = ProductItem(image_paths=[str(source)], title='테스트', sale_price=10000)
    def progress(value):
        if value == 100:
            raise RuntimeError('closed progress receiver')
    result = export_workspace_bundle([product], [product], tmp_path,
        studio_mapping={str(source): str(staged)}, progress_callback=progress)
    assert result.excel_path.exists()
    assert source.read_bytes() == b'processed'
    assert (tmp_path / '원본사진' / 'source.jpg').read_bytes() == b'original'
