"""레이어 종류별 y범위: 기준선, 쌓은 합, 계단의 격자 밖 이웃 (application/layers.py·y_ranges.py)."""

import numpy as np
import pytest

from webchart.application.layers import axis_value_bounds
from webchart.application.windows import WindowSet
from webchart.application.y_ranges import resolve_y_ranges
from webchart.domain.bucket_stats import BucketStats, aggregate_sorted, merge_into
from webchart.domain.geometry import BucketGrid
from webchart.domain.projection import SeriesWindow
from webchart.domain.y_range import YRange, YRangePolicy
from webchart.models.chart import ChartSpec
from webchart.models.dataset import ColumnInfo, ColumnKind, DatasetMeta

GRID = BucketGrid(0.0, 1.0, 4)


def _window(x, y, lead=None, trail=None) -> SeriesWindow:
    x, y = np.asarray(x, float), np.asarray(y, float)
    ids, stats = aggregate_sorted(x, y, GRID.index_of(x))
    dense = BucketStats.empty(GRID.bucket_count)
    merge_into(dense, ids, stats)
    return SeriesWindow(
        GRID,
        dense,
        BucketStats.from_points(np.array([lead[0]]), np.array([lead[1]]))
        if lead
        else BucketStats.empty(0),
        BucketStats.from_points(np.array([trail[0]]), np.array([trail[1]]))
        if trail
        else BucketStats.empty(0),
    )


def _windows(**series: SeriesWindow) -> WindowSet:
    return WindowSet(series, is_exact=True, source="raw")


def _spec(*layers: dict) -> ChartSpec:
    return ChartSpec(dataset_id="d", x_axis={"column": "x"}, layers=list(layers))


def _meta(**bounds: tuple[float, float]) -> DatasetMeta:
    columns = [
        ColumnInfo(name=name, dtype="float64", kind=ColumnKind.NUMERIC, min_numeric=low,
                   max_numeric=high)
        for name, (low, high) in bounds.items()
    ]  # fmt: skip
    return DatasetMeta(dataset_id="d", name="d", columns=columns)


def test_stem_and_area_bounds_include_the_baseline():
    windows = _windows(a=_window([0.5, 1.5], [2.0, 3.0]))
    for kind in ("stem", "area", "bar"):
        spec = _spec({"kind": kind, "column": "a", "baseline": -4.0, "agg": "max"})
        assert axis_value_bounds(spec, "y", windows, dpr=1) == (-4.0, 3.0)
    line = _spec({"kind": "line", "column": "a"})
    assert axis_value_bounds(line, "y", windows, dpr=1) == (2.0, 3.0)


def test_range_bounds_cover_both_columns():
    windows = _windows(lo=_window([0.5, 1.5], [1.0, 2.0]), hi=_window([0.5, 1.5], [5.0, 4.0]))
    spec = _spec({"kind": "range", "columns": ["lo", "hi"]})
    assert axis_value_bounds(spec, "y", windows, dpr=1) == (1.0, 5.0)


@pytest.mark.parametrize(
    "position, expected",
    [("post", (-7.0, 3.0)), ("pre", (2.0, 9.0)), ("mid", (-7.0, 9.0))],
)
def test_step_bounds_include_the_neighbor_drawn_across_the_grid(position, expected):
    """post 계단은 왼쪽 이웃(lead) 높이로 격자 안까지 가로선을 그린다 (pre는 오른쪽 이웃)."""
    window = _window([1.5, 2.5], [2.0, 3.0], lead=(-5.0, -7.0), trail=(9.0, 9.0))
    spec = _spec({"kind": "step", "column": "a", "step": position})
    assert axis_value_bounds(spec, "y", _windows(a=window), dpr=1) == expected


def test_stacked_bounds_are_the_stacked_totals():
    windows = _windows(a=_window([0.5, 1.5], [2.0, -1.0]), b=_window([0.5, 1.5], [3.0, -2.0]))
    bars = _spec({"kind": "stacked_bar", "columns": ["a", "b"], "agg": "sum", "group_px": 1})
    assert axis_value_bounds(bars, "y", windows, dpr=1) == (-3.0, 5.0)


def test_global_policy_includes_the_baseline_and_computes_stacks_from_the_view():
    meta = _meta(a=(2.0, 3.0), b=(1.0, 4.0))
    windows = _windows(a=_window([0.5, 1.5], [2.0, 3.0]), b=_window([0.5, 1.5], [4.0, 1.0]))
    probed = []

    def probe() -> WindowSet:
        probed.append(True)
        return windows

    stem = _spec({"kind": "stem", "column": "a", "baseline": -8.0})
    ranges = resolve_y_ranges(meta, stem, YRangePolicy.GLOBAL, probe, 1, snap_viewport=False)
    assert ranges["y"] == YRange.autoscaled(-8.0, 3.0) and not probed  # 통계 + 기준선

    stacked = _spec({"kind": "stacked_area", "columns": ["a", "b"], "agg": "sum"})
    ranges = resolve_y_ranges(meta, stacked, YRangePolicy.GLOBAL, probe, 1, snap_viewport=False)
    # 쌓은 합(최대 2 + 4 = 6)은 컬럼 통계(최대 4)로 알 수 없어 보이는 구간을 집계한다
    assert probed and ranges["y"] == YRange.autoscaled(0.0, 6.0)
