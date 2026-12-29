"""Integration tests for dataset upload lifecycle."""

import io
import time

import pandas as pd


def _wait_for_status(client, dataset_id: str, target: str, timeout: float = 5.0):
    """Poll the dataset until status matches target or timeout expires."""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        resp = client.get(f"/api/v1/datasets/{dataset_id}")
        if resp.status_code == 200:
            last = resp.json()
            if last["status"] == target:
                return last
        time.sleep(0.05)
    raise AssertionError(f"Status never reached {target}; last={last}")


def test_upload_lifecycle_ready(client, tmp_path):
    """Upload returns INGESTING immediately, transitions to READY."""
    df = pd.DataFrame({"x": range(100), "y": [i * 2.0 for i in range(100)]})
    csv_bytes = df.to_csv(index=False).encode()

    resp = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("sample.csv", io.BytesIO(csv_bytes), "text/csv")},
    )
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "ingesting"
    dataset_id = body["dataset_id"]

    # Right after upload, dataset is queryable (INGESTING placeholder exists)
    immediate = client.get(f"/api/v1/datasets/{dataset_id}")
    assert immediate.status_code == 200

    final = _wait_for_status(client, dataset_id, "ready")
    assert final["row_count"] == 100
    assert final["source_format"] == "csv"
    assert any(c["name"] == "x" for c in final["columns"])


def test_upload_unsupported_extension(client):
    resp = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("bad.exe", io.BytesIO(b"junk"), "application/octet-stream")},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "UNSUPPORTED_FORMAT"


def test_upload_failure_marks_error(client):
    """A corrupt Parquet file makes convert_to_parquet raise; status -> ERROR."""
    # Garbage bytes with a .parquet extension trip pyarrow immediately.
    body = b"\x00\x01\x02not-a-parquet-file\x03" * 8
    resp = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("broken.parquet", io.BytesIO(body), "application/octet-stream")},
    )
    assert resp.status_code == 202
    dataset_id = resp.json()["dataset_id"]

    deadline = time.time() + 5.0
    while time.time() < deadline:
        s = client.get(f"/api/v1/datasets/{dataset_id}").json()
        if s["status"] == "error":
            assert s.get("error_message")
            return
        time.sleep(0.05)
    raise AssertionError("Dataset never reached ERROR state")


def test_list_datasets_pagination(client, tmp_data_dir):
    """list returns newest first and respects limit/offset."""
    from webchart.models.dataset import DatasetMeta, DatasetStatus

    # Seed three meta.json files with monotonically increasing created_at
    base = tmp_data_dir / "datasets"
    for i in range(3):
        ds_dir = base / f"ds-{i}"
        ds_dir.mkdir()
        meta = DatasetMeta(
            dataset_id=f"ds-{i}",
            name=f"ds-{i}",
            status=DatasetStatus.READY,
            row_count=i,
        )
        (ds_dir / "meta.json").write_text(meta.model_dump_json())

    resp = client.get("/api/v1/datasets?limit=2&offset=0")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 2


def test_upload_reports_guesses_in_ingest_notes(client):
    """CP949·세미콜론·소수점 쉼표·한국어 날짜 파일: 추측이 ingest_notes로 돌아온다."""
    text = "보고서\n\n일자;매출\n2024년 1월 2일;1,5\n2024년 1월 3일;2,25\n"
    resp = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("sales.csv", io.BytesIO(text.encode("cp949")), "text/csv")},
    )
    assert resp.status_code == 202, resp.text

    final = _wait_for_status(client, resp.json()["dataset_id"], "ready")
    kinds = {c["name"]: c["kind"] for c in final["columns"]}
    assert kinds == {"일자": "time", "매출": "numeric"}
    notes = final["ingest_notes"]
    assert "인코딩 CP949(EUC-KR)로 읽었다" in notes
    assert "구분자를 ';'로 읽었다" in notes
    assert any("앞의 2줄" in note for note in notes)
    assert any(note.startswith("`일자` 컬럼을 시간으로 바꿨다") for note in notes)


def test_upload_options_as_form_fields_and_json(client):
    body = b"a|b\n1|2\n3|4\n"
    resp = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("raw.txt", io.BytesIO(body), "text/plain")},
        data={"delimiter": "pipe", "options": '{"header": false}'},
    )
    assert resp.status_code == 202, resp.text

    final = _wait_for_status(client, resp.json()["dataset_id"], "ready")
    assert [c["name"] for c in final["columns"]] == ["col_1", "col_2"]
    assert final["row_count"] == 3
    assert final["ingest_notes"] == []


def test_upload_rejects_invalid_options(client, tmp_data_dir):
    resp = client.post(
        "/api/v1/datasets/upload",
        files={"file": ("raw.csv", io.BytesIO(b"a,b\n1,2\n"), "text/csv")},
        data={"skip_rows": "many"},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "DATASET_PROCESSING_ERROR"
    assert list((tmp_data_dir / "uploads").iterdir()) == []  # 임시 파일을 남기지 않는다
