"""격자 하나에 대한 시리즈 집계(SeriesWindow)를 가져온다: 어느 저장소를 읽을지 정하는 곳.

경로 선택 (계획 문서 2.4)
1. 피라미드 레벨 격자가 요청 격자와 경계가 맞으면 → 피라미드 (정확)
   타일은 항상 여기에 해당한다 (L = z + log2(타일 px · dpr) ≤ 최대 레벨일 때).
   열 하나가 레벨 버킷을 너무 많이 묶으면(MAX_ALIGNED_BUCKETS_PER_COLUMN 초과) 3으로 간다.
2. 원본 읽기량이 예산 안이면 → 원본 즉석 집계 (정확)
3. 피라미드가 있으면 → 피라미드를 픽셀 열로 정확히 다시 묶기 (application/view_regroup.py).
   열 경계에 걸친 최상세 버킷만 원본으로 나눈다. 그 원본이 예산을 넘으면 걸친 버킷 하나
   폭 이내의 근사로 남기고 exact=false로 표시한다
4. 그 외 → 원본 즉석 집계 (정확하지만 읽는 행 수에 비례해 느리다).
   자동 피라미드 대상이면 기다리게 하지 않고 PyramidBuildingError(503)로 돌려보낸다
   (application/pyramid_jobs.py).

타일은 피라미드를 만드는 중에도 그린다 (스트리밍). 빌드 중인 피라미드의 완성 구간 안에 있는
타일은 정확하고, 완성 구간에 걸친 타일은 원본이 예산 안이면 원본으로, 아니면 완성 구간만 채운
부분 타일(is_partial)로 그린다. WS 프레임은 빌드가 진행되는 대로 부분 타일을 다시 보낸다.

x범위를 지정하지 않은 정적 렌더는 snap_auto_view로 자동 범위를 최상세 버킷 경계에 맞춘다.
그러면 열 경계에 걸친 버킷이 없어 3이 원본을 읽지 않고도 정확하다.

결과에는 정확 여부(exact)와 출처(source)가 붙어 응답 헤더까지 전달된다 (P3).
"""

import hashlib
import logging
import math
from dataclasses import dataclass
from pathlib import Path

from webchart.application.pyramid_jobs import require_pyramid
from webchart.application.view_regroup import regroup_view
from webchart.config import settings
from webchart.domain.bucket_stats import BucketStats
from webchart.domain.geometry import BucketGrid, PixelLattice, TileAddress, XRange
from webchart.domain.projection import SeriesWindow
from webchart.infrastructure.pyramid_store import PyramidReader
from webchart.models.dataset import PYRAMID_FORMAT_VERSION, DatasetMeta, PyramidInfo
from webchart.services.data.access import raw_store

logger = logging.getLogger("webchart.application.windows")

SOURCE_RAW = "raw"


@dataclass(frozen=True, slots=True)
class WindowSet:
    """시리즈별 집계 창과 그 출처.

    Attributes:
        windows: y 컬럼 이름 → 창 (요청한 순서)
        is_exact: 원본 전체로 그린 그림과 같음을 보증하는지
        source: "raw" 또는 "pyramid:L{레벨}"
        is_partial: 빌드 중인 피라미드의 완성 구간까지만 채운 창 (나머지는 비어 있다).
            빌드가 진행되면 다시 그려야 하고 캐시하지 않는다.
    """

    windows: dict[str, SeriesWindow]
    is_exact: bool
    source: str
    is_partial: bool = False

    def cropped(self, first: int, count: int) -> "WindowSet":
        """격자의 버킷 [first, first + count)만 남긴 창 (이웃 없음). 덧그리기 여백을 뺄 때 쓴다."""
        windows = {
            name: SeriesWindow(
                grid=window.grid.sub_grid(first, count),
                stats=window.stats.take(slice(first, first + count)),
                lead=BucketStats.empty(0),
                trail=BucketStats.empty(0),
            )
            for name, window in self.windows.items()
        }
        return WindowSet(windows, self.is_exact, self.source, self.is_partial)

    @classmethod
    def joined(cls, parts: list["WindowSet"]) -> "WindowSet":
        """이웃한 격자들(왼쪽부터, 같은 버킷 폭)의 창을 하나로 잇는다 (프레임의 보이는 타일들)."""
        windows = {}
        for name in parts[0].windows:
            series = [part.windows[name] for part in parts]
            first_grid = series[0].grid
            windows[name] = SeriesWindow(
                grid=BucketGrid(
                    first_grid.origin,
                    first_grid.bucket_width,
                    sum(window.grid.bucket_count for window in series),
                ),
                stats=BucketStats.concat([window.stats for window in series]),
                lead=series[0].lead,
                trail=series[-1].trail,
            )
        return cls(
            windows,
            is_exact=all(part.is_exact for part in parts),
            source="+".join(dict.fromkeys(part.source for part in parts)),
            is_partial=any(part.is_partial for part in parts),
        )

    def y_bounds(self) -> tuple[float, float] | None:
        """격자 안(이웃 제외) 모든 시리즈의 y 최솟값·최댓값."""
        bounds = [b for w in self.windows.values() if (b := w.stats.y_bounds()) is not None]
        if not bounds:
            return None
        return min(low for low, _ in bounds), max(high for _, high in bounds)


def lattice_for(meta: DatasetMeta, x_column: str, tile_size_px: int) -> PixelLattice:
    """데이터셋 x 컬럼의 타일 격자.

    고정된 범위(meta.x_domains, 피라미드 빌드·실시간 추가 때 정해진다)가 있으면 그것을,
    없으면 컬럼 통계(정규 좌표 최솟값·최댓값)를 쓴다. 통계도 없으면 [0, 1)로 대체한다
    (타일 위치가 데이터와 맞지 않으므로 경고).
    """
    if x_column in meta.x_domains:
        return PixelLattice(XRange(*meta.x_domains[x_column]), tile_size_px)
    column = next((c for c in meta.columns if c.name == x_column), None)
    if column is not None and column.min_numeric is not None and column.max_numeric is not None:
        return PixelLattice.from_data_bounds(column.min_numeric, column.max_numeric, tile_size_px)
    logger.warning(
        f"x 컬럼 '{x_column}'의 수치 범위를 알 수 없어 [0, 1) 격자로 대체한다 "
        f"(dataset={meta.dataset_id})"
    )
    return PixelLattice(XRange(0.0, 1.0), tile_size_px)


def pyramid_dir(dataset_id: str, x_column: str) -> Path:
    """x 컬럼 하나의 피라미드 디렉터리.

    컬럼 이름은 사용자 데이터에서 오므로 그대로 경로 조각으로 쓸 수 없는 이름(`..`, `/` 포함 등)은
    해시로 바꾼다. 그렇지 않으면 빌드 뒤 옛 저장본 정리가 데이터셋 밖을 지울 수 있다.
    평범한 이름은 이전 버전과 같은 경로를 쓴다 (기존 피라미드를 그대로 읽는다).
    """
    from webchart.services.data.access import dataset_dir

    base = dataset_dir(dataset_id) / "pyramid"
    if x_column in ("", ".", "..") or any(c in x_column for c in "/\\\0") or len(x_column) > 200:
        name = "_h_" + hashlib.sha256(x_column.encode("utf-8")).hexdigest()[:24]
    else:
        name = x_column
    path = base / name
    if path.parent != base:  # 방어: 어떤 경우에도 pyramid/ 바로 아래여야 한다
        raise ValueError(f"잘못된 피라미드 경로: {x_column!r}")
    return path


def usable_pyramid(
    meta: DatasetMeta, x_column: str, y_columns: list[str], allow_building: bool = False
) -> PyramidReader | None:
    """지금 원본과 맞고 요청한 시리즈를 모두 담은 피라미드. 없으면 None.

    allow_building이면 다 만든 피라미드가 없을 때 빌드 중인 피라미드를 돌려준다
    (reader.is_partial, 완성 구간은 reader.complete_buckets). 타일만 쓴다.
    """
    reader = _open_pyramid(meta, x_column, y_columns, meta.pyramids.get(x_column), False)
    if reader is None and allow_building:
        info = meta.pyramid_builds.get(x_column)
        reader = _open_pyramid(meta, x_column, y_columns, info, True)
    return reader


def pyramid_build_progress(meta: DatasetMeta, x_column: str, y_columns: list[str]) -> float | None:
    """타일이 빌드 중인 피라미드를 쓰고 있으면 그 진행률(0..1). 아니면 None."""
    reader = usable_pyramid(meta, x_column, y_columns, allow_building=True)
    return reader.progress() if reader is not None and reader.is_partial else None


def _open_pyramid(
    meta: DatasetMeta,
    x_column: str,
    y_columns: list[str],
    info: PyramidInfo | None,
    building: bool,
) -> PyramidReader | None:
    if info is None or info.version != PYRAMID_FORMAT_VERSION:
        return None
    if info.data_version != meta.data_version:
        return None  # 재인제스트 이후의 낡은 피라미드
    if not set(y_columns) <= set(info.columns):
        return None
    try:
        return PyramidReader(pyramid_dir(meta.dataset_id, x_column), info, building=building)
    except (ValueError, OSError) as error:
        logger.warning(f"피라미드를 열 수 없어 원본을 쓴다: {error}")
        return None


def fetch_tile_windows(
    meta: DatasetMeta,
    x_column: str,
    y_columns: list[str],
    lattice: PixelLattice,
    tile: TileAddress,
    dpr: int,
    padding: int = 0,
) -> WindowSet:
    """타일 하나의 창. 타일 격자는 피라미드 레벨 격자의 일부라 어느 경로든 정확하다.

    padding > 0이면 타일 양옆으로 버킷 padding개씩 더 넓은 격자를 쓴다 (덧그리기 여백).
    여백도 같은 레벨 격자라 정확하다.
    """
    tile_grid = lattice.tile_grid(tile, dpr)
    grid = BucketGrid(
        tile_grid.origin - padding * tile_grid.bucket_width,
        tile_grid.bucket_width,
        tile_grid.bucket_count + 2 * padding,
    )
    level_number = lattice.tile_level(tile.zoom, dpr)
    reader = usable_pyramid(meta, x_column, y_columns, allow_building=True)
    if (
        reader is not None
        and level_number <= reader.info.max_level
        and reader.lattice.domain == lattice.domain
    ):
        level = reader.level(level_number)
        first = tile.index * tile_grid.bucket_count - padding
        complete = reader.complete_buckets(level_number)
        source = f"pyramid:L{level_number}"
        if first + grid.bucket_count <= complete or not reader.is_partial:
            windows = {s: reader.window(level, s, first, grid.bucket_count) for s in y_columns}
            return WindowSet(windows, is_exact=True, source=source)
        # 빌드 중이고 타일이 완성 구간에 걸친다: 원본이 싸면 원본으로, 아니면 완성 구간만
        rows = raw_store(meta).estimate_rows(x_column, grid.x_range)
        if rows <= settings.exact_raw_row_budget:
            return _raw_windows(meta, x_column, y_columns, grid)
        windows = {
            s: reader.window(level, s, first, grid.bucket_count, limit=complete) for s in y_columns
        }
        return WindowSet(windows, is_exact=False, source=f"{source}:building", is_partial=True)
    if reader is None:
        rows = raw_store(meta).estimate_rows(x_column, grid.x_range)
        require_pyramid(meta, x_column, rows, settings.exact_raw_row_budget)
    return _raw_windows(meta, x_column, y_columns, grid)


def fetch_view_windows(
    meta: DatasetMeta,
    x_column: str,
    y_columns: list[str],
    grid: BucketGrid,
    raw_row_budget: int | None = None,
) -> WindowSet:
    """임의의 x 구간·폭(정적 렌더, 뷰포트 y범위 계산)의 창. 경로 선택은 모듈 설명 참고."""
    budget = settings.exact_raw_row_budget if raw_row_budget is None else raw_row_budget
    reader = usable_pyramid(meta, x_column, y_columns)

    aligned = None
    if reader is not None:
        aligned = _aligned_level(reader, grid)
        ratio = None if aligned is None else _buckets_per_column(reader, grid, aligned)
        if aligned is not None and ratio is not None and ratio <= MAX_ALIGNED_BUCKETS_PER_COLUMN:
            level = reader.level(aligned)
            windows = {s: reader.regrouped_window(level, s, grid) for s in y_columns}
            return WindowSet(windows, is_exact=True, source=f"pyramid:L{aligned}")

    store = raw_store(meta)
    if reader is None:
        require_pyramid(meta, x_column, store.estimate_rows(x_column, grid.x_range), budget)
        return _raw_windows(meta, x_column, y_columns, grid)
    if aligned is None and store.estimate_rows(x_column, grid.x_range) <= budget:
        return _raw_windows(meta, x_column, y_columns, grid)

    # 경계가 맞는 격자도 여기로 온다 (열이 넓어 2진 블록으로 읽는 편이 싸다). 걸친 버킷이 없어
    # 원본을 읽지 않는다.
    regrouped = regroup_view(reader, store, x_column, y_columns, grid, budget)
    return WindowSet(regrouped.windows, regrouped.is_exact, regrouped.source)


# 경계가 맞는 레벨 버킷을 열마다 통째로 읽어 묶는 상한. 넘으면 view_regroup이 2진 블록으로
# 읽는다 (열 하나에 레벨마다 버킷 2개 이하).
MAX_ALIGNED_BUCKETS_PER_COLUMN = 64
# snap_auto_view가 자동 범위를 넓혀도 되는 최대 폭 (데이터 영역 픽셀)
MAX_AUTO_VIEW_WIDENING_PX = 1.0


def snap_auto_view(
    meta: DatasetMeta,
    x_column: str,
    y_columns: list[str],
    view: XRange,
    width_px: int,
    raw_row_budget: int | None = None,
) -> XRange:
    """자동 x범위(정적 렌더)를 피라미드 최상세 버킷 경계에 맞춰 1픽셀 미만으로 넓힌다.

    시작을 최상세 버킷 경계로 내리고, 열 하나가 최상세 버킷 정수 개가 되도록 끝을 늘린다.
    그러면 열 경계가 모두 버킷 경계라 경계에 걸친 버킷이 없고, 원본을 읽지 않아도 정확하다.

    다음이면 view를 그대로 돌려준다.
    - 피라미드가 없거나, 원본 읽기량이 예산 안이다 (원본 즉석 집계로 이미 정확하다)
    - 최상세 버킷이 화면에 비해 거칠어 MAX_AUTO_VIEW_WIDENING_PX보다 넓혀야 한다
    """
    budget = settings.exact_raw_row_budget if raw_row_budget is None else raw_row_budget
    reader = usable_pyramid(meta, x_column, y_columns)
    if reader is None or width_px <= 0 or view.width <= 0:
        return view
    if raw_store(meta).estimate_rows(x_column, view) <= budget:
        return view

    finest = reader.lattice.level_grid(reader.info.max_level)
    bucket_width = finest.bucket_width
    first_bucket = math.floor((view.start - finest.origin) / bucket_width)
    start = finest.origin + first_bucket * bucket_width
    per_column = math.ceil((view.end - start) / (width_px * bucket_width))
    end = start + per_column * width_px * bucket_width
    widening_px = (end - start - view.width) / view.width * width_px
    if widening_px > MAX_AUTO_VIEW_WIDENING_PX:
        return view
    return XRange(start, end)


def _raw_windows(
    meta: DatasetMeta, x_column: str, y_columns: list[str], grid: BucketGrid
) -> WindowSet:
    windows = raw_store(meta).aggregate(x_column, y_columns, grid)
    return WindowSet(windows, is_exact=True, source=SOURCE_RAW)


def _aligned_level(reader: PyramidReader, grid: BucketGrid) -> int | None:
    """요청 격자의 모든 경계가 레벨 경계와 겹치는 가장 거친 레벨."""
    for level in range(reader.info.max_level + 1):
        if grid.alignment_ratio(reader.lattice.level_grid(level)) is not None:
            return level
    return None


def _buckets_per_column(reader: PyramidReader, grid: BucketGrid, level: int) -> int | None:
    return grid.alignment_ratio(reader.lattice.level_grid(level))
