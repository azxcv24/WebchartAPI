"""인터랙션 질의 테스트: 크로스헤어(원본 값), 구간 통계(피라미드 + 원본 자투리)."""

import numpy as np
import pandas as pd
import pytest

from webchart.application.interaction import nearest_points, range_summary
from webchart.application.pyramids import build_pyramid
from webchart.config import settings
from webchart.domain.geometry import XRange
from webchart.services.data.access import get_dataset_meta
from webchart.services.ingest.upload import convert_to_parquet


def _ingest(frame: pd.DataFrame, dataset_id: str):
    source = settings.data_dir / "uploads" / f"{dataset_id}.parquet"
    frame.to_parquet(source, index=False)
    convert_to_parquet(source, dataset_id)
    return get_dataset_meta(dataset_id)


@pytest.fixture
def noisy(tmp_data_dir) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    n = 100_000
    x = np.sort(rng.uniform(0, 1_000, n))
    a = rng.normal(0, 1, n)
    b = rng.normal(5, 2, n)
    b[rng.random(n) < 0.1] = np.nan
    return pd.DataFrame({"x": x, "a": a, "b": b})


def _expected(frame: pd.DataFrame, column: str, start: float, end: float) -> dict:
    inside = frame[(frame.x >= start) & (frame.x < end)].dropna(subset=[column])
    values = inside[column]
    if values.empty:
        return {"count": 0}
    return {
        "count": len(values),
        "min": values.min(),
        "max": values.max(),
        "mean": values.mean(),
        "first": values.iloc[0],
        "last": values.iloc[-1],
    }


@pytest.mark.parametrize("with_pyramid", [False, True], ids=["raw", "pyramid+raw"])
@pytest.mark.parametrize("window", [(123.456, 789.012), (0.0, 1_000.0), (500.0, 500.5)])
def test_range_summary_is_exact(noisy, with_pyramid, window):
    meta = _ingest(noisy, "noisy")
    if with_pyramid:
        build_pyramid("noisy", "x", columns=["a", "b"])
        meta = get_dataset_meta("noisy")

    summary = range_summary(meta, "x", ["a", "b"], XRange(*window))

    assert summary.is_exact
    if with_pyramid and window[1] - window[0] > 1:
        assert summary.source.startswith("pyramid:")
    for column in ("a", "b"):
        expected = _expected(noisy, column, *window)
        actual = summary.series[column]
        assert actual.count == expected["count"]
        if expected["count"]:
            assert (actual.min, actual.max) == (expected["min"], expected["max"])
            assert (actual.first, actual.last) == (expected["first"], expected["last"])
            assert actual.mean == pytest.approx(expected["mean"], rel=1e-12)


def test_crosshair_skips_missing_values_per_series(tmp_data_dir):
    frame = pd.DataFrame({"x": [0.0, 1.0, 2.0, 3.0], "a": [10.0, 11.0, 12.0, 13.0],
                          "b": [20.0, np.nan, np.nan, 23.0]})  # fmt: skip
    meta = _ingest(frame, "gappy")

    points = {p.series: p for p in nearest_points(meta, "x", ["a", "b"], 1.2, 0.5)}

    assert (points["a"].x, points["a"].y) == (1.0, 11.0)
    assert (points["b"].x, points["b"].y) == (0.0, 20.0)  # b의 1.0·2.0은 결측


def test_crosshair_labels_time_in_display_timezone(tmp_data_dir):
    times = pd.date_range("2026-01-01", periods=10, freq="h", tz="UTC")
    meta = _ingest(pd.DataFrame({"t": times, "v": np.arange(10.0)}), "times")

    point = nearest_points(meta, "t", ["v"], float(times[3].value), 1e9, "Asia/Seoul")[0]
    assert point.label == "2026-01-01T12:00:00+09:00"


def _brute_force_nearest(frame: pd.DataFrame, series: str, hover_x: float, width: float):
    """이전 구현의 정의: 창 [h-w, h+w)과 양쪽 이웃 행 중 y가 유효하고 가장 가까운 행."""
    ordered = frame.sort_values("x", kind="stable").reset_index(drop=True)
    x = ordered["x"].to_numpy()
    inside = np.flatnonzero((x >= hover_x - width) & (x < hover_x + width))
    before = np.flatnonzero(x < hover_x - width)
    after = np.flatnonzero(x >= hover_x + width)
    rows = np.concatenate([before[-1:], inside, after[:1]])
    y = ordered[series].to_numpy()[rows]
    valid = np.flatnonzero(~np.isnan(y))
    if len(valid) == 0:
        return None
    nearest = rows[valid[np.argmin(np.abs(x[rows][valid] - hover_x))]]
    return float(x[nearest]), float(ordered[series].iloc[nearest])


def test_crosshair_matches_full_window_search(tmp_data_dir, monkeypatch):
    """반경을 넓혀 가며 찾아도 창 전체를 읽은 결과와 같다 (같은 x 중복, 긴 결측 구간 포함)."""
    monkeypatch.setattr(settings, "ingest_row_group_rows", 1_000)
    rng = np.random.default_rng(3)
    n = 60_000
    x = np.round(np.sort(rng.uniform(0, 1_000, n)), 2)  # 같은 x가 여럿
    a = rng.normal(0, 1, n)
    b = rng.normal(5, 2, n)
    b[(x > 400) & (x < 460)] = np.nan  # b만 긴 결측 구간
    b[rng.random(n) < 0.3] = np.nan
    frame = pd.DataFrame({"x": x, "a": a, "b": b})
    meta = _ingest(frame, "hover-equivalence")

    for hover_x in [*rng.uniform(-5, 1_005, 40), 430.0, 0.0, 999.99]:
        for width in (0.001, 0.5, 40.0, 2_000.0):
            points = {p.series: p for p in nearest_points(meta, "x", ["a", "b"], hover_x, width)}
            for series in ("a", "b"):
                expected = _brute_force_nearest(frame, series, hover_x, width)
                actual = points.get(series)
                assert (None if actual is None else (actual.x, actual.y)) == expected


def test_crosshair_reads_little_when_zoomed_out(tmp_data_dir, monkeypatch):
    """줌아웃(창에 원본 대부분)이어도 hover_x 근처만 읽는다."""
    monkeypatch.setattr(settings, "ingest_row_group_rows", 1_000)
    n = 200_000
    frame = pd.DataFrame({"x": np.arange(n, dtype=float), "a": np.ones(n)})
    meta = _ingest(frame, "hover-wide")
    from webchart.infrastructure.raw_store import RawStore

    read_rows: list[int] = []
    original = RawStore.read_range

    def counting(self, *args, **kwargs):
        rows = original(self, *args, **kwargs)
        read_rows.append(len(rows.x))
        return rows

    monkeypatch.setattr(RawStore, "read_range", counting)
    (point,) = nearest_points(meta, "x", ["a"], 123_456.4, search_width=80_000)

    assert point.x == 123_456.0
    assert sum(read_rows) < 5_000  # 창(16만 행)이 아니라 반경 안 행만 읽었다
