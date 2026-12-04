from __future__ import annotations

from PyQt6.QtGui import QColor, QImage
from PyQt6.QtWidgets import QApplication

from core.grouping import GroupingSession
from core.vision_classifier import ShotClassification, ShotType
from ui.theme import apply_application_style
from ui.timeline_cut_view import TimelineCutView


def _classification(path: str, shot_type: ShotType, index: int) -> ShotClassification:
    return ShotClassification(
        image_path=path,
        shot_type=shot_type,
        confidence=0.95,
        image_hash=f"hash-{index}",
        source="test",
        model="test",
    )


def test_timeline_cut_merge_and_confirmation(tmp_path):
    app = QApplication.instance() or QApplication([])
    apply_application_style(app)
    paths = []
    for index in range(3):
        path = tmp_path / f"{index}.jpg"
        image = QImage(120, 90, QImage.Format.Format_RGB32)
        image.fill(QColor.fromRgb(80 + index * 30, 70, 60))
        assert image.save(str(path))
        paths.append(str(path.resolve()))
    session = GroupingSession(
        folder=str(tmp_path),
        classifications=[
            _classification(paths[0], ShotType.FRONT, 0),
            _classification(paths[1], ShotType.TAG, 1),
            _classification(paths[2], ShotType.FRONT, 2),
        ],
        cut_after_indices={1},
    )
    view = TimelineCutView()
    confirmed = []
    view.confirmRequested.connect(confirmed.append)

    view.set_session(session)
    assert len(view._cards) == 3
    assert len(view._cut_buttons) == 2
    assert view.cut_after_indices == {1}
    assert "상품 2개" in view.summary_label.text()

    view._cut_buttons[0].click()
    assert view.cut_after_indices == {0, 1}
    view._cut_buttons[1].click()
    assert view.cut_after_indices == {0}
    assert "#121212" in app.styleSheet()
    assert "#1e1e1e" in view._cards[0].styleSheet()

    view.confirm_button.click()
    assert confirmed == [{0}]
    deleted: list[str] = []
    view.photoDeleteRequested.connect(deleted.append)
    view._cards[1].selected.emit(paths[1])
    view._delete_active_photo()
    assert deleted == [paths[1]]
    assert view._cards[0].delete_button.objectName() == "thumbnailDeleteButton"
    view.shutdown()
