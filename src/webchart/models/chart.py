"""차트 명세 (API 경계 모델, 계획 문서 4.1).

ChartSpec v2는 **레이어 + 축**으로 차트를 표현한다.

    layers: [{kind: candlestick, column: price, axis: y},
             {kind: line, column: ma20, axis: y},
             {kind: bar, column: volume, agg: sum, axis: y2}]
    axes:   {y: {label: 가격}, y2: {label: 거래량, range_policy: viewport}}

v1 필드(`chart_type`, `y_columns`, `series`, `y_axis`)도 그대로 받는다. `layers`가 비어
있으면 검증기가 v1 필드를 레이어로 바꾼다 (어댑터). 이후 코드는 레이어만 본다.
"""

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from webchart.domain.y_range import YRangePolicy
from webchart.models import chart_input


class ChartType(str, Enum):
    """v1 차트 종류 (같은 이름의 레이어 종류로 바뀐다)."""

    LINE = "line"
    AREA = "area"
    STEP = "step"
    BAND = "band"
    RANGE = "range"
    BAR = "bar"
    STEM = "stem"
    STACKED_BAR = "stacked_bar"
    STACKED_AREA = "stacked_area"
    SCATTER = "scatter"
    HEATMAP = "heatmap"
    CANDLESTICK = "candlestick"
    OHLC = "ohlc"


class LayerKind(str, Enum):
    """레이어 종류. 종류마다 집계 투영과 페인터가 정해져 있다 (application/layers.py)."""

    LINE = "line"  # M4 꺾은선
    AREA = "area"  # M4 꺾은선과 기준선(baseline) 사이를 채움
    STEP = "step"  # M4 점을 계단으로 잇는 꺾은선 (step: pre / post / mid)
    BAND = "band"  # 픽셀 열별 min~max 띠
    RANGE = "range"  # 두 컬럼(아래·위) 사이를 채운 띠. 픽셀 열별 두 컬럼의 min~max
    BAR = "bar"  # 구간별 집계값(agg) 막대 (기준선부터)
    STEM = "stem"  # 기준선에서 값까지 세로선. 픽셀 열별 최솟값·최댓값 점의 세로선
    STACKED_BAR = "stacked_bar"  # 구간별 여러 컬럼의 집계값을 쌓은 막대
    STACKED_AREA = "stacked_area"  # 구간별 여러 컬럼의 집계값을 쌓은 영역
    CANDLESTICK = "candlestick"  # 구간별 OHLC 캔들
    OHLC = "ohlc"  # 구간별 OHLC 막대 (세로선 + 시가·종가 눈금)
    SCATTER = "scatter"  # 점 밀도 (단색 농도)
    HEATMAP = "heatmap"  # 점 밀도 (컬러맵)


# 버킷 집계(BucketStats)를 쓰는 레이어. 나머지(scatter, heatmap)는 2D 밀도 격자를 쓴다.
BUCKET_LAYER_KINDS = frozenset(
    {
        LayerKind.LINE,
        LayerKind.AREA,
        LayerKind.STEP,
        LayerKind.BAND,
        LayerKind.RANGE,
        LayerKind.BAR,
        LayerKind.STEM,
        LayerKind.STACKED_BAR,
        LayerKind.STACKED_AREA,
        LayerKind.CANDLESTICK,
        LayerKind.OHLC,
    }
)
DENSITY_LAYER_KINDS = frozenset({LayerKind.SCATTER, LayerKind.HEATMAP})
_LAYER_KIND_VALUES = frozenset(kind.value for kind in LayerKind)
# 원시 가격 컬럼(`column`) 하나 또는 이미 만든 OHLC 컬럼(`ohlc`)을 받는 레이어
OHLC_LAYER_KINDS = frozenset({LayerKind.CANDLESTICK, LayerKind.OHLC})
# 컬럼 여러 개(`columns`)를 받는 레이어
MULTI_COLUMN_LAYER_KINDS = frozenset(
    {LayerKind.RANGE, LayerKind.STACKED_BAR, LayerKind.STACKED_AREA}
)
# 기준선(`baseline`)에서부터 그리는 레이어
BASELINE_LAYER_KINDS = frozenset({LayerKind.AREA, LayerKind.BAR, LayerKind.STEM})
# 구간 집계값(agg)을 그리는 레이어. 값(sum 등)이 해상도(줌)에 따라 달라 컬럼 통계로
# y범위를 알 수 없다
AGGREGATE_LAYER_KINDS = frozenset({LayerKind.BAR, LayerKind.STACKED_BAR, LayerKind.STACKED_AREA})


class BarAggregate(str, Enum):
    """막대 하나(x 구간)의 값을 만드는 집계. 어떤 집계인지 API에 명시한다 (계획 문서 2.3)."""

    SUM = "sum"
    MEAN = "mean"
    COUNT = "count"
    MIN = "min"
    MAX = "max"


class StepPosition(str, Enum):
    """step 레이어에서 값이 바뀌는 자리 (matplotlib drawstyle `steps-*`와 같다).

    - post: 점의 값이 다음 점까지 이어진다 (기본, 다음 점에서 바뀐다)
    - pre: 점의 값이 앞 점부터 이어진다 (앞 점에서 바뀐다)
    - mid: 두 점의 가운데에서 바뀐다
    """

    PRE = "pre"
    POST = "post"
    MID = "mid"


class DensityNormalization(str, Enum):
    """픽셀별 점 개수 → 색 농도 변환 (Datashader 방식)."""

    LINEAR = "linear"
    LOG = "log"
    EQ_HIST = "eq_hist"  # 개수 순위로 고르게 펼친다 (분포 모양이 가장 잘 보인다)


class ImageFormat(str, Enum):
    PNG = "png"
    SVG = "svg"
    WEBP = "webp"


class DownsampleAlgorithm(str, Enum):
    """점 줄이기 방식.

    M4(기본)는 픽셀 열별 first/min/max/last로, 원본 전체를 그린 그림과 같다 (무왜곡).
    나머지는 이전 버전 호환용 근사다. 고르면 응답이 exact=false가 된다.
    """

    M4 = "m4"
    LTTB = "lttb"
    MINMAX = "minmax"
    AVERAGE = "average"


AxisName = Literal["y", "y2"]


class OhlcColumns(BaseModel):
    """이미 만들어진 OHLC 컬럼. 구간 병합: first(open), max(high), min(low), last(close)."""

    open: str
    high: str
    low: str
    close: str


class LayerStyle(BaseModel):
    color: str | None = None
    label: str | None = None
    line_width: float = Field(default=1.5, gt=0, le=20)
    opacity: float = Field(default=1.0, ge=0, le=1)
    marker_size: float | None = None
    colormap: str = "viridis"  # heatmap 전용
    # area·bar·stem: 기준선(baseline) 아래 값의 색. 없으면 color 하나로 그린다
    negative_color: str | None = None
    # stacked_bar·stacked_area: 쌓는 컬럼별 색 (columns 순서). 모자라면 처음부터 다시 쓴다
    colors: list[str] | None = Field(default=None, min_length=1)


# 한 레이어가 쌓을 수 있는 컬럼 수 상한 (컬럼마다 타일 하나에 집계 창 하나를 읽는다)
MAX_LAYER_COLUMNS = 64

# stacked_area의 기본 묶음 폭. 픽셀 열마다 값 하나라 매끈한 영역으로 보인다
# (막대처럼 8px씩 묶으면 계단이 눈에 띈다).
STACKED_AREA_GROUP_PX = 1


class LayerSpec(BaseModel):
    """레이어 하나.

    Attributes:
        kind: 레이어 종류
        column: 값 컬럼. candlestick·ohlc는 원시 가격 컬럼 또는 `ohlc` 중 하나를 쓴다
        ohlc: 이미 만들어진 OHLC 컬럼 (candlestick, ohlc)
        columns: 여러 컬럼을 쓰는 레이어의 컬럼 목록. range는 [아래, 위] 두 개,
            stacked_bar·stacked_area는 아래부터 쌓을 순서
        axis: 붙을 y축
        agg: 구간 집계 (bar, stacked_bar, stacked_area)
        group_px: 막대·캔들 하나의 폭(dpr 1 기준 픽셀, 2의 거듭제곱). 타일 경계와 맞도록
            타일 폭을 나눠떨어지게 한다. stacked_area는 지정하지 않으면 1이다
        step: 계단이 바뀌는 자리 (step)
        baseline: 채우기·막대·세로선이 시작하는 y값 (area, bar, stem)
        normalization: 밀도 농도 변환 (scatter, heatmap)
    """

    kind: LayerKind
    column: str | None = None
    ohlc: OhlcColumns | None = None
    columns: list[str] | None = Field(default=None, min_length=1, max_length=MAX_LAYER_COLUMNS)
    axis: AxisName = "y"
    agg: BarAggregate = BarAggregate.MEAN
    group_px: int = Field(default=8, ge=1, le=256)
    step: StepPosition = StepPosition.POST
    baseline: float = Field(default=0.0, allow_inf_nan=False)
    normalization: DensityNormalization = DensityNormalization.EQ_HIST
    style: LayerStyle = Field(default_factory=LayerStyle)

    @model_validator(mode="before")
    @classmethod
    def _lenient(cls, data: Any) -> Any:
        """줄임 표기: 문자열 하나, `y`/`type` 별칭, style 필드를 바로 적은 것 (chart_input)."""
        return chart_input.lenient_layer(data)

    @field_validator("kind", mode="before")
    @classmethod
    def _kind_alias(cls, value: Any) -> Any:
        return chart_input.resolve_kind(value, _LAYER_KIND_VALUES)

    @field_validator("agg", mode="before")
    @classmethod
    def _agg_alias(cls, value: Any) -> Any:
        return chart_input.resolve_agg(value)

    @field_validator("axis", mode="before")
    @classmethod
    def _axis_alias(cls, value: Any) -> Any:
        return chart_input.resolve_axis(value)

    @model_validator(mode="after")
    def _check_columns(self) -> "LayerSpec":
        kind = self.kind.value
        if self.columns is not None and self.kind not in MULTI_COLUMN_LAYER_KINDS:
            allowed = ", ".join(sorted(k.value for k in MULTI_COLUMN_LAYER_KINDS))
            raise ValueError(f"columns는 {allowed} 레이어에서만 쓴다 ({kind}는 column)")
        if self.kind in OHLC_LAYER_KINDS:
            if (self.column is None) == (self.ohlc is None):
                raise ValueError(f"{kind}은 column과 ohlc 중 하나만 지정한다")
        elif self.kind in MULTI_COLUMN_LAYER_KINDS:
            if self.column is not None:
                raise ValueError(f"{kind} 레이어는 column 대신 columns(컬럼 목록)를 쓴다")
            if not self.columns:
                raise ValueError(f"{kind} 레이어에는 columns가 필요하다")
            if self.kind == LayerKind.RANGE and len(self.columns) != 2:
                raise ValueError(f"range 레이어의 columns는 [아래, 위] 두 개다: {self.columns}")
        elif self.column is None:
            raise ValueError(f"{kind} 레이어에는 column이 필요하다")
        if self.group_px & (self.group_px - 1):
            raise ValueError(f"group_px는 2의 거듭제곱이어야 한다: {self.group_px}")
        if self.kind == LayerKind.STACKED_AREA and "group_px" not in self.model_fields_set:
            self.group_px = STACKED_AREA_GROUP_PX
        return self

    @property
    def data_columns(self) -> list[str]:
        """이 레이어가 읽는 y 컬럼들 (ohlc는 open, high, low, close 순서)."""
        if self.kind in OHLC_LAYER_KINDS and self.ohlc is not None:
            return [self.ohlc.open, self.ohlc.high, self.ohlc.low, self.ohlc.close]
        if self.columns is not None:
            return list(self.columns)
        assert self.column is not None
        return [self.column]

    @property
    def label(self) -> str:
        if self.style.label or self.column:
            return self.style.label or self.column or ""
        if self.ohlc is not None:
            return self.ohlc.close
        separator = " ~ " if self.kind == LayerKind.RANGE else ", "
        return separator.join(self.columns or [])


class AxisConfig(BaseModel):
    """v1 축 설정 (x축과 v1 y축에 쓴다)."""

    column: str
    label: str | None = None
    range: tuple[float, float] | None = None
    log_scale: bool = False
    # 시간 x축 눈금을 표시할 시간대 (예: "Asia/Seoul"). None이면 컬럼의 원래 시간대
    timezone: str | None = None


class YAxisSpec(BaseModel):
    """v2 y축 설정."""

    label: str | None = None
    range: tuple[float, float] | None = None  # 지정하면 fixed 정책
    range_policy: YRangePolicy | None = None
    log_scale: bool = False


class SeriesConfig(BaseModel):
    """v1 시리즈 스타일."""

    column: str
    label: str | None = None
    color: str | None = None
    line_width: float = 1.5
    marker_size: float | None = None
    opacity: float = 1.0


_V1_KIND_VALUES = frozenset(kind.value for kind in ChartType)


class ChartSpec(BaseModel):
    dataset_id: str
    title: str | None = None
    x_axis: AxisConfig
    layers: list[LayerSpec] = Field(default_factory=list)
    axes: dict[AxisName, YAxisSpec] = Field(default_factory=dict)
    gaps: Literal["break"] = "break"  # 결측 구간에서 선을 끊는다 (P5)
    width: int = Field(default=1200, ge=64, le=8192)
    height: int = Field(default=600, ge=64, le=8192)
    format: ImageFormat = ImageFormat.PNG
    background_color: str = "#ffffff"
    grid: bool = True
    legend: bool = True
    downsample_algorithm: DownsampleAlgorithm = DownsampleAlgorithm.M4

    # --- v1 호환 필드 (layers가 비어 있을 때만 쓴다) ---
    chart_type: ChartType = ChartType.LINE
    y_axis: AxisConfig | None = None
    y_columns: list[str] = Field(default_factory=list)
    series: list[SeriesConfig] = Field(default_factory=list)
    # y범위 정책 (v1). v2에서는 axes.y.range_policy
    y_range_policy: YRangePolicy | None = None

    # --- 느슨한 입력 (저장·해시에 넣지 않는다. application/spec_resolution.py가 채워 없앤다) ---
    # 레이어 없이 종류만 준 경우의 종류 (y를 자동으로 고를 때 쓴다)
    auto_kind: LayerKind | None = Field(default=None, exclude=True)
    # 날짜 문자열로 준 x범위 (x 컬럼의 시간대를 알아야 정규 좌표로 바꿀 수 있다)
    x_range_text: Any = Field(default=None, exclude=True)
    # 입력을 고친 내용 (사람이 읽는 메모)
    input_notes: list[str] = Field(default_factory=list, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _lenient(cls, data: Any) -> Any:
        """줄임 표기와 별칭을 고친다 (models/chart_input.py)."""
        return chart_input.lenient_chart(
            data,
            kinds=_LAYER_KIND_VALUES,
            v1_kinds=_V1_KIND_VALUES,
            fields=frozenset(cls.model_fields),
        )

    @model_validator(mode="after")
    def _adapt_v1(self) -> "ChartSpec":
        """v1 필드 → 레이어·축 (계획 문서 4.1의 어댑터)."""
        if not self.layers:
            self.layers = _layers_from_v1(self)
        if "y" not in self.axes and (self.y_axis is not None or self.y_range_policy is not None):
            self.axes["y"] = YAxisSpec(
                label=self.y_axis.label if self.y_axis else None,
                range=self.y_axis.range if self.y_axis else None,
                range_policy=self.y_range_policy,
                log_scale=self.y_axis.log_scale if self.y_axis else False,
            )
        return self

    def axis(self, name: AxisName) -> YAxisSpec:
        return self.axes.get(name) or YAxisSpec()

    @property
    def used_axes(self) -> list[AxisName]:
        """레이어가 하나라도 붙은 y축 (y, y2 순서)."""
        return [name for name in ("y", "y2") if any(layer.axis == name for layer in self.layers)]

    @property
    def data_columns(self) -> list[str]:
        """모든 레이어가 읽는 y 컬럼 (중복 없이, 처음 나온 순서)."""
        return list(dict.fromkeys(c for layer in self.layers for c in layer.data_columns))


def _layers_from_v1(spec: ChartSpec) -> list[LayerSpec]:
    """v1 시리즈 → 레이어. 컬럼마다 레이어 하나, 여러 컬럼 레이어(range, stacked)는 하나."""
    kind = spec.auto_kind or LayerKind(spec.chart_type.value)
    if spec.series:
        sources = [
            (
                s.column,
                LayerStyle(
                    color=s.color,
                    label=s.label or s.column,
                    line_width=s.line_width,
                    opacity=s.opacity,
                    marker_size=s.marker_size,
                ),
            )
            for s in spec.series
        ]
    elif spec.y_columns:
        sources = [(column, LayerStyle(label=column)) for column in spec.y_columns]
    elif spec.y_axis is not None:
        sources = [(spec.y_axis.column, LayerStyle())]
    else:
        sources = []
    if kind in MULTI_COLUMN_LAYER_KINDS:
        if not sources:
            return []
        colors = [style.color for _, style in sources if style.color]
        stack_style = LayerStyle(colors=colors if len(colors) == len(sources) else None)
        return [LayerSpec(kind=kind, columns=[column for column, _ in sources], style=stack_style)]
    return [LayerSpec(kind=kind, column=column, style=style) for column, style in sources]


class RenderResult(BaseModel):
    render_id: str
    format: ImageFormat
    width: int
    height: int
    size_bytes: int
    is_exact: bool = True  # 원본 전체를 그린 그림과 같음을 보증하는지 (P3)
    source: str = ""  # "raw" 또는 "pyramid:L{레벨}"
    point_count: int = 0
    notes: list[str] = Field(default_factory=list)  # 입력을 고친 내용 (컬럼 이름, 자동 x·y 등)
