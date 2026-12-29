"""W5 harbor-files localhost API: token identity, scope isolation, ingest through the spool."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from files_helpers import TOKENS, Env

from agent_harbor.files.callers import TokenRegistry

PDF = b"%PDF-1.4\n" + b"recibo telmex\n" * 20


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.db.close()


@pytest.fixture
def client(env):
    from agent_harbor.files.api import create_app

    return TestClient(create_app(env.svc, TokenRegistry(env.db, source=TOKENS.get)))


def auth(caller: str) -> dict:
    return {"Authorization": f"Bearer {TOKENS['tok-' + caller]}"}


def test_health_is_open_everything_else_needs_a_token(client):
    h = client.get("/v1/health")
    assert h.status_code == 200 and h.json()["service"] == "harbor-files"
    assert client.get("/v1/find", params={"q": "x"}).status_code == 401
    assert (
        client.get("/v1/find", params={"q": "x"}, headers={"Authorization": "Bearer " + "z" * 40}).status_code
        == 401
    )
    assert client.get("/v1/files/1", headers={"Authorization": "Bearer short"}).status_code == 401


def test_ingest_find_decide_and_scope_isolation(env, client):
    payload = env.cfg.tmp_dir / "dl.bin"
    payload.write_bytes(PDF)
    body = {"id": "m-1", "file": str(payload), "source": {"original_name": "Recibo.pdf", "chat_id": "5"}}
    # the caller name in a body is never trusted: there is no field for it, identity is the token
    r = client.post("/v1/ingest", json=body, headers=auth("pilot"))
    assert r.status_code == 202 and r.json()["scope"] == "personal"
    assert (env.cfg.spool_in / "pilot" / "m-1.json").exists()
    env.svc.tick(now=0.0)
    fid = env.db.one("SELECT file_id FROM file")["file_id"]

    assert client.get(f"/v1/files/{fid}", headers=auth("pilot")).json()["status"] == "landed"
    assert client.get(f"/v1/files/{fid}", headers=auth("family")).status_code == 404
    assert client.get("/v1/files/999", headers=auth("pilot")).status_code == 404
    r = client.post(
        f"/v1/files/{fid}/decision", json={"action": "change", "category": "finance"}, headers=auth("family")
    )
    assert r.status_code == 403  # review fix wave A: only `pilot` decides (checked before any lookup)
    r = client.post(
        f"/v1/files/{fid}/decision", json={"action": "change", "category": "nope"}, headers=auth("pilot")
    )
    assert r.status_code == 422
    r = client.post(
        f"/v1/files/{fid}/decision",
        json={"action": "change", "category": "home", "subject": "telmex", "title": "Recibo Telmex"},
        headers=auth("pilot"),
    )
    assert r.status_code == 200 and r.json()["status"] == "filed"
    r = client.post(f"/v1/files/{fid}/decision", json={"action": "reject"}, headers=auth("pilot"))
    assert r.status_code == 409

    found = client.get("/v1/find", params={"q": "telmex"}, headers=auth("pilot")).json()["results"]
    assert [x["file_id"] for x in found] == [fid] and "inbox_path" not in found[0]
    assert client.get("/v1/find", params={"q": "telmex"}, headers=auth("family")).json()["results"] == []
    assert (
        client.get(
            "/v1/find", params={"q": "telmex", "scope": "personal"}, headers=auth("family")
        ).status_code
        == 403
    )
    # W18: /reprocess is queued now (was W9's 501); another scope's file is not found
    r = client.post(f"/v1/files/{fid}/reprocess", headers=auth("pilot"))
    assert r.status_code == 202 and r.json()["queued"] is True
    assert client.post(f"/v1/files/{fid}/reprocess", headers=auth("family")).status_code == 404


def test_ingest_refuses_bad_scope_and_paths(env, client, tmp_path):
    payload = env.cfg.tmp_dir / "dl.bin"
    payload.write_bytes(PDF)
    r = client.post(
        "/v1/ingest", json={"id": "a", "file": str(payload), "scope": "family/shared"}, headers=auth("pilot")
    )
    assert r.status_code == 403
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    r = client.post("/v1/ingest", json={"id": "b", "file": str(outside)}, headers=auth("pilot"))
    assert r.status_code == 422
    r = client.post("/v1/ingest", json={"id": "../c", "file": str(payload)}, headers=auth("pilot"))
    assert r.status_code == 422
    assert not list((env.cfg.spool_in / "pilot").glob("*.json"))


def test_cli_migrate_and_register_caller(tmp_path, monkeypatch, capsys):
    from agent_harbor.files.__main__ import main
    from agent_harbor.files.store import FilesDB

    monkeypatch.setenv("HARBOR_HOME", str(tmp_path))
    assert main(["migrate"]) == 0
    args = ["register-caller", "--name", "pilot", "--token-keychain", "harbor-files-token-pilot"]
    assert main([*args, "--scopes", "personal,project:*", "--default-scope", "personal"]) == 0
    assert "caller pilot" in capsys.readouterr().out
    db = FilesDB(tmp_path / "data" / "files.sqlite")
    assert db.one("SELECT token_keychain FROM caller")[0] == "harbor-files-token-pilot"
    db.close()
