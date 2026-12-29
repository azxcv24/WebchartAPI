"""임베드 토큰: 등록된 차트 하나를 API 키 없이 보여 주는 URL용 토큰.

`<img>`·`<iframe>`·CDN은 헤더를 붙일 수 없으므로 토큰을 URL 쿼리(`?token=`)에 싣는다.
토큰은 차트 하나에만 통하고, 보기만 한다 (세션의 차트 명세는 바꿀 수 없다).

- 만료(기본 30일)와 개별 폐기가 있다. 원본은 저장하지 않고 해시만 둔다.
- 허용 출처(allowed_origins): iframe 페이지는 `Content-Security-Policy: frame-ancestors`로
  브라우저가 다른 사이트에 넣지 못하게 막는다. 이미지·타일은 Origin/Referer 헤더가 오면
  비교한다 (헤더가 없는 직접 요청은 막을 수 없다: 토큰 URL을 아는 사람은 볼 수 있다).
- 이전 방식 토큰(차트 ID의 HMAC, 만료·폐기 없음)은 `embed_legacy_tokens`를 켠 때만 받는다.
"""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from webchart.application.api_keys import secret_hash
from webchart.config import settings
from webchart.core.errors import EmbedTokenNotFoundError
from webchart.infrastructure.auth_store import JsonRecordStore
from webchart.models.auth import EmbedTokenCreate, EmbedTokenRecord

TOKEN_PREFIX = "wce_"
VISIBLE_PREFIX_LENGTH = len(TOKEN_PREFIX) + 8
OPERATOR = "operator"  # 운영자 키가 만든 토큰의 created_by

_store: JsonRecordStore[EmbedTokenRecord] = JsonRecordStore("embed_tokens.json", EmbedTokenRecord)


def _now() -> datetime:
    return datetime.now(UTC)


def issue_token(
    chart_id: str, tenant: str | None, created_by: str, request: EmbedTokenCreate
) -> tuple[str, EmbedTokenRecord]:
    """차트 하나의 임베드 토큰을 만든다. 원본 토큰은 여기서만 돌려준다."""
    raw = TOKEN_PREFIX + secrets.token_urlsafe(24)
    now = _now()
    record = EmbedTokenRecord(
        token_id="emb_" + secrets.token_hex(6),
        chart_id=chart_id,
        tenant=tenant,
        label=request.label,
        prefix=raw[:VISIBLE_PREFIX_LENGTH],
        token_hash=secret_hash(raw),
        created_at=now,
        created_by=created_by,
        expires_at=(
            now + timedelta(days=request.expires_in_days) if request.expires_in_days else None
        ),
        allowed_origins=request.allowed_origins,
        interactive=request.interactive,
    )
    with _store.update() as records:
        records.append(record)
    return raw, record


def list_tokens(tenant: str | None, chart_id: str | None = None) -> list[EmbedTokenRecord]:
    """토큰 목록. tenant가 None이면 모든 테넌트(운영자용)."""
    return [
        r
        for r in _store.records()
        if (tenant is None or r.tenant == tenant) and (chart_id is None or r.chart_id == chart_id)
    ]


def get_token(token_id: str) -> EmbedTokenRecord:
    record = _store.find("token_id", token_id)
    if record is None:
        raise EmbedTokenNotFoundError(token_id)
    return record


def revoke_token(token_id: str) -> EmbedTokenRecord:
    """토큰을 폐기한다. 그 토큰으로 열린 iframe의 WebSocket도 다음 메시지에서 끊긴다."""
    with _store.update() as records:
        index = next((i for i, r in enumerate(records) if r.token_id == token_id), None)
        if index is None:
            raise EmbedTokenNotFoundError(token_id)
        if records[index].revoked_at is None:
            records[index] = records[index].model_copy(update={"revoked_at": _now()})
        return records[index]


def find_grant(chart_id: str, raw: str | None) -> EmbedTokenRecord | None:
    """이 차트에 쓸 수 있는 유효한 토큰 레코드 (폐기·만료·다른 차트면 None)."""
    if not raw or not raw.startswith(TOKEN_PREFIX):
        return None
    record = _store.find("token_hash", secret_hash(raw))
    if record is None or record.chart_id != chart_id or not record.is_active(_now()):
        return None
    return record


def find_active_token(raw: str) -> EmbedTokenRecord | None:
    """원본 토큰 → 유효한 레코드 (차트를 가리지 않는다. WebSocket은 세션의 소유자로 확인한다)."""
    if not raw.startswith(TOKEN_PREFIX):
        return None
    record = _store.find("token_hash", secret_hash(raw))
    if record is None or not record.is_active(_now()):
        return None
    return record


def is_still_active(token_id: str) -> bool:
    """열린 세션을 계속 둘지 (그 사이 폐기·만료됐는지)."""
    record = _store.find("token_id", token_id)
    return record is not None and record.is_active(_now())


def origin_allowed(record: EmbedTokenRecord, origin: str | None) -> bool:
    """요청 출처가 허용 목록에 있는지. 목록이 비었거나 출처를 모르면(헤더 없음) 허용한다."""
    if not record.allowed_origins or origin is None:
        return True
    return any(_origin_matches(pattern, origin) for pattern in record.allowed_origins)


def request_origin(origin_header: str | None, referer_header: str | None) -> str | None:
    """Origin 헤더, 없으면 Referer의 scheme://host[:port]."""
    if origin_header and origin_header != "null":
        return origin_header.lower().rstrip("/")
    if referer_header:
        parts = urlsplit(referer_header)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}".lower()
    return None


def frame_ancestors(record: EmbedTokenRecord | None) -> str:
    """iframe 페이지의 CSP frame-ancestors 값."""
    if record is None or not record.allowed_origins:
        return "*"
    return " ".join(record.allowed_origins)


def _origin_matches(pattern: str, origin: str) -> bool:
    if "://*." not in pattern:
        return origin == pattern
    scheme, host_pattern = pattern.split("://*.", 1)
    if not origin.startswith(f"{scheme}://"):
        return False
    host = origin[len(scheme) + 3 :]
    return host.endswith("." + host_pattern)


# --- 이전 방식 토큰 (v0.3까지) ----------------------------------------------------------


def legacy_token(chart_id: str) -> str | None:
    """이전 방식 토큰: 차트 ID의 HMAC. 만료·폐기가 없어 기본으로 끈다."""
    if not settings.embed_legacy_tokens:
        return None
    secret = _legacy_secret()
    if secret is None:
        return None
    return hmac.new(secret, chart_id.encode(), hashlib.sha256).hexdigest()[:32]


def is_legacy_token(chart_id: str, raw: str | None) -> bool:
    expected = legacy_token(chart_id)
    return expected is not None and raw is not None and hmac.compare_digest(expected, raw)


def _legacy_secret() -> bytes | None:
    if settings.embed_secret:
        return settings.embed_secret.encode()
    if settings.api_keys:
        return hashlib.sha256("\n".join(sorted(settings.api_keys)).encode()).digest()
    return None
