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
