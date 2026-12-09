"""2D 밀도 격자 가져오기 (scatter, heatmap, 계획 문서 2.6).

경로 선택은 windows.py와 같은 원칙이다.
1. 밀도 피라미드가 있고 요청 격자와 정렬되면(열 경계·y범위·행 수) → 피라미드 (정확)
2. 원본 읽기량이 예산 안이거나 피라미드가 없으면 → 원본을 로우그룹씩 읽어 센다 (정확).
   피라미드가 없는데 예산을 넘고 자동 피라미드 대상이면 PyramidBuildingError(503)
3. 그 외 → 피라미드 셀을 픽셀로 다시 묶는다 (근사, exact=false)

타일은 피라미드를 만드는 중에도 그린다 (windows.py와 같다). 밀도 레벨의 완성된 x 열 안이면 다 만든
피라미드와 같은 값이고, 걸치면 원본(예산 안)이나 완성 열만 채운 부분 타일(is_partial)이다.
"""

import math
from dataclasses import dataclass

import numpy as np

from webchart.application.pyramid_jobs import require_pyramid
from webchart.application.windows import SOURCE_RAW, usable_pyramid
from webchart.config import settings
from webchart.domain.geometry import BucketGrid, PixelLattice, TileAddress
from webchart.domain.projection import DensityGrid, add_points, empty_density
from webchart.domain.y_range import YRange
from webchart.infrastructure.pyramid_store import PyramidReader
from webchart.models.dataset import DatasetMeta
from webchart.services.data.access import raw_store


@dataclass(frozen=True, slots=True)
class DensityResult:
    density: DensityGrid
    is_exact: bool
    source: str
    is_partial: bool = False  # 빌드 중 완성 열까지만 센 결과 (캐시하지 않는다)


def fetch_tile_density(
    meta: DatasetMeta,
    x_column: str,
    y_column: str,
    lattice: PixelLattice,
    tile: TileAddress,
    dpr: int,
    y_range: YRange,
) -> DensityResult:
    grid = lattice.tile_grid(tile, dpr)
    return fetch_view_density(
        meta, x_column, y_column, grid, y_range, rows=grid.bucket_count, allow_building=True
    )


def fetch_view_density(
    meta: DatasetMeta,
    x_column: str,
    y_column: str,
    grid: BucketGrid,
    y_range: YRange,
    rows: int,
    raw_row_budget: int | None = None,
    allow_building: bool = False,
) -> DensityResult:
    budget = settings.exact_raw_row_budget if raw_row_budget is None else raw_row_budget
    reader = usable_pyramid(meta, x_column, [y_column], allow_building=allow_building)
    level = _density_level(reader, y_column, grid) if reader is not None else None
    if reader is not None and reader.is_partial:
        if level is None:
            reader = None  # 밀도 레벨이 없는 빌드: 피라미드가 없을 때와 같다
        else:
            building = _building_density(meta, reader, x_column, y_column, grid, y_range, rows,
                                         level, budget)  # fmt: skip
            if building is not None:
                return building

    if reader is not None and level is not None:
        density, is_exact = reader.density(level, y_column, grid, *y_range.as_tuple(), rows)
        if is_exact:
            return DensityResult(density, True, f"pyramid:D{level}")

    store = raw_store(meta)
    if reader is None:
        require_pyramid(meta, x_column, store.estimate_rows(x_column, grid.x_range), budget)
    if reader is None or level is None or store.estimate_rows(x_column, grid.x_range) <= budget:
        return DensityResult(_raw_density(meta, x_column, y_column, grid, y_range, rows), True,
                             SOURCE_RAW)  # fmt: skip
    return DensityResult(density, False, f"pyramid:D{level}")


def _building_density(
    meta: DatasetMeta,
    reader: PyramidReader,
    x_column: str,
    y_column: str,
    grid: BucketGrid,
    y_range: YRange,
    rows: int,
    level: int,
    budget: int,
) -> DensityResult | None:
    """빌드 중인 피라미드로 센다. 격자가 완성 열 안이면 None (다 만든 피라미드와 같은 경로)."""
    complete = reader.complete_density_columns(level)
    level_grid = reader.lattice.level_grid(level)
    needed = int(np.clip(level_grid.index_of(np.array([grid.end]))[0] + 1, 0,
                         level_grid.bucket_count))  # fmt: skip
    if needed <= complete:
        return None
    if raw_store(meta).estimate_rows(x_column, grid.x_range) <= budget:
        return DensityResult(_raw_density(meta, x_column, y_column, grid, y_range, rows), True,
                             SOURCE_RAW)  # fmt: skip
    density, _ = reader.density(level, y_column, grid, *y_range.as_tuple(), rows, limit=complete)
    return DensityResult(density, False, f"pyramid:D{level}:building", is_partial=True)


def _density_level(reader: PyramidReader, y_column: str, grid: BucketGrid) -> int | None:
    """열 폭 이하 셀을 가진 가장 거친 밀도 레벨 (피라미드 상한을 넘으면 최상세)."""
    if not reader.has_density(y_column):
        return None
    assert reader.info.density_max_level is not None
    wanted = math.ceil(math.log2(reader.lattice.domain.width / grid.bucket_width) - 1e-9)
    return max(0, min(reader.info.density_max_level, wanted))


def _raw_density(
    meta: DatasetMeta,
    x_column: str,
    y_column: str,
    grid: BucketGrid,
    y_range: YRange,
    rows: int,
) -> DensityGrid:
    density = empty_density(grid, y_range.low, y_range.high, rows)
    for x, values in raw_store(meta).scan(x_column, [y_column], grid.x_range):
        add_points(density, x, values[y_column])
    return density
