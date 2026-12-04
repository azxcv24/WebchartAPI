"""실제 서버에 붙는 커넥터 통합 테스트의 공용 fixture.

서버는 docker-compose.integration.yml이 띄운다. 환경변수 WEBCHART_INTEGRATION=1일 때만
실행하고, 그 밖에는 모두 건너뛴다 (평소 `pytest tests`와 CI의 test 작업은 그대로다).

    docker compose -f docker-compose.integration.yml up -d --wait
    WEBCHART_INTEGRATION=1 pytest tests/integration -q

- 서버는 모두 127.0.0.1에 있으므로 SSRF 가드(block_private_egress)를 여기서 명시적으로
  끈다. 가드를 켠 채 검사한 IP로만 접속하는지 보는 테스트는 fake_dns fixture를 쓴다.
- 드라이버(boto3, asyncssh, clickhouse-connect 등)는 [connectors] extra라, 건너뛰는
  실행에서도 수집이 깨지지 않도록 fixture 안에서 import한다.
"""

import asyncio
import os
import socket
import urllib.request
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from webchart.config import settings
from webchart.services.ingest import common

from .harness import (
    CLICKHOUSE_DB,
    CLICKHOUSE_PORT,
    CLICKHOUSE_TABLE,
    CONNECTOR_TIMEOUT_S,
    FIXTURES_DIR,
    HTTP_PORT,
    LOOPBACK,
    PASSWORD,
    PINNED_HOST,
    S3_ACCESS_KEY,
    S3_BUCKET,
    S3_PORT,
    S3_SECRET_KEY,
    SERVER_PORTS,
    SFTP_PORT,
    USERNAME,
)

INTEGRATION_DIR = Path(__file__).resolve().parent
IS_ENABLED = os.environ.get("WEBCHART_INTEGRATION") == "1"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """이 디렉터리의 테스트에 integration 표시를 달고, 켜지 않았으면 건너뛴다."""
    skip = pytest.mark.skip(
        reason="통합 테스트: WEBCHART_INTEGRATION=1과 docker-compose.integration.yml 서버 필요"
    )
    for item in items:
        if INTEGRATION_DIR not in item.path.parents:
            continue
        item.add_marker(pytest.mark.integration)
        if not IS_ENABLED:
            item.add_marker(skip)


@pytest.fixture(scope="session", autouse=True)
def integration_servers() -> None:
    """서버가 모두 떠 있는지 먼저 확인한다. 하나라도 없으면 띄우는 방법을 알려 주고 실패한다."""
    down = []
    for name, port in SERVER_PORTS.items():
        try:
            socket.create_connection((LOOPBACK, port), timeout=2).close()
        except OSError:
            down.append(f"{name}({port})")
    if down:
        pytest.fail(
            f"통합 테스트 서버에 접속할 수 없다: {', '.join(down)}. "
            "먼저 `docker compose -f docker-compose.integration.yml up -d --wait`를 실행한다.",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def egress_guard_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """서버가 루프백에 있으므로 SSRF 가드를 끈다 (루트 conftest와 상관없이 명시적으로).

    제한 시간도 줄여, 잘못된 자격 증명이나 끊긴 연결이 멈추지 않고 실패하는지 드러낸다.
    """
    monkeypatch.setattr(settings, "block_private_egress", False)
    monkeypatch.setattr(settings, "connector_timeout", CONNECTOR_TIMEOUT_S)


@pytest.fixture(scope="session")
def sample_frame() -> pd.DataFrame:
    """서버에 올라가 있는 고정 데이터 (원본 = fixtures/sample.csv)."""
    return pd.read_csv(FIXTURES_DIR / "sample.csv")


@pytest.fixture(scope="session")
def seeded_s3() -> None:
    """MinIO에 버킷을 만들고 고정 데이터를 data/ 아래에 올린다 (이미 있으면 덮어쓴다)."""
    boto3 = pytest.importorskip("boto3")
    client = boto3.client(
        "s3",
        endpoint_url=f"http://{LOOPBACK}:{S3_PORT}",
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
        region_name="us-east-1",
    )
    existing = {bucket["Name"] for bucket in client.list_buckets().get("Buckets", [])}
    if S3_BUCKET not in existing:
        client.create_bucket(Bucket=S3_BUCKET)
    for name in ("sample.csv", "sample.parquet"):
        client.upload_file(str(FIXTURES_DIR / name), S3_BUCKET, f"data/{name}")


@pytest.fixture(scope="session")
def seeded_clickhouse(sample_frame: pd.DataFrame) -> pd.DataFrame:
    """ClickHouse에 samples 테이블을 새로 만들고 넣은 행을 돌려준다.

    ts는 2024-01-01 UTC부터 x분 간격이다 (Arrow 결과의 시간 컬럼 처리를 보려고).
    """
    clickhouse_connect = pytest.importorskip("clickhouse_connect")
    client = clickhouse_connect.get_client(
        host=LOOPBACK,
        port=CLICKHOUSE_PORT,
        username=USERNAME,
        password=PASSWORD,
        database=CLICKHOUSE_DB,
    )
    rows = sample_frame.assign(
        ts=pd.Timestamp("2024-01-01", tz="UTC") + pd.to_timedelta(sample_frame["x"], "min")
    )
    try:
        client.command(f"DROP TABLE IF EXISTS {CLICKHOUSE_TABLE}")
        client.command(
            f"CREATE TABLE {CLICKHOUSE_TABLE} ("
            " x UInt32, y Float64, label LowCardinality(String), ts DateTime64(3, 'UTC')"
            ") ENGINE = MergeTree ORDER BY x"
        )
        client.insert_df(CLICKHOUSE_TABLE, rows)
    finally:
        client.close()
    return rows


@pytest.fixture(scope="session")
def test_ca_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Caddy 내부 CA의 루트 인증서 (PINNED_HOST 인증서를 검증할 때 쓴다)."""
    path = tmp_path_factory.mktemp("ca") / "root.crt"
    with urllib.request.urlopen(f"http://{LOOPBACK}:{HTTP_PORT}/ca/root.crt", timeout=10) as resp:
        path.write_bytes(resp.read())
    return path


@pytest.fixture
def trust_test_ca(monkeypatch: pytest.MonkeyPatch, test_ca_file: Path) -> Path:
    """httpx와 urllib3(clickhouse-connect)가 테스트 CA만 신뢰하게 한다 (SSL_CERT_FILE)."""
    monkeypatch.setenv("SSL_CERT_FILE", str(test_ca_file))
    return test_ca_file


@pytest.fixture(scope="session")
def sftp_host_key() -> str:
    """SFTP 서버의 호스트 공개 키 한 줄 ("ssh-ed25519 AAAA...").

    컨테이너가 처음 뜰 때 만든 키라 미리 알 수 없어서, 검증 없이 한 번 접속해 받아 둔다.
    테스트는 이 키로 known_hosts를 만들어 호스트 키 검증을 켠 채 접속한다.
    """
    asyncssh = pytest.importorskip("asyncssh")

    async def fetch() -> str:
        async with asyncssh.connect(
            LOOPBACK,
            port=SFTP_PORT,
            username=USERNAME,
            password=PASSWORD,
            known_hosts=None,
            server_host_key_algs=["ssh-ed25519"],
        ) as conn:
            key = conn.get_server_host_key()
            return key.export_public_key("openssh").decode().strip()

    return asyncio.run(fetch())


@pytest.fixture
def known_hosts_file(tmp_path: Path, sftp_host_key: str) -> Callable[..., str]:
    """known_hosts 파일을 만들어 경로를 돌려주는 함수. key를 주면 그 키를 대신 적는다."""

    def write(*hosts: str, key: str | None = None) -> str:
        path = tmp_path / "known_hosts"
        lines = [f"[{host}]:{SFTP_PORT} {key or sftp_host_key}" for host in hosts]
        path.write_text("\n".join(lines) + "\n")
        return str(path)

    return write


@pytest.fixture
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """PINNED_HOST를 LOOPBACK으로 푸는 가짜 DNS. 이름별 조회 횟수를 센다.

    SSRF 가드를 켜고, 테스트 서버가 있는 LOOPBACK 한 곳만 공인 주소처럼 통과시킨다.
    커넥터가 가드가 검사한 IP로 접속하면 PINNED_HOST 조회는 가드의 한 번뿐이다.
    """
    lookups: dict[str, int] = {}
    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host == PINNED_HOST:
            lookups[host] = lookups.get(host, 0) + 1
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (LOOPBACK, port or 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(settings, "block_private_egress", True)
    monkeypatch.setattr(common, "_is_blocked_ip", lambda ip: ip != LOOPBACK)
    return SimpleNamespace(lookups=lookups)
