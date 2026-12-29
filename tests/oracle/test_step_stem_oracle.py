"""step·stem 무왜곡 오라클 (래스터 비교, 계획 문서 8장의 line과 같은 기준).

정답은 원본 전체 행을 같은 페인터로 그린 그림이다.
- step: 모든 행을 matplotlib drawstyle(`steps-pre/post/mid`)로 이은 계단선. 결측 행에서는
  matplotlib이 계단을 끊고 결측 행까지 가로 토막을 그린다 (그것까지 같아야 한다)
- stem: 모든 행의 기준선 → 값 세로선

허용 오차는 line과 같다 (세로 1px, 가로 1열 × dpr: 선 굵기 번짐).
"""

import numpy as np
import pandas as pd
import pytest

from webchart.application.pyramids import build_pyramid
from webchart.config import settings
from webchart.models.chart import AxisConfig, ChartSpec, LayerSpec
from webchart.services.data.access import get_dataset_meta
from webchart.testing.synthetic import X_COLUMN, SyntheticSpec, generate

from .harness import (
    assert_no_distortion,
    diff_static_against_reference,
    diff_tiles_against_reference,
    ingest,
)

POSITIONS = ["post", "pre", "mid"]

# 타일 하나(512px)에 약 400행: 열마다 집계가 일어난다
SPIKY = SyntheticSpec(rows=200_000, spikes_per_series=30, seed=31)

# 결측 행이 띄엄띄엄(한 행씩) 있고 x 간격이 불규칙하다. 깊은 줌에서는 열마다 행이 몇 개뿐이라
# 결측 행이 다른 열에 놓여 계단 토막이 열을 건너는 경우가 많다.
SPARSE_GAPS = SyntheticSpec(
    rows=100_000, spikes_per_series=10, irregular_x=True, gaps_per_series=3_000, gap_rows=1,
    seed=32,
)  # fmt: skip

# 결측이 길게(2천 행) 이어지는 데이터
LONG_GAPS = SyntheticSpec(rows=200_000, spikes_per_series=10, gaps_per_series=8, gap_rows=2_000,
                          seed=33)  # fmt: skip

# stem: 세로선을 행마다 그리는 정답이 무거워 행을 줄인다 (타일 하나에 열마다 약 100행)
STEMS = SyntheticSpec(rows=50_000, spikes_per_series=20, gaps_per_series=4, seed=34)


def _spec(dataset_id: str, **layer: object) -> ChartSpec:
    return ChartSpec(
        dataset_id=dataset_id, x_axis=AxisConfig(column=X_COLUMN), layers=[LayerSpec(**layer)]
    )


@pytest.mark.parametrize("with_pyramid", [False, True], ids=["raw", "pyramid"])
@pytest.mark.parametrize("position", POSITIONS)
async def test_step_tiles_match_raw_steps(position, with_pyramid):
    """M4 점을 계단으로 이어도 원본 모든 행의 계단선과 같다 (열마다 세로 범위·열 사이 계단)."""
    frame = generate(SPIKY)
    dataset_id = f"step-{position}"
    ingest(frame, dataset_id)
    if with_pyramid:
        build_pyramid(dataset_id, X_COLUMN, columns=SPIKY.y_columns)
    meta = get_dataset_meta(dataset_id)
    spec = _spec(dataset_id, kind="step", column="s0", step=position)

    for zoom in (0, 2) if with_pyramid else (0,):
        assert_no_distortion(await diff_tiles_against_reference(frame, meta, spec, zoom=zoom))


@pytest.mark.parametrize("position", POSITIONS)
async def test_step_gap_stubs_cross_columns_like_matplotlib(position, monkeypatch):
    """결측 행 앞뒤의 계단 토막이 열(타일)을 건너도 원본과 같다.

    줌 0(원본 경로), 줌 2(피라미드), 피라미드보다 깊은 줌 6(원본 범위 읽기, 열마다 몇 행)을 본다.
    """
    monkeypatch.setattr(settings, "pyramid_max_level", 12)
    frame = generate(SPARSE_GAPS)
    dataset_id = f"step-gaps-{position}"
    meta = ingest(frame, dataset_id)
    spec = _spec(dataset_id, kind="step", column="s0", step=position)
    assert_no_distortion(await diff_tiles_against_reference(frame, meta, spec, zoom=0))

    build_pyramid(dataset_id, X_COLUMN, columns=SPARSE_GAPS.y_columns)
    meta = get_dataset_meta(dataset_id)
    assert_no_distortion(await diff_tiles_against_reference(frame, meta, spec, zoom=2))
    # 줌 6 → 레벨 15 > 12: 원본 경로. 가운데 타일 3장 (타일 경계를 건너는 토막 포함)
    diff = await diff_tiles_against_reference(frame, meta, spec, zoom=6, tiles=range(30, 33))
    assert_no_distortion(diff)


def _clusters_with_lone_gap_rows(clusters: int = 40, rows_per_cluster: int = 2_000) -> pd.DataFrame:
    """빽빽한 행 묶음(열 2~3개 폭) 사이 빈 구간 가운데에 결측 행이 하나씩 있는 데이터.

    계단 토막(묶음 끝 → 결측 행, 결측 행 → 다음 묶음 처음)이 빈 열 여러 개를 가로지른다.
    토막을 빼먹으면 빈 열에 잉크가 없어 바로 드러난다.
    """
    rng = np.random.default_rng(35)
    period, width, gap_at = 100.0, 20.0, 60.0
    parts = []
    for index in range(clusters):
        x = index * period + np.sort(rng.uniform(0, width, rows_per_cluster))
        y = rng.normal(0, 1, rows_per_cluster).cumsum() / 10 + rng.uniform(-5, 5)
        parts.append(pd.DataFrame({X_COLUMN: x, "s0": y}))
        parts.append(pd.DataFrame({X_COLUMN: [index * period + gap_at], "s0": [np.nan]}))
    return pd.concat(parts, ignore_index=True)


@pytest.mark.parametrize("position", POSITIONS)
async def test_step_stubs_across_empty_columns(position):
    """결측 행까지의 계단 토막이 빈 열을 건너도 원본과 같다 (원본·피라미드 경로)."""
    frame = _clusters_with_lone_gap_rows()
    dataset_id = f"step-clusters-{position}"
    meta = ingest(frame, dataset_id)
    spec = _spec(dataset_id, kind="step", column="s0", step=position)
    assert_no_distortion(await diff_tiles_against_reference(frame, meta, spec, zoom=0))

    build_pyramid(dataset_id, X_COLUMN, columns=["s0"])
    meta = get_dataset_meta(dataset_id)
    for zoom in (0, 2):
        assert_no_distortion(await diff_tiles_against_reference(frame, meta, spec, zoom=zoom))


@pytest.mark.parametrize("position", POSITIONS)
async def test_step_long_gaps_and_high_dpr(position):
    """결측 구간이 길어도(선 끊김) dpr 2 타일이 원본과 같다."""
    frame = generate(LONG_GAPS)
    dataset_id = f"step-long-{position}"
    ingest(frame, dataset_id)
    build_pyramid(dataset_id, X_COLUMN, columns=LONG_GAPS.y_columns)
    meta = get_dataset_meta(dataset_id)
    spec = _spec(dataset_id, kind="step", column="s0", step=position)

    assert_no_distortion(await diff_tiles_against_reference(frame, meta, spec, zoom=1, dpr=2))


@pytest.mark.parametrize("position", POSITIONS)
def test_static_step_render_matches_raw_steps(client, position):
    """정적 렌더(/charts/render)도 원본 계단선과 같다 (원본 경로, exact=true)."""
    frame = generate(SPARSE_GAPS)
    dataset_id = f"static-step-{position}"
    ingest(frame, dataset_id)
    spec = _spec(dataset_id, kind="step", column="s0", step=position).model_copy(
        update={"width": 800, "height": 400}
    )

    diff, headers = diff_static_against_reference(client, frame, spec)
    assert_no_distortion(diff)
    assert (headers["X-Webchart-Exact"], headers["X-Webchart-Source"]) == ("true", "raw")


@pytest.mark.parametrize("with_pyramid", [False, True], ids=["raw", "pyramid"])
async def test_stem_tiles_match_every_raw_stem(with_pyramid):
    """열마다 최솟값·최댓값 점의 세로선 = 원본 모든 행의 세로선 (기준선 0이 아니고 두 색)."""
    frame = generate(STEMS)
    dataset_id = "stems"
    ingest(frame, dataset_id)
    if with_pyramid:
        build_pyramid(dataset_id, X_COLUMN, columns=STEMS.y_columns)
    meta = get_dataset_meta(dataset_id)
    spec = _spec(
        dataset_id, kind="stem", column="s0", baseline=0.5, style={"negative_color": "#d62728"}
    )

    for zoom in (0, 1) if with_pyramid else (0,):
        assert_no_distortion(await diff_tiles_against_reference(frame, meta, spec, zoom=zoom))


def test_static_stem_render_matches_every_raw_stem(client):
    """정적 렌더의 stem: y범위가 기준선을 포함하고 원본 세로선과 같은 그림."""
    frame = generate(STEMS)
    ingest(frame, "static-stems")
    spec = _spec("static-stems", kind="stem", column="s0", baseline=-5.0).model_copy(
        update={"width": 800, "height": 400}
    )

    diff, headers = diff_static_against_reference(client, frame, spec)
    assert_no_distortion(diff)
    assert headers["X-Webchart-Exact"] == "true"
