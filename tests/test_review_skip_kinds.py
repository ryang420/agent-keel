"""Session kinds the memory review skips (docs/design/2026-11-29-review-skip-kinds.md)."""

import httpx
import pytest

from keel.api import Keel, create_app
from keel.config import ServiceCredential
from keel.events import InMemoryEventBus
from keel.models import Message, TextPart
from keel.providers.base import ProviderRegistry
from keel.providers.fake import FakeProvider
from keel.runner import RunExecutor

LEASE = 30.0
RULES = {"turns": 1, "idle_seconds": 60.0, "max_age_seconds": 600.0}
PROFILE = {"models": [{"provider": "fake", "model": "m"}], "sandbox": {}, "soul": "", "skills": [], "memory": True}


async def profile(store, skip=(), memory=True):
    return await store.upsert_profile("p1", models=[{"provider": "fake", "model": "m"}], sandbox={}, soul="",
                                      skills=[], memory=memory, memory_review_skip_kinds=skip)


async def completed(store, session, kind=None):
    await store.ensure_session("p1", session, kind=kind)
    run = await store.create_run(profile_id="p1", session_id=session, provider="fake", model="m",
                                 reasoning_effort=None, input_parts=[{"type": "text", "text": "Use the skill."}],
                                 instructions=None)
    await store.append_message(session, run.id, Message("user", (TextPart("Use the skill."),)))
    await store.append_message(session, run.id, Message("assistant", (TextPart("Done."),)))
    await store.finish_run(run.id, "completed", output="Done.")


async def reviewed_sessions(store) -> set[str]:
    return {row["session_id"] for row in await store.db.fetch("SELECT session_id FROM memory_reviews")}


async def claimed(store, clock) -> list[str]:
    """Every session the queue turns into a job, claiming and releasing one at a time."""
    clock.now += 60
    sessions = []
    while (claim := await store.claim_review("w1", LEASE, **RULES)) is not None:
        sessions.append(claim.job.session_id)
        await store.release_review(claim)
        await store.db.execute("UPDATE memory_review_jobs SET status = 'done' WHERE id = ?", claim.job.id)
    return sessions


@pytest.fixture
def queue(store, clock):
    store.coordination_clock = clock
    return store


async def test_a_skipped_kind_is_never_marked_or_queued(queue, clock):
    await profile(queue, skip=("job",))
    await completed(queue, "s-job", kind="job")
    await completed(queue, "s-chat", kind="chat")
    await completed(queue, "s-none")
    assert await reviewed_sessions(queue) == {"s-chat", "s-none"}
    assert sorted(await claimed(queue, clock)) == ["s-chat", "s-none"]


async def test_skipping_a_kind_drops_its_waiting_ranges_and_jobs_but_not_others(queue, clock):
    await profile(queue)
    await completed(queue, "s-job", kind="job")
    await completed(queue, "s-chat", kind="chat")
    clock.now += 60
    first = await queue.claim_review("w1", LEASE, **RULES)
    await queue.release_review(first)  # one session now has a pending job, the other only a range
    await profile(queue, skip=("job",))
    assert await reviewed_sessions(queue) == {"s-chat"}
    jobs = await queue.db.fetch("SELECT session_id FROM memory_review_jobs")
    assert {row["session_id"] for row in jobs} <= {"s-chat"}


async def test_a_running_review_of_a_newly_skipped_kind_finishes(queue, clock):
    await profile(queue)
    await completed(queue, "s-job", kind="job")
    clock.now += 60
    running = await queue.claim_review("w1", LEASE, **RULES)
    await profile(queue, skip=("job",))
    row = await queue.db.fetchrow("SELECT status FROM memory_review_jobs WHERE id = ?", running.job.id)
    assert row["status"] == "running"


async def test_a_session_given_a_skipped_kind_later_is_not_queued(queue, clock):
    await profile(queue, skip=("job",))
    await completed(queue, "s1")
    await queue.set_session_kind("p1", "s1", "job")
    assert await claimed(queue, clock) == []
    await profile(queue, skip=("job",))
    assert await reviewed_sessions(queue) == set()


async def test_the_list_is_stored_and_omitting_it_clears_it(queue):
    assert (await profile(queue, skip=("job", "batch"))).memory_review_skip_kinds == ("job", "batch")
    assert (await profile(queue)).memory_review_skip_kinds == ()


@pytest.fixture
async def client(store):
    registry = ProviderRegistry()
    registry.register(FakeProvider())
    bus = InMemoryEventBus()
    keel = Keel(store=store, bus=bus, providers=registry, executor=RunExecutor(store, bus, registry),
                credentials=(ServiceCredential(1, "key-one"),), max_running=1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(keel)), base_url="http://keel",
                                 headers={"Authorization": "Bearer key-one"}) as http:
        yield http, store


async def test_the_api_takes_echoes_and_resets_the_list(client):
    http, store = client
    ok = await http.put("/v1/profiles/p1", json={**PROFILE, "memory_review_skip_kinds": ["mapping"]})
    assert ok.status_code == 200 and ok.json()["memory_review_skip_kinds"] == ["mapping"]
    assert (await store.get_profile("p1")).memory_review_skip_kinds == ("mapping",)
    assert (await http.put("/v1/profiles/p1", json=PROFILE)).json()["memory_review_skip_kinds"] == []
    off = await http.put("/v1/profiles/p1", json={**PROFILE, "memory": False, "memory_review_skip_kinds": ["job"]})
    assert off.status_code == 200 and off.json()["memory_review_skip_kinds"] == ["job"]


@pytest.mark.parametrize("value", ["mapping", [1], ["Mapping"], ["a b"], ["job", "job"], [f"k{i}" for i in range(17)]])
async def test_the_api_refuses_an_invalid_list(client, value):
    http, _ = client
    bad = await http.put("/v1/profiles/p1", json={**PROFILE, "memory_review_skip_kinds": value})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_input"
