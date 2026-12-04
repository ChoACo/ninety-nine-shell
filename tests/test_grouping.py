from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from PIL import Image

from core.diagnostics import diagnostics
from core.grouping import (
    GroupingSession,
    ImageType,
    ProductImage,
    ProductItem,
    balance_small_groups,
    build_grouping_session,
    confirm_grouping_boundaries,
    discover_images,
    extract_capture_time,
    infer_ai_cut_indices,
    merge_products,
    move_image_between_products,
    products_from_cuts,
    sort_images_chronologically,
    split_product,
)
from core.knowledge_base import KnowledgeBase
from core.vision_classifier import ShotClassification, ShotType


def _photo(path: Path, color: str = "gray", exif_time: str | None = None) -> str:
    image = Image.new("RGB", (160, 120), color)
    if exif_time:
        exif = Image.Exif()
        exif[36867] = exif_time
        image.save(path, exif=exif)
    else:
        image.save(path)
    return str(path.resolve())


def _shot(path: str, shot_type: ShotType, index: int) -> ShotClassification:
    return ShotClassification(
        image_path=path,
        shot_type=shot_type,
        confidence=0.95,
        image_hash=f"hash-{index}",
        source="test",
        model="test-model",
    )


def test_discover_images_excludes_derivatives_and_special_folders(tmp_path):
    root = tmp_path / "photos"
    originals = root / "원본사진"
    review = root / "작업" / "확인 요망 상품 보류"
    allowed = root / "일반 하위폴더"
    for directory in (root, originals, review, allowed):
        directory.mkdir(parents=True, exist_ok=True)

    keep = Path(_photo(root / "20260825_181547.jpg"))
    nested_keep = Path(_photo(allowed / "20260825_181548.png"))
    for name in (
        "20260825_181547_studio.jpg",
        "20260825_181547_STUDIO.PNG",
        "20260825_181547_studio_tmp.jpg",
        "20260825_181547_clean.jpg",
    ):
        _photo(root / name)
    _photo(originals / "20260825_181547.jpg")
    _photo(review / "20260825_181549.jpg")

    discovered = discover_images(root)

    assert set(discovered) == {keep, nested_keep}


def test_timestamp_sort_and_three_minute_gap_define_hard_boundary(tmp_path):
    paths = [
        _photo(tmp_path / "IMG_20260824_121000_3.jpg"),
        _photo(tmp_path / "IMG_20260824_120000_1.jpg"),
        _photo(tmp_path / "IMG_20260824_120002_2.jpg"),
    ]

    ordered = sort_images_chronologically(paths)
    classifications = [
        _shot(str(path), ShotType.DETAIL, index)
        for index, path in enumerate(ordered)
    ]
    cuts, _sources = infer_ai_cut_indices(classifications)

    assert [path.name for path in ordered] == [
        "IMG_20260824_120000_1.jpg",
        "IMG_20260824_120002_2.jpg",
        "IMG_20260824_121000_3.jpg",
    ]
    assert cuts == {1}
    assert _sources[1] == "time_gap_split"


def test_exif_timestamp_is_retained_only_as_order_metadata(tmp_path):
    path = Path(_photo(tmp_path / "plain.jpg", exif_time="2026:08:24 12:34:56"))

    capture = extract_capture_time(path)

    assert capture.source == "exif"
    assert capture.value == datetime(2026, 8, 24, 12, 34, 56, tzinfo=timezone.utc)


def test_front_sequence_creates_cuts_and_consecutive_tags_stay_at_tail(tmp_path):
    paths = [
        _photo(tmp_path / f"{index:02d}.jpg")
        for index in range(7)
    ]
    types = [
        ShotType.FRONT,
        ShotType.DETAIL,
        ShotType.BACK,
        ShotType.TAG,
        ShotType.FRONT,
        ShotType.DETAIL,
        ShotType.TAG,
    ]
    classifications = [
        _shot(path, shot_type, index)
        for index, (path, shot_type) in enumerate(zip(paths, types, strict=True))
    ]

    cuts, sources = infer_ai_cut_indices(classifications)
    products = products_from_cuts(classifications, cuts, boundary_sources=sources)

    assert cuts == {3}
    assert sources[3] == "ai_tag_to_front"
    assert [len(product.images) for product in products] == [4, 3]
    assert products[0].images[1].image_type == ImageType.DETAIL
    assert [image.image_type for image in products[0].tag_images] == [
        ImageType.TAG,
    ]
    assert products[0].representative_image == paths[0]
    assert products[1].representative_image == paths[4]


def test_front_burst_within_five_seconds_stays_in_same_product(tmp_path):
    paths = [
        _photo(tmp_path / "IMG_20260826_120000_front.jpg"),
        _photo(tmp_path / "IMG_20260826_120002_front_alt.jpg"),
        _photo(tmp_path / "IMG_20260826_120006_detail.jpg"),
    ]
    classifications = [
        _shot(path, shot_type, index)
        for index, (path, shot_type) in enumerate(
            zip(
                paths,
                [ShotType.FRONT, ShotType.FRONT, ShotType.DETAIL],
                strict=True,
            )
        )
    ]

    cuts, sources = infer_ai_cut_indices(classifications)

    assert cuts == set()
    assert sources == {}


def test_small_fragment_merges_with_plausible_neighbour_but_not_across_time_gap(
    tmp_path,
):
    paths = [
        _photo(tmp_path / f"IMG_20260826_12000{index}_{index}.jpg")
        for index in range(7)
    ]
    classifications = [
        _shot(path, shot_type, index)
        for index, (path, shot_type) in enumerate(
            zip(
                paths,
                [
                    ShotType.FRONT,
                    ShotType.DETAIL,
                    ShotType.TAG,
                    ShotType.FRONT,
                    ShotType.FRONT,
                    ShotType.DETAIL,
                    ShotType.TAG,
                ],
                strict=True,
            )
        )
    ]

    cuts, sources = balance_small_groups(
        classifications,
        {2, 3},
        {2: "ai_front_start", 3: "ai_front_start"},
    )

    assert cuts == {2}
    assert [len(product.images) for product in products_from_cuts(classifications, cuts)] == [
        3,
        4,
    ]

    protected_cuts, protected_sources = balance_small_groups(
        classifications[:4],
        {2},
        {2: "time_gap_split"},
    )
    assert protected_cuts == {2}
    assert protected_sources[2] == "time_gap_split"


def test_first_body_shot_after_tag_tail_starts_new_visual_cycle(tmp_path):
    paths = [_photo(tmp_path / f"body-{index}.jpg") for index in range(6)]
    types = [
        ShotType.FRONT,
        ShotType.DETAIL,
        ShotType.TAG,
        ShotType.TAG,
        ShotType.DETAIL,
        ShotType.TAG,
    ]
    classifications = [
        _shot(path, shot_type, index)
        for index, (path, shot_type) in enumerate(zip(paths, types, strict=True))
    ]

    cuts, sources = infer_ai_cut_indices(classifications)
    products = products_from_cuts(classifications, cuts, boundary_sources=sources)

    assert cuts == {3}
    assert sources[3] == "ai_tag_to_body"
    assert [len(product.images) for product in products] == [4, 2]
    assert products[1].representative_image == paths[4]
    # A detail-only fragment must never be relabelled as a full-body FRONT.
    assert products[1].images[0].image_type == ImageType.DETAIL


def test_product_images_keep_capture_sequence_with_front_first(tmp_path):
    paths = [_photo(tmp_path / f"lookbook-{index}.jpg") for index in range(8)]
    unordered_types = [
        ShotType.DETAIL,
        ShotType.CARE_LABEL,
        ShotType.FRONT,
        ShotType.ETC,
        ShotType.DEFECT,
        ShotType.BACK,
        ShotType.TAG,
        ShotType.UPPER,
    ]
    classifications = [
        _shot(path, shot_type, index)
        for index, (path, shot_type) in enumerate(
            zip(paths, unordered_types, strict=True)
        )
    ]

    product = products_from_cuts(classifications, set())[0]

    assert [image.image_type for image in product.images] == [
        ImageType.FRONT, ImageType.DETAIL, ImageType.CARE_LABEL, ImageType.ETC,
        ImageType.DEFECT, ImageType.BACK, ImageType.TAG, ImageType.UPPER,
    ]
    assert product.representative_image == product.images[0].path


def test_learned_cut_and_merge_override_ai_front_rule(tmp_path):
    paths = [_photo(tmp_path / f"{index}.jpg") for index in range(5)]
    types = [
        ShotType.FRONT,
        ShotType.DETAIL,
        ShotType.DETAIL,
        ShotType.FRONT,
        ShotType.TAG,
    ]
    classifications = [
        _shot(path, shot_type, index)
        for index, (path, shot_type) in enumerate(zip(paths, types, strict=True))
    ]

    cuts, sources = infer_ai_cut_indices(
        classifications,
        learned_decisions={1: True, 2: False},
    )

    assert cuts == {1}
    assert sources[1] == "learned_boundary"
    assert sources[2] == "learned_merge"


class _FakeClassifier:
    def classify_paths(self, image_paths, *, progress_callback=None):
        types = [ShotType.FRONT, ShotType.DETAIL, ShotType.TAG, ShotType.FRONT]
        if progress_callback:
            progress_callback(100)
        return [
            _shot(str(path), types[index], index)
            for index, path in enumerate(image_paths)
        ]


def test_grouping_session_uses_ai_sequence_and_cached_learning(tmp_path):
    diagnostics.clear()
    folder = tmp_path / "photos"
    folder.mkdir()
    for index in range(4):
        _photo(folder / f"IMG_20260824_12000{index}_{index}.jpg")
    knowledge = KnowledgeBase(tmp_path / "knowledge.db")

    first = build_grouping_session(
        folder,
        knowledge_base=knowledge,
        classifier=_FakeClassifier(),
    )
    assert first.cut_after_indices == set()
    assert [len(product.images) for product in first.products] == [4]

    confirmed = confirm_grouping_boundaries(first, {1}, knowledge)
    learned = knowledge.get_learned_boundary_decisions(
        confirmed.image_hashes, confirmed.shot_types
    )
    second = build_grouping_session(
        folder,
        knowledge_base=knowledge,
        classifier=_FakeClassifier(),
    )

    assert learned == {0: False, 1: True, 2: False}
    assert second.cut_after_indices == {1}
    assert [len(product.images) for product in second.products] == [2, 2]
    events = diagnostics.snapshot()["grouping"]
    assert len(events) == 12
    assert events[0]["detected_shot_type"] == "FRONT"
    assert any(event["split_reason"] == "learned_boundary" for event in events)


def test_grouping_session_image_views_are_stable(tmp_path):
    path = _photo(tmp_path / "front.jpg")
    shot = _shot(path, ShotType.FRONT, 0)
    session = GroupingSession(str(tmp_path), [shot], products=[])

    assert session.image_paths == [path]
    assert session.image_hashes == ["hash-0"]
    assert session.shot_types == ["FRONT"]


def test_ui_editing_apis_preserve_image_metadata(tmp_path):
    paths = [str(tmp_path / f"{index}.jpg") for index in range(5)]
    source = ProductItem(image_paths=[])
    source.set_images(
        [
            ProductImage(paths[0], ImageType.FRONT),
            ProductImage(paths[1], ImageType.DETAIL),
            ProductImage(paths[2], ImageType.DETAIL),
        ]
    )
    target = ProductItem(image_paths=[])
    target.set_images(
        [
            ProductImage(paths[3], ImageType.FRONT),
            ProductImage(paths[4], ImageType.CARE_LABEL, label_confidence=0.9),
        ]
    )

    move_image_between_products(source, target, paths[1], target_index=1)
    assert [image.path for image in target.images][1] == str(Path(paths[1]).resolve())
    assert len(source.images) == 2

    created = split_product(target, [paths[1], paths[4]])
    assert {image.path for image in created.images} == {
        str(Path(paths[1]).resolve()),
        str(Path(paths[4]).resolve()),
    }
    assert created.product_id != target.product_id

    merge_products(source, [created])
    assert len(source.images) == 4
    with pytest.raises(ValueError):
        split_product(source, source.image_paths)


def test_photo_repair_preserves_product_data_and_membership(tmp_path):
    from core.grouping import repair_product_photo_roles
    from core.models import ProductItem, ProductImage
    paths = [_photo(tmp_path / f'20260923_1115{second:02d}.jpg') for second in (21,25,34,44,57)]
    product = ProductItem(image_paths=list(reversed(paths)), title='수정한 상품명', sale_price=35000, manual_fields={'title','sale_price'})
    classifications = [_shot(path, role, index) for index,(path,role) in enumerate(zip(paths,[ShotType.FRONT,ShotType.DETAIL,ShotType.BACK,ShotType.TAG,ShotType.CARE_LABEL]))]
    product_id = product.id
    repair_product_photo_roles([product], classifications)
    assert product.image_paths == paths
    assert product.representative_image == paths[0]
    assert product.id == product_id and product.title == '수정한 상품명' and product.sale_price == 35000
    assert product.manual_fields == {'title','sale_price'}
