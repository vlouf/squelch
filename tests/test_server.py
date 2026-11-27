"""Server security checks and basic API, with the ASR engine stubbed out."""

import pytest
from fastapi.testclient import TestClient

from squelch.config import Config
from squelch.events import EventBus
from squelch.server import create_app
from squelch.session import MeetingManager
from squelch.store import Store

TOKEN = "t0ken"
PORT = 8799


class StubASR:
    status = {"type": "asr.status", "state": "ready"}

    def start(self): ...
    def load(self, *a): ...
    def begin(self, *a): ...
    def feed(self, *a): ...
    def finish(self, timeout=0): return True
    def backlog(self): return 0
    def close(self): ...


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr("squelch.server.Config", Config, raising=False)
    cfg = Config()
    cfg.paths.data_dir = str(tmp_path)
    monkeypatch.setattr(Config, "save", lambda self, path=None: None)
    store = Store(cfg.db_path)
    bus = EventBus()
    mgr = MeetingManager(cfg, store, bus)
    mgr.asr = StubASR()
    app = create_app(mgr, bus, TOKEN, PORT)
    with TestClient(app, base_url=f"http://127.0.0.1:{PORT}") as c:
        c.mgr = mgr
        yield c


H = {"X-Squelch-Token": TOKEN}


def test_page_served_without_token(client):
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/../server.py").status_code == 404


def test_api_requires_token(client):
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/state", headers={"X-Squelch-Token": "nope"}).status_code == 401
    assert client.get("/api/state", headers=H).status_code == 200


def test_rejects_foreign_host_and_origin(client):
    assert client.get("/api/state", headers={**H, "Host": "evil.example:8799"}).status_code == 403
    assert client.get("/api/state", headers={**H, "Origin": "http://evil.example"}).status_code == 403
    assert client.get("/api/state", headers={**H, "Origin": f"http://localhost:{PORT}"}).status_code == 200


def test_websocket_requires_token(client):
    from starlette.websockets import WebSocketDisconnect

    host = {"host": f"127.0.0.1:{PORT}"}  # the test client sends "testserver" by default
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws?token=wrong", headers=host) as ws:
            ws.receive_json()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/ws?token={TOKEN}", headers={**host, "origin": "http://evil.example"}) as ws:
            ws.receive_json()
    with client.websocket_connect(f"/ws?token={TOKEN}", headers=host) as ws:
        assert ws.receive_json()["type"] == "hello"


def test_meeting_edit_and_export(client):
    st = client.mgr.store
    m = st.create_meeting("Sync", "en", False)
    seg = st.add_segment(m["id"], "system", 0, 1, "helo")
    r = client.patch(f"/api/segments/{seg['id']}", json={"text": "hello"}, headers=H)
    assert r.status_code == 200 and r.json()["segment"]["edited"] is True
    r = client.patch(f"/api/meetings/{m['id']}", json={"notes": "n1"}, headers=H)
    assert r.json()["meeting"]["notes"] == "n1"
    r = client.get(f"/api/meetings/{m['id']}/export", headers=H)
    assert r.status_code == 200 and "hello" in r.text and "n1" in r.text
    assert client.get("/api/meetings", headers=H).json()["meetings"][0]["title"] == "Sync"


def test_stop_without_meeting_is_409(client):
    assert client.post("/api/meetings/current/stop", headers=H).status_code == 409


def test_cancel_refine_with_nothing_running(client):
    m = client.mgr.store.create_meeting("Sync", "en", False)
    r = client.post(f"/api/meetings/{m['id']}/refine/cancel", headers=H)
    assert r.status_code == 200 and r.json() == {"cancelled": False}
    assert client.post(f"/api/meetings/{m['id']}/refine/cancel").status_code == 401
