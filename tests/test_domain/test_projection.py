"""M4·step·stem·range·stacked 투영 테스트: 원본과 같은 그림·값이 나오는지, 결측에서 끊기는지."""

import numpy as np
import pytest

from webchart.domain.bucket_stats import BucketStats, aggregate_sorted, merge_into
from webchart.domain.geometry import BucketGrid, XRange
from webchart.domain.projection import (
    SeriesWindow,
    extreme_stems,
    m4_polyline,
    range_band,
    stacked_aggregates,
    step_polyline,
)
from webchart.testing.raster import compare_envelopes, decode_png, ink_mask


def _window(x: np.ndarray, y: np.ndarray, grid: BucketGrid) -> SeriesWindow:
    index = grid.index_of(x)
    ids, stats = aggregate_sorted(x, y, index)
    dense = BucketStats.empty(grid.bucket_count)
    inside = (ids >= 0) & (ids < grid.bucket_count)
    merge_into(dense, ids[inside], stats.take(np.flatnonzero(inside)))
    return SeriesWindow(grid, dense, BucketStats.empty(0), BucketStats.empty(0))


def _render(
    x: np.ndarray, y: np.ndarray, grid: BucketGrid, y_limits, drawstyle: str = "default"
) -> np.ndarray:
    import io

    import matplotlib

    matplotlib.use("Agg")
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    with matplotlib.rc_context({"path.simplify": False}):
        figure = Figure(figsize=(grid.bucket_count / 100, 2), dpi=100)
        FigureCanvasAgg(figure)
        axes = figure.add_axes((0, 0, 1, 1))
        axes.set_axis_off()
        axes.plot(x, y, linewidth=1.5, drawstyle=drawstyle, snap=False)
        axes.set_xlim(grid.origin, grid.end)
        axes.set_ylim(*y_limits)
        buffer = io.BytesIO()
        figure.savefig(buffer, format="png")
    return ink_mask(decode_png(buffer.getvalue()))


@pytest.mark.parametrize("seed", range(3))
def test_m4_raster_equals_raw_raster(seed):
    """M4 정리: 버킷 = 픽셀 열이면 그림이 같다.

    허용 오차: 세로 1px(안티앨리어싱), 가로 1열(선 굵기 번짐, testing/raster.py 참고).
    """
    rng = np.random.default_rng(seed)
    x = np.sort(rng.uniform(0, 1, 100_000))
    y = np.cumsum(rng.normal(0, 1, len(x)))
    y[rng.choice(len(x), 20, replace=False)] += 300  # 단일 스파이크
    grid = BucketGrid.covering(XRange(0.0, 1.0), 400)

    polyline = m4_polyline(_window(x, y, grid))
    limits = (y.min() - 10, y.max() + 10)

    assert polyline.point_count <= 4 * grid.bucket_count
    expected = _render(x, y, grid, limits)
    actual = _render(polyline.x, polyline.y, grid, limits)
    diff = compare_envelopes(expected, actual, tolerance_px=1, reach_px=1)
    assert diff.mismatched_columns == 0, diff.summary()


def test_gap_between_buckets_breaks_line():
    x = np.arange(10, dtype=float)
    y = np.array([1, 1, 1, np.nan, np.nan, np.nan, 2, 2, 2, 2], dtype=float)
    grid = BucketGrid(0.0, 1.0, 10)

    polyline = m4_polyline(_window(x, y, grid))

    nan_at = np.flatnonzero(np.isnan(polyline.x))
    assert len(nan_at) == 1
    assert polyline.x[nan_at[0] - 1] == 2.0  # 끊기 전 마지막 점
    assert polyline.x[nan_at[0] + 1] == 6.0  # 끊긴 뒤 첫 점


def test_gap_inside_bucket_before_first_point_breaks_line():
    x = np.array([0.0, 1.2, 1.5])
    y = np.array([1.0, np.nan, 3.0])  # 버킷 1의 첫 유효 점(1.5) 앞에 결측
    polyline = m4_polyline(_window(x, y, BucketGrid(0.0, 1.0, 2)))
    assert np.isnan(polyline.x).sum() == 1


def test_neighbors_extend_line_to_edges():
    grid = BucketGrid(10.0, 1.0, 4)
    inside_ids, inside = aggregate_sorted(
        np.array([10.5, 12.5]), np.array([1.0, 2.0]), np.array([0, 2])
    )
    stats = BucketStats.empty(4)
    merge_into(stats, inside_ids, inside)
    lead = BucketStats.from_points(np.array([3.0]), np.array([9.0]))
    trail = BucketStats.from_points(np.array([20.0]), np.array([7.0]))

    polyline = m4_polyline(SeriesWindow(grid, stats, lead, trail))

    assert polyline.x[0] == 3.0 and polyline.x[-1] == 20.0
    assert not np.isnan(polyline.x).any()


def test_empty_window():
    grid = BucketGrid(0.0, 1.0, 4)
    window = SeriesWindow(grid, BucketStats.empty(4), BucketStats.empty(0), BucketStats.empty(0))
    assert len(m4_polyline(window)) == 0


@pytest.mark.parametrize("position", ["pre", "post", "mid"])
@pytest.mark.parametrize("seed", range(2))
def test_step_raster_equals_raw_steps(position, seed):
    """M4 점(+결측 토막)을 같은 drawstyle로 이은 계단선 = 원본 모든 점의 계단선."""
    rng = np.random.default_rng(seed)
    x = np.sort(rng.uniform(0, 1, 50_000))
    y = np.cumsum(rng.normal(0, 1, len(x)))
    y[rng.choice(len(x), 20, replace=False)] += 300
    y[rng.choice(len(x), 200, replace=False)] = np.nan  # 결측 행
    grid = BucketGrid.covering(XRange(0.0, 1.0), 400)
    style = f"steps-{position}"

    line = step_polyline(_window(x, y, grid), position)
    limits = (np.nanmin(y) - 10, np.nanmax(y) + 10)

    expected = _render(x, y, grid, limits, style)
    actual = _render(line.x, line.y, grid, limits, style)
    diff = compare_envelopes(expected, actual, tolerance_px=1, reach_px=1)
    assert diff.mismatched_columns == 0, diff.summary()


@pytest.mark.parametrize(
    "position, before, after",
    [("post", [], [4.0]), ("pre", [4.0], []), ("mid", [4.0], [4.0])],
)
def test_step_stub_points_reach_a_gap_row_in_another_bucket(position, before, after):
    """결측 행이 다른 버킷(열)에 있으면 그 x에 토막 끝점을 더하고 NaN으로 끊는다."""
    x = np.array([0.5, 1.5, 4.0, 7.5])
    y = np.array([1.0, 2.0, np.nan, 3.0])
    line = step_polyline(_window(x, y, BucketGrid(0.0, 1.0, 10)), position)

    gap = int(np.flatnonzero(np.isnan(line.x))[0])
    # post·mid: 결측 앞 점(1.5, 2.0) 높이로 결측 행(4.0)까지
    assert list(line.x[gap - 1 : gap]) == ([*after] or [1.5])
    if after:
        assert line.y[gap - 1] == 2.0
    # pre·mid: 결측 행(4.0)부터 뒤 점(7.5, 3.0) 높이로
    rest = line.x[gap:][~np.isnan(line.x[gap:])]
    assert list(rest[:1]) == ([*before] or [7.5])
    if before:
        assert line.y[np.flatnonzero(line.x == 4.0)[-1]] == 3.0


def test_step_stub_inside_the_same_bucket_is_not_added():
    """결측 행이 같은 버킷 안이면 토막이 열을 넘지 않으므로 점을 더하지 않는다."""
    x = np.array([0.2, 0.5, 0.8, 3.5])
    y = np.array([1.0, 2.0, np.nan, 3.0])
    line = step_polyline(_window(x, y, BucketGrid(0.0, 1.0, 4)), "post")
    assert 0.8 not in line.x
    assert np.isnan(line.x).sum() == 1  # 선은 끊는다


def test_step_stub_reaches_a_gap_only_neighbor_outside_the_grid():
    """격자 밖 이웃(trail)이 결측 행뿐이면 post 토막이 그 x까지 (격자 끝을 지나) 그려진다."""
    grid = BucketGrid(0.0, 1.0, 4)
    ids, inside = aggregate_sorted(np.array([1.5]), np.array([2.0]), np.array([1]))
    stats = BucketStats.empty(4)
    merge_into(stats, ids, inside)
    trail = BucketStats.from_points(np.array([9.0]), np.array([np.nan]))

    line = step_polyline(SeriesWindow(grid, stats, BucketStats.empty(0), trail), "post")
    np.testing.assert_array_equal(line.x, [1.5, 9.0, np.nan])
    np.testing.assert_array_equal(line.y[:2], [2.0, 2.0])


def test_step_rejects_unknown_position():
    window = SeriesWindow(
        BucketGrid(0.0, 1.0, 2), BucketStats.empty(2), BucketStats.empty(0), BucketStats.empty(0)
    )
    with pytest.raises(ValueError):
        step_polyline(window, "middle")


def test_stems_keep_the_extreme_points_of_each_column():
    x = np.array([0.1, 0.4, 0.6, 1.5, 2.2, 2.3])
    y = np.array([3.0, -1.0, 5.0, 2.0, 4.0, -2.0])
    stems = extreme_stems(_window(x, y, BucketGrid(0.0, 1.0, 3)), baseline=1.0)

    # 열 0: 최솟값(0.4, -1)과 최댓값(0.6, 5), 열 1: 점 하나, 열 2: 최댓값(2.2, 4)·최솟값(2.3, -2)
    np.testing.assert_array_equal(stems.x, [0.4, 0.6, 1.5, 2.2, 2.3])
    np.testing.assert_array_equal(stems.y, [-1.0, 5.0, 2.0, 4.0, -2.0])
    assert stems.y_bounds() == (-2.0, 5.0)
    far = extreme_stems(_window(x, y, BucketGrid(0.0, 1.0, 3)), baseline=10.0)
    assert far.y_bounds() == (-2.0, 10.0)  # 기준선이 범위에 들어간다


def test_range_band_is_symmetric_in_its_two_columns():
    x = np.array([0.2, 0.7, 1.2, 1.4])
    low = np.array([1.0, 0.0, 2.0, np.nan])
    high = np.array([3.0, 4.0, 2.5, 9.0])
    grid = BucketGrid(0.0, 1.0, 2)
    band = range_band(_window(x, low, grid), _window(x, high, grid))
    swapped = range_band(_window(x, high, grid), _window(x, low, grid))

    np.testing.assert_array_equal(band.low, [0.0, 2.0])
    np.testing.assert_array_equal(band.high, [4.0, 9.0])
    np.testing.assert_array_equal(band.low, swapped.low)
    np.testing.assert_array_equal(band.high, swapped.high)


def test_stacked_bars_diverge_and_areas_accumulate():
    grid = BucketGrid(0.0, 1.0, 4)
    x = np.array([0.5, 1.5, 2.5])
    a = _window(x, np.array([2.0, -1.0, 1.0]), grid)
    b = _window(x, np.array([-3.0, 4.0, np.nan]), grid)

    bars = stacked_aggregates([a, b], "sum", 1, is_diverging=True)
    np.testing.assert_array_equal(bars.left_x, [0.0, 1.0, 2.0])  # 빈 버킷 3은 없다
    np.testing.assert_array_equal(bars.bottom, [[0.0, 0.0], [0.0, 0.0], [0.0, 1.0]])
    np.testing.assert_array_equal(bars.top, [[2.0, -3.0], [-1.0, 4.0], [1.0, 1.0]])
    assert bars.y_bounds() == (-3.0, 4.0)

    areas = stacked_aggregates([a, b], "sum", 1, is_diverging=False)
    np.testing.assert_array_equal(areas.bottom, [[0.0, 2.0], [0.0, -1.0], [0.0, 1.0]])
    np.testing.assert_array_equal(areas.top, [[2.0, -1.0], [-1.0, 3.0], [1.0, 1.0]])

    grouped = stacked_aggregates([a, b], "sum", 2, is_diverging=False)
    np.testing.assert_array_equal(grouped.top, [[1.0, 2.0], [1.0, 1.0]])
