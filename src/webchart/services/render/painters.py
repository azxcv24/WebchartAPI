"""페인터 레지스트리: 도형 종류 → matplotlib 그리기 함수 (계획 문서 3.3, D10 해소).

투영(domain/projection.py)이 만든 도형을 그린다. 모든 x는 정규 좌표(시간축은 epoch
나노초)이고, 축 눈금은 별도 서비스(application/axes.py)가 붙인다.

페인터는 도형 종류(PAINTERS)로 찾는다. 같은 도형을 다르게 그리는 레이어 종류(ohlc는 Candles를
캔들 대신 OHLC 막대로, stacked_area는 Stacks를 막대 대신 영역으로)는 KIND_PAINTERS가 먼저다.

색: 레이어 순서 i에 matplotlib 기본 색 `C{i}`를 고정으로 준다. y2축은 별도 axes라
기본 색 순환이 다시 시작되므로, 순환에 맡기지 않고 레이어 번호로 정한다. 쌓는 레이어는
컬럼 k에 `C{i + k}`를 준다.
"""

from collections.abc import Callable
from typing import Any

import matplotlib
import numpy as np
from matplotlib.axes import Axes
from matplotlib.colors import to_rgba

from webchart.domain.bucket_stats import FloatArray
from webchart.domain.projection import (
    Band,
    Bars,
    Candles,
    DensityGrid,
    Polyline,
    Spans,
    Stacks,
    Stems,
    normalize_density,
)
from webchart.models.chart import LayerKind, LayerSpec

# 막대·캔들 몸통이 구간 폭에서 차지하는 비율 (나머지는 막대 사이 여백).
# OHLC 막대는 시가·종가 눈금이 가운데에서 양옆으로 이 폭의 절반씩 나온다.
BAR_FILL_RATIO = 0.8
# BAR_SNAP: 막대 사각형은 경로 맞춤(snap)을 끄고 그린다. 묶음이 1픽셀이면(정적 렌더의 홀수 폭)
# 막대 폭이 0.8px이고 양 끝이 한 픽셀 안에 있어, matplotlib이 픽셀 격자에 맞추면 폭 0이 되어
# 막대가 통째로 사라진다. 맞춤을 끄면 가장자리를 안티앨리어싱으로 칠해 언제나 보인다.
CANDLE_UP_COLOR = "#26a69a"
CANDLE_DOWN_COLOR = "#ef5350"
# area 채우기 투명도 (선 투명도에 곱한다)
AREA_FILL_ALPHA = 0.3
# scatter 밀도에서 점 1개 픽셀의 최소 불투명도 (0이면 개수 1인 픽셀이 안 보인다)
SCATTER_MIN_ALPHA = 0.2

# 페인터: (axes, 도형, 레이어 명세, 레이어 순서). 레이어 순서로 기본 색을 정한다.
Painter = Callable[[Axes, Any, LayerSpec, int], None]


def layer_color(layer: LayerSpec, index: int) -> str:
    return layer.style.color or f"C{index}"


def stack_colors(layer: LayerSpec, index: int) -> list[str]:
    """쌓는 레이어의 컬럼별 색. style.colors를 순서대로(모자라면 처음부터), 없으면 C{index+k}."""
    count = len(layer.data_columns)
    if layer.style.colors:
        return [layer.style.colors[k % len(layer.style.colors)] for k in range(count)]
    return [f"C{(index + k) % 10}" for k in range(count)]


def paint(axes: Axes, shape: object, layer: LayerSpec, index: int) -> None:
    """레이어 종류(KIND_PAINTERS), 없으면 도형 종류(PAINTERS)에 맞는 페인터로 그린다.

    index는 spec 안의 레이어 순서다 (기본 색).
    """
    painter = KIND_PAINTERS.get(layer.kind) or PAINTERS[type(shape)]
    painter(axes, shape, layer, index)


def _paint_polyline(axes: Axes, line: Polyline, layer: LayerSpec, index: int) -> None:
    """line, area, step. step은 matplotlib drawstyle이 점 사이를 계단으로 잇는다."""
    style = layer.style
    color = layer_color(layer, index)
    kwargs: dict[str, Any] = {"color": color, "alpha": style.opacity, "label": layer.label}
    if style.marker_size:
        kwargs.update(marker="o", markersize=style.marker_size)
    if layer.kind == LayerKind.STEP:
        kwargs["drawstyle"] = f"steps-{layer.step.value}"
    # 경로 맞춤(snap)을 끈다. matplotlib은 가로·세로 선분뿐이고 꼭짓점이 1024개 이하인 경로만
    # 픽셀 격자에 맞춰 옮긴다(최대 0.5px). 같은 계단선이라도 원본(꼭짓점 많음)은 그대로, M4(적음)는
    # 옮겨져 그림이 달라진다. 꼭짓점 수와 상관없이 같은 기하로 그리게 한다.
    axes.plot(line.x, line.y, linewidth=style.line_width, snap=False, **kwargs)
    if layer.kind == LayerKind.AREA:
        _fill_to_baseline(axes, line, layer, color)


def _fill_to_baseline(axes: Axes, line: Polyline, layer: LayerSpec, color: str) -> None:
    """area 채우기: 꺾은선과 기준선 사이. negative_color가 있으면 기준선 아래 부분을 그 색으로.

    두 색으로 나눌 때는 선분이 기준선을 지나는 점을 보간해(interpolate) 정확히 그 자리에서 나눈다.
    """
    style = layer.style
    alpha = style.opacity * AREA_FILL_ALPHA
    baseline = layer.baseline
    if style.negative_color is None:
        axes.fill_between(line.x, line.y, baseline, color=color, alpha=alpha, linewidth=0)
        return
    with np.errstate(invalid="ignore"):  # NaN(선 끊김)은 비교가 False라 채우지 않는다
        is_above = line.y >= baseline
        is_below = line.y <= baseline
    for where, fill_color in ((is_above, color), (is_below, style.negative_color)):
        axes.fill_between(
            line.x, line.y, baseline, where=where, interpolate=True, color=fill_color,
            alpha=alpha, linewidth=0,
        )  # fmt: skip


def _paint_band(axes: Axes, band: Band, layer: LayerSpec, index: int) -> None:
    """band, range: 픽셀 열마다 [low, high]를 채운 계단 띠."""
    x, low = _steps(band, band.low)
    _, high = _steps(band, band.high)
    axes.fill_between(
        x,
        low,
        high,
        color=layer_color(layer, index),
        alpha=layer.style.opacity,
        linewidth=0,
        label=layer.label,
    )


def _paint_stems(axes: Axes, stems: Stems, layer: LayerSpec, index: int) -> None:
    """stem: 점마다 기준선에서 값까지 세로선. negative_color면 기준선 아래 세로선을 그 색으로."""
    style = layer.style
    color = layer_color(layer, index)
    colors = _signed_colors(stems.y, stems.baseline, color, style.negative_color)
    axes.vlines(
        stems.x,
        stems.baseline,
        stems.y,
        colors=colors,
        linewidth=style.line_width,
        alpha=style.opacity,
        label=layer.label,
    )
    if style.marker_size:
        axes.scatter(stems.x, stems.y, s=style.marker_size**2, c=colors, alpha=style.opacity)


def _signed_colors(
    values: FloatArray, baseline: float, color: str, negative_color: str | None
) -> str | list[str]:
    """값마다 색: 기준선 아래면 negative_color (없으면 모두 color)."""
    if negative_color is None:
        return color
    return list(np.where(values < baseline, negative_color, color))


def _steps(spans: Spans, values: FloatArray) -> tuple[FloatArray, FloatArray]:
    """구간 값 → 계단 꺾은선 (구간마다 왼쪽·오른쪽 두 점). 이어지지 않는 구간 사이는 NaN."""
    x = np.column_stack([spans.left_x, spans.right_x, np.full(len(spans), np.nan)])
    y = np.column_stack([values, values, np.full(len(spans), np.nan)])
    is_continuous = np.append(spans.left_x[1:] == spans.right_x[:-1], False)
    keep = np.ones(x.shape, dtype=bool)
    keep[:, 2] = ~is_continuous
    return x[keep], y[keep]


def _paint_bars(axes: Axes, bars: Bars, layer: LayerSpec, index: int) -> None:
    """bar: 기준선에서 값까지 막대. negative_color면 기준선 아래 막대를 그 색으로."""
    left, width = _bar_extent(bars)
    color = layer_color(layer, index)
    axes.bar(
        left,
        bars.value - bars.baseline,
        bottom=bars.baseline,
        width=width,
        align="edge",
        color=_signed_colors(bars.value, bars.baseline, color, layer.style.negative_color),
        alpha=layer.style.opacity,
        label=layer.label,
        snap=False,  # BAR_SNAP 참고
    )


def _bar_extent(spans: Spans) -> tuple[FloatArray, FloatArray]:
    """구간마다 막대의 왼쪽 x와 폭 (구간 가운데 BAR_FILL_RATIO만큼)."""
    span_width = spans.right_x - spans.left_x
    return spans.left_x + span_width * (1 - BAR_FILL_RATIO) / 2, span_width * BAR_FILL_RATIO


def _paint_stacked_bars(axes: Axes, stacks: Stacks, layer: LayerSpec, index: int) -> None:
    """stacked_bar: 컬럼마다 조각 막대 (bottom → top)."""
    left, width = _bar_extent(stacks)
    for k, (column, color) in enumerate(zip(layer.data_columns, stack_colors(layer, index))):
        axes.bar(
            left,
            stacks.top[:, k] - stacks.bottom[:, k],
            bottom=stacks.bottom[:, k],
            width=width,
            align="edge",
            color=color,
            alpha=layer.style.opacity,
            label=column,
            snap=False,  # BAR_SNAP 참고
        )


def _paint_stacked_area(axes: Axes, stacks: Stacks, layer: LayerSpec, index: int) -> None:
    """stacked_area: 컬럼마다 구간 계단 띠 (bottom ~ top). 이웃 구간 띠는 끊김 없이 이어진다."""
    for k, (column, color) in enumerate(zip(layer.data_columns, stack_colors(layer, index))):
        x, bottom = _steps(stacks, stacks.bottom[:, k])
        _, top = _steps(stacks, stacks.top[:, k])
        axes.fill_between(
            x, bottom, top, color=color, alpha=layer.style.opacity, linewidth=0, label=column
        )


def _candle_colors(candles: Candles, layer: LayerSpec) -> list[str]:
    """종가 ≥ 시가면 오름 색(style.color가 있으면 그 색), 아니면 내림 색."""
    is_up = candles.close >= candles.open
    return list(np.where(is_up, layer.style.color or CANDLE_UP_COLOR, CANDLE_DOWN_COLOR))


def _paint_ohlc(axes: Axes, candles: Candles, layer: LayerSpec, index: int) -> None:
    """ohlc: 구간 가운데 저가~고가 세로선, 왼쪽에 시가 눈금, 오른쪽에 종가 눈금."""
    center = (candles.left_x + candles.right_x) / 2
    tick = (candles.right_x - candles.left_x) * BAR_FILL_RATIO / 2
    colors = _candle_colors(candles, layer)
    style = {"colors": colors, "linewidth": layer.style.line_width, "alpha": layer.style.opacity}
    axes.vlines(center, candles.low, candles.high, label=layer.label, **style)
    axes.hlines(candles.open, center - tick, center, **style)
    axes.hlines(candles.close, center, center + tick, **style)


def _paint_candles(axes: Axes, candles: Candles, layer: LayerSpec, index: int) -> None:
    center = (candles.left_x + candles.right_x) / 2
    colors = _candle_colors(candles, layer)
    axes.vlines(center, candles.low, candles.high, colors=colors, linewidth=1)
    width = (candles.right_x - candles.left_x) * BAR_FILL_RATIO
    body = candles.close - candles.open
    axes.bar(
        center - width / 2,
        np.where(body == 0, np.finfo(float).tiny, body),
        bottom=candles.open,
        width=width,
        align="edge",
        color=colors,
        alpha=layer.style.opacity,
        label=layer.label,
        snap=False,  # BAR_SNAP 참고
    )


def _paint_density(axes: Axes, density: DensityGrid, layer: LayerSpec, index: int) -> None:
    """밀도 격자를 픽셀 하나 = 셀 하나로 그린다 (보간 없음)."""
    intensity = normalize_density(density.counts, layer.normalization.value)
    occupied = density.counts > 0
    rgba = np.zeros((*density.counts.shape, 4))
    if layer.kind == LayerKind.HEATMAP:
        rgba[:] = matplotlib.colormaps[layer.style.colormap](intensity)
        rgba[..., 3] = np.where(occupied, layer.style.opacity, 0.0)
    else:
        rgba[..., :3] = to_rgba(layer_color(layer, index))[:3]
        alpha = SCATTER_MIN_ALPHA + (1 - SCATTER_MIN_ALPHA) * intensity
        rgba[..., 3] = np.where(occupied, alpha * layer.style.opacity, 0.0)
    axes.imshow(
        rgba,
        extent=(density.grid.origin, density.grid.end, density.y_low, density.y_high),
        origin="lower",
        interpolation="nearest",
        aspect="auto",
        resample=False,
    )


PAINTERS: dict[type, Painter] = {
    Polyline: _paint_polyline,
    Band: _paint_band,
    Bars: _paint_bars,
    Stacks: _paint_stacked_bars,
    Stems: _paint_stems,
    Candles: _paint_candles,
    DensityGrid: _paint_density,
}

# 같은 도형을 다르게 그리는 레이어 종류 (PAINTERS보다 먼저 찾는다)
KIND_PAINTERS: dict[LayerKind, Painter] = {
    LayerKind.OHLC: _paint_ohlc,
    LayerKind.STACKED_AREA: _paint_stacked_area,
}
