"""피라미드를 만드는 동안의 차트 스트리밍 (점진 빌드, 부분 타일, WS 갱신).

원본은 x로 정렬되어 있어 빌드가 왼쪽부터 끝난다. 빌드 중에 공개된 완성 구간은 최종
피라미드와 같아야 하고(더 바뀌지 않는다), 타일은 그 구간까지 그려 스트리밍한다.
빌드를 중간에 멈추는 게이트(_Gate)로 "빌드 중" 상태를 만든다.
"""

import asyncio
import io
import json
import struct
import threading
import time
from dataclasses import fields

import numpy as np
import pandas as pd
import pytest

from webchart.application import pyramid_jobs
from webchart.application.tiles import (
    CachedTileRenderer,
    PipelineTileRenderer,
    TileRequest,
    render_tile,
    tile_drawings,
)
from webchart.application.windows import fetch_tile_windows, lattice_for, pyramid_dir
from webchart.cache.memory_cache import ByteLRU
from webchart.config import settings
from webchart.core.priority_gate import PriorityGate
from webchart.domain.geometry import TileAddress
from webchart.domain.y_range import YRange
from webchart.infrastructure import pyramid_store
from webchart.infrastructure.raw_store import RawStore
from webchart.models.chart import ChartSpec
from webchart.models.ws_messages import TILE_HEADER_FORMAT
from webchart.services.data.access import get_dataset_meta
from webchart.services.ingest.upload import convert_to_parquet

ROWS = 40_000
ZOOM = 2  # 타일 4장 (레벨 11 = 이 데이터의 피라미드 최상세 레벨)


@pytest.fixture(autouse=True)
def small_dataset_settings(monkeypatch):
    """작은 데이터로 큰 데이터셋을 흉내 낸다: 로우그룹 1천 행(40개), 원본 예산 1천 행."""
    monkeypatch.setattr(settings, "ingest_row_group_rows", 1_000)
    monkeypatch.setattr(settings, "pyramid_auto_min_rows", 10_000)
    monkeypatch.setattr(settings, "exact_raw_row_budget", 1_000)
    monkeypatch.setattr(pyramid_store, "PROGRESS_INTERVAL_S", 0.0)  # 로우그룹마다 공개
    yield
    assert pyramid_jobs.wait_idle(30), "빌드 스레드가 테스트 뒤에도 돈다"


class _Gate:
    """피라미드 빌드가 로우그룹 after개를 합친 뒤 release될 때까지 멈추게 한다."""

    def __init__(self, monkeypatch, after: int) -> None:
        self.reached = threading.Event()
        self.release = threading.Event()
        original = RawStore.iter_row_groups
        gate = self

        def iter_row_groups(store, columns):
            for index, batch in enumerate(original(store, columns)):
                if index == after:
                    gate.reached.set()
                    gate.release.wait(30)
                yield batch

        monkeypatch.setattr(RawStore, "iter_row_groups", iter_row_groups)


def _frame(rows: int = ROWS) -> pd.DataFrame:
    x = np.arange(rows, dtype=np.float64)
    return pd.DataFrame({"x": x, "y": np.sin(x / 300.0), "z": np.cos(x / 700.0)})


def _ingest(dataset_id: str) -> None:
    source = settings.data_dir / "uploads" / f"{dataset_id}.parquet"
    _frame().to_parquet(source, index=False)
    convert_to_parquet(source, dataset_id)


def test_published_buckets_never_change(monkeypatch):
    """빌드 중에 완성으로 공개한 버킷은 최종 피라미드와 같다 (레벨마다, 공개할 때마다)."""
    _ingest("progressive")
    snapshots: list[tuple[np.ndarray, dict[int, np.ndarray]]] = []
    original = RawStore.iter_row_groups

    def iter_row_groups(store, columns):
        for batch in original(store, columns):
            info = get_dataset_meta("progressive").pyramid_builds["x"]
            storage = pyramid_dir("progressive", "x") / info.storage
            progress = np.load(storage / pyramid_store.PROGRESS_FILE).copy()
            sums = {
                level: np.load(storage / f"L{level}" / "y:sum_y.npy")[: progress[level]].copy()
                for level in range(info.max_level + 1)
            }
            snapshots.append((progress, sums))
            yield batch

    monkeypatch.setattr(RawStore, "iter_row_groups", iter_row_groups)
    assert pyramid_jobs.schedule_pyramid_build("progressive", "x")
    info = _wait_for_pyramid("progressive")

    meta = get_dataset_meta("progressive")
    assert meta.pyramid_builds == {}
    storage = pyramid_dir("progressive", "x") / info.storage
    final = {
        level: np.load(storage / f"L{level}" / "y:sum_y.npy") for level in range(info.max_level + 1)
    }
    progresses = np.array([progress for progress, _ in snapshots])
    assert (np.diff(progresses, axis=0) >= 0).all()  # 완성 구간은 줄지 않는다
    assert progresses[-1][info.max_level] > 0  # 빌드 중에 공개된 구간이 있다
    for progress, sums in snapshots:
        for level, published in sums.items():
            np.testing.assert_array_equal(published, final[level][: progress[level]])


def test_unsorted_x_is_published_only_at_the_end(monkeypatch):
    """원본이 그 x로 정렬되어 있지 않으면 빌드가 끝나기 전에는 완성 구간이 없다."""
    frame = _frame()
    frame["w"] = frame["x"].to_numpy()[::-1].copy()  # 정렬 컬럼(x)과 반대 순서
    source = settings.data_dir / "uploads" / "unsorted.parquet"
    frame.to_parquet(source, index=False)
    convert_to_parquet(source, "unsorted", sort_column="x")
    seen: list[int] = []
    original = RawStore.iter_row_groups

    def iter_row_groups(store, columns):
        for batch in original(store, columns):
            info = get_dataset_meta("unsorted").pyramid_builds["w"]
            storage = pyramid_dir("unsorted", "w") / info.storage
            seen.append(int(np.load(storage / pyramid_store.PROGRESS_FILE)[-1]))
            yield batch

    monkeypatch.setattr(RawStore, "iter_row_groups", iter_row_groups)
    pyramid_jobs.schedule_pyramid_build("unsorted", "w", ["y"])
    info = _wait_for_pyramid("unsorted", "w")
    assert seen and set(seen) == {0}
    assert info.max_level > 0


def test_tiles_stream_the_completed_part_while_building(monkeypatch):
    _ingest("streaming")
    gate = _Gate(monkeypatch, after=20)  # 로우그룹 40개 중 절반에서 멈춘다
    pyramid_jobs.schedule_pyramid_build("streaming", "x")
    assert gate.reached.wait(10)
    meta = get_dataset_meta("streaming")
    assert "x" in meta.pyramid_builds and "x" not in meta.pyramids
    lattice = lattice_for(meta, "x", settings.tile_size)

    # 첫 타일(x 앞 1/4)은 완성 구간 안: 정확하다. 마지막 타일은 아직이다: 부분 타일
    first = fetch_tile_windows(meta, "x", ["y"], lattice, TileAddress(ZOOM, 0), dpr=1)
    last = fetch_tile_windows(meta, "x", ["y"], lattice, TileAddress(ZOOM, 3), dpr=1)
    assert first.is_exact and not first.is_partial
    assert last.is_partial and not last.is_exact and last.source.endswith(":building")
    assert not last.windows["y"].stats.has_values.any()  # 완성 구간 밖이라 비어 있다

    # 부분 타일은 캐시하지 않는다. 완성 구간의 타일은 최종 피라미드와 같아 캐시해도 된다
    spec = ChartSpec(dataset_id="streaming", x_axis={"column": "x"}, y_axis={"column": "y"})
    y_ranges = {"y": YRange(-1.1, 1.1)}
    memory = ByteLRU(1 << 24)
    renderer = CachedTileRenderer(PipelineTileRenderer(), memory, PriorityGate(2))
    requests = [TileRequest(meta, spec, lattice, TileAddress(ZOOM, i), 1, y_ranges) for i in (0, 3)]
    rendered = asyncio.run(_render_all(renderer, requests))
    assert [r.is_partial for r in rendered] == [False, True]
    assert memory.get(requests[0].cache_key()) is not None
    assert memory.get(requests[1].cache_key()) is None

    gate.release.set()
    _wait_for_pyramid("streaming")
    meta = get_dataset_meta("streaming")
    final = fetch_tile_windows(meta, "x", ["y"], lattice, TileAddress(ZOOM, 0), dpr=1)
    for field in ("count", "sum_y", "min_y", "max_y", "first_y", "last_y"):
        np.testing.assert_array_equal(
            getattr(final.windows["y"].stats, field), getattr(first.windows["y"].stats, field)
        )


def test_every_bucket_layer_kind_streams_while_building(monkeypatch):
    """step·stem·range·stacked·ohlc도 빌드 중에 그린다. 완성 구간의 타일은 최종 피라미드와 같다."""
    _ingest("kinds")
    gate = _Gate(monkeypatch, after=20)
    pyramid_jobs.schedule_pyramid_build("kinds", "x")
    assert gate.reached.wait(10)
    meta = get_dataset_meta("kinds")
    lattice = lattice_for(meta, "x", settings.tile_size)
    layers = [
        {"kind": "step", "column": "y", "step": "mid"},
        {"kind": "stem", "column": "z", "baseline": 0.5},
        {"kind": "range", "columns": ["y", "z"]},
        {"kind": "stacked_bar", "columns": ["y", "z"]},
        {"kind": "stacked_area", "columns": ["y", "z"], "agg": "max"},
        {"kind": "ohlc", "column": "y"},
    ]
    spec = ChartSpec(dataset_id="kinds", x_axis={"column": "x"}, layers=layers)
    y_ranges = {"y": YRange(-3.0, 3.0)}

    def request(meta, index):
        return TileRequest(meta, spec, lattice, TileAddress(ZOOM, index), 1, y_ranges)

    building = [tile_drawings(request(meta, index)) for index in (0, 3)]
    assert [drawn.is_partial for drawn in building] == [False, True]
    assert render_tile(request(meta, 3)).image[:8] == b"\x89PNG\r\n\x1a\n"

    gate.release.set()
    _wait_for_pyramid("kinds")
    final = tile_drawings(request(get_dataset_meta("kinds"), 0))
    for during, done in zip(building[0].drawings, final.drawings, strict=True):
        for field in fields(done.shape):
            np.testing.assert_array_equal(
                getattr(during.shape, field.name), getattr(done.shape, field.name), field.name
            )


async def _render_all(renderer, requests):
    return [await renderer.render(request) for request in requests]


def test_websocket_frame_streams_until_the_build_finishes(client, monkeypatch):
    """viewport → 부분 프레임(frame_end partial) → 빌드가 끝나면 완성 타일과 partial=false."""
    from webchart.services.session import stream

    monkeypatch.setattr(stream, "PARTIAL_REFRESH_S", 0.05)
    gate = _Gate(monkeypatch, after=20)
    csv = _frame().to_csv(index=False).encode()
    upload = client.post(
        "/api/v1/datasets/upload", files={"file": ("d.csv", io.BytesIO(csv), "text/csv")}
    )
    dataset_id = upload.json()["dataset_id"]
    deadline = time.time() + 10
    while client.get(f"/api/v1/datasets/{dataset_id}").json()["status"] != "ready":
        assert time.time() < deadline
        time.sleep(0.05)
    assert gate.reached.wait(10)  # 업로드가 건 자동 빌드가 절반에서 멈췄다

    session = client.post(
        "/api/v1/sessions",
        json={
            "dataset_id": dataset_id,
            "chart_config": {
                "dataset_id": dataset_id,
                "x_axis": {"column": "x"},
                "layers": [{"kind": "line", "column": "y"}],
            },
            "viewport": {"x_range": [0, ROWS], "zoom": ZOOM},
        },
    ).json()["session_id"]
    with client.websocket_connect(f"/api/v1/ws/{session}") as ws:
        ws.send_json({"type": "viewport", "req_id": 1, "x_range": [0, ROWS], "zoom": ZOOM,
                      "width_px": 1024, "height_px": 300})  # fmt: skip
        ends, tiles = _receive_until(ws, req_id=1, stop=lambda end: end["partial"])
        assert ends[-1]["partial"] and 0 < ends[-1]["progress"] < 1
        assert not ends[-1]["exact"]
        assert len(tiles) >= 4

        gate.release.set()
        ends, refreshed = _receive_until(ws, req_id=1, stop=lambda end: not end["partial"])
        assert ends[-1]["exact"] and ends[-1]["progress"] is None
        assert refreshed  # 부분이던 타일을 다시 보냈다
    _wait_for_pyramid(dataset_id)


def _receive_until(ws, req_id: int, stop) -> tuple[list[dict], list[tuple]]:
    """stop(frame_end)이 참인 frame_end가 올 때까지 frame_end들과 타일 헤더를 모은다."""
    header_size = struct.calcsize(TILE_HEADER_FORMAT)
    ends, tiles = [], []
    while True:
        message = ws.receive()
        if message.get("bytes") is not None:
            header = struct.unpack(TILE_HEADER_FORMAT, message["bytes"][:header_size])
            if header[2] == req_id:
                tiles.append(header)
            continue
        payload = json.loads(message["text"])
        if payload.get("type") == "error":
            raise AssertionError(payload)
        if payload.get("type") == "frame_end" and payload["req_id"] == req_id:
            ends.append(payload)
            if stop(payload):
                return ends, tiles


def test_build_in_subprocess(monkeypatch):
    """서버 설정 그대로(임시 data_dir 포함) 별도 프로세스에서 빌드한다."""
    monkeypatch.setattr(settings, "pyramid_build_process", True)
    _ingest("subprocess")
    assert pyramid_jobs.schedule_pyramid_build("subprocess", "x")
    info = _wait_for_pyramid("subprocess")
    assert set(info.columns) == {"y", "z"}
    assert get_dataset_meta("subprocess").pyramid_builds == {}


def _wait_for_pyramid(dataset_id: str, x_column: str = "x"):
    assert pyramid_jobs.wait_idle(60)
    return get_dataset_meta(dataset_id).pyramids[x_column]


def test_viewport_y_range_is_planned_from_the_completed_part(monkeypatch):
    """VIEWPORT y범위도 빌드를 기다리지 않는다: 완성 구간의 값으로 범위를 잡는다."""
    from webchart.application.tiles import plan_frame
    from webchart.application.windows import fetch_view_windows
    from webchart.application.y_ranges import effective_policy
    from webchart.core.errors import PyramidBuildingError
    from webchart.domain.geometry import BucketGrid
    from webchart.domain.y_range import YRangePolicy

    _ingest("viewport")
    gate = _Gate(monkeypatch, after=20)
    pyramid_jobs.schedule_pyramid_build("viewport", "x")
    assert gate.reached.wait(10)
    meta = get_dataset_meta("viewport")
    spec = ChartSpec(
        dataset_id="viewport",
        x_axis={"column": "x"},
        layers=[{"kind": "line", "column": "y"}],
        axes={"y": {"range_policy": "viewport"}},
    )
    lattice = lattice_for(meta, "x", settings.tile_size)
    assert effective_policy(spec.axis("y"), YRangePolicy.GLOBAL) is YRangePolicy.VIEWPORT

    # 이전 경로(임의 격자 집계)는 원본을 예산 넘게 읽어야 해서 빌드를 기다리게 했다
    with pytest.raises(PyramidBuildingError):
        fetch_view_windows(meta, "x", ["y"], BucketGrid.covering(lattice.domain, 1024))

    plan = plan_frame(meta, spec, lattice.domain, ZOOM, prefetch_radius=0)  # 기다리지 않는다
    low, high = plan.y_ranges["y"].as_tuple()
    assert low < -0.9 and high > 0.9  # 완성 구간에 sin이 여러 주기 들어 있다

    gate.release.set()
    _wait_for_pyramid("viewport")


def test_density_tiles_stream_while_building(monkeypatch):
    """scatter·heatmap(밀도)도 빌드를 기다리지 않는다: 완성된 x 열까지 세어 보낸다."""
    from webchart.application.density import fetch_tile_density

    _ingest("density")
    gate = _Gate(monkeypatch, after=20)
    pyramid_jobs.schedule_pyramid_build("density", "x")
    assert gate.reached.wait(10)
    meta = get_dataset_meta("density")
    assert meta.pyramid_builds["x"].density_max_level is not None
    lattice = lattice_for(meta, "x", settings.tile_size)
    y_range = YRange(-1.1, 1.1)

    first = fetch_tile_density(meta, "x", "y", lattice, TileAddress(ZOOM, 0), 1, y_range)
    last = fetch_tile_density(meta, "x", "y", lattice, TileAddress(ZOOM, 3), 1, y_range)
    assert not first.is_partial
    assert last.is_partial and last.source.endswith(":building")
    assert last.density.counts.sum() == 0  # 완성 열 밖이라 아직 비어 있다

    gate.release.set()
    _wait_for_pyramid("density")
    meta = get_dataset_meta("density")
    final = fetch_tile_density(meta, "x", "y", lattice, TileAddress(ZOOM, 0), 1, y_range)
    np.testing.assert_array_equal(final.density.counts, first.density.counts)
    assert final.density.counts.sum() > 0
