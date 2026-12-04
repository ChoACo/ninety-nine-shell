from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from core.exporter import export_bunjang_excel
from core.image_studio import (
    BACKUP_FOLDER_NAME,
    REVIEW_FOLDER_NAME,
    is_studio_eligible,
)
from core.models import ImageType, ProductItem, normalize_image_type


@dataclass(slots=True)
class ExportBundleResult:
    excel_path: Path
    exported_product_ids: list[str] = field(default_factory=list)
    originals_moved: list[str] = field(default_factory=list)
    review_moved: list[str] = field(default_factory=list)
    studio_committed: list[str] = field(default_factory=list)


def default_export_path(source_root: str | Path) -> Path:
    root = Path(source_root).expanduser().resolve()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return root / f"번개장터_상품_{timestamp}.xlsx"


def _safe_relative(source: Path, root: Path) -> Path:
    try:
        return source.resolve().relative_to(root)
    except ValueError as exc:
        raise ValueError(f"선택 폴더 밖의 사진은 내보낼 수 없습니다: {source}") from exc


def _available_destination(destination: Path) -> Path:
    if not destination.exists():
        return destination
    for suffix in range(2, 10_000):
        candidate = destination.with_name(
            f"{destination.stem}_{suffix}{destination.suffix}"
        )
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"파일 이름 충돌을 해결할 수 없습니다: {destination.name}")


def export_workspace_bundle(
    all_products: Iterable[ProductItem],
    selected_products: Iterable[ProductItem],
    source_root: str | Path,
    *,
    studio_mapping: Mapping[str, str] | None = None,
    output_path: str | Path | None = None,
    progress_callback: Callable[[int], None] | None = None,
    cancel_token: Any = None,
) -> ExportBundleResult:
    """Create the workbook and commit the requested folder layout atomically."""

    root = Path(source_root).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"선택한 사진 폴더를 찾을 수 없습니다: {root}")
    all_items = list(all_products)
    selected = list(selected_products)
    if not selected:
        raise ValueError("엑셀로 내보낼 상품을 하나 이상 선택해 주세요.")
    selected_ids = {product.id for product in selected}
    excluded = [product for product in all_items if product.id not in selected_ids]
    mapping = {
        str(Path(source).expanduser().resolve()): str(
            Path(staged).expanduser().resolve()
        )
        for source, staged in dict(studio_mapping or {}).items()
    }
    destination = (
        Path(output_path).expanduser().resolve()
        if output_path is not None
        else default_export_path(root)
    )
    if destination.parent != root:
        raise ValueError("내보내기 엑셀은 선택한 사진 폴더에 생성되어야 합니다.")
    destination = _available_destination(destination.with_suffix(".xlsx"))
    # Keep this name deliberately short: openpyxl creates another temporary
    # sibling and Windows still encounters legacy MAX_PATH environments.
    temporary_excel = root / f".nn-export-{uuid4().hex[:8]}.xlsx"
    moves: list[tuple[Path, Path]] = []
    staging_root = (root / ".ninety-nine-studio").resolve()
    _safe_relative(staging_root, root)
    # Validate the complete move set before the first workbook or photo mutation.
    for product in all_items + selected:
        for image in product.images:
            _safe_relative(Path(image.path), root)
    staged_paths: set[Path] = set()
    for source_text, staged_text in mapping.items():
        source, staged = Path(source_text), Path(staged_text)
        _safe_relative(source, root)
        if staged == source:
            continue  # Already committed studio output; never back it up again.
        _safe_relative(staged, staging_root)
        if staged in staged_paths:
            raise ValueError("동일 스튜디오 작업본을 여러 사진에 사용할 수 없습니다.")
        staged_paths.add(staged)
    excel_committed = False

    def check_cancelled() -> None:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

    def move(source: Path, target: Path) -> Path:
        target = _available_destination(target)
        _safe_relative(target, root)
        target.parent.mkdir(parents=True, exist_ok=True)
        source.replace(target)
        moves.append((source, target))
        return target

    result = ExportBundleResult(
        excel_path=destination,
        exported_product_ids=[product.id for product in selected],
    )
    try:
        check_cancelled()
        export_bunjang_excel(
            selected,
            temporary_excel,
            prefer_studio_images=True,
            progress_callback=(
                (lambda value: progress_callback(int(value * 0.45)))
                if progress_callback
                else None
            ),
        )
        selected_sources = {
            str(Path(image.path).expanduser().resolve())
            for product in selected
            for image in product.images
            if is_studio_eligible(image.image_type)
            # Legacy unclassified photos are never studio-rendered, but callers
            # may still provide an explicit mapping for them.
            or normalize_image_type(image.image_type) == ImageType.UNKNOWN
        }
        excluded_sources = {
            str(Path(image.path).expanduser().resolve())
            for product in excluded
            for image in product.images
        } - selected_sources

        commit_pairs = [
            (Path(source), Path(staged))
            for source, staged in mapping.items()
            if source != staged and source in selected_sources and Path(source).is_file() and Path(staged).is_file()
        ]
        total_actions = max(1, len(commit_pairs) * 2 + len(excluded_sources) + 1)
        completed = 0
        for source, staged in commit_pairs:
            check_cancelled()
            relative = _safe_relative(source, root)
            backup = move(source, root / BACKUP_FOLDER_NAME / relative)
            result.originals_moved.append(str(backup))
            completed += 1
            committed = move(staged, source)
            result.studio_committed.append(str(committed))
            completed += 1
            if progress_callback:
                progress_callback(45 + int(completed / total_actions * 50))

        for source_text in sorted(excluded_sources, key=str.casefold):
            check_cancelled()
            source = Path(source_text)
            if not source.is_file():
                continue
            relative = _safe_relative(source, root)
            review = move(source, root / REVIEW_FOLDER_NAME / relative)
            result.review_moved.append(str(review))
            completed += 1
            if progress_callback:
                progress_callback(45 + int(completed / total_actions * 50))

        check_cancelled()
        os.replace(temporary_excel, destination)
        excel_committed = True
        for source_text in excluded_sources:
            staged_text = mapping.get(source_text)
            staged = Path(staged_text) if staged_text else None
            if staged is None:
                continue
            try:
                staged.relative_to(staging_root)
            except ValueError:
                continue
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass
        # Remove only empty generated directories, never user folders.
        generated_directories = sorted(
            {
                Path(staged).parent
                for source, staged in mapping.items()
                if source in excluded_sources
            },
            key=lambda path: len(path.parts),
            reverse=True,
        )
        for directory in generated_directories:
            current = directory
            while current != staging_root:
                try:
                    current.relative_to(staging_root)
                    current.rmdir()
                except (OSError, ValueError):
                    break
                current = current.parent
        try:
            staging_root.rmdir()
        except OSError:
            pass
        if progress_callback:
            progress_callback(100)
    except Exception:
        if excel_committed:
            # Cleanup/notification failure cannot undo a published workbook after
            # excluded staging files have already been discarded.
            import traceback
            from core.diagnostics import diagnostics
            diagnostics.log_system_error("core.export_bundle.post_commit", traceback.format_exc())
            return result
        for original, moved_to in reversed(moves):
            if moved_to.is_file():
                original.parent.mkdir(parents=True, exist_ok=True)
                moved_to.replace(original)
        raise
    finally:
        if temporary_excel.is_file():
            temporary_excel.unlink()
    return result


__all__ = ["ExportBundleResult", "default_export_path", "export_workspace_bundle"]
