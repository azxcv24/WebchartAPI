"""피라미드 저장소: 격자 정렬 BucketStats 레벨 (계획 문서 2.2~2.4, 2.8, 4.3).

파일 구조: `datasets/{id}/pyramid/{x_column}/{storage}/`
- `L{level}/{컬럼}.npy`: 레벨 하나 = 컬럼별 numpy 배열 파일. 원소 i = 버킷 i (조밀 배열).
  컬럼은 `row_count`(버킷의 행 수, 결측 y 포함)와 시리즈마다 `{시리즈}:{BucketStats 필드}`.
- `D{level}/{시리즈}.npy`: 2D 밀도 개수 (x 열 우선, 열마다 y 행 rows개가 연속).
- 읽을 때 mmap으로 연다. 파이썬 힙 밖의 OS 페이지 캐시를 그대로 쓰므로(제로카피) RAM이 큰
  서버에서는 자주 쓰는 레벨이 자연히 메모리에 상주한다 (P6).
- 실시간 추가(append)는 같은 파일을 쓰기 가능한 mmap으로 열어 해당 버킷만 merge한다.
  그래서 Arrow IPC(읽기 전용 매핑) 대신 .npy를 쓴다.
- `{storage}`는 빌드·격자 확장마다 새로 만드는 디렉터리 이름이다. meta.json이 새 이름을
  가리키는 순간 읽는 쪽이 한 번에 넘어가, 반쯤 바뀐 피라미드를 읽는 일이 없다.

빌드: 원본 로우그룹을 하나씩 읽어 최상세 레벨에 merge하고(메모리 = 최상세 레벨 + 로우그룹 1개),
상위 레벨은 아래 레벨 버킷을 2개씩 merge해 만든다. BucketStats가 모노이드라 결과가 정확하다.
"""

import logging
import math
import os
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa

from webchart.core.errors import DatasetProcessingError
from webchart.domain.bucket_stats import (
    BucketStats,
    IntArray,
    aggregate_sorted,
    merge_into,
)
from webchart.domain.geometry import BucketGrid, PixelLattice, XRange
from webchart.domain.projection import DensityGrid, SeriesWindow, add_points, empty_density
from webchart.infrastructure.raw_store import RawStore
from webchart.models.dataset import PyramidInfo
from webchart.services.data.x_domain import canonical_from_arrow

logger = logging.getLogger("webchart.infrastructure.pyramid_store")

_STAT_FIELDS = tuple(BucketStats.__dataclass_fields__)
_ROW_COUNT = "row_count"

# 버킷 하나·시리즈 하나의 크기 (BucketStats 필드 12개 × 8바이트)
_BYTES_PER_SERIES_BUCKET = 8 * len(_STAT_FIELDS)

# 이웃 버킷을 찾을 때 처음 훑는 폭. 못 찾으면 4배씩 넓힌다.
_NEIGHBOR_SEARCH_START = 1024


def stat_column(series: str, field: str) -> str:
    return f"{series}:{field}"


def level_dir(storage_dir: Path, level: int) -> Path:
    return storage_dir / f"L{level}"


def density_dir(storage_dir: Path, level: int) -> Path:
    return storage_dir / f"D{level}"


def new_storage_name() -> str:
    return uuid.uuid4().hex[:12]


# 최상세 레벨 버킷 하나에 들어가는 평균 행 수의 하한. 버킷(시리즈당 96바이트)이 원본 행보다
# 훨씬 크므로, 버킷당 행이 적으면 피라미드가 원본보다 커진다. 그보다 깊은 줌은 원본을 읽어도
# 범위가 좁아 싸다 (zone map 범위 읽기).
MIN_ROWS_PER_FINEST_BUCKET = 16


def choose_max_level(row_count: int, series_count: int, max_level: int, max_bytes: int) -> int:
    """최상세 레벨을 고른다.

    - 버킷당 평균 MIN_ROWS_PER_FINEST_BUCKET행 이상이 되게 한다 (피라미드 < 원본 크기)
    - 모든 레벨의 합(최상세의 약 2배)이 max_bytes 안에 들어오게 한다
    - 설정 상한 max_level을 넘지 않는다
    """
    bytes_per_bucket = 8 + _BYTES_PER_SERIES_BUCKET * series_count
    by_budget = int(math.floor(math.log2(max(1, max_bytes // (2 * bytes_per_bucket)))))
    by_rows = int(math.floor(math.log2(max(1, row_count // MIN_ROWS_PER_FINEST_BUCKET))))
    return max(0, min(max_level, by_budget, by_rows))


@dataclass(frozen=True, slots=True)
class DensityPlan:
    """2D 밀도 피라미드 명세 (scatter, heatmap, 계획 문서 2.6).

    레벨 L은 x를 2^L 열, y를 `rows`행으로 나눈 점 개수 격자다. y 범위는 시리즈마다
    전역 자동 범위(GLOBAL 정책의 y범위와 같다)라, 그 범위로 그리는 타일만 정확히 쓸 수 있다.
    rows가 타일 높이(px · dpr)의 배수라 행을 묶으면 타일 픽셀 행과 정확히 맞는다.
    """

    max_level: int
    rows: int
    y_ranges: dict[str, tuple[float, float]]


# 빌드 중 진행 파일: 레벨마다 완성된(더 바뀌지 않는) 앞쪽 버킷 수 (int64, 레벨 0..max_level)
PROGRESS_FILE = "progress.npy"
# 밀도 레벨의 진행 파일: 레벨마다 완성된 앞쪽 x 열 수 (int64, 레벨 0..density_max_level)
DENSITY_PROGRESS_FILE = "density_progress.npy"
# 완성 구간을 위 레벨로 올리고 진행 파일에 적는 최소 간격 (초)
PROGRESS_INTERVAL_S = 0.5


def build_pyramid(
    store: RawStore,
    storage_dir: Path,
    x_column: str,
    y_columns: list[str],
    lattice_domain: XRange,
    max_level: int,
    density: DensityPlan | None = None,
    *,
    x_is_sorted: bool = False,
) -> int:
    """레벨 0..max_level(과 밀도 레벨)을 storage_dir에 만들고 전체 크기(바이트)를 반환한다.

    점진 빌드: 레벨 파일을 처음부터 storage_dir에 만들고, 완성된 구간부터 채운다.
    - 행은 메모리의 최상세 레벨에 합친다 (메모리 = 최상세 레벨, PYRAMID_MAX_BYTES로 상한).
      파일 매핑 배열에 바로 합치면 페이지 폴트가 13배 늘어 빌드가 75% 느려졌다.
    - x_is_sorted면(원본이 이 x로 정렬되어 있으면) 로우그룹을 x 순서로 합치므로, 지나온 구간의
      버킷은 더 바뀌지 않는다. PROGRESS_INTERVAL_S마다 그 구간을 파일에 쓰고 위 레벨까지 올린 뒤
      레벨마다 완성된 버킷 수를 진행 파일에 적는다. 읽는 쪽은 빌드가 끝나기 전에도 완성 구간을
      정확히 그린다 (PyramidReader(building=True)). 데이터를 먼저 쓰고 수를 나중에 적는다.
    - 정렬되지 않은 x는 끝날 때 한 번에 완성한다.
    """
    if not y_columns:
        raise DatasetProcessingError("피라미드에는 y 컬럼이 하나 이상 필요하다")
    grid = BucketGrid.covering(lattice_domain, 1 << max_level)
    storage_dir.mkdir(parents=True)
    levels = [
        _LevelArrays.create(level_dir(storage_dir, level), 1 << level, y_columns)
        for level in range(max_level + 1)
    ]
    finest = _FinestLevel(
        row_count=np.zeros(grid.bucket_count, dtype=np.int64),
        stats={series: BucketStats.empty(grid.bucket_count) for series in y_columns},
    )
    progress_map = np.lib.format.open_memmap(
        storage_dir / PROGRESS_FILE, mode="w+", dtype=np.int64, shape=(max_level + 1,)
    )
    progress: npt.NDArray[np.int64] = np.asarray(progress_map)
    densities = (
        {
            series: empty_density(
                BucketGrid.covering(lattice_domain, 1 << density.max_level),
                *density.y_ranges[series],
                rows=density.rows,
            )
            for series in density.y_ranges
        }
        if density
        else {}
    )
    density_files = (
        _DensityFiles.create(storage_dir, density, list(densities), max_level)
        if density and densities
        else None
    )

    previous_last_x = -np.inf
    published_at = time.monotonic()
    for batch in store.iter_row_groups([x_column, *y_columns]):
        x_bounds = _accumulate(batch, x_column, y_columns, grid, finest.row_count, finest.stats)
        _accumulate_density(batch, x_column, densities)
        if not x_is_sorted or x_bounds is None:
            continue
        first_x, last_x = x_bounds
        if first_x < previous_last_x:
            # 정렬되어 있다고 했는데 아니다: 지나온 구간이 다시 바뀔 수 있어 더 알리지 않는다
            logger.warning(f"피라미드 빌드: '{x_column}'이 정렬되어 있지 않아 끝날 때 완성한다")
            x_is_sorted = False
            continue
        previous_last_x = last_x
        if time.monotonic() - published_at >= PROGRESS_INTERVAL_S:
            # last_x가 든 버킷에는 다음 로우그룹의 행이 더 들어올 수 있어 그 앞까지만 완성이다
            done = int(np.clip(grid.index_of(np.array([last_x]))[0], 0, grid.bucket_count))
            # 밀도부터 공개한다: 읽는 쪽은 버킷 진행으로 "빌드 중"을 판단한다
            if density_files is not None:
                density_files.publish(densities, done)
            _publish_complete(finest, levels, progress, done)
            published_at = time.monotonic()
    if density_files is not None:
        density_files.publish(densities, grid.bucket_count)
    _publish_complete(finest, levels, progress, grid.bucket_count)
    # 디스크 동기화(msync)는 하지 않는다. 다른 프로세스는 페이지 캐시로 바로 보고, 이전의
    # np.save도 동기화하지 않았다 (10억 행에서 동기화만 수 초였다).
    del levels, progress, progress_map, density_files
    return sum(path.stat().st_size for path in storage_dir.rglob("*.npy"))


@dataclass(frozen=True, slots=True)
class _FinestLevel:
    """빌드 중 행을 합치는 메모리의 최상세 레벨."""

    row_count: npt.NDArray[np.int64]
    stats: dict[str, BucketStats]


@dataclass(frozen=True, slots=True)
class _LevelArrays:
    """빌드 중인 레벨 하나의 파일 (row_count와 시리즈별 BucketStats).

    배열은 np.memmap이 아니라 같은 메모리를 가리키는 일반 ndarray 뷰다 (memmap 하위 클래스는
    인덱싱마다 파이썬 쪽 처리를 거친다). maps는 매핑이 살아 있게 붙잡아 둔다.
    """

    row_count: npt.NDArray[np.int64]
    stats: dict[str, BucketStats]
    maps: list[np.memmap[Any, Any]]

    @classmethod
    def create(cls, directory: Path, buckets: int, y_columns: list[str]) -> "_LevelArrays":
        """레벨 파일을 만든다. 버킷은 완성될 때 통째로 써지고, 그 전에는 읽지 않는다."""
        directory.mkdir(parents=True)
        template = BucketStats.empty(1)
        maps: list[np.memmap[Any, Any]] = []

        def new_array(name: str, dtype: np.dtype[Any]) -> npt.NDArray[Any]:
            mapped = np.lib.format.open_memmap(
                directory / f"{name}.npy", mode="w+", dtype=dtype, shape=(buckets,)
            )
            maps.append(mapped)
            return np.asarray(mapped)

        return cls(
            row_count=new_array(_ROW_COUNT, np.dtype(np.int64)),
            stats={
                series: BucketStats(
                    **{
                        field: new_array(stat_column(series, field), getattr(template, field).dtype)
                        for field in _STAT_FIELDS
                    }
                )
                for series in y_columns
            },
            maps=maps,
        )


@dataclass(frozen=True, slots=True)
class _DensityFiles:
    """빌드 중인 밀도 레벨 파일과 진행 파일.

    밀도는 열 우선(x 열마다 y 행 rows개가 연속)으로 저장해 x 구간을 연속으로 자른다.
    개수는 uint32다 (셀 하나에 40억 점 미만, int64의 절반 크기).
    """

    levels: list[dict[str, npt.NDArray[np.uint32]]]
    progress: npt.NDArray[np.int64]
    rows: int
    shift: int  # 최상세 버킷 레벨 - 밀도 최상세 레벨 (밀도 열 하나 = 최상세 버킷 2^shift개)
    maps: list[np.memmap[Any, Any]]

    @classmethod
    def create(
        cls, storage_dir: Path, plan: DensityPlan, series: list[str], max_level: int
    ) -> "_DensityFiles":
        maps: list[np.memmap[Any, Any]] = []

        def new_array(path: Path, length: int, dtype: Any) -> npt.NDArray[Any]:
            mapped = np.lib.format.open_memmap(path, mode="w+", dtype=dtype, shape=(length,))
            maps.append(mapped)
            return np.asarray(mapped)

        levels = []
        for level in range(plan.max_level + 1):
            directory = density_dir(storage_dir, level)
            directory.mkdir(parents=True)
            levels.append(
                {
                    name: new_array(directory / f"{name}.npy", (1 << level) * plan.rows, np.uint32)
                    for name in series
                }  # fmt: skip
            )
        progress = new_array(storage_dir / DENSITY_PROGRESS_FILE, plan.max_level + 1, np.int64)
        return cls(levels, progress, plan.rows, max_level - plan.max_level, maps)

    def publish(self, densities: dict[str, DensityGrid], finest_done: int) -> None:
        """최상세 버킷 [0, finest_done)이 완성됐다: 밀도 열 중 완성된 것을 쓰고 위 레벨로 올린다."""
        rows, top = self.rows, len(self.levels) - 1
        done = finest_done >> self.shift  # 열 하나의 최상세 버킷이 모두 완성돼야 완성이다
        start = int(self.progress[top])
        if done > start:
            for name, density in densities.items():
                counts = density.counts[:, start:done].T.astype(np.uint32)
                self.levels[top][name][start * rows : done * rows] = counts.reshape(-1)
            self.progress[top] = done
        done = int(self.progress[top])
        for level in range(top - 1, -1, -1):
            start, stop = int(self.progress[level]), done // 2
            if stop > start:
                for name, parent in self.levels[level].items():
                    child = self.levels[level + 1][name][2 * start * rows : 2 * stop * rows]
                    pairs = child.reshape(-1, 2, rows).sum(axis=1, dtype=np.uint32)
                    parent[start * rows : stop * rows] = pairs.reshape(-1)
                self.progress[level] = stop
            done = int(self.progress[level])


def _publish_complete(
    finest: _FinestLevel,
    levels: list[_LevelArrays],
    progress: npt.NDArray[np.int64],
    finest_done: int,
) -> None:
    """최상세 버킷 [0, finest_done)이 완성됐다: 파일에 쓰고, 위 레벨을 채우고, 진행 파일에 적는다.

    레벨 L의 버킷 j는 아래 레벨 버킷 2j, 2j+1이 모두 완성되면 완성이다. 새로 완성된 구간만
    순서대로 쓴다 (위 레벨은 2개씩 합친다, merge_pairs). 레벨마다 데이터를 먼저 쓰고 완성 수를
    나중에 적는다.
    """
    top = len(levels) - 1
    start = int(progress[top])
    if finest_done > start:
        written = slice(start, finest_done)
        levels[top].row_count[written] = finest.row_count[written]
        for series, file_stats in levels[top].stats.items():
            for field in _STAT_FIELDS:
                getattr(file_stats, field)[written] = getattr(finest.stats[series], field)[written]
        progress[top] = finest_done
    done = int(progress[top])
    for level in range(top - 1, -1, -1):
        child, parent = levels[level + 1], levels[level]
        start, stop = int(progress[level]), done // 2
        if stop > start:
            pairs = slice(2 * start, 2 * stop)
            parent.row_count[start:stop] = child.row_count[pairs].reshape(-1, 2).sum(axis=1)
            for series, parent_stats in parent.stats.items():
                child_stats = child.stats[series]
                merged = BucketStats(
                    **{f: getattr(child_stats, f)[pairs] for f in _STAT_FIELDS}
                ).merge_pairs()
                for field in _STAT_FIELDS:
                    getattr(parent_stats, field)[start:stop] = getattr(merged, field)
            progress[level] = stop
        done = int(progress[level])


def _accumulate_density(batch: pa.Table, x_column: str, densities: dict[str, DensityGrid]) -> None:
    if not densities:
        return
    x = canonical_from_arrow(batch.column(x_column))
    for series, density in densities.items():
        y = canonical_from_arrow(batch.column(series))
        add_points(density, x, y)


def _accumulate(
    batch: pa.Table,
    x_column: str,
    y_columns: list[str],
    grid: BucketGrid,
    row_count: IntArray,
    stats: dict[str, BucketStats],
) -> tuple[float, float] | None:
    """로우그룹 하나를 최상세 레벨에 합치고, 합친 행의 (첫 x, 마지막 x)를 돌려준다.

    x가 저장 순서대로 오름차순이면 첫 x가 최솟값, 마지막 x가 최댓값이다. 행이 없으면 None.
    """
    x = canonical_from_arrow(batch.column(x_column))
    has_x = ~np.isnan(x)
    order = np.flatnonzero(has_x)
    if len(order) == 0:
        return None
    x = x[order]
    if np.any(np.diff(x) < 0):  # 정렬 컬럼이 아닌 x로 빌드할 때
        sorted_positions = np.argsort(x, kind="stable")
        order, x = order[sorted_positions], x[sorted_positions]
    # 격자 끝은 x 최댓값 바로 다음 float라 모든 점이 안에 들지만, 나눗셈 반올림 대비로 자른다
    index = np.clip(grid.index_of(x), 0, grid.bucket_count - 1)

    buckets, rows_per_bucket = np.unique(index, return_counts=True)
    row_count[buckets] += rows_per_bucket
    for series in y_columns:
        y = canonical_from_arrow(batch.column(series))[order]
        ids, part = aggregate_sorted(x, y, index)
        merge_into(stats[series], ids, part)
    return float(x[0]), float(x[-1])


def _write_arrays(directory: Path, arrays: dict[str, npt.NDArray[Any]]) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    total = 0
    for name, values in arrays.items():
        path = directory / f"{name}.npy"
        np.save(path, np.ascontiguousarray(values))
        total += path.stat().st_size
    return total


# --- 읽기 -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PyramidLevel:
    """mmap으로 연 피라미드 레벨 하나 (읽기 전용 배열 뷰)."""

    level: int
    grid: BucketGrid
    directory: Path

    @property
    def row_count(self) -> IntArray:
        return self.column(_ROW_COUNT)

    def stats(self, series: str, buckets: slice | IntArray) -> BucketStats:
        """버킷 구간(또는 번호 배열)의 집계. slice면 mmap 배열의 뷰라 복사하지 않는다."""
        return BucketStats(
            **{field: self.column(stat_column(series, field))[buckets] for field in _STAT_FIELDS}
        )

    def column(self, name: str) -> npt.NDArray[Any]:
        return open_array(self.directory / f"{name}.npy")


class PyramidReader:
    """피라미드 하나(데이터셋 × x 컬럼)의 레벨 읽기."""

    def __init__(self, pyramid_dir: Path, info: PyramidInfo, *, building: bool = False) -> None:
        """building이면 빌드 중인 피라미드다: 레벨마다 진행 파일의 완성 버킷 앞까지만 정확하다."""
        if info.domain_start is None or info.domain_end is None:
            raise ValueError("피라미드 정보에 격자 범위가 없다")
        self._dir = pyramid_dir / info.storage
        self.info = info
        # 격자는 타일 크기와 무관하므로 tile_size_px는 아무 2의 거듭제곱이면 된다
        self.lattice = PixelLattice(XRange(info.domain_start, info.domain_end), tile_size_px=1)
        # 진행 파일은 빌드 프로세스가 고치는 공유 매핑이라 읽을 때마다 최신 값이다
        self._progress = open_array(self._dir / PROGRESS_FILE) if building else None
        has_density = building and info.density_max_level is not None and info.density_y_ranges
        self._density_progress = (
            open_array(self._dir / DENSITY_PROGRESS_FILE) if has_density else None
        )

    @property
    def is_partial(self) -> bool:
        """아직 완성되지 않은 버킷이 있는지 (레벨 0의 버킷 하나가 완성되면 전체가 완성이다)."""
        return self._progress is not None and int(self._progress[0]) < 1

    def complete_buckets(self, level: int) -> int:
        """레벨의 앞쪽 몇 개 버킷이 완성됐는지. 완성된 피라미드는 레벨 전체다."""
        if self._progress is None:
            return 1 << level
        return int(self._progress[level])

    def complete_density_columns(self, level: int) -> int:
        """밀도 레벨의 앞쪽 몇 개 x 열이 완성됐는지. 완성된 피라미드는 레벨 전체다."""
        if self._density_progress is None:
            return 1 << level
        return int(self._density_progress[level])

    def progress(self) -> float:
        """빌드 진행률 (최상세 레벨에서 완성된 버킷 비율, 0..1)."""
        top = self.info.max_level
        return self.complete_buckets(top) / (1 << top)

    def level(self, level: int) -> PyramidLevel:
        if not 0 <= level <= self.info.max_level:
            raise ValueError(f"레벨 {level}은 0..{self.info.max_level} 범위 밖이다")
        return PyramidLevel(level, self.lattice.level_grid(level), level_dir(self._dir, level))

    def has_density(self, series: str) -> bool:
        return self.info.density_max_level is not None and series in self.info.density_y_ranges

    def density(
        self,
        level: int,
        series: str,
        grid: BucketGrid,
        y_low: float,
        y_high: float,
        rows: int,
        limit: int | None = None,
    ) -> tuple[DensityGrid, bool]:
        """밀도 레벨을 요청 격자(열 grid × 행 rows, y [y_low, y_high])로 다시 묶는다.

        반환: (밀도 격자, 정확 여부). 열 경계가 레벨 경계와 맞고, y범위가 피라미드와 같고,
        피라미드 행 수가 rows의 배수이면 정확하다. 아니면 셀 시작 위치 기준으로 배정하는
        근사다 (경계에 걸친 셀 하나만큼 오차). limit을 주면 레벨의 x 열 [0, limit)만 읽는다
        (빌드 중 완성 구간).
        """
        info = self.info
        assert info.density_max_level is not None
        level_grid = self.lattice.level_grid(level)
        stored_low, stored_high = info.density_y_ranges[series]
        stored_rows = info.density_rows
        values = open_array(density_dir(self._dir, level) / f"{series}.npy")

        first = int(
            np.clip(level_grid.index_of(np.array([grid.origin]))[0], 0, level_grid.bucket_count)
        )
        stop = int(
            np.clip(level_grid.index_of(np.array([grid.end]))[0] + 1, 0, level_grid.bucket_count)
        )
        if limit is not None:
            stop = max(first, min(stop, limit))
        cells = values[first * stored_rows : stop * stored_rows].reshape(-1, stored_rows)

        result = empty_density(grid, y_low, y_high, rows)
        if len(cells):
            # 셀 중심으로 배정한다. 시작 좌표는 경계에 딱 걸려 부동소수 반올림으로 앞 칸에
            # 들어갈 수 있지만, 중심은 경계에서 반 칸 떨어져 있어 정렬된 경우 항상 정확하다.
            cell_x = level_grid.origin + (np.arange(first, stop) + 0.5) * level_grid.bucket_width
            column = grid.index_of(cell_x)
            valid_column = (column >= 0) & (column < grid.bucket_count)
            row_height = (stored_high - stored_low) / stored_rows
            row = result.row_index_of(stored_low + (np.arange(stored_rows) + 0.5) * row_height)
            valid_row = (row >= 0) & (row < rows)
            target = row[None, valid_row] * grid.bucket_count + column[valid_column, None]
            flat = np.bincount(
                target.reshape(-1),
                weights=cells[valid_column][:, valid_row].reshape(-1).astype(np.float64),
                minlength=result.counts.size,
            )
            result.counts.reshape(-1)[:] = np.rint(flat).astype(np.int64)

        is_exact = (
            grid.alignment_ratio(level_grid) is not None
            and (stored_low, stored_high) == (y_low, y_high)
            and stored_rows % rows == 0
        )
        return result, is_exact

    def window(
        self, level: PyramidLevel, series: str, first: int, count: int, limit: int | None = None
    ) -> SeriesWindow:
        """레벨의 버킷 `[first, first + count)`를 그대로 격자로 쓰는 창 (타일용, 정확).

        레벨 밖으로 나가는 부분(타일 덧그리기 여백이 격자 끝을 넘을 때)은 빈 버킷이다.
        limit을 주면 버킷 [0, limit)만 읽는다 (빌드 중 완성 구간). 그 뒤는 빈 버킷이고 오른쪽
        이웃도 찾지 않는다 (아직 바뀌는 값으로 선을 잇지 않는다).
        """
        width = level.grid.bucket_width
        grid = BucketGrid(level.grid.origin + first * width, width, count)
        end = level.grid.bucket_count if limit is None else min(limit, level.grid.bucket_count)
        # 읽을 수 있는 [0, end)와 창 [first, first + count)의 겹침. 창이 통째로 end 뒤면 비어 있다.
        low = min(max(first, 0), first + count)
        high = max(min(first + count, end), low)
        stats = BucketStats.concat(
            [
                BucketStats.empty(low - first),
                level.stats(series, slice(low, high)),
                BucketStats.empty(first + count - high),
            ]
        )
        lead, trail = _neighbor_buckets(level, low, high, end)
        return SeriesWindow(
            grid=grid,
            stats=stats,
            lead=_single(level, series, lead),
            trail=_single(level, series, trail),
        )

    def regrouped_window(self, level: PyramidLevel, series: str, grid: BucketGrid) -> SeriesWindow:
        """레벨 버킷을 임의의 격자(픽셀 열)로 다시 묶은 창 (정적 렌더용).

        레벨 버킷 하나는 중심 x가 속한 픽셀 열로 간다. 두 격자의 경계가 맞지 않으면 경계에
        걸친 버킷 하나만큼 오차가 생길 수 있다 (호출자가 exact=false로 표시한다).
        min/max 점은 실제 x로 그리므로 위치 오차는 없다.
        """
        bucket_count = level.grid.bucket_count
        first = int(np.clip(level.grid.index_of(np.array([grid.origin]))[0], 0, bucket_count))
        stop = int(np.clip(level.grid.index_of(np.array([grid.end]))[0] + 1, 0, bucket_count))
        regrouped = BucketStats.empty(grid.bucket_count)
        if stop > first:
            # 버킷 중심으로 배정한다 (density와 같은 이유: 경계 반올림 방지)
            centers_x = level.grid.origin + (np.arange(first, stop) + 0.5) * level.grid.bucket_width
            column = grid.index_of(centers_x)
            # 중심이 격자 밖인 버킷(양 끝에 걸친 버킷)은 이웃 열에 속하므로 뺀다
            inside = np.flatnonzero((column >= 0) & (column < grid.bucket_count))
            if len(inside):
                low, high = int(inside[0]), int(inside[-1]) + 1
                column = column[low:high]
                group_starts = np.flatnonzero(np.r_[True, column[1:] != column[:-1]])
                stats = level.stats(series, slice(first + low, first + high))
                merge_into(regrouped, column[group_starts], stats.regroup(group_starts))
                first, stop = first + low, first + high
        # 이웃은 실제로 쓴 버킷의 바깥에서 찾는다 (뺀 양 끝 버킷이 이웃이 될 수 있다)
        lead, trail = _neighbor_buckets(level, first, stop)
        return SeriesWindow(
            grid=grid,
            stats=regrouped,
            lead=_single(level, series, lead),
            trail=_single(level, series, trail),
        )


def _single(level: PyramidLevel, series: str, bucket: int | None) -> BucketStats:
    if bucket is None:
        return BucketStats.empty(0)
    return level.stats(series, slice(bucket, bucket + 1))


def _neighbor_buckets(
    level: PyramidLevel, first: int, stop: int, limit: int | None = None
) -> tuple[int | None, int | None]:
    """[first, stop) 바깥에서 행이 있는 가장 가까운 버킷 (왼쪽, 오른쪽). limit 뒤는 찾지 않는다."""
    left_boundary = first if limit is None else min(first, limit)
    return (
        nearest_filled_bucket(level, left_boundary, step=-1),
        nearest_filled_bucket(level, stop, step=1, limit=limit),
    )


def nearest_filled_bucket(
    level: PyramidLevel, boundary: int, step: int, limit: int | None = None
) -> int | None:
    """boundary 바깥 방향(step=-1이면 왼쪽 [.., boundary), 1이면 오른쪽 [boundary, ..))으로
    행이 있는 가장 가까운 버킷. limit을 주면 [0, limit) 안에서만 찾는다."""
    rows = level.row_count if limit is None else level.row_count[:limit]
    if boundary > len(rows):
        return None if step > 0 else _search(rows, len(rows), step)
    return _search(rows, boundary, step)


def _search(rows: IntArray, boundary: int, step: int) -> int | None:
    """boundary 바깥 방향으로 행이 있는 첫 버킷. 폭을 4배씩 넓혀 가며 찾는다."""
    width = _NEIGHBOR_SEARCH_START
    while True:
        if step < 0:
            low = max(0, boundary - width)
            found = np.flatnonzero(rows[low:boundary])
            if len(found):
                return low + int(found[-1])
            if low == 0:
                return None
        else:
            high = min(len(rows), boundary + width)
            found = np.flatnonzero(rows[boundary:high])
            if len(found):
                return boundary + int(found[0])
            if high == len(rows):
                return None
        width *= 4


# 열린 배열 파일 캐시. mmap은 가볍지만 파일을 매번 다시 여는 비용을 아낀다.
# 키는 경로다. storage 디렉터리는 빌드·격자 확장마다 새 이름이라 같은 경로가 다른 파일을
# 가리키는 일이 없고, 실시간 추가는 같은 파일을 고치므로 공유 매핑인 열어 둔 배열에서도 바뀐
# 값이 보인다. 이전에는 inode를 보려고 접근마다 stat을 불렀다. 타일 하나에 수십 번이고
# 시스템 콜마다 GIL을 놓았다 다시 잡느라, 렌더 스레드가 많을 때 스레드 시간의 23%가 여기였다.
#
# 열린 매핑은 파일을 지워도 디스크 공간을 붙잡는다. 데이터셋을 지우거나 피라미드를 다시 만들면
# 그 파일을 매핑한 프로세스(그리기 프로세스 여럿, 피라미드 빌드)는 지운 쪽이 직접 정리할 수 없다.
# 그래서 프로세스마다 데몬 스레드가 ARRAY_SWEEP_INTERVAL_S마다 지워진 파일의 항목을 버린다
# (drop_missing_arrays). 프로세스가 쉬고 있어도 공간이 돌아온다.
_MAX_OPEN_ARRAYS = 4096
_open_arrays: OrderedDict[str, npt.NDArray[Any]] = OrderedDict()
_open_arrays_lock = threading.Lock()
ARRAY_SWEEP_INTERVAL_S = 30.0
_sweeper: threading.Thread | None = None


def open_array(path: Path) -> npt.NDArray[Any]:
    """읽기 전용 mmap 배열."""
    key = str(path)
    with _open_arrays_lock:
        cached = _open_arrays.get(key)
        if cached is not None:
            _open_arrays.move_to_end(key)
            return cached
    values: npt.NDArray[Any] = np.load(path, mmap_mode="r")
    with _open_arrays_lock:
        _open_arrays[key] = values
        while len(_open_arrays) > _MAX_OPEN_ARRAYS:
            _open_arrays.popitem(last=False)
        _start_sweeper()
    return values


def drop_missing_arrays() -> int:
    """지워진 파일을 가리키는 캐시 항목을 버린다 (매핑을 풀어 디스크 공간을 돌려준다).

    지금 그리는 중인 타일이 붙잡은 배열은 그 타일이 끝나면 풀린다. 버린 항목 수를 돌려준다.
    """
    with _open_arrays_lock:
        paths = list(_open_arrays)
    gone = [path for path in paths if not os.path.exists(path)]
    with _open_arrays_lock:
        for path in gone:
            _open_arrays.pop(path, None)
    return len(gone)


def forget_arrays(prefix: Path) -> int:
    """prefix 아래 파일의 캐시 항목을 버린다 (데이터셋을 지울 때 이 프로세스에서 바로)."""
    root = str(prefix)
    with _open_arrays_lock:
        doomed = [path for path in _open_arrays if path.startswith(root)]
        for path in doomed:
            del _open_arrays[path]
    return len(doomed)


def _start_sweeper() -> None:
    """이 프로세스의 청소 스레드를 한 번 띄운다 (_open_arrays_lock을 잡고 부른다)."""
    global _sweeper
    if _sweeper is not None and _sweeper.is_alive():
        return

    def sweep_forever() -> None:
        while True:
            time.sleep(ARRAY_SWEEP_INTERVAL_S)
            try:
                dropped = drop_missing_arrays()
            except Exception:  # 청소 실패는 다음 차례에 다시 한다
                logger.exception("지운 피라미드 파일의 매핑을 풀지 못했다")
                continue
            if dropped:
                logger.info(f"지운 피라미드 파일 {dropped}개의 매핑을 풀었다")

    _sweeper = threading.Thread(target=sweep_forever, name="pyramid-array-sweeper", daemon=True)
    _sweeper.start()


def remove_old_storage(pyramid_dir: Path, keep: str) -> None:
    """keep을 뺀 이전 storage 디렉터리(과 이전 형식 파일)를 지운다.

    지운 파일을 mmap으로 열어 둔 렌더는 계속 읽을 수 있다 (리눅스는 매핑이 닫힐 때 해제).
    """
    for entry in pyramid_dir.iterdir():
        if entry.name == keep:
            continue
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)


# --- 실시간 추가 (계획 문서 4.3) ---------------------------------------------------------


def merge_rows(
    storage_dir: Path,
    info: PyramidInfo,
    x: npt.NDArray[np.float64],
    values: dict[str, npt.NDArray[np.float64]],
) -> None:
    """추가된 행을 모든 레벨에 merge한다 (파일을 쓰기 가능한 mmap으로 열어 해당 버킷만 고친다).

    x는 결측이 없어야 하고 피라미드 격자 안이어야 한다 (밖이면 먼저 grow_storage).
    읽는 쪽은 같은 파일을 공유 매핑으로 보고 있어 바뀐 값이 바로 보인다. 쓰는 도중에 그린
    타일은 이전 캐시 키(추가 전 세대)로 저장되므로, 추가가 끝난 뒤의 요청에는 쓰이지 않는다.
    """
    order = np.argsort(x, kind="stable")
    x = x[order]
    values = {series: column[order] for series, column in values.items()}
    assert info.domain_start is not None and info.domain_end is not None
    lattice = PixelLattice(XRange(info.domain_start, info.domain_end), tile_size_px=1)

    for level in range(info.max_level + 1):
        grid = lattice.level_grid(level)
        index = np.clip(grid.index_of(x), 0, grid.bucket_count - 1)
        directory = level_dir(storage_dir, level)
        buckets, rows_per_bucket = np.unique(index, return_counts=True)
        row_count = np.load(directory / f"{_ROW_COUNT}.npy", mmap_mode="r+")
        row_count[buckets] += rows_per_bucket
        row_count.flush()
        for series in info.columns:
            target = BucketStats(
                **{
                    field: np.load(directory / f"{stat_column(series, field)}.npy", mmap_mode="r+")
                    for field in _STAT_FIELDS
                }
            )
            ids, part = aggregate_sorted(x, values[series], index)
            merge_into(target, ids, part)
            for field in _STAT_FIELDS:
                getattr(target, field).flush()

    if info.density_max_level is None:
        return
    for level in range(info.density_max_level + 1):
        grid = lattice.level_grid(level)
        for series, (y_low, y_high) in info.density_y_ranges.items():
            counts = np.load(density_dir(storage_dir, level) / f"{series}.npy", mmap_mode="r+")
            _add_density_column_major(
                counts, grid, y_low, y_high, info.density_rows, x, values[series]
            )
            counts.flush()


def _add_density_column_major(
    counts: npt.NDArray[Any],
    grid: BucketGrid,
    y_low: float,
    y_high: float,
    rows: int,
    x: npt.NDArray[np.float64],
    y: npt.NDArray[np.float64],
) -> None:
    """열 우선 저장(열마다 rows개 연속)인 밀도 배열에 점을 더한다 (add_points와 같은 경계 규칙)."""
    scratch = empty_density(grid, y_low, y_high, rows)
    add_points(scratch, x, y)
    added = scratch.counts.T.reshape(-1)
    touched = np.flatnonzero(added)
    counts[touched] = counts[touched] + added[touched].astype(counts.dtype)


def grow_storage(old_dir: Path, new_dir: Path, info: PyramidInfo, toward_end: bool) -> PyramidInfo:
    """격자 범위를 2배로 넓힌 피라미드를 new_dir에 만든다 (old_dir은 그대로 둔다).

    범위를 [s, s + 2W)(toward_end) 또는 [s - W, s + W)로 넓히면, 새 레벨 L의 절반은 이전 레벨
    L-1과 버킷 경계가 정확히 같다. 그래서 다시 집계하지 않고 이전 레벨을 옮겨 붙이기만 한다.
    레벨 0은 전체를 담은 버킷 하나라 그대로다. 최상세 레벨 번호는 유지하므로 가장 세밀한
    해상도가 절반이 되고, 그보다 깊은 줌은 원본을 읽는다.
    """
    assert info.domain_start is not None and info.domain_end is not None
    width = info.domain_end - info.domain_start
    start = info.domain_start if toward_end else info.domain_start - width
    columns = [_ROW_COUNT, *(stat_column(s, f) for s in info.columns for f in _STAT_FIELDS)]

    for level in range(info.max_level + 1):
        source = level_dir(old_dir, max(level - 1, 0))
        arrays = {}
        for name in columns:
            old = np.load(source / f"{name}.npy", mmap_mode="r")
            if level == 0:
                arrays[name] = np.array(old)
            else:
                filler = _empty_like_column(name, len(old))
                arrays[name] = np.concatenate([old, filler] if toward_end else [filler, old])
        _write_arrays(level_dir(new_dir, level), arrays)

    if info.density_max_level is not None:
        for level in range(info.density_max_level + 1):
            source = density_dir(old_dir, max(level - 1, 0))
            arrays = {}
            for series in info.density_y_ranges:
                old = np.load(source / f"{series}.npy", mmap_mode="r")
                if level == 0:
                    arrays[series] = np.array(old)
                else:
                    zeros = np.zeros_like(old)
                    arrays[series] = np.concatenate([old, zeros] if toward_end else [zeros, old])
            _write_arrays(density_dir(new_dir, level), arrays)

    return info.model_copy(
        update={"storage": new_dir.name, "domain_start": start, "domain_end": start + 2 * width}
    )


def _empty_like_column(name: str, length: int) -> npt.NDArray[Any]:
    """빈 버킷 length개의 컬럼 값 (BucketStats.empty와 같은 규칙)."""
    if name == _ROW_COUNT:
        return np.zeros(length, dtype=np.int64)
    field = name.rsplit(":", 1)[1]
    empty: npt.NDArray[Any] = getattr(BucketStats.empty(length), field)
    return empty
