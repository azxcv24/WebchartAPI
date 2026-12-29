"""인터랙티브 차트 세션의 WebSocket 엔드포인트.

접속 방법은 둘이다.
- API 키 (`X-API-Key` 헤더 또는 `api_key` 쿼리): 그 키로 만든 세션만 연다.
- 임베드 토큰 (`embed_token` 쿼리): 그 토큰으로 만든 iframe 세션만 연다 (보기 전용).
키·토큰이 폐기·만료되면 열린 연결도 다음 메시지에서 끊는다 (services/session/stream.py).
"""

from fastapi import APIRouter
from starlette.websockets import WebSocket

from webchart.api.auth import EmbedSessionAccess, KeySessionAccess, resolve_principal, ws_api_key
from webchart.application.embed_tokens import find_active_token
from webchart.services.session.stream import CLOSE_UNAUTHORIZED, handle_ws_session

router = APIRouter(tags=["websocket"])


@router.websocket("/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str):
    """세션의 실시간 차트 인터랙션 채널. 프로토콜은 services/session/stream.py가 처리한다."""
    embed_token = websocket.query_params.get("embed_token")
    if embed_token:
        record = find_active_token(embed_token)
        access = EmbedSessionAccess(record.token_id) if record is not None else None
    else:
        raw_key = ws_api_key(websocket)
        principal = resolve_principal(raw_key)
        access = KeySessionAccess(principal, raw_key) if principal is not None else None
    if access is None:
        await websocket.close(code=CLOSE_UNAUTHORIZED, reason="invalid api key or embed token")
        return
    await handle_ws_session(websocket, session_id, access)
