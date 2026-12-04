"""POST /api/v1/datasets/connect로 모든 커넥터를 실제 서버에 붙여 본다 (API 전체 경로).

연결 요청은 202를 바로 돌려주고 백그라운드에서 가져온다. 상태가 ready가 되면 스키마와
미리보기가 고정 데이터와 같은지, 실패하면 error 상태와 원인이 남는지 본다.
"""

import time

import pytest

from webchart.config import settings
from webchart.models.dataset import RemoteSourceSpec

from .harness import (
    CLICKHOUSE_TABLE,
    FIXTURES_DIR,
    INGEST_DEADLINE_S,
    LOOPBACK,
    SAMPLE_ROWS,
    clickhouse_spec,
    file_spec,
    with_wrong_secret,
)

SOURCES = ["file", "http", "s3", "ftp", "sftp", "smb", "clickhouse"]


@pytest.fixture
def connect_body(monkeypatch, seeded_s3, seeded_clickhouse, known_hosts_file):
    """명세 이름 → /connect 요청 본문. file://은 고정 데이터 디렉터리만 허용한다."""
    monkeypatch.setattr(settings, "local_ingest_root", FIXTURES_DIR)

    def body(source: str, *, wrong_secret: bool = False) -> dict:
        if source == "file":
            spec = RemoteSourceSpec(protocol="file", uri=(FIXTURES_DIR / "sample.csv").as_uri())
        elif source == "clickhouse":
            spec = clickhouse_spec(options={"table": CLICKHOUSE_TABLE})
        elif source == "sftp":
            spec = file_spec("sftp", options={"known_hosts": known_hosts_file(LOOPBACK)})
        else:
            spec = file_spec(source)
        if wrong_secret:
            spec = with_wrong_secret(spec)
        return spec.model_dump()

    return body


def wait_until_settled(client, dataset_id: str) -> dict:
    """데이터셋 상태가 ready나 error가 될 때까지 기다린다."""
    deadline = time.monotonic() + INGEST_DEADLINE_S
    while time.monotonic() < deadline:
        detail = client.get(f"/api/v1/datasets/{dataset_id}").json()
        if detail["status"] in ("ready", "error"):
            return detail
        time.sleep(0.1)
    raise AssertionError(f"dataset {dataset_id} did not settle in {INGEST_DEADLINE_S}s")


@pytest.mark.parametrize("source", SOURCES)
def test_connect_ingests_remote_source(client, connect_body, sample_frame, source):
    response = client.post("/api/v1/datasets/connect", json=connect_body(source))
    assert response.status_code == 202, response.text
    dataset_id = response.json()["dataset_id"]

    detail = wait_until_settled(client, dataset_id)

    assert detail["status"] == "ready", detail["error_message"]
    assert detail["row_count"] == SAMPLE_ROWS
    expected_columns = ["x", "y", "label"] + (["ts"] if source == "clickhouse" else [])
    assert [column["name"] for column in detail["columns"]] == expected_columns

    preview = client.get(f"/api/v1/datasets/{dataset_id}/preview", params={"rows": 5}).json()
    assert preview["columns"] == expected_columns
    first_rows = [row[:3] for row in preview["data"]]
    assert first_rows == sample_frame.head(5).values.tolist()


@pytest.mark.parametrize("source", ["http-basic", "s3", "ftp", "sftp", "smb", "clickhouse"])
def test_connect_records_authentication_failure(client, connect_body, source):
    response = client.post("/api/v1/datasets/connect", json=connect_body(source, wrong_secret=True))
    assert response.status_code == 202, response.text

    detail = wait_until_settled(client, response.json()["dataset_id"])

    assert detail["status"] == "error"
    assert detail["error_message"]
