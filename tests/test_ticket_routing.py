"""
Ticket routing fields: brand, group, requester by email, private first comment,
and user lookup by email. Exercised through the MCP tool layer against a mocked
Zendesk so the wire format sent to Zendesk is what gets asserted.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
import responses

from zendesk_mcp_server.tokens import TokenSet, TokenStore

SUBDOMAIN = "example"
CLIENT_ID = "zendesk-mcp-client"
API = f"https://{SUBDOMAIN}.zendesk.com/api/v2"
BEARER = "Bearer oauth-access-token"

CREATED = {
    "id": 101,
    "subject": "Backup power install",
    "description": "Internal context",
    "status": "new",
    "priority": None,
    "type": None,
    "created_at": "2026-12-11T10:00:00Z",
    "updated_at": "2026-12-11T10:00:00Z",
    "requester_id": 555,
    "assignee_id": None,
    "organization_id": None,
    "brand_id": 11,
    "group_id": 22,
    "tags": ["gm_backup_power"],
}

EXISTING = {**CREATED, "id": 42, "brand_id": 1, "group_id": 2}


@pytest.fixture
def srv(monkeypatch, tmp_path):
    token_file = tmp_path / "tokens.json"
    TokenStore(token_file).save(
        TokenSet(
            access_token="oauth-access-token",
            subdomain=SUBDOMAIN,
            client_id=CLIENT_ID,
            refresh_token="oauth-refresh-token",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
            refresh_token_expires_at=datetime.now(timezone.utc) + timedelta(days=90),
            scope="tickets:read tickets:write ticket_attachments:read users:read hc:read",
        )
    )
    monkeypatch.setenv("ZENDESK_SUBDOMAIN", SUBDOMAIN)
    monkeypatch.setenv("ZENDESK_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("ZENDESK_TOKEN_FILE", str(token_file))
    from zendesk_mcp_server import server as server_module

    monkeypatch.setattr(server_module, "_zendesk_client", None)
    return server_module


def call(srv, name, args):
    return asyncio.run(srv.handle_call_tool(name, args))


def sent_ticket(method="POST"):
    req = [c.request for c in responses.calls if c.request.method == method][0]
    assert req.headers["Authorization"] == BEARER
    return json.loads(req.body)["ticket"]


@responses.activate
def test_create_ticket_sends_brand_group_requester_email_and_private_note(srv):
    responses.add(responses.POST, f"{API}/tickets.json", json={"ticket": CREATED}, status=201)

    result = call(srv, "create_ticket", {
        "subject": "Backup power install",
        "description": "Internal context",
        "brand_id": 11,
        "group_id": 22,
        "requester_email": "customer@example.com",
        "requester_name": "Pat Customer",
        "comment_public": False,
        "tags": ["gm_backup_power"],
    })

    sent = sent_ticket()
    assert sent["brand_id"] == 11
    assert sent["group_id"] == 22
    assert sent["requester"] == {"email": "customer@example.com", "name": "Pat Customer"}
    assert "requester_id" not in sent
    assert sent["comment"] == {"body": "Internal context", "public": False}
    assert sent["tags"] == ["gm_backup_power"]

    body = json.loads(result[0].text)
    assert body["ticket"]["id"] == 101
    assert body["ticket"]["brand_id"] == 11
    assert body["ticket"]["group_id"] == 22
    assert body["ticket"]["requester_id"] == 555


@responses.activate
def test_create_ticket_defaults_unchanged(srv):
    """Old callers get a public first comment and no new fields on the wire."""
    responses.add(responses.POST, f"{API}/tickets.json", json={"ticket": CREATED}, status=201)

    call(srv, "create_ticket", {"subject": "s", "description": "d", "requester_id": 7})

    sent = sent_ticket()
    assert sent["comment"] == {"body": "d", "public": True}
    assert sent["requester_id"] == 7
    for key in ("brand_id", "group_id", "requester", "assignee_id", "tags"):
        assert key not in sent


@pytest.mark.parametrize("args, msg", [
    ({"requester_id": 7, "requester_email": "a@b.com"}, "not both"),
    ({"requester_name": "Pat"}, "needs requester_email"),
])
@responses.activate
def test_create_ticket_rejects_bad_requester_combos_without_calling_zendesk(srv, args, msg):
    result = call(srv, "create_ticket", {"subject": "s", "description": "d", **args})

    assert result[0].text.startswith("Error:")
    assert msg in result[0].text
    assert len(responses.calls) == 0


@responses.activate
def test_create_ticket_surfaces_zendesk_errors(srv):
    responses.add(
        responses.POST, f"{API}/tickets.json",
        json={"error": "RecordInvalid", "details": {"brand_id": [{"description": "invalid"}]}},
        status=422,
    )

    result = call(srv, "create_ticket", {"subject": "s", "description": "d", "brand_id": 999})

    assert result[0].text.startswith("Error: Failed to create ticket: HTTP 422")
    assert "brand_id" in result[0].text


@responses.activate
def test_update_ticket_sets_brand_and_group(srv):
    responses.add(responses.GET, f"{API}/tickets/42.json", json={"ticket": EXISTING})
    responses.add(
        responses.PUT, f"{API}/tickets/42.json",
        json={"ticket": EXISTING, "audit": {"id": 1, "ticket_id": 42, "events": []}},
    )

    call(srv, "update_ticket", {"ticket_id": 42, "brand_id": 11, "group_id": 22})

    sent = sent_ticket("PUT")
    assert sent["brand_id"] == 11
    assert sent["group_id"] == 22


@responses.activate
def test_find_user_by_email(srv):
    responses.add(
        responses.GET, f"{API}/users/search.json",
        json={"users": [{"id": 555, "name": "Pat", "email": "customer@example.com",
                         "role": "end-user", "organization_id": None, "phone": "x"}]},
    )

    result = call(srv, "find_user_by_email", {"email": " customer@example.com "})

    req = responses.calls[0].request
    assert req.headers["Authorization"] == BEARER
    assert "query=email%3Acustomer%40example.com" in req.url
    users = json.loads(result[0].text)["users"]
    assert users == [{"id": 555, "name": "Pat", "email": "customer@example.com",
                      "role": "end-user", "organization_id": None}]


@responses.activate
def test_find_user_by_email_no_match(srv):
    responses.add(responses.GET, f"{API}/users/search.json", json={"users": []})

    result = call(srv, "find_user_by_email", {"email": "nobody@example.com"})

    assert json.loads(result[0].text)["users"] == []


def test_find_user_by_email_requires_email(srv):
    result = call(srv, "find_user_by_email", {})
    assert result[0].text.startswith("Error:")


def test_tool_schemas_expose_new_fields(srv):
    tools = {t.name: t for t in asyncio.run(srv.handle_list_tools())}
    create = tools["create_ticket"].inputSchema["properties"]
    for field in ("brand_id", "group_id", "requester_email", "requester_name", "comment_public"):
        assert field in create
    update = tools["update_ticket"].inputSchema["properties"]
    assert "brand_id" in update and "group_id" in update
    assert "find_user_by_email" in tools
