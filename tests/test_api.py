"""The web demo must work when every request lands on a fresh server instance."""
from fastapi.testclient import TestClient

from payroll_agent import api

client = TestClient(api.app)


def call(path, **body):
    api._cache.clear()                     # simulate a different serverless instance each time
    r = client.post(path, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_full_flow_is_stateless():
    s = call("/api/state", ctx={})
    caps = [f["id"] for f in s["verify"]["findings"] if f["kind"] == "unusual_minutes"]
    d = call("/api/decide", ctx=s["ctx"], ids=caps, decision="pay_usual_minutes")
    ready = [l["employee"] for l in d["draft"]["lines"] if l["status"] == "ready"]
    assert set(ready) == {"Hina Raza", "Sana Tariq"}
    p = call("/api/prepare", ctx=d["ctx"], employees=ready)
    assert p["approval_id"] in p["ctx"]["pending"]
    a = call("/api/approve", ctx=p["ctx"], approval_id=p["approval_id"])
    assert len(a["sent"]) == 2 and a["ctx"]["pending"] == {}
    assert {l["employee"] for l in a["draft"]["lines"]} == {"Omar Farooq", "Bilal Ahmed"}
    api._cache.clear()
    again = client.post("/api/approve", json={"ctx": a["ctx"], "approval_id": p["approval_id"]})
    assert again.status_code == 409
    # replaying the approval from the browser's state never pays twice
    assert {l["employee"] for l in call("/api/state", ctx=a["ctx"])["draft"]["lines"]} == {"Omar Farooq", "Bilal Ahmed"}


def test_invoice_of_pending_approval_can_be_opened():
    s = call("/api/state", ctx={})
    caps = [f["id"] for f in s["verify"]["findings"] if f["kind"] == "unusual_minutes"]
    d = call("/api/decide", ctx=s["ctx"], ids=caps, decision="pay_usual_minutes")
    p = call("/api/prepare", ctx=d["ctx"], employees=["Hina Raza"])
    api._cache.clear()
    r = client.post("/api/file", json={"ctx": p["ctx"], "kind": "invoice", "name": p["emails"][0]["attachment"]})
    assert r.status_code == 200 and r.content[:4] == b"%PDF"


def test_chat_without_key_fails_politely(monkeypatch):
    monkeypatch.setattr(api.llm, "providers", [])
    r = client.post("/api/chat", json={"ctx": {}, "message": "hello"})
    assert r.status_code == 503 and "panel" in r.json()["detail"]


def test_stale_paid_entries_are_dropped():
    s = call("/api/state", ctx={"paid": [["Omar Farooq"], ["Nobody"]]})     # Omar isn't payable: blocked
    assert s["ctx"]["paid"] == []
    assert "Omar Farooq" in {l["employee"] for l in s["draft"]["lines"]}
