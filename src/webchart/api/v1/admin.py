"""키 관리 API (admin 역할, 운영자 키): 발급, 목록, 조회, 폐기. 그리고 지금 키 확인(/auth/me).

키 원본은 발급 응답에서만 보인다. 저장소에는 해시만 둔다 (application/api_keys.py).
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query

from webchart.api.auth import Principal, is_admin, require_principal
from webchart.application import api_keys
from webchart.core.errors import WebchartError, webchart_error_to_http
from webchart.models.auth import (
    TENANT_PATTERN,
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyInfo,
    WhoAmI,
)

router = APIRouter(prefix="/admin/keys", tags=["admin"])
auth_router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("", response_model=ApiKeyCreated, status_code=201)
async def create_key(request: ApiKeyCreate, _: Principal = Depends(is_admin)) -> ApiKeyCreated:
    """키를 발급한다. 응답의 `key`는 이번 한 번만 보이니 바로 전달·보관한다."""
    raw, record = api_keys.issue_key(request)
    info = ApiKeyInfo.of(record, datetime.now(UTC))
    return ApiKeyCreated(**info.model_dump(), key=raw)


@router.get("", response_model=list[ApiKeyInfo])
async def list_keys(
    tenant: str | None = Query(default=None, pattern=TENANT_PATTERN),
    _: Principal = Depends(is_admin),
) -> list[ApiKeyInfo]:
    """발급한 키 목록 (폐기된 키 포함). tenant로 거를 수 있다."""
    now = datetime.now(UTC)
    return [ApiKeyInfo.of(record, now) for record in api_keys.list_keys(tenant)]


@router.get("/{key_id}", response_model=ApiKeyInfo)
async def get_key(key_id: str, _: Principal = Depends(is_admin)) -> ApiKeyInfo:
    try:
        return ApiKeyInfo.of(api_keys.get_key(key_id), datetime.now(UTC))
    except WebchartError as error:
        raise webchart_error_to_http(error) from error


@router.delete("/{key_id}", status_code=204)
async def revoke_key(key_id: str, _: Principal = Depends(is_admin)) -> None:
    """키를 폐기한다. 모든 워커에서 다음 요청부터 막히고, 그 키로 연 WebSocket도 끊긴다."""
    try:
        api_keys.revoke_key(key_id)
    except WebchartError as error:
        raise webchart_error_to_http(error) from error


@auth_router.get("/me", response_model=WhoAmI)
async def who_am_i(principal: Principal = Depends(require_principal)) -> WhoAmI:
    """지금 요청한 키의 테넌트·역할·만료."""
    return WhoAmI(
        auth_enabled=api_keys.auth_enabled(),
        key_id=principal.key_id,
        tenant=principal.tenant,
        role=principal.role,
        expires_at=principal.expires_at,
    )
