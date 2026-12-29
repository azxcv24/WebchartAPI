"""레퍼런스 웹 뷰어 (계획 문서 5장, 3.3): /viewer, 그리고 iframe 임베드 페이지 /embed/{chart_id}.

정적 파일(viewer.html, embed.html, webchart.js, embed.js)을 내준다. 데이터 API를 호출할 때 뷰어는
사용자가 입력한 API 키를, 임베드 페이지는 URL의 임베드 토큰을 붙이므로, 이 경로들은 데이터를
직접 내주지 않는다.
"""

import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from webchart.api.auth import request_api_key, resolve_principal
from webchart.application.chart_registry import load_chart
from webchart.application.embed_tokens import find_grant, frame_ancestors
from webchart.core.errors import WebchartError
from webchart.services.data import access

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

router = APIRouter(tags=["viewer"], include_in_schema=False)


@router.get("/viewer")
async def viewer_redirect() -> RedirectResponse:
    # 상대 경로 import("./webchart.js")가 /viewer/ 아래를 가리키도록 끝에 /를 붙인다
    return RedirectResponse("/viewer/")


@router.get("/viewer/")
async def viewer_page() -> FileResponse:
    return FileResponse(WEB_DIR / "viewer.html", media_type="text/html")


@router.get("/viewer/webchart.js")
async def viewer_script() -> FileResponse:
    return FileResponse(WEB_DIR / "webchart.js", media_type="text/javascript")


@router.get("/viewer/embed.js")
async def embed_script() -> FileResponse:
    return FileResponse(WEB_DIR / "embed.js", media_type="text/javascript")


@router.get("/embed/{chart_id}")
async def embed_page(request: Request, chart_id: str, token: str | None = None) -> Response:
    """iframe으로 넣는 인터랙티브 차트 페이지.

    토큰의 허용 출처로 `frame-ancestors`를 정해, 브라우저가 허용되지 않은 사이트 안에서는 이
    페이지를 그리지 않게 한다. 토큰이 URL에 있으므로 Referer로 새지 않게 no-referrer다.
    """
    grant = find_grant(chart_id, token)
    allowed = grant is not None and grant.interactive
    if not allowed:
        # 토큰 없이 열 수 있는 경우: 인증이 꺼져 있거나, 그 데이터셋을 보는 API 키 헤더
        try:
            spec = load_chart(chart_id)
            principal = resolve_principal(request_api_key(request))
            allowed = principal is not None and principal.can_see(
                access.dataset_owner(spec.dataset_id)
            )
        except WebchartError:
            allowed = False
    headers = _embed_headers(request, frame_ancestors(grant))
    if not allowed:
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><p>차트를 볼 수 없다: 임베드 토큰이 없거나 "
            "만료·폐기됐다.</p>",
            status_code=401,
            headers=headers,
        )
    return FileResponse(WEB_DIR / "embed.html", media_type="text/html", headers=headers)


# Host 헤더를 CSP에 넣기 전에 거른다 (호스트 이름·IPv6·포트 문자만)
_HOST = re.compile(r"^[A-Za-z0-9.\-\[\]:]{1,255}$")


def _embed_headers(request: Request, ancestors: str) -> dict[str, str]:
    host = request.headers.get("host", "")
    websocket_sources = f" ws://{host} wss://{host}" if _HOST.match(host) else ""
    csp = "; ".join(
        [
            "default-src 'none'",
            "script-src 'self'",
            f"connect-src 'self'{websocket_sources}",
            "img-src 'self' blob: data:",
            "style-src 'self' 'unsafe-inline'",
            "base-uri 'none'",
            "form-action 'none'",
            f"frame-ancestors {ancestors}",
        ]
    )
    return {
        "Content-Security-Policy": csp,
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
