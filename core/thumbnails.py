from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QImage, QImageReader


def load_thumbnail(
    image_path: str,
    size: int = 180,
    *,
    progress_callback: Callable[[int], None] | None = None,
) -> tuple[str, QImage]:
    """Decode only a scaled thumbnail; never materialize the full source image."""

    if progress_callback:
        progress_callback(10)
    reader = QImageReader(image_path)
    reader.setAutoTransform(True)
    original_size = reader.size()
    if original_size.isValid():
        scaled_size = QSize(original_size)
        scaled_size.scale(size, size, Qt.AspectRatioMode.KeepAspectRatio)
        reader.setScaledSize(scaled_size)
    image = reader.read()
    if image.isNull():
        raise OSError(
            f"이미지를 읽을 수 없습니다: {image_path} ({reader.errorString()})"
        )
    if progress_callback:
        progress_callback(100)
    return image_path, image
