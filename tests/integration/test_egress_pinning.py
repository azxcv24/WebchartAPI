"""SSRF 가드를 켠 채 실제 서버에 붙어, 커넥터가 가드가 검사한 IP로만 접속하는지 본다.

다른 모듈은 서버가 루프백에 있어 가드를 끄고(conftest의 egress_guard_off) 돌린다.
여기서는 다시 켠다.

- 기본 동작: 가드를 켜면 루프백 서버는 모든 커넥터에서 거부된다.
- 주소 고정(fake_dns): PINNED_HOST(실제 DNS에 없는 이름)를 가짜 DNS로 LOOPBACK에 묶고
  그 주소만 통과시킨다. 이름 조회가 가드의 한 번뿐이면 커넥터가 DNS를 다시 풀지 않은
  것이다(DNS 리바인딩 방지). 그래도 원래 이름은 HTTP Host 헤더, TLS SNI·인증서 검사,
  SSH known_hosts 조회, S3 SigV4 서명(Host), SMB 인증 대상 이름(cifs/<이름>)과 UNC 경로에
  그대로 쓰여야 서버가 이름으로 접속한 것과 같게 본다.
"""

import re

import pytest

from webchart.config import settings
from webchart.core.errors import ConnectorError

from .harness import (
    CLICKHOUSE_TABLE,
    CLICKHOUSE_TLS_PORT,
    FILE_SOURCES,
    FTP_PORT,
    HTTP_PORT,
    PINNED_HOST,
    S3_BUCKET,
    S3_PORT,
    S3_TLS_PORT,
    SAMPLE_ROWS,
    SFTP_PORT,
    assert_sample_dataset,
    clickhouse_spec,
    file_spec,
    ingest,
    with_wrong_secret,
)


@pytest.mark.parametrize("source", [*FILE_SOURCES, "clickhouse"])
async def test_guard_refuses_loopback_servers(monkeypatch, source):
    monkeypatch.setattr(settings, "block_private_egress", True)
    if source == "clickhouse":
        spec = clickhouse_spec(options={"table": CLICKHOUSE_TABLE})
    else:
        spec = file_spec(source)

    with pytest.raises(ConnectorError, match="Refusing to fetch from private/loopback"):
        await ingest(spec)


async def test_http_sends_original_host_header(fake_dns, sample_frame):
    """/vhost/는 Host가 PINNED_HOST일 때만 파일을 준다 (IP로 접속해도 이름은 그대로)."""
    spec = file_spec("http", uri=f"http://{PINNED_HOST}:{HTTP_PORT}/vhost/sample.csv")

    meta = await ingest(spec)

    assert_sample_dataset(meta, sample_frame)
    assert fake_dns.lookups == {PINNED_HOST: 1}


async def test_https_verifies_certificate_for_original_name(fake_dns, trust_test_ca, sample_frame):
    """IP로 접속하지만 SNI와 인증서 검사는 이름으로 한다 (서버는 이름 SNI에만 인증서를 준다)."""
    meta = await ingest(file_spec("https"))

    assert_sample_dataset(meta, sample_frame)
    assert fake_dns.lookups == {PINNED_HOST: 1}


async def test_https_rejects_untrusted_certificate(fake_dns, monkeypatch):
    """테스트 CA를 신뢰하지 않으면 인증서 검사에서 실패한다 (검사를 건너뛰지 않는다)."""
    certifi = pytest.importorskip("certifi")
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())

    with pytest.raises(ConnectorError, match="HTTP download failed"):
        await ingest(file_spec("https"))


async def test_ftp_connects_to_checked_address(fake_dns, sample_frame):
    spec = file_spec("ftp", uri=f"ftp://{PINNED_HOST}:{FTP_PORT}/data/sample.csv")

    meta = await ingest(spec)

    assert_sample_dataset(meta, sample_frame)
    assert fake_dns.lookups == {PINNED_HOST: 1}


async def test_sftp_checks_host_key_under_original_name(fake_dns, known_hosts_file, sample_frame):
    """known_hosts에는 이름으로만 적혀 있다. IP로 접속해도 이름(host_key_alias)으로 검증한다."""
    spec = file_spec(
        "sftp",
        uri=f"sftp://{PINNED_HOST}:{SFTP_PORT}/data/sample.csv",
        options={"known_hosts": known_hosts_file(PINNED_HOST)},
    )

    meta = await ingest(spec)

    assert_sample_dataset(meta, sample_frame)
    assert fake_dns.lookups == {PINNED_HOST: 1}


async def test_clickhouse_tls_uses_original_name(fake_dns, trust_test_ca, seeded_clickhouse):
    """clickhouses://도 IP로 접속하고 SNI·인증서 검사는 이름(server_host_name)으로 한다."""
    spec = clickhouse_spec(
        host=PINNED_HOST,
        port=CLICKHOUSE_TLS_PORT,
        secure=True,
        options={"table": CLICKHOUSE_TABLE},
    )

    meta = await ingest(spec)

    assert meta.row_count == SAMPLE_ROWS
    assert fake_dns.lookups == {PINNED_HOST: 1}


async def test_s3_endpoint_signs_for_original_name(fake_dns, seeded_s3, sample_frame):
    """MinIO는 SigV4 서명을 받은 Host로 다시 계산한다. IP로 접속해도 Host가 원래 이름이라 맞는다."""
    spec = file_spec("s3", options={"endpoint_url": f"http://{PINNED_HOST}:{S3_PORT}"})

    meta = await ingest(spec)

    assert_sample_dataset(meta, sample_frame)
    assert fake_dns.lookups == {PINNED_HOST: 1}


async def test_s3_https_endpoint_verifies_certificate_for_original_name(
    fake_dns, seeded_s3, test_ca_file, monkeypatch, sample_frame
):
    """https 엔드포인트도 IP로 접속하고 SNI·인증서 검사는 이름으로 한다 (CA는 AWS_CA_BUNDLE)."""
    monkeypatch.setenv("AWS_CA_BUNDLE", str(test_ca_file))
    spec = file_spec("s3", options={"endpoint_url": f"https://{PINNED_HOST}:{S3_TLS_PORT}"})

    meta = await ingest(spec)

    assert_sample_dataset(meta, sample_frame)
    assert fake_dns.lookups == {PINNED_HOST: 1}


async def test_s3_https_endpoint_rejects_untrusted_certificate(fake_dns, seeded_s3, monkeypatch):
    """테스트 CA를 신뢰하지 않으면(기본 certifi) 인증서 검사에서 실패한다."""
    monkeypatch.delenv("AWS_CA_BUNDLE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")  # botocore가 SSL 오류를 재시도하지 않게
    spec = file_spec("s3", options={"endpoint_url": f"https://{PINNED_HOST}:{S3_TLS_PORT}"})

    with pytest.raises(ConnectorError, match="SSL validation failed"):
        await ingest(spec)


async def test_s3_virtual_style_checks_bucket_host(fake_dns, seeded_s3):
    """virtual 주소 방식은 bucket.이름으로 접속한다. 그 이름도 가드가 검사해 막는다."""
    bucket_host = f"{S3_BUCKET}.{PINNED_HOST}"
    spec = file_spec(
        "s3",
        options={
            "endpoint_url": f"http://{PINNED_HOST}:{S3_PORT}",
            "addressing_style": "virtual",
        },
    )

    # 가짜 DNS는 PINNED_HOST만 안다. bucket.PINNED_HOST는 실제 DNS에서 .invalid라 풀리지 않는다
    with pytest.raises(ConnectorError, match=re.escape(f"Cannot resolve host '{bucket_host}'")):
        await ingest(spec)
    assert fake_dns.lookups == {PINNED_HOST: 1}


@pytest.fixture
def smb_auth_targets(monkeypatch) -> list[str]:
    """SMB 세션 인증(SPNEGO)에 넘긴 대상 호스트 이름 (SPN cifs/<이름>).

    negotiate는 안쪽 방식(NTLM 등)의 문맥을 다시 spnego.client로 만들어 이름이 여러 번 남는다.
    """
    spnego = pytest.importorskip("spnego")
    targets: list[str] = []
    real_client = spnego.client

    def client(*args, **kwargs):
        targets.append(kwargs.get("hostname"))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(spnego, "client", client)
    return targets


async def test_smb_connects_to_checked_address(fake_dns, smb_auth_targets, sample_frame):
    """TCP는 검사한 IP로 열고, 인증 대상 이름과 UNC 경로는 원래 이름을 쓴다."""
    spec = file_spec("smb", uri=f"smb://{PINNED_HOST}/data/sample.csv")

    meta = await ingest(spec)

    assert_sample_dataset(meta, sample_frame)
    assert fake_dns.lookups == {PINNED_HOST: 1}
    assert smb_auth_targets and set(smb_auth_targets) == {PINNED_HOST}


async def test_smb_pinned_session_checks_password(fake_dns):
    """미리 여는 고정 세션도 요청의 자격 증명으로 인증한다 (틀린 비밀번호는 거부)."""
    spec = with_wrong_secret(file_spec("smb", uri=f"smb://{PINNED_HOST}/data/sample.csv"))

    with pytest.raises(ConnectorError, match="SMB download failed"):
        await ingest(spec)
