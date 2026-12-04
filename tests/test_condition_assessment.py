from types import SimpleNamespace
from PIL import Image
from openpyxl import load_workbook
import pytest

from core.models import ProductItem, ProductImage, ImageType
from core.vision import prepare_condition_images, VisionError
from core.ai_routing import RoutedOpenRouterProvider
from core.condition_assessment import assess_pending_conditions
from core.exporter import export_bunjang_excel


def test_condition_covers_details_defects_and_unknown_photos(tmp_path):
    images = []
    for role in (ImageType.FRONT, ImageType.BACK, ImageType.DETAIL, ImageType.DEFECT, ImageType.ETC, ImageType.TAG):
        path = tmp_path / f'{role.value}.jpg'
        Image.new('RGB', (1000, 800), 'gray').save(path)
        images.append(ProductImage(str(path), role))
    product = ProductItem(image_paths=[])
    product.set_images(images)
    assert [i.role for i in prepare_condition_images(product)] == ['front', 'back', 'detail', 'defect', 'etc']


def test_condition_batches_preserve_worst_evidence_and_disallow_unproved_new(monkeypatch):
    provider = RoutedOpenRouterProvider('test')
    answers = iter([
        {'condition': '새상품', 'new_verified': False, 'condition_notes': '택이 있음'},
        {'condition': '사용감 많음', 'new_verified': False, 'condition_notes': '소매 구멍 관찰'},
    ])
    monkeypatch.setattr(provider, '_json_call', lambda *a, **k: (next(answers), []))
    result = provider.analyze_condition([object()] * 7)
    assert result['condition'] == '사용감 많음'
    assert '소매 구멍' in result['condition_notes']
    monkeypatch.setattr(provider, '_json_call', lambda *a, **k: ({'condition': '새상품', 'new_verified': False, 'condition_notes': '택'}, []))
    assert provider.analyze_condition([object()])['condition'] == '사용감 적음'


def test_25_legacy_products_export_without_manual_state_selection(tmp_path, monkeypatch):
    monkeypatch.setattr('core.condition_assessment.prepare_condition_images', lambda p: [p.id])
    products = [ProductItem(image_paths=[], title=f'상품 {i}', sale_price=10000, condition='확인 필요',
                            condition_notes='상태 확인 필요', description='상품 설명\n상태 확인 필요') for i in range(25)]
    calls = []
    def analyze(images):
        calls.append(images)
        return {'condition': '사용감 적음', 'condition_notes': '사진 기준 약한 사용감'}
    provider = SimpleNamespace(analyze_condition=analyze)
    assert assess_pending_conditions(products, provider) == 25
    assert assess_pending_conditions(products, provider) == 0
    assert len(calls) == 25
    assert all('상태 확인 필요' not in p.description for p in products)
    path = tmp_path / 'auto.xlsx'
    export_bunjang_excel(products, path)
    book = load_workbook(path)
    assert all(book.active.cell(row, 23).value == 3 for row in range(6, 31))
    book.close()


def test_assessment_failure_keeps_batch_unchanged(monkeypatch):
    monkeypatch.setattr('core.condition_assessment.prepare_condition_images', lambda p: [p.id])
    products = [ProductItem(image_paths=[], condition='확인 필요') for _ in range(2)]
    def fail(images):
        if images == [products[1].id]:
            raise VisionError('API failure')
        return {'condition': '사용감 많음', 'condition_notes': '마모'}
    with pytest.raises(VisionError):
        assess_pending_conditions(products, SimpleNamespace(analyze_condition=fail))
    assert all(p.condition == '확인 필요' for p in products)
