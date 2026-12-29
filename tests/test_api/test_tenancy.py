"""발급 키·역할·테넌트 분리 테스트."""

import io
import time
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from webchart.application import api_keys
from webchart.cli import main as cli_main
from webchart.config import settings

OPERATOR = "operator-key"


@pytest.fixture
def operator(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", [OPERATOR])
    return {"X-API-Key": OPERATOR}


def issue(client, operator, **body) -> dict:
    response = client.post("/api/v1/admin/keys", json={"name": "t", **body}, headers=operator)
    assert response.status_code == 201, response.text
    return response.json()


def header(created: dict) -> dict:
    return {"X-API-Key": created["key"]}


def upload(client, headers, rows: int = 2_000, query: str = "") -> str:
    x = np.arange(rows, dtype=float)
    frame = pd.DataFrame({"x": x, "y": np.sin(x / 50.0)})
    response = client.post(
        f"/api/v1/datasets/upload{query}",
        files={"file": ("d.csv", io.BytesIO(frame.to_csv(index=False).encode()), "text/csv")},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    dataset_id = response.json()["dataset_id"]
    deadline = time.time() + 10
    while client.get(f"/api/v1/datasets/{dataset_id}", headers=headers).json()["status"] != "ready":
        assert time.time() < deadline
        time.sleep(0.05)
    return dataset_id


def spec(dataset_id: str) -> dict:
    return {
        "dataset_id": dataset_id,
        "x_axis": {"column": "x"},
        "layers": [{"kind": "line", "column": "y"}],
        "width": 300,
        "height": 200,
    }


def test_issued_key_works_and_key_is_shown_once(client, operator):
    created = issue(client, operator, tenant="acme", role="read", expires_in_days=7)
    assert created["key"].startswith("wck_") and created["prefix"] == created["key"][:12]
    me = client.get("/api/v1/auth/me", headers=header(created)).json()
    assert me == {
        "auth_enabled": True,
        "key_id": created["key_id"],
        "tenant": "acme",
        "role": "read",
        "expires_at": me["expires_at"],
    }
    listed = client.get("/api/v1/admin/keys", headers=operator).json()
    assert [k["key_id"] for k in listed] == [created["key_id"]]
    assert all("key" not in k and "key_hash" not in k for k in listed)
    # 저장소에는 원본이 없다
    stored = (settings.data_dir / "auth" / "api_keys.json").read_text()
    assert created["key"] not in stored


def test_roles(client, operator):
    reader = header(issue(client, operator, tenant="acme", role="read"))
    writer = header(issue(client, operator, tenant="acme", role="write"))
    csv = {"file": ("d.csv", io.BytesIO(b"x,y\n1,2\n"), "text/csv")}
    assert client.post("/api/v1/datasets/upload", files=csv, headers=reader).status_code == 403
    dataset_id = upload(client, writer)
    assert client.get(f"/api/v1/datasets/{dataset_id}", headers=reader).status_code == 200
    assert client.delete(f"/api/v1/datasets/{dataset_id}", headers=reader).status_code == 403
    # 키 관리는 admin만
    assert client.get("/api/v1/admin/keys", headers=writer).status_code == 403
    admin = header(issue(client, operator, tenant="ops", role="admin"))
    assert client.get("/api/v1/admin/keys", headers=admin).status_code == 200


def test_tenants_cannot_see_each_other(client, operator):
    acme = header(issue(client, operator, tenant="acme"))
    acme_reader = header(issue(client, operator, tenant="acme", role="read"))
    other = header(issue(client, operator, tenant="other"))
    dataset_id = upload(client, acme)
    base = f"/api/v1/datasets/{dataset_id}"

    # 같은 테넌트의 다른 키는 본다
    assert client.get(base, headers=acme_reader).status_code == 200
    # 다른 테넌트에게는 없는 것과 같다
    assert client.get("/api/v1/datasets", headers=other).json() == []
    for path in (base, f"{base}/schema", f"{base}/preview", f"{base}/pyramids"):
        assert client.get(path, headers=other).status_code == 404, path
    assert client.delete(base, headers=other).status_code == 404
    assert (
        client.post(f"{base}/rows", json={"columns": {"x": [1]}}, headers=other).status_code == 404
    )
    assert client.post(f"{base}/pyramid", json={"x_column": "x"}, headers=other).status_code == 404
    assert (
        client.post("/api/v1/charts/render", json=spec(dataset_id), headers=other).status_code
        == 404
    )
    assert client.post("/api/v1/charts", json=spec(dataset_id), headers=other).status_code == 404
    session = {
        "dataset_id": dataset_id,
        "chart_config": spec(dataset_id),
        "viewport": {"x_range": [0, 2000]},
    }
    assert client.post("/api/v1/sessions", json=session, headers=other).status_code == 404

    # 등록한 차트도 남에게는 404
    chart_id = client.post("/api/v1/charts", json=spec(dataset_id), headers=acme).json()["chart_id"]
    assert client.get(f"/api/v1/charts/{chart_id}", headers=other).status_code == 404
    assert client.get(f"/api/v1/charts/{chart_id}/image.png", headers=other).status_code == 401

    # 운영자는 모두 본다
    listed = client.get("/api/v1/datasets", headers=operator).json()
    assert [d["dataset_id"] for d in listed] == [dataset_id]
    assert client.get(base, headers=acme).status_code == 200


def test_session_cannot_point_at_another_dataset(client, operator):
    acme = header(issue(client, operator, tenant="acme"))
    other = header(issue(client, operator, tenant="other"))
    victim = upload(client, acme)
    mine = upload(client, other)
    body = {"dataset_id": mine, "chart_config": spec(victim), "viewport": {"x_range": [0, 1]}}
    response = client.post("/api/v1/sessions", json=body, headers=other)
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "DATASET_MISMATCH"


def test_operator_creates_dataset_for_a_tenant(client, operator):
    acme = header(issue(client, operator, tenant="acme"))
    dataset_id = upload(client, operator, query="?tenant=acme")
    assert client.get(f"/api/v1/datasets/{dataset_id}", headers=acme).status_code == 200
    # 테넌트 키는 남의 테넌트로 만들 수 없다
    csv = {"file": ("d.csv", io.BytesIO(b"x,y\n1,2\n"), "text/csv")}
    response = client.post("/api/v1/datasets/upload?tenant=other", files=csv, headers=acme)
    assert response.status_code == 403


def test_local_files_are_operator_only(client, operator, tmp_path, monkeypatch):
    root = tmp_path / "shared"
    root.mkdir()
    pd.DataFrame({"x": [1.0, 2.0], "y": [3.0, 4.0]}).to_csv(root / "a.csv", index=False)
    monkeypatch.setattr(settings, "local_ingest_root", root)
    source = {"protocol": "file", "uri": f"file://{root / 'a.csv'}"}
    acme = header(issue(client, operator, tenant="acme"))
    assert client.post("/api/v1/datasets/connect", json=source, headers=acme).status_code == 403
    response = client.post("/api/v1/datasets/connect?tenant=acme", json=source, headers=operator)
    assert response.status_code == 202


def test_datasets_without_owner_are_operator_only(client, operator, tmp_data_dir):
    from webchart.services.ingest.upload import convert_to_parquet

    source = tmp_data_dir / "uploads" / "legacy.parquet"
    pd.DataFrame({"x": [1.0, 2.0], "y": [3.0, 4.0]}).to_parquet(source, index=False)
    convert_to_parquet(source, "legacy")  # 이전 버전처럼 소유자 기록이 없다
    acme = header(issue(client, operator, tenant="acme"))
    assert client.get("/api/v1/datasets/legacy", headers=acme).status_code == 404
    assert client.get("/api/v1/datasets/legacy", headers=operator).status_code == 200


def test_revoked_and_expired_keys_are_rejected(client, operator):
    created = issue(client, operator, tenant="acme")
    assert client.get("/api/v1/datasets", headers=header(created)).status_code == 200
    assert (
        client.delete(f"/api/v1/admin/keys/{created['key_id']}", headers=operator).status_code
        == 204
    )
    assert client.get("/api/v1/datasets", headers=header(created)).status_code == 401
    info = client.get(f"/api/v1/admin/keys/{created['key_id']}", headers=operator).json()
    assert info["active"] is False and info["revoked_at"]

    expiring = issue(client, operator, tenant="acme", expires_in_days=1)
    with api_keys._store.update() as records:
        for index, record in enumerate(records):
            if record.key_id == expiring["key_id"]:
                past = datetime.now(UTC) - timedelta(seconds=1)
                records[index] = record.model_copy(update={"expires_at": past})
    assert client.get("/api/v1/datasets", headers=header(expiring)).status_code == 401


def test_auth_turns_on_with_issued_keys_and_stays_on(client, monkeypatch):
    monkeypatch.setattr(settings, "api_keys", [])
    assert client.get("/api/v1/datasets").status_code == 200  # 개발 모드
    raw, record = api_keys.issue_key(api_keys.ApiKeyCreate(name="first", role="admin"))
    assert client.get("/api/v1/datasets").status_code == 401
    assert client.get("/api/v1/datasets", headers={"X-API-Key": raw}).status_code == 200
    api_keys.revoke_key(record.key_id)
    assert client.get("/api/v1/datasets").status_code == 401  # 모두 폐기해도 꺼지지 않는다


def test_per_key_rate_limit(client, operator, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1000)
    limited = header(issue(client, operator, tenant="acme", rate_limit_per_minute=3))
    codes = [client.get("/api/v1/datasets", headers=limited).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]


def test_cli_keys(capsys):
    assert cli_main(["keys", "create", "--name", "cli", "--tenant", "acme", "--role", "read"]) == 0
    created = capsys.readouterr().out
    import json

    record = json.loads(created)
    assert record["key"].startswith("wck_") and record["tenant"] == "acme"
    assert cli_main(["keys", "list"]) == 0
    assert record["key_id"] in capsys.readouterr().out
    assert cli_main(["keys", "revoke", record["key_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["active"] is False
    assert cli_main(["keys", "revoke", "key_missing"]) == 1
