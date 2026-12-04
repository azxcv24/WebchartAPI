"""파일 커넥터(HTTP, S3, FTP, SFTP, SMB)를 실제 서버에 붙여 끝까지 돌려 본다.

내려받기 → Parquet 변환 → 저장된 값 비교까지 확인하고, 크기 상한·잘못된 자격 증명·
없는 파일이 멈추지 않고 깔끔한 WebchartError로 끝나는지 본다.
"""

import time
from collections.abc import Callable

import pandas as pd
import pytest

from webchart.config import settings
from webchart.core.errors import ConnectorError, FileTooLargeError
from webchart.models.dataset import RemoteSourceSpec
from webchart.services.ingest import common, ftp, s3, sftp

from .harness import (
    CONNECTOR_TIMEOUT_S,
    FILE_SOURCES,
    FIXTURES_DIR,
    HTTP_PORT,
    LOOPBACK,
    PASSWORD,
    SAMPLE_CSV_BYTES,
    SFTP_PORT,
    SMB_PORT,
    USERNAME,
    assert_sample_dataset,
    file_spec,
    ingest,
    leftover_downloads,
    with_wrong_secret,
)

# 받기 전에 원격이 알려 준 크기로 먼저 거르는 커넥터 (나머지는 받으면서 센다)
PRECHECKED_SOURCES = {"s3", "ftp", "sftp"}
CONNECTORS = ["http", "s3", "ftp", "sftp", "smb"]
AUTHENTICATED_SOURCES = ["http-basic", "http-bearer", "s3", "ftp", "sftp", "smb"]


@pytest.fixture
def make_spec(seeded_s3, known_hosts_file) -> Callable[..., RemoteSourceSpec]:
    """FILE_SOURCES 이름으로 명세를 만든다. SFTP는 호스트 키 검증을 켠 known_hosts를 쓴다."""

    def make(source: str, filename: str = "sample.csv", **overrides) -> RemoteSourceSpec:
        if source == "sftp" and "options" not in overrides:
            overrides["options"] = {"known_hosts": known_hosts_file(LOOPBACK)}
        return file_spec(source, filename, **overrides)

    return make


@pytest.fixture
def small_limit(monkeypatch: pytest.MonkeyPatch) -> int:
    """다운로드 상한을 고정 CSV 크기의 절반으로 줄인다."""
    limit = SAMPLE_CSV_BYTES // 2
    monkeypatch.setattr(settings, "max_upload_size", limit)
    return limit


@pytest.fixture
def write_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """CappedDownload.write가 받은 조각 크기 기록 (실제로 내려받기 시작했는지 본다)."""
    calls: list[int] = []
    original = common.CappedDownload.write

    def spy(self, block: bytes) -> None:
        calls.append(len(block))
        original(self, block)

    monkeypatch.setattr(common.CappedDownload, "write", spy)
    return calls


@pytest.mark.parametrize("filename", ["sample.csv", "sample.parquet"])
@pytest.mark.parametrize("source", FILE_SOURCES)
async def test_downloads_and_stores_the_same_rows(make_spec, sample_frame, source, filename):
    meta = await ingest(make_spec(source, filename))

    assert meta.source_format == filename.rsplit(".", 1)[1]
    assert_sample_dataset(meta, sample_frame)
    assert leftover_downloads() == []  # 변환이 끝나면 임시 파일을 지운다


async def test_http_follows_same_origin_redirect(make_spec, sample_frame):
    spec = make_spec("http", uri=f"http://{LOOPBACK}:{HTTP_PORT}/redirect/sample.csv")
    meta = await ingest(spec)
    assert_sample_dataset(meta, sample_frame)


@pytest.mark.parametrize("source", CONNECTORS)
async def test_size_cap_stops_download(make_spec, small_limit, write_calls, source):
    with pytest.raises(FileTooLargeError) as error:
        await ingest(make_spec(source))

    if source in PRECHECKED_SOURCES:
        # 서버가 알려 준 크기로 받기 전에 거른다 (한 바이트도 쓰지 않는다)
        assert f"File size {SAMPLE_CSV_BYTES} exceeds maximum {small_limit}" in str(error.value)
        assert write_calls == []
    else:
        assert write_calls, "streamed connectors count bytes while downloading"
    assert leftover_downloads() == []
    assert not (settings.data_dir / "datasets" / "ds").exists()


@pytest.mark.parametrize("source", sorted(PRECHECKED_SOURCES))
async def test_size_cap_holds_when_server_hides_size(
    make_spec, small_limit, write_calls, monkeypatch, source
):
    """원격이 크기를 알려 주지 않거나 속여도 받은 양으로 끊는다 (실제 전송 도중 중단)."""
    if source == "ftp":

        async def unknown_size(client, remote_path):
            return None

        monkeypatch.setattr(ftp, "_declared_size_bytes", unknown_size)
    else:
        module = {"s3": s3, "sftp": sftp}[source]
        monkeypatch.setattr(module, "enforce_size", lambda num_bytes, suffix: None)

    with pytest.raises(FileTooLargeError):
        await ingest(make_spec(source))

    assert sum(write_calls[:-1]) <= small_limit < sum(write_calls)
    assert leftover_downloads() == []


@pytest.mark.parametrize("source", AUTHENTICATED_SOURCES)
async def test_wrong_credentials_fail_cleanly(make_spec, source):
    spec = with_wrong_secret(make_spec(source))
    started = time.monotonic()

    with pytest.raises(ConnectorError):
        await ingest(spec)

    # 제한 시간까지 기다린 끝의 실패가 아니라 인증 거부로 바로 끝나야 한다
    assert time.monotonic() - started < CONNECTOR_TIMEOUT_S
    assert leftover_downloads() == []


@pytest.mark.parametrize("source", CONNECTORS)
async def test_missing_file_fails_cleanly(make_spec, source):
    with pytest.raises(ConnectorError):
        await ingest(make_spec(source, "missing.csv"))
    assert leftover_downloads() == []


async def test_sftp_rejects_unknown_host_key(make_spec, known_hosts_file):
    """known_hosts의 키와 서버 키가 다르면 접속하지 않는다 (중간자 공격 방어)."""
    asyncssh = pytest.importorskip("asyncssh")
    other_key = asyncssh.generate_private_key("ssh-ed25519").export_public_key("openssh")
    known_hosts = known_hosts_file(LOOPBACK, key=other_key.decode().strip())
    spec = make_spec("sftp", options={"known_hosts": known_hosts})

    with pytest.raises(ConnectorError, match="SFTP download failed"):
        await ingest(spec)


async def test_sftp_logs_in_with_private_key(make_spec, sample_frame):
    """비밀번호 대신 개인 키(암호 걸린 PKCS#8 PEM)로 로그인한다."""
    asyncssh = pytest.importorskip("asyncssh")
    key = asyncssh.generate_private_key("ssh-ed25519")
    # 공개 키는 비밀번호로 한 번 접속해 ~/.ssh/authorized_keys에 올린다 (chroot 안 경로)
    async with asyncssh.connect(
        LOOPBACK, port=SFTP_PORT, username=USERNAME, password=PASSWORD, known_hosts=None
    ) as conn:
        async with conn.start_sftp_client() as client:
            async with client.open("/.ssh/authorized_keys", "wb") as remote:
                await remote.write(key.export_public_key("openssh"))

    private_key = key.export_private_key("pkcs8-pem", passphrase="key-passphrase").decode()
    spec = make_spec(
        "sftp",
        credentials={
            "username": USERNAME,
            "private_key": private_key,
            "passphrase": "key-passphrase",
        },
    )
    meta = await ingest(spec)
    assert_sample_dataset(meta, sample_frame)


async def test_smb_does_not_reuse_an_earlier_session(make_spec, sample_frame):
    """앞 요청이 인증한 SMB 세션을 다음 요청이 자격 증명 없이 물려받지 않는다.

    smbclient의 기본 전역 연결 캐시는 사용자 이름이 같으면(또는 이름이 없으면) 이미 인증된
    세션을 비밀번호 확인 없이 다시 쓴다. 서버가 여러 사용자의 요청을 받으므로, 커넥터는
    요청마다 따로 연결하고 끝나면 닫아야 한다.
    """
    meta = await ingest(make_spec("smb"), dataset_id="first")
    assert_sample_dataset(meta, sample_frame, dataset_id="first")

    with pytest.raises(ConnectorError):
        await ingest(with_wrong_secret(make_spec("smb")), dataset_id="wrong-password")
    with pytest.raises(ConnectorError):
        await ingest(make_spec("smb", credentials={}), dataset_id="no-credentials")


async def test_smb_reads_a_file_another_client_has_open(make_spec, sample_frame):
    """다른 클라이언트가 읽으려고 열어 둔 파일도 읽는다 (읽기 공유로 연다)."""
    smbclient = pytest.importorskip("smbclient")
    other_client_cache: dict = {}
    path = rf"\\{LOOPBACK}\data\sample.csv"
    try:
        with smbclient.open_file(
            path,
            mode="rb",
            share_access="r",
            username=USERNAME,
            password=PASSWORD,
            port=SMB_PORT,
            connection_cache=other_client_cache,
        ):
            meta = await ingest(make_spec("smb"))
    finally:
        smbclient.reset_connection_cache(connection_cache=other_client_cache)
    assert_sample_dataset(meta, sample_frame)


def test_parquet_fixture_matches_csv_fixture(sample_frame):
    """sample.parquet은 sample.csv와 같은 데이터여야 한다 (두 형식 테스트의 기대값이 같다)."""
    parquet_frame = pd.read_parquet(FIXTURES_DIR / "sample.parquet")
    pd.testing.assert_frame_equal(parquet_frame, sample_frame)
