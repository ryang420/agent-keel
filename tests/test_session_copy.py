"""Copying a session into another profile of the same tenant (docs/design/2026-11-28-session-copy.md)."""

import json

import httpx
import pytest

from keel.api import Keel, create_app
from keel.config import ServiceCredential
from keel.events import InMemoryEventBus
from keel.models import ImagePart, Message, ReasoningItem, TextPart, ToolCall
from keel.providers.base import ProviderRegistry
from keel.providers.fake import FakeProvider
from keel.runner import RunExecutor
from keel.store.base import ProfileTenantMismatch, SessionBusy, SessionExists, SessionNotFound

SRC = "console-src"
OLD_ROOT = "/workspace/keel/aaa/sessions"
NEW_ROOT = "/workspace/keel/bbb/sessions"
REWRITE = [(OLD_ROOT, NEW_ROOT)]


async def profiles(store):
    for profile_id, tenant in (("p1", 1), ("p2", 1), ("p3", 2)):
        await store.upsert_profile(profile_id, models=[], sandbox={}, soul="", skills=[], tenant_id=tenant)


async def conversation(store):
    """p1's session: an image, a tool round trip naming its own folder, reasoning, a compaction and a cwd."""
    await profiles(store)
    await store.ensure_session("p1", SRC, kind="console")
    blob = await store.put_blob("p1", SRC, "image/png", "aGVsbG8=")
    first = await store.append_message(SRC, None, Message("user", (TextPart("Chart sales"), ImagePart("image/png",
                                                                                                    blob_id=blob))))
    path = f"{OLD_ROOT}/{SRC}/charts/sales.html"
    await store.append_message(SRC, None, Message(
        "assistant", (), (ToolCall("c1", "terminal", json.dumps({"command": f"ls {path}"})),),
        reasoning=(ReasoningItem("fake", "m", "thinking", {"text": "secret"}),)))
    await store.append_message(SRC, None, Message("tool", (TextPart(f"{path}"),), (), "c1", "terminal"))
    last = await store.append_message(SRC, None, Message("assistant", (TextPart(f"Saved {SRC}/charts/sales.html"),)))
    await store.compact_session(SRC, summary=f"Charted sales into {path}", head_id=first.id, tail_id=first.id,
                                system_prompt="owner prompt", tools=["terminal"])
    await store.set_session_cwd(SRC, f"{OLD_ROOT}/{SRC}")
    await store.set_title("p1", SRC, "Sales chart", "user")
    return first, last


async def dump(store, session_id):
    session = await store.db.fetchrow("SELECT * FROM sessions WHERE id = ?", session_id)
    messages = await store.db.fetch("SELECT * FROM messages WHERE session_id = ? ORDER BY id", session_id)
    blobs = await store.db.fetch("SELECT * FROM blobs WHERE session_id = ? ORDER BY id", session_id)
    return dict(session), [dict(m) for m in messages], [dict(b) for b in blobs]


async def copy(store, **overrides):
    args = {"from_profile": "p1", "session_id": SRC, "to_profile": "p2", "new_session_id": "console-new",
            "tenant_id": 1, "rewrite": REWRITE, **overrides}
    return await store.copy_session(**args)


async def test_a_copy_carries_messages_images_and_compaction_and_leaves_the_source_alone(store, clock):
    first, last = await conversation(store)
    before = await dump(store, SRC)
    clock.now += 50
    result = await copy(store)

    assert await dump(store, SRC) == before
    session = result.session
    assert (session.id, session.profile_id, session.title, session.title_source, session.kind) == (
        "console-new", "p2", "Sales chart", "user", "console")
    assert session.last_active_at == clock.now and session.message_count == 4
    assert session.system_prompt is None and session.tools is None and session.model is None
    assert session.summary == f"Charted sales into {NEW_ROOT}/console-new/charts/sales.html"
    assert session.cwd == f"{NEW_ROOT}/console-new"
    assert (session.summary_head_id, session.summary_tail_id, session.pruned_id) == (
        result.message_ids[first.id], result.message_ids[first.id], result.message_ids[first.id])

    copied = await store.messages_after("console-new", 0)
    assert [m.id for m in copied] == [result.message_ids[i] for i in sorted(result.message_ids)]
    assert [m.message.role for m in copied] == ["user", "assistant", "tool", "assistant"]
    assert all(m.run_id is None and m.message.reasoning == () for m in copied)
    image = copied[0].message.parts[1]
    assert image.blob_id and image.blob_id != before[1][0]["parts"] and image.blob_id not in json.dumps(before[2])
    assert await store.get_blobs([image.blob_id], profile_id="p2", session_id="console-new") == {
        image.blob_id: ("image/png", "aGVsbG8=")}
    assert json.loads(copied[1].message.tool_calls[0].arguments) == {
        "command": f"ls {NEW_ROOT}/console-new/charts/sales.html"}
    assert copied[2].message.text == f"{NEW_ROOT}/console-new/charts/sales.html"
    assert copied[3].message.text == "Saved console-new/charts/sales.html"
    assert last.id in result.message_ids


async def test_inactive_messages_keep_their_flag(store):
    await conversation(store)
    await store.db.execute("UPDATE messages SET active = 0 WHERE session_id = ? AND role = 'tool'", SRC)
    await copy(store)
    rows = await store.db.fetch("SELECT role, active FROM messages WHERE session_id = ? ORDER BY id", "console-new")
    assert [(r["role"], r["active"]) for r in rows] == [("user", 1), ("assistant", 1), ("tool", 0), ("assistant", 1)]


async def test_a_title_the_target_uses_is_freed_and_kind_can_be_given(store):
    await conversation(store)
    await store.ensure_session("p2", "console-other")
    await store.set_title("p2", "console-other", "Sales chart", "user")
    result = await copy(store, kind="shared")
    assert (result.session.title, result.session.kind) == ("Sales chart (2)", "shared")


async def test_the_copy_is_found_by_history_search_of_the_target_only(store):
    await conversation(store)
    await copy(store)
    rows = await store.db.fetch("SELECT profile_id, session_id FROM message_search WHERE session_id = ?",
                                "console-new")
    assert rows and {(r["profile_id"], r["session_id"]) for r in rows} == {("p2", "console-new")}


async def nothing_copied(store):
    assert await store.db.fetchrow("SELECT id FROM sessions WHERE id = 'console-new'") is None
    assert await store.db.fetchrow("SELECT id FROM messages WHERE session_id = 'console-new'") is None
    assert await store.db.fetchrow("SELECT id FROM blobs WHERE session_id = 'console-new'") is None


@pytest.mark.parametrize("overrides, error", [
    ({"session_id": "console-missing"}, SessionNotFound),
    ({"from_profile": "p2"}, SessionNotFound),            # the session is not p2's
    ({"to_profile": "p3"}, ProfileTenantMismatch),        # target of another tenant
    ({"to_profile": "p9"}, ProfileTenantMismatch),        # target missing
    ({"tenant_id": 2}, ProfileTenantMismatch),            # source of another tenant
    ({"new_session_id": SRC}, SessionExists),
])
async def test_refusals_write_nothing(store, overrides, error):
    await conversation(store)
    with pytest.raises(error):
        await copy(store, **overrides)
    if overrides.get("new_session_id") != SRC:
        await nothing_copied(store)
    else:
        assert (await store.db.fetchrow("SELECT count(*) AS n FROM sessions"))["n"] == 1


async def test_a_session_with_a_run_in_flight_is_busy(store):
    await conversation(store)
    await store.create_run(profile_id="p1", session_id=SRC, provider="fake", model="m", reasoning_effort=None,
                           input_parts=[{"type": "text", "text": "more"}], instructions=None)
    with pytest.raises(SessionBusy):
        await copy(store)
    await nothing_copied(store)


# -- API ------------------------------------------------------------------------------------------------------------

@pytest.fixture
async def http(store):
    registry = ProviderRegistry()
    registry.register(FakeProvider())
    bus = InMemoryEventBus()
    keel = Keel(store=store, bus=bus, providers=registry, executor=RunExecutor(store, bus, registry),
                credentials=(ServiceCredential(1, "key-one"), ServiceCredential(2, "key-two")), max_running=1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(keel)), base_url="http://keel",
                                 headers={"Authorization": "Bearer key-one"}) as client:
        yield client


def body(**overrides):
    return {"to_profile": "p2", "session_id": "console-new", "rewrite": [list(p) for p in REWRITE], **overrides}


async def test_the_api_copies_and_maps_message_ids(http, store):
    first, _ = await conversation(store)
    response = await http.post(f"/v1/profiles/p1/sessions/{SRC}/copy", json=body())
    assert response.status_code == 201
    payload = response.json()
    assert payload["session"]["id"] == "console-new" and payload["session"]["title"] == "Sales chart"
    assert len(payload["message_ids"]) == 4 and str(first.id) in payload["message_ids"]
    listed = (await http.get("/v1/profiles/p2/sessions")).json()["data"]
    assert [s["id"] for s in listed] == ["console-new"]


@pytest.mark.parametrize("path, payload, status, code", [
    (f"/v1/profiles/p1/sessions/{SRC}/copy", body(to_profile="p3"), 404, "profile_not_found"),
    (f"/v1/profiles/p1/sessions/console-missing/copy", body(), 404, "session_not_found"),
    (f"/v1/profiles/p3/sessions/{SRC}/copy", body(), 404, "profile_not_found"),
    (f"/v1/profiles/p1/sessions/{SRC}/copy", body(session_id=SRC), 409, "session_exists"),
    (f"/v1/profiles/p1/sessions/{SRC}/copy", body(session_id="../x"), 400, "invalid_input"),
    (f"/v1/profiles/p1/sessions/{SRC}/copy", body(to_profile=None), 400, "invalid_input"),
    (f"/v1/profiles/p1/sessions/{SRC}/copy", body(kind="Bad Kind"), 400, "invalid_input"),
    (f"/v1/profiles/p1/sessions/{SRC}/copy", body(rewrite=[["a"]]), 400, "invalid_input"),
    (f"/v1/profiles/p1/sessions/{SRC}/copy", body(rewrite=[["a", 'b"c']]), 400, "invalid_input"),
    (f"/v1/profiles/p1/sessions/{SRC}/copy", body(rewrite=[["a", ""]]), 400, "invalid_input"),
    (f"/v1/profiles/p1/sessions/{SRC}/copy", body(rewrite=[["a", "b"]] * 9), 400, "invalid_input"),
])
async def test_api_refusals(http, store, path, payload, status, code):
    await conversation(store)
    response = await http.post(path, json=payload)
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)


async def test_another_tenants_key_cannot_copy_out_of_this_tenant(http, store):
    await conversation(store)
    response = await http.post(f"/v1/profiles/p1/sessions/{SRC}/copy", json=body(to_profile="p3"),
                               headers={"Authorization": "Bearer key-two"})
    assert response.status_code == 404


async def test_api_busy(http, store):
    await conversation(store)
    await store.create_run(profile_id="p1", session_id=SRC, provider="fake", model="m", reasoning_effort=None,
                           input_parts=[{"type": "text", "text": "more"}], instructions=None)
    response = await http.post(f"/v1/profiles/p1/sessions/{SRC}/copy", json=body())
    assert (response.status_code, response.json()["error"]["code"]) == (409, "session_busy")
