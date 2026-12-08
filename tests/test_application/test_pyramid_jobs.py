"""피라미드 자동 빌드 (application/pyramid_jobs.py).

- 인제스트가 끝나면 행 수가 기준 이상인 데이터셋의 정렬 컬럼 피라미드를 만든다.
- 피라미드가 없는데 원본을 예산 넘게 읽어야 하는 요청은 PYRAMID_BUILDING(503)으로 돌려보낸다.
- 빌드가 실패한 데이터 버전은 다시 막지 않는다 (느려도 원본으로 그린다).
"""

import time

import numpy as np
import pandas as pd
import pytest

from webchart.application import pyramid_jobs
from webchart.application.tiles import PipelineTileRenderer, TileRequest, plan_frame
from webchart.application.windows import fetch_tile_windows, lattice_for
from webchart.config import settings
from webchart.core.errors import PyramidBuildingError
from webchart.domain.geometry import TileAddress
from webchart.models.chart import ChartSpec
from webchart.services.data.access import get_dataset_meta
from webchart.services.ingest.upload import convert_to_parquet

ROWS = 40_000


@pytest.fixture(autouse=True)
def small_thresholds(monkeypatch):
    """작은 데이터로 큰 데이터셋을 흉내 낸다: 자동 기준 1만 행, 원본 예산 1천 행."""
    monkeypatch.setattr(settings, "pyramid_auto_min_rows", 10_000)
    monkeypatch.setattr(settings, "exact_raw_row_budget", 1_000)
    yield
    assert pyramid_jobs.wait_idle(30), "빌드 스레드가 테스트 뒤에도 돈다"


def _ingest(dataset_id: str, rows: int = ROWS) -> None:
    x = np.arange(rows, dtype=np.float64)
    frame = pd.DataFrame({"x": x, "y": np.sin(x / 500.0), "z": np.cos(x / 700.0)})
    source = settings.data_dir / "uploads" / f"{dataset_id}.parquet"
    frame.to_parquet(source, index=False)
    convert_to_parquet(source, dataset_id)


def _wait_for_pyramid(dataset_id: str) -> dict:
    assert pyramid_jobs.wait_idle(30)
    return get_dataset_meta(dataset_id).pyramids


def test_auto_column_is_sort_column_of_large_datasets():
    _ingest("auto-big")
    _ingest("auto-small", rows=5_000)
    assert pyramid_jobs.auto_pyramid_column(get_dataset_meta("auto-big")) == "x"
    assert pyramid_jobs.auto_pyramid_column(get_dataset_meta("auto-small")) is None


def test_auto_build_disabled_with_zero(monkeypatch):
    monkeypatch.setattr(settings, "pyramid_auto_min_rows", 0)
    _ingest("auto-off")
    assert pyramid_jobs.auto_pyramid_column(get_dataset_meta("auto-off")) is None
    assert not pyramid_jobs.schedule_auto_pyramid("auto-off")


def test_scheduled_build_covers_all_numeric_columns():
    _ingest("auto-cols")
    assert pyramid_jobs.schedule_auto_pyramid("auto-cols")
    pyramids = _wait_for_pyramid("auto-cols")
    assert set(pyramids["x"].columns) == {"y", "z"}


def test_tile_over_budget_waits_for_pyramid_then_uses_it():
    _ingest("auto-tile")
    meta = get_dataset_meta("auto-tile")
    lattice = lattice_for(meta, "x", settings.tile_size)

    with pytest.raises(PyramidBuildingError):
        fetch_tile_windows(meta, "x", ["y"], lattice, TileAddress(0, 0), dpr=1)
    pyramids = _wait_for_pyramid("auto-tile")
    assert "x" in pyramids

    meta = get_dataset_meta("auto-tile")
    windows = fetch_tile_windows(meta, "x", ["y"], lattice, TileAddress(0, 0), dpr=1)
    assert windows.source.startswith("pyramid:L") and windows.is_exact


def test_auto_build_skips_fresh_pyramid():
    _ingest("auto-fresh")
    pyramid_jobs.schedule_auto_pyramid("auto-fresh")
    storage = _wait_for_pyramid("auto-fresh")["x"].storage
    pyramid_jobs.schedule_auto_pyramid("auto-fresh")
    assert _wait_for_pyramid("auto-fresh")["x"].storage == storage


def test_failed_build_falls_back_to_raw(monkeypatch):
    """빌드가 실패하면 그 데이터 버전에서는 막지 않고 원본으로 그린다 (무한 503 방지)."""
    from webchart.application import pyramids

    def broken(*args, **kwargs):
        raise RuntimeError("디스크가 가득 찼다")

    monkeypatch.setattr(pyramids, "build_pyramid", broken)
    _ingest("auto-broken")
    meta = get_dataset_meta("auto-broken")
    lattice = lattice_for(meta, "x", settings.tile_size)
    with pytest.raises(PyramidBuildingError):
        fetch_tile_windows(meta, "x", ["y"], lattice, TileAddress(0, 0), dpr=1)
    assert pyramid_jobs.wait_idle(30)

    windows = fetch_tile_windows(meta, "x", ["y"], lattice, TileAddress(0, 0), dpr=1)
    assert windows.source == "raw" and windows.is_exact


def test_upload_schedules_pyramid_and_static_render_answers_503_meanwhile(client, monkeypatch):
    """업로드가 끝나면 피라미드를 만든다. 그 전에 온 큰 정적 렌더는 503 + Retry-After."""
    gate = pyramid_jobs._build_slot
    gate.acquire()  # 빌드를 잠시 붙잡아 둔다
    try:
        x = np.arange(ROWS, dtype=np.float64)
        frame = pd.DataFrame({"x": x, "y": np.sin(x / 500.0)})
        path = settings.data_dir / "uploads" / "auto-api.csv"
        frame.to_csv(path, index=False)
        with path.open("rb") as file:
            created = client.post("/api/v1/datasets/upload", files={"file": ("auto.csv", file)})
        assert created.status_code == 202
        dataset_id = created.json()["dataset_id"]
        assert pyramid_jobs.is_building(dataset_id, "x")

        spec = {"dataset_id": dataset_id, "x_axis": {"column": "x"}, "y_axis": {"column": "y"}}
        response = client.post("/api/v1/charts/render", json=spec)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "PYRAMID_BUILDING"
        assert int(response.headers["Retry-After"]) > 0
    finally:
        gate.release()

    deadline = time.monotonic() + 30
    while "x" not in get_dataset_meta(dataset_id).pyramids and time.monotonic() < deadline:
        time.sleep(0.05)
    response = client.post("/api/v1/charts/render", json=spec)
    assert response.status_code == 200
    assert response.headers["X-Webchart-Source"].startswith("pyramid:L")


async def test_tile_renderer_reports_building_then_renders():
    _ingest("auto-render")
    meta = get_dataset_meta("auto-render")
    spec = ChartSpec(dataset_id="auto-render", x_axis={"column": "x"}, y_axis={"column": "y"})
    lattice = lattice_for(meta, "x", settings.tile_size)
    plan = plan_frame(meta, spec, lattice.domain, 0, prefetch_radius=0)
    request = TileRequest(meta, spec, plan.lattice, TileAddress(0, 0), 1, plan.y_ranges)
    with pytest.raises(PyramidBuildingError):
        await PipelineTileRenderer().render(request)

    _wait_for_pyramid("auto-render")
    meta = get_dataset_meta("auto-render")
    request = TileRequest(meta, spec, plan.lattice, TileAddress(0, 0), 1, plan.y_ranges)
    rendered = await PipelineTileRenderer().render(request)
    assert rendered.source.startswith("pyramid:L")


@pytest.fixture
def paint_worker(tmp_data_dir, monkeypatch):
    """그리기 프로세스 하나로 렌더한다 (fetch·project도 그 프로세스에서 한다)."""
    from webchart.core import concurrency

    concurrency.shutdown_render_pool()
    monkeypatch.setattr(settings, "paint_processes", 1)
    concurrency.init_render_pool()
    yield
    concurrency.shutdown_render_pool()


async def test_paint_worker_leaves_build_decisions_to_server(paint_worker, monkeypatch):
    """그리기 프로세스는 빌드를 걸지 않는다.

    서버 프로세스가 빌드를 걸고, 빌드가 실패한 데이터 버전이면 원본으로 그린다.
    """
    from webchart.application import pyramids

    def broken(*args, **kwargs):
        raise RuntimeError("디스크가 가득 찼다")

    monkeypatch.setattr(pyramids, "build_pyramid", broken)  # 서버 프로세스의 빌드만 바꾼다
    _ingest("auto-worker")
    meta = get_dataset_meta("auto-worker")
    spec = ChartSpec(dataset_id="auto-worker", x_axis={"column": "x"}, y_axis={"column": "y"})
    lattice = lattice_for(meta, "x", settings.tile_size)
    plan = plan_frame(meta, spec, lattice.domain, 0, prefetch_radius=0)
    request = TileRequest(meta, spec, plan.lattice, TileAddress(0, 0), 1, plan.y_ranges)

    with pytest.raises(PyramidBuildingError) as raised:
        await PipelineTileRenderer().render(request)
    assert raised.value.x_column == "x"
    assert pyramid_jobs.wait_idle(30)  # 서버 프로세스에 걸린 빌드가 실패로 끝났다

    rendered = await PipelineTileRenderer().render(request)
    assert rendered.source == "raw" and rendered.is_exact
