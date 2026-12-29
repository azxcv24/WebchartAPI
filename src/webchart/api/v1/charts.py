"""차트 API: 정적 렌더, 차트 등록, 임베드 토큰, 임베드 이미지·XYZ 타일·iframe 세션 (계획 문서 4.2).

권한: 렌더·등록·조회는 read, 임베드 토큰 발급·폐기는 write 역할. 모두 그 데이터셋을 볼 수
있는 키여야 한다. 임베드 라우터(이미지, 타일, iframe 세션)는 API 키 대신 임베드 토큰을 받는다.
"""

import hashlib
import html
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from webchart.api.auth import (
    Principal,
    can_read,
    can_write,
    ensure_dataset_visible,
    request_api_key,
    resolve_principal,
)
from webchart.api.specs import notes_header, resolve_visible_spec
from webchart.application.chart_registry import load_chart, register_chart
from webchart.application.embed_tokens import (
    find_grant,
    get_token,
    is_legacy_token,
    issue_token,
    legacy_token,
    list_tokens,
    origin_allowed,
    request_origin,
    revoke_token,
)
from webchart.application.spec_resolution import fit_x_range
from webchart.application.static_chart import RenderedChart, render_static_chart
from webchart.application.tiles import (
    FramePlan,
    RenderedTile,
    TileRequest,
    default_tile_renderer,
    plan_frame,
)
from webchart.application.windows import lattice_for
from webchart.config import settings
from webchart.core.concurrency import run_in_thread, run_interactive
from webchart.core.errors import (
    EmbedTokenNotFoundError,
    WebchartError,
    webchart_error_to_http,
)
from webchart.domain.geometry import MAX_ZOOM, TileAddress
from webchart.models.auth import EmbedTokenCreate, EmbedTokenCreated, EmbedTokenInfo
from webchart.models.chart import ChartSpec, ImageFormat, RenderResult
from webchart.models.dataset import DatasetMeta
from webchart.models.session import ViewportWindow
from webchart.services.data import access
from webchart.services.data.access import get_dataset_meta
from webchart.services.session import manager

router = APIRouter(prefix="/charts", tags=["charts"])

_MIME_TYPES = {
    ImageFormat.PNG: "image/png",
    ImageFormat.SVG: "image/svg+xml",
    ImageFormat.WEBP: "image/webp",
}


async def _render(spec: ChartSpec) -> RenderedChart:
    try:
        return await run_in_thread(render_static_chart, spec)
    except WebchartError as error:
        raise webchart_error_to_http(error) from error


def _provenance_headers(rendered: RenderedChart) -> dict[str, str]:
    """그림이 원본 전체 렌더와 같은지(exact)와 어디서 읽었는지(source)를 알린다 (P3)."""
    return {
        "X-Render-Id": str(uuid.uuid4()),
        "X-Data-Points": str(rendered.point_count),
        "X-Webchart-Exact": "true" if rendered.is_exact else "false",
        "X-Webchart-Source": rendered.source,
    }


def _load_visible_chart(chart_id: str, principal: Principal) -> ChartSpec:
    try:
        spec = load_chart(chart_id)
        ensure_dataset_visible(spec.dataset_id, principal)
    except WebchartError as error:
        raise webchart_error_to_http(error) from error
    return spec


@router.post("/render")
async def render_chart(spec: ChartSpec, principal: Principal = Depends(can_read)) -> Response:
    """차트 이미지를 그린다. 응답 헤더에 exact/source가 붙는다.

    명세를 고쳤으면(컬럼 이름, 자동 x·y 등) 그 메모가 `X-Webchart-Notes`에 붙는다.
    """
    resolved = resolve_visible_spec(spec, principal)
    rendered = await _render(resolved.spec)
    return Response(
        content=rendered.image,
        media_type=_MIME_TYPES[resolved.spec.format],
        headers={**_provenance_headers(rendered), **notes_header(resolved.notes)},
    )


class ResolvedChart(BaseModel):
    spec: ChartSpec  # 데이터셋에 맞춘 명세 (그대로 다시 보내면 같은 차트다)
    notes: list[str] = Field(default_factory=list)  # 입력을 고친 내용


@router.post("/resolve", response_model=ResolvedChart)
async def resolve_chart(spec: ChartSpec, principal: Principal = Depends(can_read)) -> ResolvedChart:
    """그리지 않고 명세를 어떻게 이해했는지만 돌려준다 (줄임 표기·컬럼 이름 확인용)."""
    resolved = resolve_visible_spec(spec, principal)
    return ResolvedChart(spec=resolved.spec, notes=resolved.notes)


@router.post("/render/info", response_model=RenderResult)
async def render_chart_info(
    spec: ChartSpec, principal: Principal = Depends(can_read)
) -> RenderResult:
    """차트를 그리고 이미지 대신 메타데이터만 반환한다."""
    resolved = resolve_visible_spec(spec, principal)
    spec = resolved.spec
    rendered = await _render(spec)
    return RenderResult(
        render_id=str(uuid.uuid4()),
        format=spec.format,
        width=spec.width,
        height=spec.height,
        size_bytes=len(rendered.image),
        is_exact=rendered.is_exact,
        source=rendered.source,
        point_count=rendered.point_count,
        notes=resolved.notes,
    )


# --- 차트 등록 + 임베드 (계획 문서 4.2) -----------------------------------------------


class RegisteredChart(BaseModel):
    chart_id: str
    image_url: str  # 이미지 경로. API 키 헤더나 임베드 토큰(?token=)을 붙여 쓴다
    tile_url_template: str  # {z}, {i}, {dpr}를 채워 쓰는 XYZ 타일 경로
    embed_tokens_url: str  # API 키 없이 <img>·<iframe>으로 넣으려면 여기서 임베드 토큰을 발급한다
    token: str | None = None  # 이전 방식 토큰 (embed_legacy_tokens를 켠 경우에만)
    notes: list[str] = Field(default_factory=list)  # 입력을 고친 내용 (등록된 것은 고친 명세)


@router.post("", response_model=RegisteredChart, status_code=201)
async def register(spec: ChartSpec, principal: Principal = Depends(can_read)) -> RegisteredChart:
    """차트 spec을 등록한다. 데이터셋에 맞춘 명세를 저장하며, 같은 명세는 같은 chart_id다."""
    resolved = resolve_visible_spec(spec, principal)
    spec = resolved.spec
    chart_id = register_chart(spec)
    token = legacy_token(chart_id)
    query = f"?token={token}" if token else ""
    base = f"/api/v1/charts/{chart_id}"
    return RegisteredChart(
        chart_id=chart_id,
        image_url=f"{base}/image.{spec.format.value}{query}",
        tile_url_template=f"{base}/tiles/{{z}}/{{i}}@{{dpr}}x.png{query}",
        embed_tokens_url=f"{base}/embed-tokens",
        token=token,
        notes=resolved.notes,
    )


@router.get("/{chart_id}", response_model=ChartSpec)
async def get_chart(chart_id: str, principal: Principal = Depends(can_read)) -> ChartSpec:
    return _load_visible_chart(chart_id, principal)


# --- 임베드 토큰 (발급·목록·폐기) ---------------------------------------------------------

# iframe 기본 높이 (CSS px). 뷰어 차트 높이(타일 크기 512)에 여백을 더한 값
EMBED_IFRAME_HEIGHT_PX = 540


@router.post("/{chart_id}/embed-tokens", response_model=EmbedTokenCreated, status_code=201)
async def create_embed_token(
    chart_id: str,
    request_body: EmbedTokenCreate,
    request: Request,
    principal: Principal = Depends(can_write),
) -> EmbedTokenCreated:
    """차트 하나를 API 키 없이 보여 주는 임베드 토큰을 만든다.

    응답의 `iframe_html`(인터랙티브 차트)이나 `img_html`(이미지)을 페이지에 그대로 붙여 넣는다.
    토큰 원본은 이 응답에서만 보인다.
    """
    spec = _load_visible_chart(chart_id, principal)
    owner = access.dataset_owner(spec.dataset_id)
    raw, record = issue_token(chart_id, owner, principal.actor, request_body)
    base = str(request.base_url).rstrip("/")
    query = f"?token={raw}"
    iframe_url = f"{base}/embed/{chart_id}{query}"
    image_url = f"{base}/api/v1/charts/{chart_id}/image.{spec.format.value}{query}"
    title = html.escape(spec.title or "chart", quote=True)
    info = EmbedTokenInfo.of(record, datetime.now(UTC))
    return EmbedTokenCreated(
        **info.model_dump(),
        token=raw,
        iframe_url=iframe_url,
        image_url=image_url,
        tile_url_template=f"{base}/api/v1/charts/{chart_id}/tiles/{{z}}/{{i}}@{{dpr}}x.png{query}",
        iframe_html=(
            f'<iframe src="{html.escape(iframe_url, quote=True)}" title="{title}" width="100%" '
            f'height="{EMBED_IFRAME_HEIGHT_PX}" style="border:0" loading="lazy"></iframe>'
        ),
        img_html=f'<img src="{html.escape(image_url, quote=True)}" alt="{title}">',
    )


embed_tokens_router = APIRouter(prefix="/embed-tokens", tags=["embed"])


@embed_tokens_router.get("", response_model=list[EmbedTokenInfo])
async def list_embed_tokens(
    chart_id: str | None = None, principal: Principal = Depends(can_read)
) -> list[EmbedTokenInfo]:
    """이 키의 테넌트가 가진 임베드 토큰 목록 (운영자·admin은 전부)."""
    now = datetime.now(UTC)
    return [EmbedTokenInfo.of(r, now) for r in list_tokens(principal.tenant, chart_id)]


@embed_tokens_router.delete("/{token_id}", status_code=204)
async def revoke_embed_token(token_id: str, principal: Principal = Depends(can_write)) -> None:
    """임베드 토큰을 폐기한다. 그 토큰을 쓰는 이미지·iframe이 곧바로 막힌다.

    브라우저·CDN이 이미 받아 둔 이미지는 캐시 시간(EMBED_MAX_AGE_S)이 지날 때까지 보일 수 있다.
    """
    try:
        record = get_token(token_id)
        if not principal.can_see(record.tenant):
            raise EmbedTokenNotFoundError(token_id)
        revoke_token(token_id)
    except WebchartError as error:
        raise webchart_error_to_http(error) from error


# 임베드 라우터는 전역 API 키 의존성을 거치지 않는다. 헤더 키 또는 차트별 임베드 토큰으로 인증한다.
embed_router = APIRouter(prefix="/charts", tags=["embed"])

# 임베드 응답의 브라우저·CDN 캐시 시간. 데이터가 재인제스트되면 ETag가 바뀐다.
EMBED_MAX_AGE_S = 300

_TILE_NAME = re.compile(r"^(?P<index>\d+)@(?P<dpr>[124])x\.png$")

# 어떻게 허가됐는지: 헤더 키면 응답을 공유 캐시에 두지 않는다 (키 없는 사람에게 나가면 안 된다)
Via = Literal["key", "token"]


def _authorize_embed(
    request: Request, chart_id: str, token: str | None, *, interactive: bool = False
) -> tuple[ChartSpec, Via, str | None]:
    """등록된 차트를 보여 줘도 되는지 확인한다. (명세, 허가 방식, 임베드 토큰 ID)를 돌려준다.

    1. 그 데이터셋을 볼 수 있는 API 키 헤더 (인증이 꺼져 있으면 항상)
    2. 이 차트의 유효한 임베드 토큰 (허용 출처, iframe이면 interactive 허용, 소유 테넌트 일치)
    3. 이전 방식 토큰 (embed_legacy_tokens를 켠 경우, 이미지·타일만)
    """
    try:
        spec = load_chart(chart_id)
    except WebchartError as error:
        raise webchart_error_to_http(error) from error
    owner = access.dataset_owner(spec.dataset_id)

    principal = resolve_principal(request_api_key(request))
    if principal is not None and principal.can_see(owner):
        return spec, "key", None

    grant = find_grant(chart_id, token)
    if grant is not None:
        origin = request_origin(request.headers.get("origin"), request.headers.get("referer"))
        if not origin_allowed(grant, origin):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "ORIGIN_NOT_ALLOWED",
                    "message": "이 사이트에는 넣을 수 없는 차트다",
                },
            )
        if interactive and not grant.interactive:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "NOT_INTERACTIVE", "message": "이미지·타일 전용 토큰이다"},
            )
        if grant.tenant is None or grant.tenant == owner:
            return spec, "token", grant.token_id

    if not interactive and is_legacy_token(chart_id, token):
        return spec, "token", None

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "UNAUTHORIZED", "message": "API 키 또는 유효한 임베드 토큰이 필요하다"},
    )


def _cached_response(
    request: Request, etag: str, via: Via, build: Callable[[], Response]
) -> Response:
    """If-None-Match가 같으면 304, 아니면 ETag·Cache-Control을 붙여 응답한다.

    토큰 URL은 URL 자체가 권한이라 공유 캐시(CDN)에 둘 수 있다. 헤더 키로 받은 응답은
    같은 URL을 키 없이 요청한 사람에게 나가면 안 되므로 private이다.
    """
    quoted = f'"{etag}"'
    scope = "public" if via == "token" else "private"
    headers = {"ETag": quoted, "Cache-Control": f"{scope}, max-age={EMBED_MAX_AGE_S}"}
    if via == "key":
        headers["Vary"] = settings.api_key_header
    if request.headers.get("if-none-match") == quoted:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    response = build()
    response.headers.update(headers)
    return response


def _embed_x_range(spec: ChartSpec, meta: DatasetMeta, x0: str, x1: str) -> tuple[float, float]:
    column = next((c for c in meta.columns if c.name == spec.x_axis.column), None)
    if column is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "x column not found")
    try:
        return fit_x_range([x0, x1], column, meta, spec.x_axis.timezone, [])
    except WebchartError as error:
        raise webchart_error_to_http(error) from error


@embed_router.get("/{chart_id}/image.{extension}")
async def chart_image(
    request: Request,
    chart_id: str,
    extension: ImageFormat,
    x0: Annotated[str | None, Query(max_length=64)] = None,
    x1: Annotated[str | None, Query(max_length=64)] = None,
    w: Annotated[int | None, Query(ge=64, le=8192)] = None,
    h: Annotated[int | None, Query(ge=64, le=8192)] = None,
    token: str | None = None,
) -> Response:
    """등록된 차트를 이미지 하나로 (`<img src>` 임베드).

    x0/x1은 x범위다. 정규 좌표 숫자, 시간 축이면 날짜 문자열("2026-01-15")이나 epoch 초도 받는다.
    """
    spec, via, _ = _authorize_embed(request, chart_id, token)
    meta = await run_interactive(get_dataset_meta, spec.dataset_id)
    overrides: dict[str, Any] = {"format": extension}
    if w is not None:
        overrides["width"] = w
    if h is not None:
        overrides["height"] = h
    if x0 is not None and x1 is not None:
        x_range = _embed_x_range(spec, meta, x0, x1)
        overrides["x_axis"] = spec.x_axis.model_copy(update={"range": x_range})
    spec = spec.model_copy(update=overrides)
    etag = hashlib.sha256(
        f"{chart_id}:{meta.data_version}:{meta.generation}:{x0}:{x1}:{w}:{h}:{extension.value}".encode()
    ).hexdigest()[:24]

    rendered: list[RenderedChart] = []
    if request.headers.get("if-none-match") != f'"{etag}"':
        rendered.append(await _render(spec))

    def build() -> Response:
        return Response(
            content=rendered[0].image,
            media_type=_MIME_TYPES[extension],
            headers=_provenance_headers(rendered[0]),
        )

    return _cached_response(request, etag, via, build)


@embed_router.get("/{chart_id}/tiles/{zoom}/{tile_name}")
async def chart_tile(
    request: Request,
    chart_id: str,
    zoom: Annotated[int, Path(ge=0, le=MAX_ZOOM)],
    tile_name: str,
    token: str | None = None,
) -> Response:
    """XYZ 타일: `/tiles/{z}/{i}@{dpr}x.png`. 리버스 프록시·CDN 캐시에 그대로 올릴 수 있다.

    y범위는 줌마다 고정이다 (프레임이 없으므로 화면 전체 = x 전체로 계획한다).
    """
    matched = _TILE_NAME.match(tile_name)
    if matched is None:
        raise HTTPException(
            status_code=404, detail={"code": "TILE_NOT_FOUND", "message": tile_name}
        )
    spec, via, _ = _authorize_embed(request, chart_id, token)
    index, dpr = int(matched["index"]), int(matched["dpr"])
    if index >= 1 << zoom:
        raise HTTPException(
            status_code=404, detail={"code": "TILE_NOT_FOUND", "message": tile_name}
        )

    meta = await run_interactive(get_dataset_meta, spec.dataset_id)
    plan = await run_interactive(_zoom_plan, chart_id, meta, spec, zoom, dpr)
    tile_request = TileRequest(
        meta, spec, plan.lattice, TileAddress(zoom, index), dpr, plan.y_ranges
    )
    etag = hashlib.sha256(tile_request.cache_key().encode()).hexdigest()[:24]

    tiles: list[RenderedTile] = []
    if request.headers.get("if-none-match") != f'"{etag}"':
        tiles.append(await default_tile_renderer.render(tile_request))

    def build() -> Response:
        tile = tiles[0]
        return Response(
            content=tile.image,
            media_type="image/png",
            headers={
                "X-Webchart-Exact": "true" if tile.is_exact else "false",
                "X-Webchart-Source": tile.source,
            },
        )

    return _cached_response(request, etag, via, build)


class EmbedSessionRequest(BaseModel):
    """iframe이 처음 여는 화면 크기."""

    width_px: int = Field(default=1200, ge=64, le=8192)
    dpr: Literal[1, 2, 4] = 1


class EmbedSessionResponse(BaseModel):
    session_id: str
    websocket_url: str  # 같은 임베드 토큰을 embed_token 쿼리로 붙여 연결한다
    domain: tuple[float, float]  # x 전체 범위 (정규 좌표)
    title: str | None


@embed_router.post("/{chart_id}/embed-session", response_model=EmbedSessionResponse)
async def create_embed_session(
    request: Request,
    chart_id: str,
    body: EmbedSessionRequest | None = None,
    token: str | None = None,
) -> EmbedSessionResponse:
    """iframe 인터랙티브 차트의 세션을 만든다 (/embed/{chart_id} 페이지가 부른다).

    세션의 차트 명세는 등록된 차트 그대로이고 바꿀 수 없다 (WebSocket은 화면 이동·호버·구간
    선택만 받는다). 토큰을 폐기하면 열린 WebSocket도 다음 메시지에서 끊긴다.
    """
    spec, via, token_id = _authorize_embed(request, chart_id, token, interactive=True)
    body = body or EmbedSessionRequest()
    try:
        meta = await run_interactive(get_dataset_meta, spec.dataset_id)
        domain = lattice_for(meta, spec.x_axis.column, settings.tile_size).domain
        principal = resolve_principal(request_api_key(request)) if via == "key" else None
        state = await manager.create_session(
            dataset_id=spec.dataset_id,
            chart_config=spec,
            viewport=ViewportWindow(
                x_range=domain.as_tuple(), pixel_width=body.width_px, dpr=body.dpr
            ),
            owner_key_hash=principal.key_hash if principal else None,
            owner_embed_token=token_id,
        )
    except WebchartError as error:
        raise webchart_error_to_http(error) from error
    return EmbedSessionResponse(
        session_id=state.session_id,
        websocket_url=f"/api/v1/ws/{state.session_id}",
        domain=domain.as_tuple(),
        title=spec.title,
    )


# (chart_id, data_version, zoom, dpr) → 그 줌의 프레임 계획. y범위 계산(막대 축은 집계 필요)을
# 타일마다 반복하지 않는다.
_ZOOM_PLANS: dict[tuple[str, str, int, int], FramePlan] = {}
_MAX_ZOOM_PLANS = 1024

# 막대 축 y범위를 x 전체로 집계할 때의 줌 상한 (2^10 × 512열). 더 깊은 줌은 이 줌의 범위를 쓴다.
_MAX_PLANNING_ZOOM = 10


def _zoom_plan(chart_id: str, meta: DatasetMeta, spec: ChartSpec, zoom: int, dpr: int) -> FramePlan:
    key = (chart_id, f"{meta.data_version}:{meta.generation}", zoom, dpr)
    plan = _ZOOM_PLANS.get(key)
    if plan is None:
        lattice = lattice_for(meta, spec.x_axis.column, settings.tile_size)
        planning_zoom = min(zoom, _MAX_PLANNING_ZOOM)
        coarse = plan_frame(meta, spec, lattice.domain, planning_zoom, dpr, prefetch_radius=0)
        plan = FramePlan(lattice, [], [], coarse.y_ranges, dpr)
        if len(_ZOOM_PLANS) >= _MAX_ZOOM_PLANS:
            _ZOOM_PLANS.clear()
        _ZOOM_PLANS[key] = plan
    return plan
