"""임베드 토큰: 발급·만료·폐기·허용 출처, iframe 페이지와 보기 전용 WebSocket 세션."""

import json

import pytest
from starlette.websockets import WebSocketDisconnect

from tests.test_api.test_tenancy import OPERATOR, header, issue, spec, upload
from webchart.application import embed_tokens
from webchart.config import settings


@pytest.fixture
def operator(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", [OPERATOR])
    return {"X-API-Key": OPERATOR}


@pytest.fixture
def acme(client, operator):
    return header(issue(client, operator, tenant="acme"))


@pytest.fixture
def chart(client, acme):
    dataset_id = upload(client, acme)
    return client.post("/api/v1/charts", json=spec(dataset_id), headers=acme).json()["chart_id"]


def make_token(client, headers, chart_id, **body) -> dict:
    response = client.post(f"/api/v1/charts/{chart_id}/embed-tokens", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_token_opens_image_tiles_and_page(client, acme, chart):
    created = make_token(client, acme, chart, label="home")
    assert created["token"].startswith("wce_") and created["expires_at"]  # 기본 30일
    assert "<iframe" in created["iframe_html"] and created["iframe_url"] in created["iframe_html"]
    assert client.get(created["image_url"]).status_code == 200
    tile = created["tile_url_template"].format(z=0, i=0, dpr=1)
    assert client.get(tile).status_code == 200

    page = client.get(created["iframe_url"])
    assert page.status_code == 200 and "/viewer/embed.js" in page.text
    assert "frame-ancestors *" in page.headers["content-security-policy"]
    assert page.headers["referrer-policy"] == "no-referrer"
    assert client.get(f"/embed/{chart}").status_code == 401

    # 토큰 URL은 공유 캐시에 둘 수 있고, 헤더 키로 받은 응답은 private이다
    assert client.get(created["image_url"]).headers["cache-control"].startswith("public")
    keyed = client.get(f"/api/v1/charts/{chart}/image.png", headers=acme)
    assert keyed.headers["cache-control"].startswith("private")


def test_token_is_bound_to_one_chart(client, acme, chart):
    created = make_token(client, acme, chart)
    other_spec = spec(upload(client, acme)) | {"width": 400}
    other = client.post("/api/v1/charts", json=other_spec, headers=acme).json()["chart_id"]
    assert (
        client.get(f"/api/v1/charts/{other}/image.png?token={created['token']}").status_code == 401
    )


def test_revoked_token_stops_working(client, acme, chart):
    created = make_token(client, acme, chart)
    listed = client.get("/api/v1/embed-tokens", headers=acme).json()
    assert [t["token_id"] for t in listed] == [created["token_id"]]
    assert all("token" not in t and "token_hash" not in t for t in listed)
    assert (
        client.delete(f"/api/v1/embed-tokens/{created['token_id']}", headers=acme).status_code
        == 204
    )
    assert client.get(created["image_url"]).status_code == 401
    assert client.get(created["iframe_url"]).status_code == 401


def test_allowed_origins(client, acme, chart):
    created = make_token(
        client, acme, chart, allowed_origins=["https://example.com", "https://*.corp.io"]
    )
    page = client.get(created["iframe_url"])
    assert (
        "frame-ancestors https://example.com https://*.corp.io"
        in page.headers["content-security-policy"]
    )
    image = created["image_url"]
    assert client.get(image, headers={"Referer": "https://example.com/post/1"}).status_code == 200
    assert client.get(image, headers={"Referer": "https://a.corp.io/"}).status_code == 200
    assert client.get(image, headers={"Referer": "https://evil.test/"}).status_code == 403
    assert client.get(image, headers={"Referer": "https://corp.io/"}).status_code == 403
    bad = client.post(
        f"/api/v1/charts/{chart}/embed-tokens",
        json={"allowed_origins": ["javascript:x"]},
        headers=acme,
    )
    assert bad.status_code == 422


def test_image_only_token_cannot_open_interactive_session(client, acme, chart):
    created = make_token(client, acme, chart, interactive=False)
    assert client.get(created["image_url"]).status_code == 200
    session = client.post(f"/api/v1/charts/{chart}/embed-session?token={created['token']}")
    assert session.status_code == 403
    assert client.get(created["iframe_url"]).status_code == 401


def test_other_tenant_cannot_issue_list_or_revoke(client, operator, acme, chart):
    other = header(issue(client, operator, tenant="other"))
    reader = header(issue(client, operator, tenant="acme", role="read"))
    assert (
        client.post(f"/api/v1/charts/{chart}/embed-tokens", json={}, headers=other).status_code
        == 404
    )
    assert (
        client.post(f"/api/v1/charts/{chart}/embed-tokens", json={}, headers=reader).status_code
        == 403
    )
    created = make_token(client, acme, chart)
    assert client.get("/api/v1/embed-tokens", headers=other).json() == []
    assert (
        client.delete(f"/api/v1/embed-tokens/{created['token_id']}", headers=other).status_code
        == 404
    )
    # 운영자가 만든 토큰도 데이터셋 소유 테넌트의 것이다 (그 테넌트가 보고 폐기할 수 있다)
    by_operator = make_token(client, operator, chart)
    assert by_operator["tenant"] == "acme"
    assert (
        client.delete(f"/api/v1/embed-tokens/{by_operator['token_id']}", headers=acme).status_code
        == 204
    )


def _frame(ws):
    while True:
        message = ws.receive()
        if message.get("bytes"):
            continue
        payload = json.loads(message["text"])
        if payload["type"] == "frame_end":
            return payload
        assert payload["type"] in ("frame_begin",), payload


def test_embed_session_is_view_only_and_closes_on_revoke(client, acme, chart):
    created = make_token(client, acme, chart)
    token = created["token"]
    session = client.post(
        f"/api/v1/charts/{chart}/embed-session?token={token}", json={"width_px": 600}
    )
    assert session.status_code == 200, session.text
    body = session.json()
    session_id = body["session_id"]
    viewport = {
        "type": "viewport",
        "req_id": 1,
        "x_range": body["domain"],
        "zoom": 0,
        "width_px": 512,
        "height_px": 512,
        "dpr": 1,
    }

    # 다른 토큰·API 키로는 이 세션을 열 수 없다
    second = make_token(client, acme, chart)["token"]
    with client.websocket_connect(f"/api/v1/ws/{session_id}?embed_token={second}") as ws:
        assert json.loads(ws.receive_text())["code"] == "FORBIDDEN"
    with client.websocket_connect(f"/api/v1/ws/{session_id}?api_key={acme['X-API-Key']}") as ws:
        assert json.loads(ws.receive_text())["code"] == "FORBIDDEN"

    with client.websocket_connect(f"/api/v1/ws/{session_id}?embed_token={token}") as ws:
        ws.send_text(json.dumps(viewport))
        end = _frame(ws)
        assert end["sent"] >= 1 and end["exact"] is True
        embed_tokens.revoke_token(created["token_id"])
        ws.send_text(json.dumps(viewport | {"req_id": 2}))
        message = json.loads(ws.receive_text())
        assert message["code"] == "UNAUTHORIZED"
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 4401


def test_websocket_closes_when_api_key_is_revoked(client, operator):
    created = issue(client, operator, tenant="acme")
    key = header(created)
    dataset_id = upload(client, key)
    body = {
        "dataset_id": dataset_id,
        "chart_config": spec(dataset_id),
        "viewport": {"x_range": [0, 2000]},
    }
    session_id = client.post("/api/v1/sessions", json=body, headers=key).json()["session_id"]
    with client.websocket_connect(f"/api/v1/ws/{session_id}?api_key={created['key']}") as ws:
        ws.send_text(json.dumps({"type": "ping"}))
        assert json.loads(ws.receive_text())["type"] == "pong"
        client.delete(f"/api/v1/admin/keys/{created['key_id']}", headers=operator)
        ws.send_text(json.dumps({"type": "ping"}))
        assert json.loads(ws.receive_text())["code"] == "UNAUTHORIZED"
