from __future__ import annotations

from pathlib import Path
from shutil import copy2

import pytest
from PIL import Image, ImageDraw

import core.image_studio as image_studio
from core.image_studio import (
    extract_dominant_color,
    is_studio_eligible,
    original_backup_path,
    render_products_studio_images,
    render_studio_image,
    studio_metadata_path,
    studio_output_path,
    studio_render_status,
)
from core.models import ImageType, ProductImage, ProductItem


def _source(path: Path, color: str = "#7f1d1d") -> str:
    image = Image.new("RGB", (520, 760), "#eeeeec")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((110, 75, 410, 690), 45, fill=color)
    image.save(path, quality=95)
    return str(path.resolve())


def _deterministic_remover(image: Image.Image) -> Image.Image:
    rgba = image.convert("RGBA")
    alpha = Image.new("L", rgba.size, 0)
    ImageDraw.Draw(alpha).rounded_rectangle((110, 75, 410, 690), 45, fill=255)
    rgba.putalpha(alpha)
    return rgba


def _color_delta(left: tuple[int, ...], right: tuple[int, ...]) -> float:
    return sum(
        (left_channel - right_channel) ** 2
        for left_channel, right_channel in zip(left, right, strict=True)
    ) ** 0.5


def test_studio_renderer_creates_square_gradient_shadow_composite(tmp_path):
    source = _source(tmp_path / "front.jpg")

    result = render_studio_image(source, remover=_deterministic_remover)

    output = Path(result.output_path)
    assert output == studio_output_path(source)
    assert output.name == "front_studio_tmp.jpg"
    assert result.mask_engine == "injected"
    assert result.created is True
    with Image.open(output) as rendered:
        assert rendered.size == (1_200, 1_200)
        assert rendered.mode == "RGB"
        center = rendered.getpixel((600, 600))
        corner = rendered.getpixel((0, 0))
        assert center[0] > center[1] * 2
        assert all(220 <= channel <= 250 for channel in corner)


def test_studio_eligibility_accepts_only_full_body_front_and_back():
    assert is_studio_eligible(ImageType.FRONT)
    assert is_studio_eligible(ImageType.BACK)
    assert is_studio_eligible("FRONT")
    assert is_studio_eligible("FRONT_FULL")
    assert is_studio_eligible("BACK")
    assert is_studio_eligible("BACK_FULL")
    assert not is_studio_eligible(ImageType.DETAIL)
    assert not is_studio_eligible("DETAIL_BODY")
    assert not is_studio_eligible(ImageType.NECK_TAG)
    assert not is_studio_eligible(ImageType.CARE_LABEL)
    assert not is_studio_eligible("unknown-role")


def test_product_batch_renders_front_and_back_but_preserves_detail_and_tags(tmp_path):
    paths = {
        image_type: _source(tmp_path / f"{image_type.value}.jpg")
        for image_type in (
            ImageType.FRONT,
            ImageType.DETAIL,
            ImageType.BACK,
            ImageType.NECK_TAG,
            ImageType.CARE_LABEL,
        )
    }
    Image.new("RGB", (520, 760), "#7f1d1d").save(paths[ImageType.DETAIL])
    product = ProductItem(image_paths=[])
    product.set_images(
        [ProductImage(path, image_type) for image_type, path in paths.items()]
    )
    progress: list[int] = []

    first = render_products_studio_images(
        [product],
        source_root=tmp_path,
        remover=_deterministic_remover,
        progress_callback=progress.append,
    )
    second = render_products_studio_images(
        [product], source_root=tmp_path, remover=_deterministic_remover
    )

    assert first.rendered == 2
    assert first.reused == 0
    assert first.skipped == 3
    assert len(first.mapping) == 2
    assert len(first.backups) == 2
    assert progress[-1] == 100
    assert all(not Path(path).name.endswith("_studio.jpg") for path in first.mapping.values())
    assert all(Path(path).is_file() for path in first.mapping.values())
    assert all(Path(path).is_file() for path in first.backups.values())
    assert all(
        studio_metadata_path(path, tmp_path).is_file() for path in first.mapping
    )
    assert all(not studio_output_path(path).exists() for path in first.mapping.values())
    with Image.open(paths[ImageType.FRONT]) as swapped:
        assert swapped.size == (1_200, 1_200)
    with Image.open(paths[ImageType.BACK]) as swapped:
        assert swapped.size == (1_200, 1_200)
    with Image.open(original_backup_path(paths[ImageType.FRONT], tmp_path)) as backup:
        assert backup.size == (520, 760)
    with Image.open(paths[ImageType.DETAIL]) as detail:
        assert detail.size == (520, 760)
    assert not original_backup_path(paths[ImageType.DETAIL], tmp_path).exists()
    assert not studio_output_path(paths[ImageType.DETAIL]).exists()
    assert not studio_output_path(paths[ImageType.NECK_TAG]).exists()
    assert not studio_output_path(paths[ImageType.CARE_LABEL]).exists()
    assert second.rendered == 0
    assert second.reused == 2
    assert product.dominant_color is not None

    with Image.open(paths[ImageType.FRONT]) as front_rendered, Image.open(
        paths[ImageType.BACK]
    ) as back_rendered:
        for point in ((0, 0), (100, 100), (1_199, 1_199)):
            front_pixel = front_rendered.getpixel(point)
            back_pixel = back_rendered.getpixel(point)
            assert max(
                abs(front_channel - back_channel)
                for front_channel, back_channel in zip(
                    front_pixel, back_pixel, strict=True
                )
            ) <= 1


def test_front_dominant_color_is_cached_without_rendering_detail(tmp_path):
    front = _source(tmp_path / "front-color-memory.jpg")
    detail = _source(tmp_path / "wall-detail.jpg")
    dominant = extract_dominant_color(front)

    assert _color_delta(dominant, (127, 29, 29)) <= 30
    product = ProductItem(image_paths=[])
    product.set_images(
        [
            ProductImage(front, ImageType.FRONT),
            ProductImage(detail, ImageType.DETAIL),
        ]
    )
    result = render_products_studio_images(
        [product], source_root=tmp_path, remover=_deterministic_remover
    )

    assert product.dominant_color is not None
    assert result.rendered == 1
    assert not original_backup_path(detail, tmp_path).exists()
    with Image.open(detail) as unchanged:
        assert unchanged.size == (520, 760)


def test_studio_render_status_requires_every_eligible_derivative(tmp_path):
    front = tmp_path / "front.jpg"
    back = tmp_path / "back.jpg"
    detail = tmp_path / "detail.jpg"
    tag = tmp_path / "tag.jpg"
    _source(front)
    _source(back)
    for path in (detail, tag):
        Image.new("RGB", (40, 40), "gray").save(path)
    product = ProductItem(image_paths=[])
    product.set_images(
        [
            ProductImage(str(front), ImageType.FRONT),
            ProductImage(str(back), ImageType.BACK),
            ProductImage(str(detail), ImageType.DETAIL),
            ProductImage(str(tag), ImageType.CARE_LABEL),
        ]
    )

    before = studio_render_status([product], source_root=tmp_path)
    front_backup = original_backup_path(front, tmp_path)
    front_backup.parent.mkdir(parents=True, exist_ok=True)
    copy2(front, front_backup)
    back_backup = original_backup_path(back, tmp_path)
    copy2(back, back_backup)
    legacy = studio_render_status([product], source_root=tmp_path)
    rendered = render_products_studio_images(
        [product], source_root=tmp_path, remover=_deterministic_remover
    )
    complete = studio_render_status([product], source_root=tmp_path)

    assert (before.total, before.completed, before.percent, before.complete) == (
        2,
        0,
        0,
        False,
    )
    assert legacy.completed == 0
    assert legacy.complete is False
    assert rendered.rendered == 2
    assert rendered.reused == 0
    assert complete.complete is True
    assert complete.percent == 100


def test_rembg_failure_does_not_save_pillow_fallback(monkeypatch):
    def fail_rembg(_source):
        raise OSError("model missing")

    def forbidden_fallback(_source):
        raise AssertionError("Pillow fallback must not run")

    monkeypatch.setattr(image_studio, "_rembg_foreground", fail_rembg)
    monkeypatch.setattr(image_studio, "_pillow_foreground_fallback", forbidden_fallback)

    with pytest.raises(RuntimeError, match="고품질 스튜디오"):
        image_studio.extract_foreground(Image.new("RGB", (32, 32), "white"))


def test_legacy_studio_derivative_is_skipped_without_value_error(tmp_path):
    derivative = _source(tmp_path / "front_studio.jpg")

    result = render_studio_image(derivative, remover=_deterministic_remover)

    assert result.source_path == derivative
    assert result.output_path == derivative
    assert result.mask_engine == "derived_skipped"
    assert result.created is False


def test_batch_failure_keeps_every_original_and_removes_temporary_outputs(tmp_path):
    valid = Path(_source(tmp_path / "valid.jpg"))
    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"not-an-image")
    product = ProductItem(image_paths=[])
    product.set_images(
        [
            ProductImage(str(valid), ImageType.FRONT),
            ProductImage(str(corrupt), ImageType.BACK),
        ]
    )

    result = render_products_studio_images(
        [product], source_root=tmp_path, remover=_deterministic_remover
    )

    assert len(result.failures) == 1
    assert result.mapping == {}
    assert valid.is_file()
    assert corrupt.is_file()
    assert not original_backup_path(valid, tmp_path).exists()
    assert not studio_output_path(valid).exists()
    with Image.open(valid) as unchanged:
        assert unchanged.size == (520, 760)
