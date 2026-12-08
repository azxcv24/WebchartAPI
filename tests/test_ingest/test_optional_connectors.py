"""Tests for connectors whose drivers are optional extras.

These verify URI parsing and the clear-error behavior when the driver is
not installed, without requiring the actual servers.
"""

import io
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from webchart.core.errors import ConnectorError
from webchart.models.dataset import RemoteSourceSpec
from webchart.services.ingest import common, smb
from webchart.services.ingest.clickhouse import ClickHouseIngestBackend
from webchart.services.ingest.ftp import FtpIngestBackend
from webchart.services.ingest.sftp import SftpIngestBackend
from webchart.services.ingest.smb import SmbIngestBackend


def test_smb_unc_path():
    assert (
        SmbIngestBackend._unc_path("smb://host/share/dir/file.csv") == r"\\host\share\dir\file.csv"
    )


def test_smb_unc_path_invalid():
    with pytest.raises(ConnectorError):
        SmbIngestBackend._unc_path("smb://host")


def test_clickhouse_query_from_table():
    b = ClickHouseIngestBackend()
    spec = RemoteSourceSpec(
        protocol="clickhouse", uri="clickhouse://h/db", options={"table": "events"}
    )
    assert b._resolve_query(spec) == ("SELECT * FROM events", "events")


def test_clickhouse_query_explicit():
    b = ClickHouseIngestBackend()
    spec = RemoteSourceSpec(
        protocol="clickhouse", uri="clickhouse://h/db", options={"query": "SELECT 1"}
    )
    assert b._resolve_query(spec) == ("SELECT 1", "clickhouse_query")


def test_clickhouse_requires_query_or_table():
    b = ClickHouseIngestBackend()
    with pytest.raises(ConnectorError):
        b._resolve_query(RemoteSourceSpec(protocol="clickhouse", uri="clickhouse://h/db"))


def test_clickhouse_table_identifier_validated():
    b = ClickHouseIngestBackend()
    # db.table is fine
    spec_ok = RemoteSourceSpec(
        protocol="clickhouse", uri="clickhouse://h/db", options={"table": "analytics.events"}
    )
    assert b._resolve_query(spec_ok)[0] == "SELECT * FROM analytics.events"
    # injection attempt via table is rejected
    spec_bad = RemoteSourceSpec(
        protocol="clickhouse",
        uri="clickhouse://h/db",
        options={"table": "events; DROP TABLE users"},
    )
    with pytest.raises(ConnectorError):
        b._resolve_query(spec_bad)


@pytest.mark.parametrize(
    "backend_cls, scheme, lib",
    [
        (FtpIngestBackend, "ftp", "aioftp"),
        (SftpIngestBackend, "sftp", "asyncssh"),
    ],
)
async def test_missing_driver_raises_connector_error(backend_cls, scheme, lib, tmp_data_dir):
    try:
        __import__(lib)
        pytest.skip(f"{lib} is installed; missing-driver path not exercised")
    except ImportError:
        pass

    backend = backend_cls()
    spec = RemoteSourceSpec(protocol=scheme, uri=f"{scheme}://h/path/data.csv")
    with pytest.raises(ConnectorError) as exc:
        await backend.ingest_to_parquet(spec, tmp_data_dir / "datasets" / "ds-x")
    assert lib in str(exc.value)


async def test_smb_missing_driver(tmp_data_dir):
    try:
        __import__("smbclient")
        pytest.skip("smbclient installed")
    except ImportError:
        pass
    spec = RemoteSourceSpec(protocol="smb", uri="smb://h/share/data.csv")
    with pytest.raises(ConnectorError):
        await SmbIngestBackend().ingest_to_parquet(spec, tmp_data_dir / "datasets" / "ds-x")


async def test_smb_opens_with_private_session_and_read_sharing(monkeypatch, tmp_data_dir):
    """요청마다 따로 연결하고 닫는다. 기본 전역 캐시는 앞 요청이 인증한 세션을 비밀번호
    확인 없이 다시 쓴다. 파일은 읽기 공유로 연다 (독점 열기는 동시 읽기를 막는다).

    실제 Samba 서버로 확인하는 테스트는 tests/integration/test_file_connectors.py에 있다.
    """
    calls: dict = {}

    def open_file(path, **kwargs):
        calls["open"] = kwargs
        return io.BytesIO(b"x,y\n1,2\n3,4\n")

    def reset_connection_cache(fail_on_error=True, connection_cache=None):
        calls["reset"] = connection_cache

    fake_smbclient = SimpleNamespace(
        open_file=open_file, reset_connection_cache=reset_connection_cache
    )
    monkeypatch.setattr(smb, "require_lib", lambda module_name, extra: fake_smbclient)
    spec = RemoteSourceSpec(
        protocol="smb",
        uri="smb://files.example/share/data.csv",
        credentials={"username": "user", "password": "secret"},
    )

    meta = await SmbIngestBackend().ingest_to_parquet(spec, tmp_data_dir / "datasets" / "ds")

    assert meta.row_count == 2
    assert calls["open"]["share_access"] == "r"
    assert calls["open"]["connection_cache"] is calls["reset"]


CHECKED_IP = "93.184.216.34"  # 예시용 공인 주소 (실제로 접속하지 않는다)


def _fake_smb_modules(log: dict, extra_connection: bool = False) -> dict[str, SimpleNamespace]:
    """smbclient·smbprotocol 가짜 모듈. 연결·세션 인자와 open_file이 받은 캐시를 기록한다.

    extra_connection이면 open_file이 캐시에 다른 연결을 하나 더 만든다 (smbclient가 이름으로
    따로 접속한 경우, 예: 다른 서버로 가는 DFS 참조).
    """

    class Connection:
        def __init__(self, guid, server_name, port=445, require_signing=True):
            log["connection"] = {"server_name": server_name, "port": port}

        def connect(self, timeout=60):
            log["connect_timeout"] = timeout

    class Session:
        def __init__(self, connection, **kwargs):
            log["session"] = kwargs

        def connect(self):
            log["session_connected"] = True

    def open_file(path, connection_cache, **kwargs):
        log["path"] = path
        log["cache_keys"] = list(connection_cache)
        if extra_connection:
            connection_cache["other.example:445"] = object()
        return io.BytesIO(b"x,y\n1,2\n3,4\n")

    def reset_connection_cache(fail_on_error=True, connection_cache=None):
        log["reset_keys"] = list(connection_cache)

    smbclient = SimpleNamespace(
        ClientConfig=lambda: SimpleNamespace(client_guid="guid", auth_protocol="negotiate"),
        open_file=open_file,
        reset_connection_cache=reset_connection_cache,
    )
    return {
        "smbclient": smbclient,
        "smbprotocol.connection": SimpleNamespace(Connection=Connection),
        "smbprotocol.session": SimpleNamespace(Session=Session),
    }


async def _smb_ingest_with_checked_address(monkeypatch, tmp_data_dir, modules):
    monkeypatch.setattr(smb, "require_lib", lambda module_name, extra: modules[module_name])
    monkeypatch.setattr(smb, "guard_egress_host", lambda host: CHECKED_IP)
    spec = RemoteSourceSpec(
        protocol="smb",
        uri="smb://files.example/share/data.csv",
        credentials={"username": "user", "password": "secret"},
    )
    return await SmbIngestBackend().ingest_to_parquet(spec, tmp_data_dir / "datasets" / "ds")


async def test_smb_connects_to_checked_address_under_original_name(monkeypatch, tmp_data_dir):
    """TCP는 검사한 IP로 열고, 인증 대상 이름(SPN)과 UNC 경로는 원래 이름을 쓴다.

    고정한 연결은 smbclient가 UNC 이름으로 찾는 키("이름:포트")로 이 요청 전용 캐시에 넣는다.
    """
    log: dict = {}

    meta = await _smb_ingest_with_checked_address(monkeypatch, tmp_data_dir, _fake_smb_modules(log))

    assert meta.row_count == 2
    assert log["connection"] == {"server_name": CHECKED_IP, "port": 445}
    assert log["session"]["hostname_override"] == "files.example"
    assert (log["session"]["username"], log["session"]["password"]) == ("user", "secret")
    assert log["path"] == r"\\files.example\share\data.csv"
    assert log["cache_keys"] == ["files.example:445"]
    assert log["reset_keys"] == ["files.example:445"]  # 끝나면 이 요청의 연결을 닫는다


async def test_smb_refuses_connection_outside_checked_address(monkeypatch, tmp_data_dir):
    """smbclient가 고정한 연결 말고 다른 연결을 만들면 읽지 않고 거부한다."""
    log: dict = {}
    modules = _fake_smb_modules(log, extra_connection=True)

    with pytest.raises(ConnectorError, match="outside the checked address"):
        await _smb_ingest_with_checked_address(monkeypatch, tmp_data_dir, modules)

    assert sorted(log["reset_keys"]) == ["files.example:445", "other.example:445"]
    assert list((tmp_data_dir / "uploads").iterdir()) == []


@pytest.mark.parametrize(
    "backend_cls, scheme",
    [
        (FtpIngestBackend, "ftp"),
        (SftpIngestBackend, "sftp"),
        (SmbIngestBackend, "smb"),
        (ClickHouseIngestBackend, "clickhouse"),
    ],
)
async def test_missing_driver_hint_names_an_existing_extra(
    monkeypatch, tmp_data_dir, backend_cls, scheme
):
    """드라이버가 없을 때 알려 주는 설치 명령의 extra가 pyproject에 실제로 있어야 한다."""

    def import_module(name):
        raise ImportError(name)

    monkeypatch.setattr(common, "importlib", SimpleNamespace(import_module=import_module))
    spec = RemoteSourceSpec(protocol=scheme, uri=f"{scheme}://h/path/data.csv")

    with pytest.raises(ConnectorError) as exc:
        await backend_cls().ingest_to_parquet(spec, tmp_data_dir / "datasets" / "ds-x")

    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    extras = tomllib.loads(pyproject.read_text())["project"]["optional-dependencies"]
    hint = re.search(r"webchart\[(\w+)\]", str(exc.value))
    assert hint and hint.group(1) in extras
