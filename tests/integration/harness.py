"""커넥터 통합 테스트 도구: 서버 주소·자격 증명, 원격 소스 명세, 인제스트와 결과 확인.

서버는 docker-compose.integration.yml이 띄운다. 포트와 자격 증명은 거기 적힌 값과 같다.
고정 데이터는 fixtures/sample.csv(500행: x, y, label)와 같은 내용의 sample.parquet이다.
"""

import asyncio
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from webchart.config import settings
from webchart.infrastructure.raw_store import data_files
from webchart.models.dataset import DatasetMeta, RemoteSourceSpec
from webchart.services.ingest.base import IngestBackend
from webchart.services.ingest.clickhouse import ClickHouseIngestBackend
from webchart.services.ingest.ftp import FtpIngestBackend
from webchart.services.ingest.http import HttpIngestBackend
from webchart.services.ingest.local import LocalIngestBackend
from webchart.services.ingest.s3 import S3IngestBackend
from webchart.services.ingest.sftp import SftpIngestBackend
from webchart.services.ingest.smb import SmbIngestBackend

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

LOOPBACK = "127.0.0.1"
# 실제 DNS에는 없는 이름(.invalid). 테스트의 가짜 DNS로만 LOOPBACK으로 풀린다.
# Caddy 내부 CA가 이 이름으로 TLS 인증서를 발급한다.
PINNED_HOST = "webchart-it.invalid"

# docker-compose.integration.yml의 호스트 포트
HTTP_PORT = 29080
HTTPS_PORT = 29443
S3_PORT = 29000
FTP_PORT = 29021
SFTP_PORT = 29022
SMB_PORT = 29445
CLICKHOUSE_PORT = 29123
CLICKHOUSE_TLS_PORT = 29843  # Caddy가 TLS를 풀어 ClickHouse로 넘긴다
S3_TLS_PORT = 29943  # Caddy가 TLS를 풀어 MinIO로 넘긴다
SERVER_PORTS = {
    "http": HTTP_PORT,
    "https": HTTPS_PORT,
    "minio": S3_PORT,
    "minio-tls": S3_TLS_PORT,
    "ftp": FTP_PORT,
    "sftp": SFTP_PORT,
    "samba": SMB_PORT,
    "clickhouse": CLICKHOUSE_PORT,
    "clickhouse-tls": CLICKHOUSE_TLS_PORT,
}

USERNAME = "test"
PASSWORD = "test"
BEARER_TOKEN = "test-token"
S3_ACCESS_KEY = "webchart"
S3_SECRET_KEY = "webchart-secret"
S3_BUCKET = "webchart-it"
CLICKHOUSE_DB = "webchart"
CLICKHOUSE_TABLE = "samples"

SAMPLE_ROWS = 500
SAMPLE_CSV_BYTES = (FIXTURES_DIR / "sample.csv").stat().st_size

# 커넥터 한 번의 제한 시간. 서버가 응답하지 않을 때 멈추지 않고 실패하는지 본다.
CONNECTOR_TIMEOUT_S = 20
INGEST_DEADLINE_S = 60

# 파일 커넥터 명세 이름 (커넥터 스킴 + 인증 방식). sftp는 known_hosts 옵션을 따로 넣는다.
FILE_SOURCES = ["http", "http-basic", "http-bearer", "s3", "ftp", "sftp", "smb"]

BACKENDS: dict[str, IngestBackend] = {
    protocol: backend
    for backend in (
        LocalIngestBackend(),
        S3IngestBackend(),
        HttpIngestBackend(),
        FtpIngestBackend(),
        SftpIngestBackend(),
        SmbIngestBackend(),
        ClickHouseIngestBackend(),
    )
    for protocol in backend.supported_protocols
}


def file_spec(source: str, filename: str = "sample.csv", **overrides) -> RemoteSourceSpec:
    """고정 데이터 파일 하나를 가리키는 명세. overrides로 uri·credentials·options를 바꾼다.

    source는 FILE_SOURCES의 이름이나 https다 (https는 PINNED_HOST로 접속한다).
    """
    sources = {
        "http": {"uri": f"http://{LOOPBACK}:{HTTP_PORT}/{filename}"},
        "http-basic": {
            "uri": f"http://{LOOPBACK}:{HTTP_PORT}/basic/{filename}",
            "credentials": {"username": USERNAME, "password": PASSWORD},
        },
        "http-bearer": {
            "uri": f"http://{LOOPBACK}:{HTTP_PORT}/bearer/{filename}",
            "credentials": {"bearer": BEARER_TOKEN},
        },
        "https": {"uri": f"https://{PINNED_HOST}:{HTTPS_PORT}/{filename}"},
        "s3": {
            "uri": f"s3://{S3_BUCKET}/data/{filename}",
            "credentials": {"access_key": S3_ACCESS_KEY, "secret_key": S3_SECRET_KEY},
            "options": {"endpoint_url": f"http://{LOOPBACK}:{S3_PORT}"},
        },
        "ftp": {
            "uri": f"ftp://{LOOPBACK}:{FTP_PORT}/data/{filename}",
            "credentials": {"username": USERNAME, "password": PASSWORD},
        },
        "sftp": {
            "uri": f"sftp://{LOOPBACK}:{SFTP_PORT}/data/{filename}",
            "credentials": {"username": USERNAME, "password": PASSWORD},
        },
        "smb": {
            "uri": f"smb://{LOOPBACK}/data/{filename}",
            "credentials": {"username": USERNAME, "password": PASSWORD},
            "options": {"port": str(SMB_PORT)},
        },
    }
    fields = {**sources[source], **overrides}
    return RemoteSourceSpec(protocol=fields["uri"].split("://", 1)[0], **fields)


def with_wrong_secret(spec: RemoteSourceSpec) -> RemoteSourceSpec:
    """비밀값(비밀번호, 토큰, 비밀 키)만 틀리게 바꾼 명세."""
    credentials = dict(spec.credentials)
    for key in ("password", "bearer", "secret_key"):
        if key in credentials:
            credentials[key] = "wrong-" + credentials[key]
    return spec.model_copy(update={"credentials": credentials})


def clickhouse_spec(
    *, host: str = LOOPBACK, port: int = CLICKHOUSE_PORT, secure: bool = False, **fields
) -> RemoteSourceSpec:
    """ClickHouse 명세. fields로 credentials·options를 준다."""
    scheme = "clickhouses" if secure else "clickhouse"
    fields.setdefault("credentials", {"username": USERNAME, "password": PASSWORD})
    return RemoteSourceSpec(
        protocol=scheme, uri=f"{scheme}://{host}:{port}/{CLICKHOUSE_DB}", **fields
    )


async def ingest(spec: RemoteSourceSpec, dataset_id: str = "ds") -> DatasetMeta:
    """커넥터로 데이터셋을 만든다. INGEST_DEADLINE_S 안에 끝나지 않으면 멈춘 것으로 본다."""
    backend = BACKENDS[spec.uri.split("://", 1)[0]]
    dest = settings.data_dir / "datasets" / dataset_id
    return await asyncio.wait_for(backend.ingest_to_parquet(spec, dest), INGEST_DEADLINE_S)


def read_dataset(dataset_id: str = "ds") -> pd.DataFrame:
    """저장된 데이터셋 전체를 x 순서로 읽는다."""
    data_dir = settings.data_dir / "datasets" / dataset_id / "data"
    frame = pa.concat_tables(pq.read_table(path) for path in data_files(data_dir)).to_pandas()
    return frame.sort_values("x").reset_index(drop=True)


def assert_sample_dataset(meta: DatasetMeta, expected: pd.DataFrame, dataset_id: str = "ds"):
    """데이터셋이 고정 데이터와 행 수·컬럼·값까지 같은지 확인한다."""
    assert meta.row_count == SAMPLE_ROWS
    assert [column.name for column in meta.columns] == ["x", "y", "label"]
    stored = read_dataset(dataset_id)
    assert stored["x"].tolist() == expected["x"].tolist()
    assert stored["y"].tolist() == expected["y"].tolist()
    assert stored["label"].astype(str).tolist() == expected["label"].tolist()


def leftover_downloads() -> list[Path]:
    """uploads/에 남은 임시 다운로드 파일 (실패한 다운로드는 지워야 한다)."""
    return list((settings.data_dir / "uploads").iterdir())
