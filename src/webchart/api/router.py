"""`/api/v1` 아래 라우터를 하나로 묶는다."""

from fastapi import APIRouter, Depends

from webchart.api.auth import require_principal
from webchart.api.v1 import admin, charts, datasets, sessions, ws

# HTTP 라우트는 API 키 의존성을 공유한다 (역할은 라우트마다 검사한다). 브라우저 WebSocket은
# 헤더를 붙이기 어려워서 WebSocket 라우트는 자체 검사(api/v1/ws.py)를 쓴다.
api_router = APIRouter(prefix="/api/v1")
http_router = APIRouter(dependencies=[Depends(require_principal)])

http_router.include_router(datasets.router)
http_router.include_router(charts.router)
http_router.include_router(charts.embed_tokens_router)
http_router.include_router(sessions.router)
http_router.include_router(admin.router)
http_router.include_router(admin.auth_router)

api_router.include_router(http_router)
api_router.include_router(ws.router)
# 임베드 이미지·XYZ 타일·iframe 세션: 헤더 키 또는 임베드 토큰으로 인증한다
# (<img>·CDN은 헤더를 못 붙인다)
api_router.include_router(charts.embed_router)
