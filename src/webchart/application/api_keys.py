"""API 키 발급·조회·폐기와 요청 키 확인.

키 종류
- 운영자 키: 환경 변수 `WEBCHART_API_KEYS`. 모든 테넌트의 데이터를 보고 키를 관리한다.
- 발급 키: 이 모듈이 만든다 (`/api/v1/admin/keys` 또는 `python -m webchart.cli keys create`).
  테넌트 하나에 속하고 역할(read/write/admin)과 만료가 있다.

인증을 켜는 조건: 운영자 키가 있거나, 키를 한 번이라도 발급했다(키 파일이 있다).
모든 키를 폐기해도 인증은 켜진 채다 (닫힌 쪽으로 둔다). 끄려면 키 파일을 직접 지운다.
"""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

from webchart.config import settings
from webchart.core.errors import ApiKeyNotFoundError
from webchart.infrastructure.auth_store import JsonRecordStore
from webchart.models.auth import ApiKeyCreate, ApiKeyRecord

KEY_PREFIX = "wck_"
# 목록에서 키를 알아보는 앞부분 길이 (접두사 포함). 비밀 부분이 32바이트(43자)라
# 앞 8자는 보여도 된다
VISIBLE_PREFIX_LENGTH = len(KEY_PREFIX) + 8

_store: JsonRecordStore[ApiKeyRecord] = JsonRecordStore("api_keys.json", ApiKeyRecord)


def _now() -> datetime:
    return datetime.now(UTC)


def secret_hash(raw: str) -> str:
    """키·토큰 원본의 SHA-256 (16진). 원본은 엔트로피가 충분해(256비트) 느린 해시가 필요 없다."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def auth_enabled() -> bool:
    return bool(settings.api_keys) or _store.exists()


def is_operator_key(raw: str) -> bool:
    """환경 변수의 운영자 키인지. 타이밍 공격을 막으려고 hmac.compare_digest로 비교한다."""
    return any(hmac.compare_digest(raw, key) for key in settings.api_keys)


def find_active_key(raw: str) -> ApiKeyRecord | None:
    """원본 키에 해당하는 유효한(폐기·만료되지 않은) 발급 키."""
    if not raw.startswith(KEY_PREFIX):
        return None
    record = _store.find("key_hash", secret_hash(raw))
    if record is None or not record.is_active(_now()):
        return None
    return record


def issue_key(request: ApiKeyCreate) -> tuple[str, ApiKeyRecord]:
    """새 키를 만든다. 원본 키는 여기서만 돌려주고 저장하지 않는다."""
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    key_id = "key_" + secrets.token_hex(6)
    now = _now()
    record = ApiKeyRecord(
        key_id=key_id,
        name=request.name,
        tenant=request.tenant or key_id,
        role=request.role,
        prefix=raw[:VISIBLE_PREFIX_LENGTH],
        key_hash=secret_hash(raw),
        created_at=now,
        expires_at=(
            now + timedelta(days=request.expires_in_days) if request.expires_in_days else None
        ),
        rate_limit_per_minute=request.rate_limit_per_minute,
    )
    with _store.update() as records:
        records.append(record)
    return raw, record


def list_keys(tenant: str | None = None) -> list[ApiKeyRecord]:
    """발급 키 목록 (만든 순서). tenant를 주면 그 테넌트의 키만."""
    return [r for r in _store.records() if tenant is None or r.tenant == tenant]


def get_key(key_id: str) -> ApiKeyRecord:
    record = _store.find("key_id", key_id)
    if record is None:
        raise ApiKeyNotFoundError(key_id)
    return record


def revoke_key(key_id: str) -> ApiKeyRecord:
    """키를 폐기한다. 기록은 남긴다 (언제 폐기했는지). 이미 폐기된 키는 그대로 돌려준다."""
    with _store.update() as records:
        index = next((i for i, r in enumerate(records) if r.key_id == key_id), None)
        if index is None:
            raise ApiKeyNotFoundError(key_id)  # 블록 안에서 나가므로 아무것도 쓰지 않는다
        if records[index].revoked_at is None:
            records[index] = records[index].model_copy(update={"revoked_at": _now()})
        return records[index]
