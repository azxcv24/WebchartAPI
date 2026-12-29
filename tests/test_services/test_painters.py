"""페인터: 기준선 아래 두 번째 색(negative_color), 쌓는 레이어의 색, OHLC 막대 모양."""

import numpy as np
import pytest

from webchart.domain.geometry import XRange
from webchart.domain.projection import Bars, Candles, Polyline, Stems
from webchart.domain.y_range import YRange
from webchart.models.chart import LayerSpec
from webchart.services.render.matplotlib_renderer import MatplotlibRenderer, PaintItem
from webchart.services.render.painters import stack_colors
from webchart.testing.raster import decode_png

SIZE_PX = 100
BLUE, RED = "#0000ff", "#ff0000"


def _raster(layer: LayerSpec, shape: object, x_range=(0.0, 2.0), y_range=(-3.0, 3.0)):
    png = MatplotlibRenderer().render_raster(
        [PaintItem(layer, shape)], XRange(*x_range), {"y": YRange(*y_range)}, SIZE_PX, SIZE_PX
    )
    return decode_png(png)[..., :3].astype(int)


def _tinted(rgb: np.ndarray, channel: int) -> np.ndarray:
    """그 채널이 다른 두 채널보다 뚜렷하게 큰(그 색이 칠해진) 픽셀."""
    others = np.delete(rgb, channel, axis=-1)
    return rgb[..., channel] - others.max(axis=-1) > 40


def _half_split(rgb: np.ndarray, channel: int) -> tuple[int, int]:
    """(위쪽 절반, 아래쪽 절반)에서 그 색으로 칠해진 픽셀 수. 행 0이 위쪽이다."""
    tinted = _tinted(rgb, channel)
    return int(tinted[: SIZE_PX // 2 - 1].sum()), int(tinted[SIZE_PX // 2 + 1 :].sum())


def test_bars_below_the_baseline_use_the_negative_color():
    layer = LayerSpec(kind="bar", column="y", style={"color": BLUE, "negative_color": RED})
    bars = Bars(np.array([0.0, 1.0]), np.array([1.0, 2.0]), np.array([2.0, -2.0]), baseline=0.0)
    rgb = _raster(layer, bars)

    blue_above, blue_below = _half_split(rgb, 2)
    red_above, red_below = _half_split(rgb, 0)
    assert blue_above > 0 and red_below > 0
    assert blue_below == 0 and red_above == 0


def test_bars_start_at_the_baseline():
    layer = LayerSpec(kind="bar", column="y", baseline=2.0, style={"color": BLUE})
    bars = Bars(np.array([0.0]), np.array([2.0]), np.array([1.0]), baseline=2.0)
    rgb = _raster(layer, bars)

    rows = np.flatnonzero(_tinted(rgb, 2).any(axis=1))
    # y 2 → 행 약 16, y 1 → 행 약 33 (y범위 -3~3, 100px)
    assert 14 <= rows.min() <= 18 and 31 <= rows.max() <= 35


def test_area_fill_switches_color_where_the_line_crosses_the_baseline():
    layer = LayerSpec(kind="area", column="y", style={"color": BLUE, "negative_color": RED})
    line = Polyline(np.array([0.0, 1.0, 2.0]), np.array([2.0, -2.0, 2.0]))
    rgb = _raster(layer, line)

    # 선(파랑) 자체는 기준선 아래로도 내려가므로 채우기 안쪽 점을 본다
    above_fill = rgb[41, 5]  # x 0.1, y 0.5 (선은 y 1.6)
    below_fill = rgb[66, 50]  # x 1.0, y -1 (선은 y -2)
    assert above_fill[2] > above_fill[0] + 40  # 연한 파랑
    assert below_fill[0] > below_fill[2] + 40  # 연한 빨강
    red_above, _ = _half_split(rgb, 0)
    assert red_above == 0


def test_stems_below_the_baseline_use_the_negative_color():
    layer = LayerSpec(kind="stem", column="y", style={"color": BLUE, "negative_color": RED})
    stems = Stems(np.array([0.5, 1.5]), np.array([2.0, -2.0]), baseline=0.0)
    rgb = _raster(layer, stems)

    blue = np.flatnonzero(_tinted(rgb, 2).any(axis=0))
    red = np.flatnonzero(_tinted(rgb, 0).any(axis=0))
    assert blue.max() < SIZE_PX // 2 < red.min()  # 왼쪽 세로선은 파랑, 오른쪽은 빨강


def test_ohlc_bar_has_open_tick_left_and_close_tick_right():
    layer = LayerSpec(kind="ohlc", column="y", style={"color": BLUE, "line_width": 2})
    candle = Candles(
        np.array([0.0]),
        np.array([2.0]),
        open=np.array([-1.5]),
        high=np.array([2.5]),
        low=np.array([-2.5]),
        close=np.array([1.5]),
    )
    ink = _tinted(_raster(layer, candle), 2)
    open_row, close_row = 75, 25  # y -1.5, 1.5

    assert ink[open_row - 2 : open_row + 3, 15:45].any(axis=0).all()  # 시가 눈금: 가운데 왼쪽
    assert not ink[open_row - 2 : open_row + 3, 55:85].any()
    assert ink[close_row - 2 : close_row + 3, 55:85].any(axis=0).all()  # 종가 눈금: 오른쪽
    assert not ink[close_row - 2 : close_row + 3, 15:45].any()
    assert ink[10:90, 48:53].any(axis=1).all()  # 저가~고가 세로선


@pytest.mark.parametrize(
    "style, index, expected",
    [
        ({}, 2, ["C2", "C3", "C4"]),
        ({"colors": ["red", "blue"]}, 0, ["red", "blue", "red"]),
        ({"color": "green"}, 9, ["C9", "C0", "C1"]),  # color는 쌓는 레이어에 쓰지 않는다
    ],
)
def test_stack_colors(style, index, expected):
    layer = LayerSpec(kind="stacked_bar", columns=["a", "b", "c"], style=style)
    assert stack_colors(layer, index) == expected
