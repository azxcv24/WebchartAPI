"""레이어 레지스트리: 레이어 종류 → 투영 (계획 문서 3.3 Strategy + Registry, D10 해소).

차트 종류를 추가하려면 domain/projection.py에 투영을, services/render/painters.py에
페인터를 만들고 아래 PROJECTIONS에 한 줄 등록한다. 렌더 경로의 다른 코드는 바꾸지 않는다.
"""

from collections.abc import Callable
from dataclasses import dataclass

from webchart.application.windows import WindowSet
from webchart.domain.geometry import BucketGrid
from webchart.domain.projection import (
    Band,
    Bars,
    Candles,
    DensityGrid,
    Polyline,
    Stacks,
    Stems,
    aggregate_bars,
    envelope_band,
    extreme_stems,
    m4_polyline,
    ohlc_candles,
    price_candles,
    range_band,
    stacked_aggregates,
    step_polyline,
)
from webchart.models.chart import (
    AGGREGATE_LAYER_KINDS,
    BASELINE_LAYER_KINDS,
    AxisName,
    ChartSpec,
    LayerKind,
    LayerSpec,
    StepPosition,
)

Shape = Polyline | Band | Bars | Stacks | Stems | Candles | DensityGrid


@dataclass(frozen=True, slots=True)
class LayerDrawing:
    """투영을 마친 레이어: 그릴 도형과 그 레이어 명세."""

    layer: LayerSpec
    shape: Shape

    @property
    def axis(self) -> AxisName:
        return self.layer.axis

    @property
    def point_count(self) -> int:
        if isinstance(self.shape, Polyline):
            return self.shape.point_count
        if isinstance(self.shape, DensityGrid):
            return int(self.shape.counts.sum())
        if isinstance(self.shape, Stacks):
            return int(self.shape.top.size)  # 조각 수 (구간 × 컬럼)
        return len(self.shape)


Projection = Callable[[LayerSpec, WindowSet, int], Shape]


def _line(layer: LayerSpec, windows: WindowSet, dpr: int) -> Shape:
    return m4_polyline(windows.windows[layer.data_columns[0]])


def _step(layer: LayerSpec, windows: WindowSet, dpr: int) -> Shape:
    return step_polyline(windows.windows[layer.data_columns[0]], layer.step.value)


def _band(layer: LayerSpec, windows: WindowSet, dpr: int) -> Shape:
    return envelope_band(windows.windows[layer.data_columns[0]])


def _range(layer: LayerSpec, windows: WindowSet, dpr: int) -> Shape:
    low, high = (windows.windows[column] for column in layer.data_columns)
    return range_band(low, high)


def _stem(layer: LayerSpec, windows: WindowSet, dpr: int) -> Shape:
    return extreme_stems(windows.windows[layer.data_columns[0]], layer.baseline)


def _bar(layer: LayerSpec, windows: WindowSet, dpr: int) -> Shape:
    window = windows.windows[layer.data_columns[0]]
    group = _group_columns(layer, window.grid, dpr)
    return aggregate_bars(window, layer.agg.value, group, layer.baseline)


def _stacked(layer: LayerSpec, windows: WindowSet, dpr: int) -> Shape:
    stacked = [windows.windows[column] for column in layer.data_columns]
    group = _group_columns(layer, stacked[0].grid, dpr)
    # 막대는 양수·음수를 따로 쌓아 겹치지 않게, 영역은 순서대로 더한다 (stacked_aggregates)
    is_diverging = layer.kind == LayerKind.STACKED_BAR
    return stacked_aggregates(stacked, layer.agg.value, group, is_diverging)


def _candlestick(layer: LayerSpec, windows: WindowSet, dpr: int) -> Shape:
    first = windows.windows[layer.data_columns[0]]
    group = _group_columns(layer, first.grid, dpr)
    if layer.ohlc is None:
        return price_candles(first, group)
    open_, high, low, close = (windows.windows[c] for c in layer.data_columns)
    return ohlc_candles(open_, high, low, close, group)


def _group_columns(layer: LayerSpec, grid: BucketGrid, dpr: int) -> int:
    """막대·캔들 하나가 묶는 픽셀 열 수 (dpr 반영).

    격자 폭이 나눠떨어지지 않으면(정적 렌더의 임의 폭) 나눠떨어질 때까지 절반으로 줄인다.
    """
    wanted = layer.group_px * dpr
    while grid.bucket_count % wanted:
        wanted //= 2  # 정적 렌더처럼 격자 폭이 2의 거듭제곱 배수가 아닐 때
    return max(1, wanted)


# 버킷 집계(BucketStats) 레이어의 투영. 밀도 레이어는 DensityGrid를 그대로 그린다.
# candlestick과 ohlc는 같은 투영(Candles)을 다른 페인터로 그린다.
PROJECTIONS: dict[LayerKind, Projection] = {
    LayerKind.LINE: _line,
    LayerKind.AREA: _line,
    LayerKind.STEP: _step,
    LayerKind.BAND: _band,
    LayerKind.RANGE: _range,
    LayerKind.BAR: _bar,
    LayerKind.STEM: _stem,
    LayerKind.STACKED_BAR: _stacked,
    LayerKind.STACKED_AREA: _stacked,
    LayerKind.CANDLESTICK: _candlestick,
    LayerKind.OHLC: _candlestick,
}


# 픽셀 열마다 선으로 그리는 레이어. 선 굵기가 이웃 픽셀로 번지므로 타일 덧그리기 여백이
# 필요하다. 열을 묶는 레이어(bar, stacked, candlestick, ohlc)는 묶음이 타일 경계에서 시작해야
# 하므로 여기에 넣지 않는다 (선이 묶음 안쪽에만 있어 번지지 않는다).
STROKED_KINDS = frozenset({LayerKind.LINE, LayerKind.AREA, LayerKind.STEP, LayerKind.STEM})


def project_layers(
    spec: ChartSpec,
    windows: WindowSet | None,
    densities: dict[int, DensityGrid],
    dpr: int,
    fill_windows: WindowSet | None = None,
) -> list[LayerDrawing]:
    """spec의 레이어를 순서대로 투영한다. densities는 레이어 번호 → 밀도 격자.

    fill_windows: STROKED_KINDS가 아닌 레이어(band, range, bar, stacked, candlestick, ohlc)에
    쓸 창. 타일에서는 덧그리기 여백을 뺀 창을 넘긴다 (막대 묶음이 타일 경계에서 시작해야
    하므로). 없으면 windows.
    """
    drawings = []
    for index, layer in enumerate(spec.layers):
        if index in densities:
            drawings.append(LayerDrawing(layer, densities[index]))
            continue
        source = windows if layer.kind in STROKED_KINDS else (fill_windows or windows)
        assert source is not None
        drawings.append(LayerDrawing(layer, PROJECTIONS[layer.kind](layer, source, dpr)))
    return drawings


def axis_value_bounds(
    spec: ChartSpec, axis: AxisName, windows: WindowSet, dpr: int
) -> tuple[float, float] | None:
    """축에 붙은 레이어들이 실제로 그릴 y값의 최솟값·최댓값 (보이는 격자 기준)."""
    bounds = [
        layer_bounds
        for layer in spec.layers
        if layer.axis == axis and (layer_bounds := layer_value_bounds(layer, windows, dpr))
    ]
    if not bounds:
        return None
    return min(low for low, _ in bounds), max(high for _, high in bounds)


def layer_value_bounds(
    layer: LayerSpec, windows: WindowSet, dpr: int
) -> tuple[float, float] | None:
    """레이어 하나가 보이는 격자에 그릴 y값의 최솟값·최댓값.

    - bar, stacked: 투영한 집계값(sum 등, 쌓은 합)의 범위. 기준선(0)을 포함한다
    - 그 밖: 원본 값의 범위 (집계 창의 min/max, 여러 컬럼이면 모두)
    - area, bar, stem: 기준선부터 그리므로 기준선을 포함한다
    - step: 격자 밖 이웃 점의 값도 포함한다. 계단은 이웃 점의 높이로 격자 안까지 가로선을
      그린다 (post면 격자 왼쪽 이웃, pre면 오른쪽 이웃, mid면 둘 다)
    """
    if layer.kind in AGGREGATE_LAYER_KINDS:
        shape = PROJECTIONS[layer.kind](layer, windows, dpr)
        assert isinstance(shape, Bars | Stacks)
        return shape.y_bounds()
    values = [
        bound
        for column in layer.data_columns
        if (column_bounds := windows.windows[column].stats.y_bounds())
        for bound in column_bounds
    ]
    if not values:
        return None
    if layer.kind in BASELINE_LAYER_KINDS:
        values.append(layer.baseline)
    if layer.kind == LayerKind.STEP:
        values.extend(_step_neighbor_values(layer, windows))
    return min(values), max(values)


def _step_neighbor_values(layer: LayerSpec, windows: WindowSet) -> list[float]:
    window = windows.windows[layer.data_columns[0]]
    neighbors = []
    if layer.step != StepPosition.PRE:
        neighbors.append(window.lead)
    if layer.step != StepPosition.POST:
        neighbors.append(window.trail)
    return [value for stats in neighbors if (bounds := stats.y_bounds()) for value in bounds]
