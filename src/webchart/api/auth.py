"""HTTP·WebSocket 인증과 권한: 요청의 API 키 → Principal(누가, 어느 테넌트, 어떤 역할).

- 운영자 키(`WEBCHART_API_KEYS`)와 admin 역할 발급 키는 모든 테넌트의 데이터를 본다.
- read/write 발급 키는 자기 테넌트의 데이터셋만 본다. 남의 데이터셋은 없는 것처럼 404다
  (있는지조차 알려 주지 않는다).
- 인증이 꺼져 있으면(운영자 키도 발급 키도 없음, 개발 모드) 모든 요청이 운영자다.
"""

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from fastapi import Depends, HTTPException, Request, status
from starlette.websockets import WebSocket

from webchart.application.api_keys import (
    auth_enabled,
    find_active_key,
    is_operator_key,
    secret_hash,
)
from webchart.application.embed_tokens import is_still_active
from webchart.config import settings
from webchart.core.errors import DatasetNotFoundError
from webchart.models.auth import KeyRole
from webchart.models.dataset import DatasetMeta
from webchart.models.session import SessionState
from webchart.services.data import access

OPERATOR_ACTOR = "operator"


@dataclass(frozen=True, slots=True)
class Principal:
    """인증된 호출자.

    Attributes:
        key_id: 발급 키 ID. 운영자 키나 인증이 꺼져 있으면 None
        tenant: 데이터 소유 단위. None이면 모든 테넌트를 본다 (운영자, admin)
        role: 할 수 있는 일
        key_hash: 원본 키의 SHA-256. 세션 소유자를 기록할 때 쓴다 (인증이 꺼져 있으면 None)
    """

    key_id: str | None
    tenant: str | None
    role: KeyRole
    key_hash: str | None
    rate_limit_per_minute: int | None = None
    expires_at: datetime | None = None

    @property
    def sees_all(self) -> bool:
        return self.tenant is None

    @property
    def actor(self) -> str:
        """기록용 이름: 발급 키면 key_id, 아니면 operator."""
        return self.key_id or OPERATOR_ACTOR

    def can_see(self, owner: str | None) -> bool:
        """소유 테넌트가 owner인 데이터를 볼 수 있는지. 소유자 기록이 없으면 운영자만 본다."""
        return self.tenant is None or owner == self.tenant


# 인증이 꺼진 개발 모드의 호출자
OPEN_PRINCIPAL = Principal(key_id=None, tenant=None, role=KeyRole.ADMIN, key_hash=None)


def hash_api_key(key: str | None) -> str | None:
    """키의 SHA-256 해시. 원본 키를 보관하지 않고 저장·비교하기 위해 쓴다."""
    if not key:
        return None
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def resolve_principal(raw_key: str | None) -> Principal | None:
    """원본 키 → Principal. 키가 없거나 틀렸거나 폐기·만료됐으면 None."""
    if not auth_enabled():
        return OPEN_PRINCIPAL
    if not raw_key:
        return None
    if is_operator_key(raw_key):
        return Principal(None, None, KeyRole.ADMIN, secret_hash(raw_key))
    record = find_active_key(raw_key)
    if record is None:
        return None
    return Principal(
        key_id=record.key_id,
        tenant=None if record.role == KeyRole.ADMIN else record.tenant,
        role=record.role,
        key_hash=secret_hash(raw_key),
        rate_limit_per_minute=record.rate_limit_per_minute,
        expires_at=record.expires_at,
    )


def key_is_valid(candidate: str | None) -> bool:
    """키가 유효한지 (인증이 꺼져 있으면 항상 참)."""
    return resolve_principal(candidate) is not None


def request_api_key(request: Request) -> str | None:
    return request.headers.get(settings.api_key_header)


def ws_api_key(websocket: WebSocket) -> str | None:
    """WebSocket 요청에서 키를 꺼낸다. 헤더가 우선이고, 없으면 `api_key` 쿼리 파라미터다."""
    return websocket.headers.get(settings.api_key_header.lower()) or websocket.query_params.get(
        "api_key"
    )


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "UNAUTHORIZED", "message": "Invalid or missing API key"},
        headers={"WWW-Authenticate": f'ApiKey realm="{settings.api_key_header}"'},
    )


async def require_principal(request: Request) -> Principal:
    """HTTP 라우트용 의존성: 유효한 키가 없으면 401. 같은 요청 안에서는 한 번만 계산된다."""
    principal = resolve_principal(request_api_key(request))
    if principal is None:
        raise _unauthorized()
    return principal


def require_role(role: KeyRole) -> Callable[..., Awaitable[Principal]]:
    """역할이 모자라면 403을 내는 의존성을 만든다."""

    async def dependency(principal: Principal = Depends(require_principal)) -> Principal:
        if not principal.role.allows(role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "FORBIDDEN",
                    "message": (
                        f"이 일에는 {role.value} 이상의 역할이 필요하다 "
                        f"(이 키: {principal.role.value})"
                    ),
                },
            )
        return principal

    return dependency


# 라우트에서 쓰는 이름 (Depends 기본값으로 쓰려면 모듈 수준 객체여야 한다)
can_read = require_role(KeyRole.READ)
can_write = require_role(KeyRole.WRITE)
is_admin = require_role(KeyRole.ADMIN)


def visible_dataset(dataset_id: str, principal: Principal) -> DatasetMeta:
    """principal이 볼 수 있는 데이터셋의 메타데이터. 남의 것이면 없는 것과 같다(404)."""
    if not principal.can_see(access.dataset_owner(dataset_id)):
        raise DatasetNotFoundError(dataset_id)
    return access.get_dataset_meta(dataset_id)


def ensure_dataset_visible(dataset_id: str, principal: Principal) -> None:
    if not principal.can_see(access.dataset_owner(dataset_id)):
        raise DatasetNotFoundError(dataset_id)
    if not access.dataset_exists(dataset_id):
        raise DatasetNotFoundError(dataset_id)


# --- WebSocket 접속 권한 ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class KeySessionAccess:
    """API 키로 연 WebSocket. 세션을 만든 키와 같은 키여야 하고, 키가 폐기되면 끊는다."""

    principal: Principal
    raw_key: str | None

    def owns(self, state: SessionState) -> bool:
        if state.owner_embed_token is not None:
            return False
        if state.owner_key_hash is None:
            return self.principal.sees_all  # 소유자 기록이 없는 세션은 운영자만
        return state.owner_key_hash == self.principal.key_hash

    def is_valid(self) -> bool:
        return resolve_principal(self.raw_key) is not None


@dataclass(frozen=True, slots=True)
class EmbedSessionAccess:
    """임베드 토큰으로 연 WebSocket. 그 토큰으로 만든 세션만 열고, 토큰이 폐기·만료되면 끊는다."""

    token_id: str

    def owns(self, state: SessionState) -> bool:
        return state.owner_embed_token == self.token_id

    def is_valid(self) -> bool:
        return is_still_active(self.token_id)
