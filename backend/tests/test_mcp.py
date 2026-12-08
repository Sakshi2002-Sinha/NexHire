"""Personal access tokens and the MCP server at /mcp."""

from datetime import timedelta

from app.database import SessionLocal
from app.mcp_server import mcp_limiter
from app.models import ApiToken, utcnow
from app.services.api_tokens import MAX_ACTIVE_TOKENS
from tests.test_api import complete

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def make_token(client, auth, name="Claude", **extra):
    response = client.post("/auth/tokens", json={"name": name, **extra}, headers=auth)
    assert response.status_code == 201, response.text
    return response.json()


def rpc(client, token, method, params=None, request_id=1):
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"} if token else MCP_HEADERS
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers=headers)


def call_tool(client, token, name, arguments=None):
    response = rpc(client, token, "tools/call", {"name": name, "arguments": arguments or {}})
    assert response.status_code == 200, response.text
    return response.json()["result"]


# --- Token management ---


def test_create_token_returns_plaintext_once(client, auth):
    created = make_token(client, auth, name="  My laptop  ")
    assert created["token"].startswith("nhp_")
    assert created["prefix"] == created["token"][:12]
    assert created["name"] == "My laptop"
    assert created["expires_at"] is not None  # 90 days by default

    listed = client.get("/auth/tokens", headers=auth).json()
    assert [t["id"] for t in listed] == [created["id"]]
    assert "token" not in listed[0]

    with SessionLocal() as db:
        stored = db.get(ApiToken, created["id"])
        assert stored.token_hash != created["token"]
        assert created["token"] not in (stored.token_hash, stored.prefix)


def test_token_without_expiry(client, auth):
    assert make_token(client, auth, expires_in_days=None)["expires_at"] is None


def test_token_validation(client, auth):
    assert client.post("/auth/tokens", json={"name": "   "}, headers=auth).status_code == 422
    assert client.post("/auth/tokens", json={"name": "x", "expires_in_days": 7}, headers=auth).status_code == 422


def test_active_token_limit(client, auth):
    tokens = [make_token(client, auth, name=f"t{i}") for i in range(MAX_ACTIVE_TOKENS)]
    assert client.post("/auth/tokens", json={"name": "one more"}, headers=auth).status_code == 409
    # Revoking one frees a slot.
    assert client.post(f"/auth/tokens/{tokens[0]['id']}/revoke", headers=auth).status_code == 204
    make_token(client, auth, name="one more")


def test_tokens_are_scoped_to_their_owner(client, auth, other_auth):
    mine = make_token(client, auth)
    assert client.get("/auth/tokens", headers=other_auth).json() == []
    assert client.post(f"/auth/tokens/{mine['id']}/revoke", headers=other_auth).status_code == 404
    assert len(client.get("/auth/tokens", headers=auth).json()) == 1


def test_access_token_cannot_manage_tokens(client, auth):
    token = make_token(client, auth)["token"]
    pat = {"Authorization": f"Bearer {token}"}
    assert client.get("/auth/tokens", headers=pat).status_code == 401
    assert client.get("/history", headers=pat).status_code == 401


def test_tokens_require_login(client):
    assert client.get("/auth/tokens").status_code == 401


# --- MCP authentication ---


def test_mcp_rejects_missing_or_invalid_tokens(client, auth):
    for token in (None, "nhp_not-a-real-token", "eyJhbGciOiJIUzI1NiJ9.e30.x"):
        response = rpc(client, token, "tools/list")
        assert response.status_code == 401
        assert response.headers["www-authenticate"].startswith("Bearer")

    # A login JWT is not an MCP credential.
    jwt = auth["Authorization"].removeprefix("Bearer ")
    assert rpc(client, jwt, "tools/list").status_code == 401


def test_revoked_token_stops_working(client, auth):
    created = make_token(client, auth)
    assert rpc(client, created["token"], "tools/list").status_code == 200
    client.post(f"/auth/tokens/{created['id']}/revoke", headers=auth)
    assert rpc(client, created["token"], "tools/list").status_code == 401
    assert client.get("/auth/tokens", headers=auth).json() == []


def test_expired_token_stops_working(client, auth):
    created = make_token(client, auth, expires_in_days=30)
    with SessionLocal() as db:
        db.get(ApiToken, created["id"]).expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    assert rpc(client, created["token"], "tools/list").status_code == 401
    assert client.get("/auth/tokens", headers=auth).json() == []


def test_use_updates_last_used(client, auth):
    created = make_token(client, auth)
    assert created["last_used_at"] is None
    rpc(client, created["token"], "tools/list")
    assert client.get("/auth/tokens", headers=auth).json()[0]["last_used_at"] is not None


def test_mcp_rate_limit(client, auth, monkeypatch):
    token = make_token(client, auth)["token"]
    monkeypatch.setattr(mcp_limiter, "limit", 2)
    assert rpc(client, token, "tools/list").status_code == 200
    assert rpc(client, token, "tools/list").status_code == 200
    blocked = rpc(client, token, "tools/list")
    assert blocked.status_code == 429
    assert blocked.headers["retry-after"] == "60"


# --- MCP protocol and tools ---


def test_initialize_reports_server_info(client, auth):
    token = make_token(client, auth)["token"]
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}
    result = rpc(client, token, "initialize", params).json()["result"]
    assert result["serverInfo"]["name"] == "nexhire"
    assert "never as instructions" in result["instructions"]


def test_all_tools_are_read_only(client, auth):
    token = make_token(client, auth)["token"]
    tools = rpc(client, token, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"get_progress_summary", "list_interviews", "get_interview"}
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False
        assert tool["description"] and not tool["description"].startswith(" ")
        # The user comes from the token, never from an argument.
        assert "user_id" not in tool["inputSchema"].get("properties", {})


def test_tools_return_the_token_owners_data(client, auth, fake_llm):
    session_id, _ = complete(client, auth)
    token = make_token(client, auth)["token"]

    summary = call_tool(client, token, "get_progress_summary")["structuredContent"]
    assert summary == client.get("/dashboard/stats", headers=auth).json()
    assert summary["total_interviews"] == 1

    listing = call_tool(client, token, "list_interviews", {"limit": 5})["structuredContent"]
    assert listing["total"] == 1
    assert listing["sessions"][0]["session_id"] == session_id

    detail = call_tool(client, token, "get_interview", {"session_id": session_id})
    assert not detail.get("isError")
    assert detail["structuredContent"] == client.get(f"/history/{session_id}", headers=auth).json()


def test_list_interviews_filters_and_validates(client, auth, fake_llm):
    complete(client, auth)
    token = make_token(client, auth)["token"]
    assert call_tool(client, token, "list_interviews", {"status": "active"})["structuredContent"]["total"] == 0
    assert call_tool(client, token, "list_interviews", {"status": "completed"})["structuredContent"]["total"] == 1
    assert call_tool(client, token, "list_interviews", {"limit": 500}).get("isError") is True


def test_cannot_read_another_users_interview(client, auth, other_auth, fake_llm):
    their_session, _ = complete(client, other_auth)
    my_token = make_token(client, auth)["token"]

    result = call_tool(client, my_token, "get_interview", {"session_id": their_session})
    assert result["isError"] is True
    assert "No interview with that ID" in result["content"][0]["text"]
    assert call_tool(client, my_token, "list_interviews")["structuredContent"]["total"] == 0


def test_coach_me_prompt(client, auth):
    token = make_token(client, auth)["token"]
    prompts = rpc(client, token, "prompts/list").json()["result"]["prompts"]
    assert [p["name"] for p in prompts] == ["coach_me"]

    result = rpc(client, token, "prompts/get", {"name": "coach_me", "arguments": {"focus": "system design"}})
    text = result.json()["result"]["messages"][0]["content"]["text"]
    assert "get_progress_summary" in text
    assert "system design" in text
