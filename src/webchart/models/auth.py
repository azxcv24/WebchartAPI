"""인증 모델: 발급 API 키와 임베드 토큰 (저장 레코드 + API 경계 모델).

키와 토큰의 원본은 저장하지 않는다. 발급할 때 한 번만 돌려주고, 저장소에는 SHA-256 해시와
식별용 앞부분(prefix)만 둔다.

- 테넌트(tenant): 데이터 소유 단위. 같은 테넌트의 키들은 서로의 데이터셋을 본다.
  다른 테넌트의 데이터셋은 없는 것처럼 404다.
- 역할(role): read < write < admin. 위 역할은 아래 역할의 권한을 모두 갖는다.
"""

import re
from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field, field_validator

TENANT_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"

# 임베드를 허용할 상위 페이지 출처: scheme://host[:port], 하위 도메인 와일드카드(*.)만 허용
_ORIGIN = re.compile(r"^https?://(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9-]+)*(:\d{1,5})?$")

MAX_EXPIRY_DAYS = 3650


class KeyRole(str, Enum):
    """키 역할. 위 역할은 아래 역할의 권한을 모두 갖는다."""

    READ = "read"  # 조회, 렌더, 인터랙티브 세션
    WRITE = "write"  # + 업로드·원격 연결·행 추가·삭제·피라미드, 임베드 토큰 발급·폐기
    ADMIN = "admin"  # + 키 관리, 모든 테넌트의 데이터

    def allows(self, needed: "KeyRole") -> bool:
        return _ROLE_RANK[self] >= _ROLE_RANK[needed]


_ROLE_RANK = {KeyRole.READ: 0, KeyRole.WRITE: 1, KeyRole.ADMIN: 2}


def _is_active(expires_at: datetime | None, revoked_at: datetime | None, now: datetime) -> bool:
    return revoked_at is None and (expires_at is None or now < expires_at)


# --- 발급 API 키 -----------------------------------------------------------------------


class ApiKeyRecord(BaseModel):
    """저장소의 키 한 개. key_hash는 원본 키의 SHA-256(16진)이다."""

    key_id: str
    name: str
    tenant: str
    role: KeyRole
    prefix: str  # 키 앞부분 (목록에서 어떤 키인지 알아보는 용도, 비밀이 아니다)
    key_hash: str
    created_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    rate_limit_per_minute: int | None = None  # None이면 서버 기본값

    def is_active(self, now: datetime) -> bool:
        return _is_active(self.expires_at, self.revoked_at, now)


class ApiKeyInfo(BaseModel):
    """응답용 키 정보 (해시를 내보내지 않는다)."""

    key_id: str
    name: str
    tenant: str
    role: KeyRole
    prefix: str
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    rate_limit_per_minute: int | None
    active: bool

    @classmethod
    def of(cls, record: ApiKeyRecord, now: datetime) -> "ApiKeyInfo":
        return cls(
            **record.model_dump(exclude={"key_hash"}),
            active=record.is_active(now),
        )


class ApiKeyCreate(BaseModel):
    """키 발급 요청.

    Attributes:
        name: 사람이 알아보는 이름 (예: "acme 대시보드 서버")
        tenant: 데이터 소유 단위. 비우면 이 키만의 새 테넌트를 만든다
        role: read / write / admin
        expires_in_days: 만료까지 일 수. 비우면 만료 없음
        rate_limit_per_minute: 이 키의 분당 요청 상한. 비우면 서버 기본값
    """

    name: str = Field(min_length=1, max_length=100)
    tenant: str | None = Field(default=None, pattern=TENANT_PATTERN)
    role: KeyRole = KeyRole.WRITE
    expires_in_days: int | None = Field(default=None, ge=1, le=MAX_EXPIRY_DAYS)
    rate_limit_per_minute: int | None = Field(default=None, ge=1, le=100_000)


class ApiKeyCreated(ApiKeyInfo):
    """발급 응답. `key`는 이번 한 번만 보인다."""

    key: str


# --- 임베드 토큰 ------------------------------------------------------------------------


class EmbedTokenRecord(BaseModel):
    """저장소의 임베드 토큰 한 개. 차트 하나만 볼 수 있다.

    tenant가 None이면 운영자(모든 테넌트를 보는 키)가 만든 토큰이다.
    """

    token_id: str
    chart_id: str
    tenant: str | None
    label: str | None = None
    prefix: str
    token_hash: str
    created_at: datetime
    created_by: str  # 발급한 키의 key_id, 운영자 키면 "operator"
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    allowed_origins: list[str] = Field(default_factory=list)  # 비면 어느 사이트에나 넣을 수 있다
    interactive: bool = True  # False면 이미지·XYZ 타일만 (iframe 인터랙티브 차트는 안 된다)

    def is_active(self, now: datetime) -> bool:
        return _is_active(self.expires_at, self.revoked_at, now)


class EmbedTokenInfo(BaseModel):
    token_id: str
    chart_id: str
    tenant: str | None
    label: str | None
    prefix: str
    created_at: datetime
    created_by: str
    expires_at: datetime | None
    revoked_at: datetime | None
    allowed_origins: list[str]
    interactive: bool
    active: bool

    @classmethod
    def of(cls, record: EmbedTokenRecord, now: datetime) -> "EmbedTokenInfo":
        return cls(
            **record.model_dump(exclude={"token_hash"}),
            active=record.is_active(now),
        )


class EmbedTokenCreate(BaseModel):
    """임베드 토큰 발급 요청.

    Attributes:
        label: 어디에 넣는 토큰인지 메모 (예: "회사 홈페이지")
        expires_in_days: 만료까지 일 수 (기본 30일). null이면 만료 없음
        allowed_origins: 차트를 넣을 수 있는 페이지 출처 (예: "https://example.com",
            "https://*.example.com"). 비우면 어느 사이트에나 넣을 수 있다
        interactive: iframe 인터랙티브 차트를 허용할지. False면 이미지·타일만
    """

    label: str | None = Field(default=None, max_length=100)
    expires_in_days: int | None = Field(default=30, ge=1, le=MAX_EXPIRY_DAYS)
    allowed_origins: list[str] = Field(default_factory=list, max_length=50)
    interactive: bool = True

    @field_validator("allowed_origins")
    @classmethod
    def _normalize_origins(cls, origins: list[str]) -> list[str]:
        normalized = []
        for origin in origins:
            value = origin.strip().lower().rstrip("/")
            if not _ORIGIN.match(value):
                raise ValueError(f"출처 형식이 아니다 (예: https://example.com): {origin}")
            normalized.append(value)
        return list(dict.fromkeys(normalized))


class EmbedTokenCreated(EmbedTokenInfo):
    """발급 응답. `token`과 URL들은 이번 한 번만 보인다 (토큰 원본은 저장하지 않는다)."""

    token: str
    iframe_url: str
    image_url: str
    tile_url_template: str
    iframe_html: str  # 그대로 붙여 넣는 <iframe> 태그
    img_html: str  # 그대로 붙여 넣는 <img> 태그


class WhoAmI(BaseModel):
    """지금 요청한 키가 누구인지."""

    auth_enabled: bool
    key_id: str | None  # 운영자 키(WEBCHART_API_KEYS)나 인증이 꺼져 있으면 None
    tenant: str | None  # None이면 모든 테넌트를 본다 (운영자·admin)
    role: KeyRole
    expires_at: datetime | None = None
