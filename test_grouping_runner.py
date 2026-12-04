from __future__ import annotations

import argparse
import sys
from pathlib import Path

from core.grouping import ImageType, ProductItem, group_images
from core.vision_classifier import VisionClassifierConfig


def _configure_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def _names(product: ProductItem, *image_types: ImageType) -> str:
    accepted = set(image_types)
    names = [
        Path(image.path).name
        for image in product.images
        if image.image_type in accepted
    ]
    return ", ".join(names) if names else "없음"


def format_product_line(index: int, product: ProductItem) -> str:
    """Format one group for quick verification against the physical shoot."""

    front = (
        Path(product.representative_image).name
        if product.representative_image
        else "없음"
    )
    return (
        f"상품 {index:03d}: {len(product.images)}장 "
        f"(정면: {front}, 목택: {_names(product, ImageType.TAG, ImageType.NECK_TAG)}, "
        f"케어택: {_names(product, ImageType.CARE_LABEL)}, "
        f"하자/디테일: {_names(product, ImageType.DEFECT, ImageType.DETAIL)})"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="촬영 원본 사진 폴더를 자동 그룹핑 결과와 함께 콘솔에서 확인합니다."
    )
    parser.add_argument("folder", type=Path, help="입력 사진 폴더 경로")
    parser.add_argument(
        "--model",
        choices=("google/gemini-2.0-flash-001", "openai/gpt-4o-mini"),
        default="google/gemini-2.0-flash-001",
        help="OpenRouter 그룹핑 모델",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_console()
    args = build_parser().parse_args(argv)
    try:
        products = group_images(
            args.folder,
            classifier_config=VisionClassifierConfig.from_environment(
                model=args.model
            ),
        )
    except (NotADirectoryError, ValueError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2

    print(f"총 {len(products)}개 상품 · 사진 {sum(len(p.images) for p in products)}장")
    for index, product in enumerate(products, start=1):
        print(format_product_line(index, product))
        print(f"  분석 근거: {product.analysis_source}")
    if not products:
        print("그룹핑되는 상품을 찾지 못했습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
