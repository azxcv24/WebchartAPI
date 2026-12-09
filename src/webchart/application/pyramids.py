"""피라미드 빌드 유스케이스: 원본 → 격자 정렬 BucketStats 레벨 (계획 문서 1.3)."""

import logging
import math
import shutil
from collections.abc import Callable
from datetime import UTC, datetime

from webchart.application.windows import lattice_for, pyramid_dir
from webchart.config import settings
from webchart.core.errors import DatasetProcessingError
from webchart.domain.y_range import YRange
from webchart.infrastructure.pyramid_store import (
    DensityPlan,
    choose_max_level,
    new_storage_name,
    remove_old_storage,
)
from webchart.infrastructure.pyramid_store import build_pyramid as build_levels
from webchart.models.dataset import PYRAMID_FORMAT_VERSION, ColumnKind, DatasetMeta, PyramidInfo
from webchart.services.data.access import (
    exclusive_update,
    get_dataset_meta,
    raw_store,
    save_dataset_meta,
)

logger = logging.getLogger("webchart.application.pyramids")


def build_pyramid(
    dataset_id: str,
    x_column: str,
    columns: list[str] | None = None,
    *,
    skip_if_fresh: bool = False,
) -> PyramidInfo:
    """x 컬럼 하나에 대한 피라미드를 만들고 meta.json에 기록한다.

    Args:
        dataset_id: 데이터셋 ID
        x_column: 수치 또는 시간 컬럼
        columns: 집계할 y 컬럼. None이면 x를 뺀 모든 수치 컬럼
        skip_if_fresh: 지금 원본과 맞고 columns를 모두 담은 피라미드가 있으면 만들지 않고
            그것을 돌려준다 (자동 빌드가 워커 여럿에서 겹쳐 걸릴 때)

    빌드하는 동안 행 추가를 막는다 (빌드가 읽는 원본과 피라미드가 어긋나지 않게).
    """
    with exclusive_update(dataset_id):
        if skip_if_fresh:
            existing = _fresh_pyramid(get_dataset_meta(dataset_id), x_column, columns)
            if existing is not None:
                return existing
        return _build_locked(dataset_id, x_column, columns)


def _fresh_pyramid(
    meta: DatasetMeta, x_column: str, columns: list[str] | None
) -> PyramidInfo | None:
    info = meta.pyramids.get(x_column)
    if info is None or info.version != PYRAMID_FORMAT_VERSION:
        return None
    if info.data_version != meta.data_version:
        return None
    numeric = [c.name for c in meta.columns if c.kind is ColumnKind.NUMERIC and c.name != x_column]
    return info if set(columns or numeric) <= set(info.columns) else None


def _build_locked(dataset_id: str, x_column: str, columns: list[str] | None) -> PyramidInfo:
    meta = get_dataset_meta(dataset_id)
    kinds = {column.name: column.kind for column in meta.columns}
    if kinds.get(x_column) not in (ColumnKind.NUMERIC, ColumnKind.TIME):
        raise DatasetProcessingError(f"x_column '{x_column}'은 수치나 시간 컬럼이어야 한다")

    numeric = [name for name, kind in kinds.items() if kind is ColumnKind.NUMERIC]
    y_columns = [c for c in (columns or numeric) if c != x_column]
    not_numeric = [c for c in y_columns if kinds.get(c) is not ColumnKind.NUMERIC]
    if not_numeric:
        raise DatasetProcessingError(f"y 컬럼은 수치여야 한다: {not_numeric}")
    if not y_columns:
        raise DatasetProcessingError("피라미드에는 수치 y 컬럼이 하나 이상 필요하다")

    domain = lattice_for(meta, x_column, tile_size_px=1).domain
    max_level = choose_max_level(
        meta.row_count, len(y_columns), settings.pyramid_max_level, settings.pyramid_max_bytes
    )
    density = _density_plan(meta, y_columns, max_level)
    storage = new_storage_name()
    info = PyramidInfo(
        version=PYRAMID_FORMAT_VERSION,
        storage=storage,
        x_column=x_column,
        columns=y_columns,
        max_level=max_level,
        data_version=meta.data_version,
        domain_start=domain.start,
        domain_end=domain.end,
        density_max_level=density.max_level if density else None,
        density_rows=density.rows if density else 0,
        density_y_ranges=density.y_ranges if density else {},
    )
    storage_dir = pyramid_dir(dataset_id, x_column) / storage
    # 빌드 중인 피라미드를 알린다. 원본이 이 x로 정렬되어 있으면 완성 구간이 왼쪽부터 늘어,
    # 타일은 빌드가 끝나기 전에도 그 구간을 그려 보낸다 (스트리밍).
    _update_meta(dataset_id, lambda fresh: fresh.pyramid_builds.__setitem__(x_column, info))
    try:
        size_bytes = build_levels(
            raw_store(meta),
            storage_dir,
            x_column,
            y_columns,
            domain,
            max_level,
            density,
            x_is_sorted=meta.sort_column == x_column,
        )
    except BaseException:
        _update_meta(dataset_id, lambda fresh: fresh.pyramid_builds.pop(x_column, None))
        shutil.rmtree(storage_dir, ignore_errors=True)
        raise
    info = info.model_copy(update={"size_bytes": size_bytes, "built_at": datetime.now(UTC)})

    def finish(fresh: DatasetMeta) -> None:
        fresh.pyramids[x_column] = info
        fresh.pyramid_builds.pop(x_column, None)

    _update_meta(dataset_id, finish)
    remove_old_storage(pyramid_dir(dataset_id, x_column), keep=storage)
    logger.info(
        f"피라미드 빌드: {dataset_id}/{x_column} L0..L{max_level}, {size_bytes / 1e6:.1f} MB"
    )
    return info


def _update_meta(dataset_id: str, change: Callable[[DatasetMeta], object]) -> None:
    """meta.json을 다시 읽어 change만 적용해 저장한다.

    락 밖에서 meta를 고치는 작업(상태 기록 등)을 덮어쓰지 않도록 피라미드 항목만 바꾼다.
    """
    fresh = get_dataset_meta(dataset_id)
    change(fresh)
    save_dataset_meta(fresh)


# 밀도 최상세 레벨의 셀 수 상한 (데이터 행 수 대비)
MAX_DENSITY_CELLS_PER_ROW = 4


def _density_plan(meta: DatasetMeta, y_columns: list[str], max_level: int) -> DensityPlan | None:
    """밀도 레벨 명세. y 범위는 GLOBAL 정책과 같은 전역 자동 범위다 (통계가 없는 컬럼은 뺀다)."""
    y_ranges = {}
    for column in meta.columns:
        if column.name in y_columns and column.min_numeric is not None:
            assert column.max_numeric is not None
            y_ranges[column.name] = YRange.autoscaled(
                column.min_numeric, column.max_numeric
            ).as_tuple()
    if not y_ranges:
        return None
    # 셀 수(2^L × 행 수)가 데이터 행 수의 몇 배를 넘지 않게 한다. 작은 데이터에 수백만 셀
    # 격자를 만들면 거의 비어 있고 공간만 차지한다. 그보다 깊은 줌은 원본을 세도 싸다.
    by_rows = int(math.floor(math.log2(max(1, MAX_DENSITY_CELLS_PER_ROW * meta.row_count
                                            // settings.density_rows))))  # fmt: skip
    return DensityPlan(
        max_level=max(0, min(max_level, settings.density_max_level, by_rows)),
        rows=settings.density_rows,
        y_ranges=y_ranges,
    )
