"""인터랙티브 세션 관리 API.

세션은 만든 호출자의 API 키 해시를 기록하고, 조회·종료는 같은 키로만 허용한다.
세션을 만들려면 그 데이터셋을 볼 수 있는 키(read 이상)여야 한다.
"""

from fastapi import APIRouter, Depends, HTTPException, status

from webchart.api.auth import KeySessionAccess, Principal, can_read, ensure_dataset_visible
from webchart.api.specs import resolve_visible_spec
from webchart.core.errors import WebchartError, webchart_error_to_http
from webchart.models.session import SessionCreate, SessionResponse, SessionState
from webchart.services.session import manager

router = APIRouter(prefix="/sessions", tags=["sessions"])


def _check_owner(state: SessionState, principal: Principal) -> None:
    """세션 소유 키와 다른 키로 접근하면 403을 낸다 (임베드 세션은 API로 다루지 않는다)."""
    if not KeySessionAccess(principal, None).owns(state):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "FORBIDDEN", "message": "Session belongs to another caller"},
        )


@router.post("", response_model=SessionResponse, status_code=201)
async def create_session(req: SessionCreate, principal: Principal = Depends(can_read)):
    """인터랙티브 차트 세션을 만든다. 응답의 websocket_url로 연결한다."""
    try:
        ensure_dataset_visible(req.dataset_id, principal)
        if req.chart_config.dataset_id != req.dataset_id:
            # 권한은 dataset_id로 검사하므로 명세가 다른 데이터셋을 가리키면 거절한다
            raise WebchartError("chart_config.dataset_id와 dataset_id가 다르다", "DATASET_MISMATCH")
    except WebchartError as e:
        raise webchart_error_to_http(e)
    resolved = resolve_visible_spec(req.chart_config, principal)
    try:
        state = await manager.create_session(
            dataset_id=req.dataset_id,
            chart_config=resolved.spec,
            viewport=req.viewport,
            owner_key_hash=principal.key_hash,
        )
    except WebchartError as e:
        raise webchart_error_to_http(e)

    return _response(state, resolved.notes)


@router.get("/{session_id}", response_model=SessionResponse)
async def get_session(session_id: str, principal: Principal = Depends(can_read)):
    """세션 상태를 조회한다."""
    try:
        state = await manager.get_session(session_id)
    except WebchartError as e:
        raise webchart_error_to_http(e)
    _check_owner(state, principal)
    return _response(state)


@router.delete("/{session_id}", status_code=204)
async def close_session(session_id: str, principal: Principal = Depends(can_read)):
    """세션을 닫는다."""
    try:
        state = await manager.get_session(session_id)
    except WebchartError as e:
        raise webchart_error_to_http(e)
    _check_owner(state, principal)
    try:
        await manager.close_session(session_id)
    except WebchartError as e:
        raise webchart_error_to_http(e)


def _response(state: SessionState, notes: list[str] | None = None) -> SessionResponse:
    return SessionResponse(
        session_id=state.session_id,
        dataset_id=state.dataset_id,
        websocket_url=f"/api/v1/ws/{state.session_id}",
        viewport=state.viewport,
        created_at=state.created_at,
        notes=notes or [],
    )
