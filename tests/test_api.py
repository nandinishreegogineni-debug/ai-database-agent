"""HTTP API: authentication, role-based access, audit."""
import pytest
from fastapi.testclient import TestClient

import app.server as server
from agent.audit import AuditLog
from agent.auth import TokenSigner, UserStore


@pytest.fixture(scope="module")
def client(agent, settings):
    server.users = UserStore(settings.users_file)
    server.audit = AuditLog(settings.audit_db)
    server.signer = TokenSigner("test-secret", 3600)
    server.state["agent"] = agent
    server.users.upsert("lead", "lead-password-123", "dba", pii_access=True)
    server.users.upsert("ana", "analyst-password-1", "analyst")
    return TestClient(server.app)   # no context manager -> lifespan (which closes the agent) not run


def login(client, u, p):
    r = client.post("/api/login", json={"username": u, "password": p})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_requires_auth(client):
    assert client.post("/api/tune", json={"sql": "SELECT 1"}).status_code == 401
    assert client.get("/api/me", headers={"Authorization": "Bearer forged.token"}).status_code == 401


def test_bad_password(client):
    assert client.post("/api/login", json={"username": "lead", "password": "nope"}).status_code == 401


def test_dba_flow(client):
    h = login(client, "lead", "lead-password-123")
    me = client.get("/api/me", headers=h).json()
    assert me["agent"]["readonly_role"]["ok"] and "workload" in me["permissions"]
    r = client.post("/api/tune", headers=h, json={"sql": "SELECT customer_id, email FROM shop.customers "
                                                          "WHERE email = 'user42@example.com'"}).json()
    assert r["status"] == "ok" and r["result"]["rows"][0][1] == "user42@example.com"   # dba has PII access
    assert client.get("/api/health", headers=h).json()["score"] >= 0
    assert client.get("/api/workload?limit=3", headers=h).json()["available"]
    hist = client.get("/api/history?all=true", headers=h).json()
    assert any(x["action"] == "tune" for x in hist)


def test_analyst_restrictions(client):
    h = login(client, "ana", "analyst-password-1")
    assert client.get("/api/workload", headers=h).status_code == 403
    assert client.get("/api/health", headers=h).status_code == 403
    assert client.post("/api/tune", headers=h, json={"sql": "SELECT 1", "force": True}).status_code == 403
    r = client.post("/api/tune", headers=h, json={"sql": "SELECT customer_id, email FROM shop.customers "
                                                          "WHERE customer_id = 42"}).json()
    assert "***" in r["result"]["rows"][0][1]                                           # analyst: masked
    blocked = client.post("/api/ask", headers=h, json={"question": "DROP TABLE shop.orders"}).json()
    assert blocked["status"] == "blocked"
    own = client.get("/api/history?all=true", headers=h).json()
    assert {x["username"] for x in own} == {"ana"}


def test_disabled_user(client):
    h = login(client, "ana", "analyst-password-1")
    server.users.set_active("ana", False)
    try:
        assert client.get("/api/me", headers=h).status_code == 401
    finally:
        server.users.set_active("ana", True)


def test_run_without_tuning(client):
    h = login(client, "lead", "lead-password-123")
    r = client.post("/api/tune", headers=h, json={"sql": "SELECT region_id, name FROM shop.regions ORDER BY 1",
                                                  "tune": False}).json()
    assert r["status"] == "ok" and r["result"]["row_count"] == 6 and "tuning" not in r
