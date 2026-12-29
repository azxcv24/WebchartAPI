"""느슨하게 적은 차트 명세 ("대충 넣어도 얼추 맞춘다").

형식 줄임 표기(models/chart_input.py)와 데이터셋에 맞추기(application/spec_resolution.py)를
API로 확인한다. 고친 내용은 notes(헤더 X-Webchart-Notes)로 돌아온다.
"""

import io
import json
import time
from urllib.parse import unquote

import pandas as pd
import pytest

from webchart.models.chart import ChartSpec


def _upload(client, df: pd.DataFrame) -> str:
    csv = df.to_csv(index=False).encode()
    response = client.post(
        "/api/v1/datasets/upload", files={"file": ("d.csv", io.BytesIO(csv), "text/csv")}
    )
    dataset_id = response.json()["dataset_id"]
    deadline = time.time() + 5
    while client.get(f"/api/v1/datasets/{dataset_id}").json()["status"] != "ready":
        assert time.time() < deadline, "dataset never became ready"
        time.sleep(0.05)
    return dataset_id


@pytest.fixture
def sensors(client) -> str:
    times = pd.date_range("2026-01-01", periods=2_000, freq="min")
    return _upload(
        client,
        pd.DataFrame(
            {
                "Timestamp": times.astype(str),
                "Temperature (C)": [20 + i % 7 for i in range(2_000)],
                "load_pct": [i % 100 for i in range(2_000)],
                "site": ["a", "b"] * 1_000,
            }
        ),
    )


@pytest.fixture
def prices(client) -> str:
    times = pd.date_range("2026-01-01", periods=500, freq="h")
    base = pd.Series(range(500), dtype=float)
    return _upload(
        client,
        pd.DataFrame(
            {
                "date": times.astype(str),
                "시가": base,
                "고가": base + 2,
                "저가": base - 2,
                "종가": base + 1,
                "거래량": [100 + i for i in range(500)],
            }
        ),
    )


def _resolve(client, body: dict) -> dict:
    response = client.post("/api/v1/charts/resolve", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_nothing_but_the_dataset_draws_a_chart(client, sensors):
    """x·y·종류를 모두 빼도 그린다: 시간 컬럼이 x, 수치 컬럼이 선, 문자열 컬럼은 뺀다."""
    body = _resolve(client, {"dataset_id": sensors})
    spec = body["spec"]
    assert spec["x_axis"]["column"] == "Timestamp"
    assert [layer["column"] for layer in spec["layers"]] == ["Temperature (C)", "load_pct"]
    assert {layer["kind"] for layer in spec["layers"]} == {"line"}
    assert any("x축" in note for note in body["notes"])

    response = client.post("/api/v1/charts/render", json={"dataset_id": sensors})
    assert response.status_code == 200, response.text
    assert response.content[:8] == b"\x89PNG\r\n\x1a\n"
    notes = json.loads(unquote(response.headers["X-Webchart-Notes"]))
    assert notes == body["notes"]


def test_column_names_are_matched_loosely(client, sensors):
    body = _resolve(
        client,
        {"dataset_id": sensors, "x": "timestamp", "y": "temperature c, LoadPct", "kind": "막대"},
    )
    spec = body["spec"]
    assert spec["x_axis"]["column"] == "Timestamp"
    assert [(layer["kind"], layer["column"]) for layer in spec["layers"]] == [
        ("bar", "Temperature (C)"),
        ("bar", "load_pct"),
    ]
    assert len(body["notes"]) == 3


def test_typo_or_prefix_of_a_column_name(client, sensors):
    body = _resolve(client, {"dataset_id": sensors, "x": "Timestamp", "y": "load_pcnt"})
    assert body["spec"]["layers"][0]["column"] == "load_pct"
    assert "가장 비슷한" in body["notes"][0]
    body = _resolve(client, {"dataset_id": sensors, "x": "time", "y": "temp"})
    assert body["spec"]["x_axis"]["column"] == "Timestamp"
    assert body["spec"]["layers"][0]["column"] == "Temperature (C)"


def test_unknown_column_suggests_close_names(client, sensors):
    response = client.post("/api/v1/charts/resolve", json={"dataset_id": sensors, "y": "pressure"})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "INVALID_CHART_SPEC"
    assert "Temperature (C)" in detail["message"]


def test_text_column_cannot_be_plotted(client, sensors):
    response = client.post("/api/v1/charts/resolve", json={"dataset_id": sensors, "y": "site"})
    assert response.status_code == 422
    assert "수치" in response.json()["detail"]["message"]
    response = client.post("/api/v1/charts/resolve", json={"dataset_id": sensors, "x": "site"})
    assert response.status_code == 422
    assert "x축" in response.json()["detail"]["message"]


def test_ohlc_columns_become_a_candlestick_with_volume(client, prices):
    body = _resolve(client, {"dataset_id": prices})
    layers = body["spec"]["layers"]
    assert layers[0]["kind"] == "candlestick"
    assert layers[0]["ohlc"] == {"open": "시가", "high": "고가", "low": "저가", "close": "종가"}
    assert (layers[1]["kind"], layers[1]["column"], layers[1]["axis"], layers[1]["agg"]) == (
        "bar",
        "거래량",
        "y2",
        "sum",
    )
    # 컬럼 4개를 직접 줘도 캔들 하나다
    body = _resolve(
        client, {"dataset_id": prices, "kind": "candle", "y": ["시가", "고가", "저가", "종가"]}
    )
    assert [layer["kind"] for layer in body["spec"]["layers"]] == ["candlestick"]


def test_date_strings_as_x_range(client, sensors):
    body = _resolve(
        client,
        {
            "dataset_id": sensors,
            "y": "load_pct",
            "x_range": ["2026-01-01 01:00", "2026-01-01 02:00"],
        },
    )
    start, end = body["spec"]["x_axis"]["range"]
    assert (start, end) == (
        float(pd.Timestamp("2026-01-01 01:00").value),
        float(pd.Timestamp("2026-01-01 02:00").value),
    )


def test_epoch_seconds_on_a_time_axis(client, sensors):
    """시간 축에 epoch 초를 주면 데이터 범위를 보고 초로 읽는다 (정규 좌표는 나노초)."""
    seconds = [
        pd.Timestamp("2026-01-01 01:00").timestamp(),
        pd.Timestamp("2026-01-01 02:00").timestamp(),
    ]
    body = _resolve(client, {"dataset_id": sensors, "y": "load_pct", "x_range": seconds})
    start, _ = body["spec"]["x_axis"]["range"]
    assert start == pytest.approx(float(pd.Timestamp("2026-01-01 01:00").value))
    assert any("epoch 초" in note for note in body["notes"])
    # 나노초로 준 범위는 그대로다
    nanos = [
        float(pd.Timestamp("2026-01-01 01:00").value),
        float(pd.Timestamp("2026-01-01 02:00").value),
    ]
    body = _resolve(client, {"dataset_id": sensors, "y": "load_pct", "x_range": nanos})
    assert body["spec"]["x_axis"]["range"] == nanos


def test_registered_chart_stores_the_resolved_spec(client, sensors):
    loose = client.post("/api/v1/charts", json={"dataset_id": sensors, "y": "LOAD PCT"})
    assert loose.status_code == 201, loose.text
    assert loose.json()["notes"]
    stored = client.get(f"/api/v1/charts/{loose.json()['chart_id']}").json()
    assert stored["layers"][0]["column"] == "load_pct"
    # 같은 차트를 정확히 적어도 같은 chart_id다
    exact = client.post("/api/v1/charts", json=stored)
    assert exact.json()["chart_id"] == loose.json()["chart_id"]
    assert exact.json()["notes"] == []
    image = client.get(loose.json()["image_url"])
    assert image.status_code == 200


def test_session_accepts_loose_spec(client, sensors):
    body = {
        "dataset_id": sensors,
        "chart_config": {"y": "temperature"},
        "viewport": {"x_range": [0, 1]},
    }
    response = client.post("/api/v1/sessions", json=body)
    assert response.status_code == 201, response.text
    assert response.json()["notes"]


def test_shorthand_without_a_dataset():
    """형식 줄임 표기 (데이터셋을 보지 않는 부분)."""
    spec = ChartSpec.model_validate(
        {
            "dataset": "d",
            "x_axis": "ts",
            "layers": [
                "price",
                {"y": "vol", "type": "막대 그래프", "agg": "합계", "axis": "right"},
            ],
            "titel": "가격",
            "size": "800x300",
            "colour_scheme": "dark",
        }
    )
    assert spec.dataset_id == "d"
    assert spec.x_axis.column == "ts"
    assert [(layer.kind.value, layer.column, layer.axis) for layer in spec.layers] == [
        ("line", "price", "y"),
        ("bar", "vol", "y2"),
    ]
    assert spec.layers[1].agg.value == "sum"
    assert (spec.title, spec.width, spec.height) == ("가격", 800, 300)
    assert any("colour_scheme" in note for note in spec.input_notes)
    # 메모·자동 필드는 저장(직렬화)하지 않는다
    assert "input_notes" not in spec.model_dump()


def test_unknown_kind_lists_supported_kinds():
    with pytest.raises(ValueError, match="쓸 수 있는 종류"):
        ChartSpec.model_validate({"dataset_id": "d", "kind": "pie"})


def test_embed_image_takes_dates_for_x_range(client, sensors):
    chart = client.post("/api/v1/charts", json={"dataset_id": sensors, "y": "load_pct"}).json()
    url = f"/api/v1/charts/{chart['chart_id']}/image.png"
    response = client.get(f"{url}?x0=2026-01-01T01:00&x1=2026-01-01T02:00&w=300")
    assert response.status_code == 200, response.text
    assert client.get(f"{url}?x0=yesterday-ish&x1=2026-01-01").status_code == 422


def test_new_kinds_take_loose_columns(client, sensors, prices):
    body = _resolve(client, {"dataset_id": sensors, "kind": "누적 막대"})
    assert [(layer["kind"], layer["columns"]) for layer in body["spec"]["layers"]] == [
        ("stacked_bar", ["Temperature (C)", "load_pct"])
    ]
    body = _resolve(client, {"dataset_id": sensors, "kind": "range", "y": "temp, LOAD_PCT"})
    assert body["spec"]["layers"][0]["columns"] == ["Temperature (C)", "load_pct"]
    # range를 y 없이 주면 저가·고가처럼 아래·위로 보이는 컬럼을 고른다
    body = _resolve(client, {"dataset_id": prices, "kind": "범위"})
    assert body["spec"]["layers"][0]["columns"] == ["저가", "고가"]
    body = _resolve(client, {"dataset_id": prices, "kind": "ohlc"})
    assert body["spec"]["layers"][0]["kind"] == "ohlc"
    response = client.post(
        "/api/v1/charts/render", json={"dataset_id": sensors, "kind": "계단", "y": "load"}
    )
    assert response.status_code == 200, response.text
