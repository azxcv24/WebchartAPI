"""타일 렌더 유스케이스 (계획 문서 1.5, 3.2).

파이프라인: plan(격자·레벨·y범위) → fetch(피라미드|원본) → project(M4) → paint → encode(PNG).
`CachedTileRenderer`(데코레이터)가 파이프라인을 감싸 캐시를 조회·저장한다.

한 화면(프레임)의 모든 타일은 같은 y범위를 쓴다(D1). y범위는 캐시 키에 들어가므로
다른 y범위로 그린 타일이 섞이지 않는다.
"""

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from functools import partial
from typing import Protocol

from webchart.application.append import tile_epoch
from webchart.application.density import fetch_tile_density
from webchart.application.layers import LayerDrawing, project_layers
from webchart.application.pyramid_jobs import resolve_building_error
from webchart.application.windows import (
    WindowSet,
    fetch_tile_windows,
    fetch_view_windows,
    lattice_for,
)
from webchart.application.y_ranges import resolve_y_ranges
from webchart.cache import redis_cache
from webchart.cache.memory_cache import ByteLRU
from webchart.config import settings
from webchart.core.concurrency import paint, render_concurrency, run_in_thread
from webchart.core.errors import PyramidBuildingError
from webchart.core.metrics import metrics, source_kind
from webchart.core.priority_gate import GateTicket, PriorityGate
from webchart.domain.geometry import BucketGrid, PixelLattice, TileAddress, XRange
from webchart.domain.projection import DensityGrid
from webchart.domain.y_range import YRange, YRangePolicy
from webchart.models.chart import (
    BUCKET_LAYER_KINDS,
    DENSITY_LAYER_KINDS,
    AxisName,
    ChartSpec,
)
from webchart.models.dataset import DatasetMeta
from webchart.services.render.matplotlib_renderer import paint_items, paint_raster

logger = logging.getLogger("webchart.application.tiles")

# 프리페치: 보이는 타일 좌우로 미리 그려 둘 타일 수
PREFETCH_RADIUS = 2

# 타일 덧그리기 여백 (dpr 1 기준 px). 타일마다 따로 그리면 타일 경계에서 선이 잘려,
# 경계 근처의 가파른 선분은 이어 그린 그림과 안티앨리어싱·이음새 모양이 달라진다. 양옆으로
# 이만큼 더 넓게(같은 레벨 격자로) 그린 뒤 잘라 내면 경계가 그림 안쪽이 되어 같아진다.
TILE_OVERDRAW_PX = 4

# 보이는 타일이 없을 때(뷰포트가 데이터 밖) VIEWPORT y범위를 구하는 격자 폭
VIEWPORT_PROBE_BUCKETS = 512


@dataclass(frozen=True, slots=True)
class TileRequest:
    """타일 하나를 그리는 데 필요한 모든 것. 같은 요청은 같은 그림이다 (캐시 키의 근거)."""

    meta: DatasetMeta
    spec: ChartSpec
    lattice: PixelLattice
    tile: TileAddress
    dpr: int
    y_ranges: dict[AxisName, YRange]

    @property
    def size_px(self) -> int:
        return self.lattice.tile_size_px * self.dpr

    @property
    def overdraw_px(self) -> int:
        """타일 양옆 덧그리기 여백 (장치 px = 버킷 수)."""
        return TILE_OVERDRAW_PX * self.dpr

    def cache_key(self) -> str:
        """`tile:{dataset}:{data_version}:{그림 해시}:{z}-{i}@{dpr}x:e{세대}`

        그림 해시에는 격자 범위가, 마지막 칸에는 이 타일 구간을 바꾼 마지막 실시간 추가의
        세대가 들어간다. 추가가 닿지 않은 타일은 키가 그대로라 캐시를 계속 쓴다.
        """
        x_range = self.lattice.tile_range(self.tile)
        epoch = tile_epoch(self.meta, self.spec.x_axis.column, x_range)
        return (
            f"tile:{self.meta.dataset_id}:{self.meta.data_version or 'v0'}:"
            f"{render_hash(self.spec, self.y_ranges, self.lattice)}:"
            f"{self.tile.zoom}-{self.tile.index}@{self.dpr}x:e{epoch}"
        )


@dataclass(frozen=True, slots=True)
class RenderedTile:
    tile: TileAddress
    dpr: int
    image: bytes
    is_exact: bool
    source: str  # "raw", "pyramid:L{n}", "pyramid:D{n}"(밀도), "cache", 여럿이면 "+"로 잇는다
    # 빌드 중인 피라미드의 완성 구간까지만 그린 타일. 캐시하지 않고, 빌드가 진행되면 다시 그린다.
    is_partial: bool = False


# 렌더 우선순위 (작을수록 먼저). 그리기가 포화되면 보이는 타일을 프리페치보다 먼저 그린다.
PRIORITY_VISIBLE = 0
PRIORITY_PREFETCH = 1


class TileRenderer(Protocol):
    async def render(
        self, request: TileRequest, priority: int = PRIORITY_VISIBLE
    ) -> RenderedTile: ...


@dataclass(frozen=True, slots=True)
class TileDrawings:
    drawings: list[LayerDrawing]
    is_exact: bool
    source: str
    is_partial: bool = False


def tile_drawings(request: TileRequest) -> TileDrawings:
    """fetch → project: 타일의 레이어 그림들 (동기)."""
    spec, meta = request.spec, request.meta
    x_column = spec.x_axis.column
    bucket_columns = bucket_layer_columns(spec)
    exact: list[bool] = []
    sources: list[str] = []
    partial = False

    padding = request.overdraw_px
    windows = fill_windows = None
    if bucket_columns:
        windows = fetch_tile_windows(
            meta, x_column, bucket_columns, request.lattice, request.tile, request.dpr, padding
        )
        fill_windows = windows.cropped(padding, request.size_px)
        exact.append(windows.is_exact)
        sources.append(windows.source)
        partial = partial or windows.is_partial

    densities: dict[int, DensityGrid] = {}
    for index, layer in enumerate(spec.layers):
        if layer.kind in DENSITY_LAYER_KINDS:
            result = fetch_tile_density(
                meta,
                x_column,
                layer.data_columns[0],
                request.lattice,
                request.tile,
                request.dpr,
                request.y_ranges[layer.axis],
            )
            densities[index] = result.density
            exact.append(result.is_exact)
            sources.append(result.source)
            partial = partial or result.is_partial

    drawings = project_layers(spec, windows, densities, request.dpr, fill_windows)
    return TileDrawings(drawings, all(exact), "+".join(dict.fromkeys(sources)), partial)


def render_tile(request: TileRequest) -> RenderedTile:
    """fetch → project → paint → PNG (동기).

    PipelineTileRenderer가 그리기 프로세스에서 부른다 (프로세스 풀이 없으면 렌더 스레드에서).
    """
    drawn = tile_drawings(request)
    grid = request.lattice.tile_grid(request.tile, request.dpr)
    margin = request.overdraw_px * grid.bucket_width
    image = paint_raster(
        paint_items(drawn.drawings),
        XRange(grid.origin - margin, grid.end + margin),
        request.y_ranges,
        request.size_px,
        request.size_px,
        request.dpr,
        request.spec.background_color,
        request.overdraw_px,
    )
    return RenderedTile(
        request.tile, request.dpr, image, drawn.is_exact, drawn.source, drawn.is_partial
    )


class PipelineTileRenderer:
    """캐시 없이 타일을 실제로 그린다.

    그리기만이 아니라 fetch(피라미드·원본 읽기)와 project(M4)도 그리기 프로세스에서 한다.
    서버 프로세스에서 하면 렌더 스레드들이 GIL 하나를 나눠 써서, 스레드를 8개에서 32개로
    늘려도 워커 하나가 초당 약 120장에서 더 늘지 않았다. 프로세스로 넘기는 것은 TileRequest
    (메타데이터·spec·격자)뿐이고, 각 프로세스는 같은 파일을 mmap해 OS 페이지 캐시를 같이 쓴다.
    """

    async def render(self, request: TileRequest, priority: int = PRIORITY_VISIBLE) -> RenderedTile:
        return await run_in_thread(self._render_sync, request)

    @staticmethod
    def _render_sync(request: TileRequest) -> RenderedTile:
        try:
            return paint(render_tile, request)
        except PyramidBuildingError as error:
            # 그리기 프로세스는 빌드를 걸 수 없고 실패 기록도 모른다 (서버 프로세스 상태).
            # 여기서 다시 판단한다: 빌드를 걸고 다시 내거나, 실패한 버전이면 원본으로 그린다.
            resolve_building_error(request.meta, error.x_column)
            return render_tile(request)


class CachedTileRenderer:
    """데코레이터: L1(프로세스 메모리) → L2(Redis) → 내부 렌더러 순으로 찾는다.

    렌더한 타일은 L1과 L2 모두에 저장한다. 캐시 장애는 렌더를 막지 않는다
    (경고만 남기고 캐시 없이 그린다). 타일 경로는 근사가 없으므로(밀도 피라미드는 정렬될
    때만 쓴다) 캐시에서 나온 타일도 정확하다.

    L1에 없는 타일은 키마다 한 번만 찾고 그린다 (single-flight). 여러 연결이 같은 화면을
    동시에 요청하면(서버 기동 직후 첫 화면 등) 같은 타일을 연결 수만큼 그리던 것을 하나로
    줄인다. 기다리던 프레임이 모두 취소되면 그 렌더도 취소한다 (빠른 패닝에서 일을 쌓지 않는다).

    실제 렌더는 우선순위 관문(gate)을 지난다. 동시에 그리는 수를 렌더 스레드 수로 묶고, 보이는
    타일을 프리페치보다 먼저 들여보낸다. 진행 중인 프리페치 렌더에 보이는 타일 요청이 합류하면
    그 렌더의 우선순위를 올린다.
    """

    def __init__(self, inner: TileRenderer, memory: ByteLRU, gate: PriorityGate) -> None:
        self._inner = inner
        self._memory = memory
        self._gate = gate
        self._in_flight: dict[str, _SharedRender] = {}

    async def render(self, request: TileRequest, priority: int = PRIORITY_VISIBLE) -> RenderedTile:
        key = request.cache_key()
        cached = self._memory.get(key)
        if cached is not None:
            metrics.increment(_TILE_REQUESTS, _TILE_REQUESTS_HELP, outcome="l1_hit")
            return RenderedTile(request.tile, request.dpr, cached, True, "cache")

        shared = self._in_flight.get(key)
        if shared is None:
            ticket = self._gate.ticket(priority)
            shared = _SharedRender(asyncio.ensure_future(self._load(key, request, ticket)), ticket)
            self._in_flight[key] = shared
            shared.task.add_done_callback(partial(self._forget, key, shared))
        else:
            metrics.increment(_TILE_REQUESTS, _TILE_REQUESTS_HELP, outcome="joined")
            shared.ticket.promote(priority)
        shared.waiters += 1
        try:
            return await asyncio.shield(shared.task)
        finally:
            shared.waiters -= 1
            if shared.waiters == 0 and not shared.task.done():
                shared.task.cancel()  # 기다리는 프레임이 모두 취소됐다

    def _forget(
        self, key: str, shared: "_SharedRender", task: "asyncio.Future[RenderedTile]"
    ) -> None:
        if self._in_flight.get(key) is shared:
            del self._in_flight[key]
        if not task.cancelled():
            task.exception()  # 기다리는 쪽이 없어도 "예외를 꺼내지 않았다" 경고를 내지 않게

    async def _load(self, key: str, request: TileRequest, ticket: GateTicket) -> RenderedTile:
        """L2를 보고, 없으면 (관문을 지나) 그려서 L1·L2에 넣는다."""
        try:
            cached = await redis_cache.get_tile(key)
        except Exception as error:
            logger.debug(f"타일 캐시 조회 실패, 캐시 없이 그린다: {error}")
            cached = None
        if cached is not None:
            metrics.increment(_TILE_REQUESTS, _TILE_REQUESTS_HELP, outcome="l2_hit")
            self._memory.put(key, cached)
            return RenderedTile(request.tile, request.dpr, cached, True, "cache")

        async with self._gate.slot(ticket):
            started = time.perf_counter()
            rendered = await self._inner.render(request)
        source = source_kind(rendered.source)
        metrics.increment(_TILE_REQUESTS, _TILE_REQUESTS_HELP, outcome="rendered")
        metrics.increment(_EXACT, _EXACT_HELP, source=source, exact=str(rendered.is_exact).lower())
        metrics.observe(_LATENCY, _LATENCY_HELP, time.perf_counter() - started, source=source)
        if rendered.is_partial:
            return rendered  # 빌드가 진행되면 달라진다: 캐시하지 않는다
        self._memory.put(key, rendered.image)
        try:
            await redis_cache.set_tile(key, rendered.image)
        except Exception as error:
            logger.debug(f"타일 캐시 저장 실패: {error}")
        return rendered


@dataclass(slots=True)
class _SharedRender:
    """같은 캐시 키로 진행 중인 렌더 하나, 그 관문 표, 기다리는 요청 수."""

    task: "asyncio.Future[RenderedTile]"
    ticket: GateTicket
    waiters: int = 0


_TILE_REQUESTS = "webchart_tile_requests_total"
_TILE_REQUESTS_HELP = "타일 요청 수 (l1_hit, l2_hit, rendered, joined: 진행 중인 같은 렌더에 합류)"
_EXACT = "webchart_tile_renders_total"
_EXACT_HELP = "실제로 그린 타일 수 (경로별, exact 여부별)"
_LATENCY = "webchart_tile_render_seconds"
_LATENCY_HELP = "캐시 없이 타일 하나를 그린 시간 (경로별)"

tile_memory_cache = ByteLRU(settings.tile_memory_cache_bytes)

default_tile_renderer: TileRenderer = CachedTileRenderer(
    PipelineTileRenderer(), tile_memory_cache, PriorityGate(render_concurrency())
)


@dataclass(frozen=True, slots=True)
class FramePlan:
    """뷰포트 하나를 채우는 타일 목록과 축별 공유 y범위."""

    lattice: PixelLattice
    visible: list[TileAddress]
    prefetch: list[TileAddress]
    y_ranges: dict[AxisName, YRange]
    dpr: int


def plan_frame(
    meta: DatasetMeta,
    spec: ChartSpec,
    view: XRange,
    zoom: int,
    dpr: int = 1,
    prefetch_radius: int = PREFETCH_RADIUS,
) -> FramePlan:
    """보이는 타일, 프리페치 타일, 축별 y범위를 정한다 (동기, 렌더 스레드에서 호출).

    VIEWPORT y범위는 보이는 타일들의 실제 격자(피라미드 레벨과 정렬)로 집계해 구한다.
    막대처럼 값이 해상도에 따라 달라지는 레이어도 타일에 그려질 값 그대로 범위를 잡는다.
    타일과 같은 경로로 읽으므로 피라미드를 만드는 중이면 완성 구간으로 범위를 잡는다
    (기다리게 하지 않는다).
    """
    lattice = lattice_for(meta, spec.x_axis.column, settings.tile_size)
    visible = lattice.tiles_covering(view, zoom)
    around = lattice.with_neighbors(visible, prefetch_radius)
    visible_set = set(visible)
    prefetch = [tile for tile in around if tile not in visible_set]

    def probe() -> WindowSet:
        if visible:
            x_column, columns = spec.x_axis.column, spec.data_columns
            return WindowSet.joined(
                [fetch_tile_windows(meta, x_column, columns, lattice, t, dpr) for t in visible]
            )
        grid = BucketGrid.covering(view, VIEWPORT_PROBE_BUCKETS)
        return fetch_view_windows(meta, spec.x_axis.column, spec.data_columns, grid)

    y_ranges = resolve_y_ranges(meta, spec, YRangePolicy.GLOBAL, probe, dpr, snap_viewport=True)
    return FramePlan(lattice, visible, prefetch, y_ranges, dpr)


def bucket_layer_columns(spec: ChartSpec) -> list[str]:
    """버킷 집계(BucketStats)가 필요한 컬럼들."""
    columns = (
        c for layer in spec.layers if layer.kind in BUCKET_LAYER_KINDS for c in layer.data_columns
    )
    return list(dict.fromkeys(columns))


# 타일 그림에 영향을 주는 spec 필드. 제목·크기·범례·축 라벨 등은 타일(축 없음)에 영향이
# 없어 빼서 크기가 다른 차트끼리도 같은 타일 캐시를 쓰게 한다.
_TILE_FIELDS = {"layers", "background_color"}


def render_hash(spec: ChartSpec, y_ranges: dict[AxisName, YRange], lattice: PixelLattice) -> str:
    """타일 그림을 결정하는 값들의 해시 (16자): 레이어, 축별 y범위, 격자(범위·타일 크기)."""
    # 기본값인 필드는 뺀다: 레이어 명세에 필드가 늘어도 같은 그림은 같은 키다
    payload = spec.model_dump(mode="json", include=_TILE_FIELDS, exclude_defaults=True)
    payload["x_column"] = spec.x_axis.column
    payload["y_ranges"] = {
        name: [repr(r.low), repr(r.high)] for name, r in sorted(y_ranges.items())
    }
    domain = lattice.domain
    payload["lattice"] = [repr(domain.start), repr(domain.end), lattice.tile_size_px]
    canonical = json.dumps(payload, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]
