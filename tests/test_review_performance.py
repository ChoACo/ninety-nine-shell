from PyQt6.QtGui import QColor, QPixmap
from PyQt6.QtWidgets import QApplication

from core.knowledge_base import KnowledgeBase
from core.vision_classifier import VisionShotClassifier
from ui.main_window import MainWindow


def test_front_swap_preserves_shooting_order_and_defect_evidence(tmp_path):
    from core.models import ProductItem, ProductImage, ImageType
    first, second = str(tmp_path / 'one.jpg'), str(tmp_path / 'two.jpg')
    product = ProductItem(image_paths=[])
    product.set_images([ProductImage(first, ImageType.FRONT), ProductImage(second, ImageType.BACK)])
    before = list(product.image_paths)
    changed = product.correct_shot_type(second, 'FRONT')
    assert len(changed) == 2
    assert product.image_paths == before
    assert product.main_image == product.representative_image == second
    assert [image.image_type for image in product.images] == [ImageType.BACK, ImageType.FRONT]
    product.correct_shot_type(first, 'DEFECT')
    assert sum(image.image_type == ImageType.DEFECT for image in product.images) == 1
    product.correct_shot_type(first, 'DETAIL')
    assert all(image.image_type != ImageType.DEFECT for image in product.images)


def test_manual_correction_survives_existing_ai_cache(tmp_path):
    path = tmp_path / 'front.jpg'
    path.write_bytes(b'identity-only')
    stat = path.stat()
    kb = KnowledgeBase(tmp_path / 'cache.db')
    for image_hash, shot, model in [('ai', 'FRONT', 'old-ai'), ('manual', 'DEFECT', 'manual-hotkey')]:
        kb.cache_image_classification(
            image_hash=image_hash, image_path=path, file_size=stat.st_size,
            file_mtime_ns=stat.st_mtime_ns, shot_type=shot,
            confidence=1, model=model)
    result = VisionShotClassifier(kb)._cached_by_stat(path)
    assert result is not None
    assert result.shot_type == 'DEFECT'


def test_small_or_stale_thumbnail_cannot_replace_selected_preview(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, '_restore_workspace', lambda self: None)
    monkeypatch.setattr(MainWindow, '_save_workspace', lambda self: None)
    monkeypatch.setattr(MainWindow, '_start_update_check', lambda self: None)
    monkeypatch.setattr(MainWindow, '_create_knowledge_base', lambda self: KnowledgeBase(tmp_path / 'ui.db'))
    window = MainWindow()
    try:
        window._current_image_path = 'selected'
        red = QPixmap(420, 420)
        red.fill(QColor('red'))
        blue = QPixmap(96, 96)
        blue.fill(QColor('blue'))
        window._apply_thumbnail('selected', red, preview=True)
        window._apply_thumbnail('selected', blue)
        window._apply_thumbnail('previous', blue, preview=True)
        assert window.representative_label.pixmap().toImage().pixelColor(0, 0) == QColor('red')
    finally:
        window.close()
        app.processEvents()
