"""SSRF 가드를 켠 채 실제 서버에 붙어, 커넥터가 가드가 검사한 IP로만 접속하는지 본다.

다른 모듈은 서버가 루프백에 있어 가드를 끄고(conftest의 egress_guard_off) 돌린다.
여기서는 다시 켠다.

- 기본 동작: 가드를 켜면 루프백 서버는 모든 커넥터에서 거부된다.
- 주소 고정(fake_dns): PINNED_HOST(실제 DNS에 없는 이름)를 가짜 DNS로 LOOPBACK에 묶고
  그 주소만 통과시킨다. 이름 조회가 가드의 한 번뿐이면 커넥터가 DNS를 다시 풀지 않은
  것이다(DNS 리바인딩 방지). 그래도 원래 이름은 HTTP Host 헤더, TLS SNI·인증서 검사,
  SSH known_hosts 조회에 그대로 쓰여야 서버가 이름으로 접속한 것과 같게 본다.
  S3 사용자 엔드포인트와 SMB는 라이브러리 구조상 다시 풀기 때문에 여기서 다루지 않는다.
"""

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
    SAMPLE_ROWS,
    SFTP_PORT,
    assert_sample_dataset,
    clickhouse_spec,
    file_spec,
    ingest,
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
