"""정적 렌더 API: ChartSpec v2 레이어·이중 y축·시간축 눈금 (Phase 2)."""

import io

import numpy as np
import pandas as pd
import pytest
from PIL import Image

from webchart.application.static_chart import render_static_chart
from webchart.domain.geometry import XRange
from webchart.models.chart import ChartSpec
from webchart.services.ingest.upload import convert_to_parquet


@pytest.fixture
def market(tmp_data_dir) -> str:
    rows = 20_000
    rng = np.random.default_rng(0)
    times = pd.date_range("2026-01-01", periods=rows, freq="min", tz="Asia/Seoul")
    price = 100 + np.cumsum(rng.normal(0, 0.5, rows))
    frame = pd.DataFrame(
        {
            "ts": times,
            "price": price,
            "low": price - rng.uniform(0, 2, rows),
            "high": price + rng.uniform(0, 2, rows),
            "volume": rng.integers(1, 1_000, rows).astype(float),
            "sell": rng.integers(1, 1_000, rows).astype(float),
        }
    )
    source = tmp_data_dir / "uploads" / "market.parquet"
    frame.to_parquet(source, index=False)
    convert_to_parquet(source, "market")
    return "market"


def _spec(**layers_and_more) -> dict:
    return {"dataset_id": "market", "x_axis": {"column": "ts"}, "width": 800, "height": 400,
            **layers_and_more}  # fmt: skip


@pytest.mark.parametrize(
    "layer",
    [
        {"kind": "line", "column": "price"},
        {"kind": "area", "column": "price"},
        {"kind": "band", "column": "price"},
        {"kind": "bar", "column": "volume", "agg": "sum"},
        {"kind": "candlestick", "column": "price"},
        {"kind": "scatter", "column": "price"},
        {"kind": "heatmap", "column": "price", "normalization": "log"},
        {"kind": "step", "column": "price"},
        {"kind": "step", "column": "price", "step": "pre"},
        {"kind": "step", "column": "price", "step": "mid"},
        {"kind": "stem", "column": "price", "baseline": 100, "style": {"negative_color": "red"}},
        {"kind": "range", "columns": ["low", "high"]},
        {"kind": "ohlc", "column": "price", "group_px": 16},
        {"kind": "ohlc", "ohlc": {"open": "price", "high": "high", "low": "low", "close": "price"}},
        {"kind": "stacked_bar", "columns": ["volume", "sell"], "agg": "sum"},
        {"kind": "stacked_area", "columns": ["volume", "sell"], "style": {"colors": ["#123456"]}},
        {"kind": "bar", "column": "price", "baseline": 100, "style": {"negative_color": "red"}},
        {"kind": "area", "column": "price", "baseline": 100, "style": {"negative_color": "red"}},
    ],
)
def test_every_layer_kind_renders_exactly(client, market, layer):
    response = client.post("/api/v1/charts/render", json=_spec(layers=[layer]))

    assert response.status_code == 200, response.text
    assert Image.open(io.BytesIO(response.content)).format == "PNG"
    assert response.headers["X-Webchart-Exact"] == "true"
    assert int(response.headers["X-Data-Points"]) > 0


@pytest.fixture
def numeric(tmp_data_dir) -> str:
    """x가 0, 1, 2, ...인 데이터 (자동 범위의 격자가 픽셀 경계에 정확히 맞는다)."""
    rows = 20_000
    rng = np.random.default_rng(1)
    x = np.arange(rows, dtype=float)
    a = 2 + np.sin(x / 900) + rng.normal(0, 0.3, rows)
    b = 1.5 + np.cos(x / 700) + rng.normal(0, 0.3, rows)
    frame = pd.DataFrame({"x": x, "a": a, "b": b})
    source = tmp_data_dir / "uploads" / "numeric.parquet"
    frame.to_parquet(source, index=False)
    convert_to_parquet(source, "numeric")
    return "numeric"


@pytest.mark.parametrize(
    "layer",
    [
        {"kind": "bar", "column": "a"},
        {"kind": "stacked_bar", "columns": ["a", "b"]},
    ],
)
def test_one_pixel_groups_stay_visible(client, numeric, layer):
    """폭 600이면 데이터 영역이 465px(홀수)라 묶음이 1px로 줄어 막대 폭이 0.8px다.
    경로 맞춤(snap)으로 막대가 폭 0이 되어 사라지면 안 된다 (범례만 남던 회귀)."""
    spec = {"dataset_id": numeric, "x_axis": {"column": "x"}, "layers": [layer], "width": 600,
            "height": 300, "legend": False, "grid": False}  # fmt: skip
    response = client.post("/api/v1/charts/render", json=spec)
    assert response.status_code == 200, response.text

    rgb = np.asarray(Image.open(io.BytesIO(response.content)).convert("RGB")).astype(int)
    colored = (rgb.max(axis=-1) - rgb.min(axis=-1)) > 60  # 회색(축·글자)이 아닌 칠
    assert colored.sum() > 5_000


def test_composite_chart_with_dual_axis(client, market):
    spec = _spec(
        layers=[
            {"kind": "candlestick", "column": "price", "group_px": 16},
            {"kind": "line", "column": "price", "style": {"color": "#e45", "label": "가격"}},
            {"kind": "bar", "column": "volume", "agg": "sum", "axis": "y2"},
        ],
        axes={"y": {"label": "가격"}, "y2": {"label": "거래량", "range_policy": "viewport"}},
    )
    response = client.post("/api/v1/charts/render", json=spec)
    assert response.status_code == 200, response.text
    assert response.headers["X-Webchart-Exact"] == "true"


def test_v1_spec_is_adapted_to_layers():
    spec = ChartSpec(
        dataset_id="d",
        chart_type="bar",
        x_axis={"column": "x"},
        y_axis={"column": "y", "range": (0, 10)},
    )
    assert [(layer.kind.value, layer.column) for layer in spec.layers] == [("bar", "y")]
    assert spec.axis("y").range == (0, 10)


def test_layer_validation():
    with pytest.raises(ValueError):
        ChartSpec(dataset_id="d", x_axis={"column": "x"}, layers=[{"kind": "line"}])
    with pytest.raises(ValueError):
        ChartSpec(
            dataset_id="d",
            x_axis={"column": "x"},
            layers=[{"kind": "bar", "column": "y", "group_px": 6}],
        )


@pytest.mark.parametrize(
    "layer, message",
    [
        ({"kind": "range", "columns": ["a"]}, "두 개"),
        ({"kind": "range", "columns": ["a", "b", "c"]}, "두 개"),
        ({"kind": "range", "column": "a"}, "columns"),
        ({"kind": "stacked_bar", "column": "a", "columns": ["a", "b"]}, "column 대신"),
        ({"kind": "stacked_area"}, "columns가 필요"),
        ({"kind": "line", "columns": ["a", "b"]}, "columns는"),
        ({"kind": "ohlc"}, "column과 ohlc"),
        ({"kind": "step", "column": "a", "step": "middle"}, "step"),
        ({"kind": "stacked_bar", "columns": [f"c{i}" for i in range(65)]}, "columns"),
    ],
)
def test_new_layer_kinds_reject_wrong_columns(layer, message):
    with pytest.raises(ValueError, match=message):
        ChartSpec(dataset_id="d", x_axis={"column": "x"}, layers=[layer])


def test_new_layer_kinds_read_their_columns():
    spec = ChartSpec(
        dataset_id="d",
        x_axis={"column": "x"},
        layers=[
            {"kind": "range", "columns": ["lo", "hi"]},
            {"kind": "stacked_area", "columns": ["a", "b", "c"]},
            {"kind": "stacked_bar", "columns": ["a", "b"], "group_px": 4},
            {"kind": "ohlc", "ohlc": {"open": "o", "high": "h", "low": "l", "close": "c"}},
        ],
    )
    rng, area, bars, ohlc = spec.layers
    assert rng.data_columns == ["lo", "hi"] and rng.label == "lo ~ hi"
    assert area.data_columns == ["a", "b", "c"] and area.label == "a, b, c"
    assert area.group_px == 1  # stacked_area 기본은 픽셀 열마다 값 하나
    assert bars.group_px == 4  # 지정한 값은 그대로
    assert ohlc.data_columns == ["o", "h", "l", "c"]
    assert spec.data_columns == ["lo", "hi", "a", "b", "c", "o", "h", "l"]
    # 저장했다 다시 읽어도 같다 (차트 등록)
    assert ChartSpec.model_validate_json(spec.model_dump_json()) == spec


def test_v1_spec_accepts_new_kinds():
    stacked = ChartSpec(
        dataset_id="d",
        chart_type="stacked_bar",
        x_axis={"column": "x"},
        series=[{"column": "a", "color": "red"}, {"column": "b", "color": "blue"}],
    )
    assert [(layer.kind.value, layer.columns) for layer in stacked.layers] == [
        ("stacked_bar", ["a", "b"])
    ]
    assert stacked.layers[0].style.colors == ["red", "blue"]

    steps = ChartSpec(
        dataset_id="d", chart_type="step", x_axis={"column": "x"}, y_columns=["a", "b"]
    )
    assert [(layer.kind.value, layer.column) for layer in steps.layers] == [
        ("step", "a"),
        ("step", "b"),
    ]


def test_time_axis_ticks_use_display_timezone(market):
    """시간축 눈금은 컬럼의 원래 시간대(Asia/Seoul)의 벽시계 값이다 (UTC 아님)."""
    from webchart.application.axes import x_ticks
    from webchart.services.data.access import get_dataset_meta

    meta = get_dataset_meta(market)
    ts = next(c for c in meta.columns if c.name == "ts")
    spec = ChartSpec(**_spec(layers=[{"kind": "line", "column": "price"}]))
    start = pd.Timestamp("2026-01-01 00:00", tz="Asia/Seoul").value
    view = XRange(float(start), float(start + 6 * 3_600 * 10**9))

    ticks = x_ticks(spec, ts, view, 600)
    assert ticks[0].label.endswith("00:00") and ticks[0].value == start

    in_utc = spec.model_copy(update={"x_axis": spec.x_axis.model_copy(update={"timezone": "UTC"})})
    assert x_ticks(in_utc, ts, view, 600)[0].label == "12-31 15:00"


def test_static_chart_reports_points_for_each_layer(market):
    spec = ChartSpec(
        **_spec(layers=[{"kind": "line", "column": "price"}, {"kind": "bar", "column": "volume"}])
    )
    rendered = render_static_chart(spec)
    assert rendered.is_exact and rendered.source == "raw"
    assert rendered.point_count > 0
