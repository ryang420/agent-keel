"""The HTTP API (spec §2): profiles, runs with replayable SSE events, and sessions."""

from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass, field
import json
import logging
import re
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from keel.commands import CommandError, parse_command
from keel.config import derived_tenant_id, tenant_id_for
from keel.deletion import (
    ProfileDeletionBusyError, ProfileDeletionService, ProfileDeletionUnavailableError,
)
from keel.memory import joined
from keel.models import part_to_dict, ImagePart, TextPart
from keel.sandbox.base import PolicyError, parse_policy, private_mount_conflict, profile_mount_root
from keel.sandbox.records import SandboxBusy
from keel.store.base import (
    ACTIVE, TERMINAL, TERMINAL_EVENT, ProfileDeletionBusy, ProfileDeletionConflict, ProfileIncarnationMismatch,
    ProfileTenantMismatch, MemorySource, ReviewNotRetryable, ReviewSourceGone, SessionBusy, SessionExists,
    SessionKindConflict, SessionNotFound, TitleInUse,
)
from keel.store.reviews import REVIEW_STATUSES
from keel.titles import sanitize_title
from keel.verify import VerifyError, verify_model

log = logging.getLogger(__name__)
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_KIND = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_TERMINAL_EVENTS = frozenset(TERMINAL_EVENT.values())
_KEEPALIVE_SECONDS = 15.0
_HEALTH_TIMEOUT_SECONDS = 3.0
IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_B64_CHARS = (MAX_IMAGE_BYTES + 2) // 3 * 4  # the longest base64 text a permitted image can have
# A command run has no model: these model-run fields are refused rather than ignored.
_MODEL_FIELDS = ("provider", "model", "input", "instructions", "reasoning_effort", "file_context")


@dataclass
class Keel:
    store: object
    bus: object
    providers: object
    executor: object
    credentials: tuple
    max_running: int
    sandbox_mount_root: str | None = None
    sandbox_resolver_dir: str | None = None
    background: object = None
    coordinator: object = None
    command_timeout_max_s: int = 3600
    service_secret: str | None = field(default=None, repr=False)
    provisioned_tenants: set = field(default_factory=set, repr=False)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        """Carry an HTTP status, stable error code and client-facing message."""
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _error(status: int, code: str, message: str) -> JSONResponse:
    """Build the API's standard JSON error envelope with the given HTTP status."""
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _check_kind(value, what: str) -> str | None:
    """A session kind, None when absent, or 400 invalid_input."""
    if value is None:
        return None
    if not isinstance(value, str) or not _KIND.fullmatch(value):
        raise ApiError(400, "invalid_input", f"{what} must be 1–32 lowercase letters, digits, '_' or '-', "
                                             "starting with a letter.")
    return value


MAX_SKIP_KINDS = 16


def _skip_kinds(value) -> tuple[str, ...]:
    """A profile's memory_review_skip_kinds: () when absent, or 400 invalid_input."""
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_SKIP_KINDS:
        raise ApiError(400, "invalid_input", f"memory_review_skip_kinds must be a list of at most {MAX_SKIP_KINDS} "
                                             "session kinds.")
    kinds = tuple(_check_kind(kind, "Each memory_review_skip_kinds entry") for kind in value)
    if None in kinds or len(set(kinds)) != len(kinds):
        raise ApiError(400, "invalid_input", "memory_review_skip_kinds must list distinct session kinds.")
    return kinds


def _session_cursor(session) -> str:
    """The opaque list cursor after `session`: its (last_active_at, id)."""
    raw = json.dumps([session.last_active_at, session.id]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _parse_session_cursor(value: str) -> tuple[float, str]:
    try:
        decoded = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        decoded = None
    if (not isinstance(decoded, list) or len(decoded) != 2 or isinstance(decoded[0], bool)
            or not isinstance(decoded[0], (int, float)) or not isinstance(decoded[1], str)):
        raise ApiError(400, "invalid_input", "cursor is not a session list cursor.")
    return float(decoded[0]), decoded[1]


def _check_id(value: str, what: str) -> str:
    """Return a valid identifier, or raise 400 invalid_input using what as its label."""
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ApiError(400, "invalid_input", f"{what} must be 1–128 letters, digits, '.', '_' or '-'.")
    return value


_MAX_REWRITES = 8
_MAX_REWRITE_CHARS = 1024
# Refused in a rewrite: the pairs are applied inside JSON text (tool-call arguments), where these would need escaping.
_REWRITE_UNSAFE = re.compile(r'["\\\x00-\x1f\x7f]')


def _check_rewrite(value) -> list[tuple[str, str]]:
    """A session copy's rewrite pairs: at most 8 [old, new] strings of 1–1,024 characters, none with a quote,
    backslash or control character; or 400 invalid_input."""
    if value is None:
        return []
    message = (f"rewrite must be a list of at most {_MAX_REWRITES} [old, new] pairs of 1–{_MAX_REWRITE_CHARS} "
               "characters without quotes, backslashes or control characters.")
    if not isinstance(value, list) or len(value) > _MAX_REWRITES:
        raise ApiError(400, "invalid_input", message)
    pairs = []
    for pair in value:
        if (not isinstance(pair, list) or len(pair) != 2
                or not all(isinstance(text, str) and 0 < len(text) <= _MAX_REWRITE_CHARS
                           and not _REWRITE_UNSAFE.search(text) for text in pair)):
            raise ApiError(400, "invalid_input", message)
        pairs.append((pair[0], pair[1]))
    return pairs


async def _json_body(request: Request) -> dict:
    """Parse a JSON object body; reject malformed JSON and other values with 400 invalid_input."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_input", "The request body must be a JSON object.")
    return body


def run_json(run) -> dict:
    """Serialize a stored run's identity, kind, status, output, usage, errors and timestamps (and a command run's
    command)."""
    body = {"run_id": run.id, "status": run.status, "session_id": run.session_id, "provider": run.provider,
            "model": run.model, "reasoning_effort": run.reasoning_effort, "output": run.output,
            "usage": run.usage.to_dict(), "error_code": run.error_code, "error": run.error,
            "created_at": run.created_at, "started_at": run.started_at, "finished_at": run.finished_at,
            "kind": run.kind}
    if run.command is not None:
        body["command"] = run.command
    return body


def message_json(stored) -> dict:
    """Serialize a stored message, including multimodal parts, tool calls and run metadata."""
    message = stored.message
    return {
        "id": stored.id, "role": message.role, "content": message.text,
        "parts": [part_to_dict(p) for p in message.parts],
        "tool_calls": [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                       for c in message.tool_calls] or None,
        "tool_call_id": message.tool_call_id, "tool_name": message.tool_name,
        "run_id": stored.run_id, "created_at": stored.created_at,
    }


def memory_item_json(item) -> dict:
    """Serialize an active memory entry with the source of its latest change."""
    return {"id": item.id, "text": item.text, "version": item.version, "created_at": item.created_at,
            "updated_at": item.updated_at, "source": {"kind": item.source_kind, "run_id": item.run_id,
                                                      "session_id": item.session_id, "message_id": item.message_id}}


def review_json(job) -> dict:
    """Serialize a memory review job: its bounds, status, error and per-attempt usage, never transcript text."""
    return {"id": job.id, "session_id": job.session_id, "status": job.status, "attempts": job.attempts,
            "error_code": job.error_code, "error": job.error, "provider": job.provider, "model": job.model,
            "source": {"after_message_id": job.source_from, "through_message_id": job.source_through},
            "cursor": {"message_id": job.cursor_message, "offset": job.cursor_offset}, "usage": job.usage,
            "created_at": job.created_at, "updated_at": job.updated_at, "finished_at": job.finished_at}


def session_json(session) -> dict:
    """Serialize a session's identity, title, timestamps and message count."""
    return {"id": session.id, "title": session.title, "title_source": session.title_source,
            "created_at": session.created_at, "last_active_at": session.last_active_at,
            "message_count": session.message_count, "kind": session.kind}


def _sse_frame(event) -> str:
    """Serialize one stored event as an SSE frame, preserving the existing payload and cursor fields."""
    payload = {**event.data, "seq": event.seq, "type": event.type, "run_id": event.run_id, "at": event.at}
    return f"id: {event.seq}\nevent: {event.type}\ndata: {json.dumps(payload)}\n\n"


def _workdir(profile) -> str | None:
    """The profile's sandbox workdir, or None for a profile without a sandbox."""
    workdir = profile.sandbox.get("workdir") if profile.sandbox else None
    return workdir if isinstance(workdir, str) else None


def _input_parts(body: dict) -> list[dict]:
    """Validate and normalize text/image input, appending non-empty file_context as text.

    Reject empty input, unsupported parts and invalid or oversized images with 400 invalid_input.
    Image parts retain base64 data here; start_run replaces it with stored blob references.
    """
    raw = body.get("input")
    if isinstance(raw, str):
        parts = [{"type": "text", "text": raw}]
    elif isinstance(raw, list) and all(isinstance(p, dict) for p in raw):
        parts = raw
    else:
        raise ApiError(400, "invalid_input", "input must be a string or a list of parts.")
    out: list[dict] = []
    for part in parts:
        if part.get("type") == "image":
            media, data = part.get("media_type"), part.get("data")
            if media not in IMAGE_TYPES:
                raise ApiError(400, "invalid_input", f"An image's media_type must be one of {', '.join(IMAGE_TYPES)}.")
            if isinstance(data, str) and len(data) > MAX_IMAGE_B64_CHARS:  # checked before decoding anything
                raise ApiError(400, "invalid_input", "Each image must be at most 5 MB.")
            try:
                size = len(base64.b64decode(data, validate=True)) if isinstance(data, str) else None
            except (binascii.Error, ValueError):
                size = None
            if size is None:
                raise ApiError(400, "invalid_input",
                               "An image's data must be raw standard base64 (no data: prefix, no line breaks).")
            if size == 0:
                raise ApiError(400, "invalid_input", "An image must not be empty.")
            if size > MAX_IMAGE_BYTES:
                raise ApiError(400, "invalid_input", "Each image must be at most 5 MB.")
            out.append(part_to_dict(ImagePart(media, data)))
        elif part.get("type") == "text" and isinstance(part.get("text"), str):
            out.append(part_to_dict(TextPart(part["text"])))
        else:
            raise ApiError(400, "invalid_input",
                           "Every input part must be {'type': 'text', 'text'} or {'type': 'image', 'media_type', 'data'}.")
    if sum(1 for p in out if p["type"] == "image") > MAX_IMAGES:
        raise ApiError(400, "invalid_input", f"A run takes at most {MAX_IMAGES} images.")
    if isinstance(body.get("file_context"), str) and body["file_context"].strip():
        out.append(part_to_dict(TextPart(body["file_context"])))
    if not any(p["type"] == "image" or p["text"].strip() for p in out):
        raise ApiError(400, "invalid_input", "input is empty.")
    return out


def _operation_id(value: str) -> str:
    """A profile-deletion operation is a UUID, validated before any mutation."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ApiError(400, "invalid_input", "operation_id must be a UUID.") from exc


async def _delete_profile(request: Request, profile_id: str):
    """Shared DELETE body: validate id and ownership, then run the resumable deletion."""
    body = await _json_body(request)
    operation_id = _operation_id(body.get("operation_id"))
    _check_id(profile_id, "profile")
    keel = request.app.state.keel
    profile = await keel.store.get_profile(profile_id)
    if profile is not None and profile.tenant_id != request.state.tenant_id:
        raise ApiError(404, "profile_not_found", "No such profile.")
    service = ProfileDeletionService(keel.store, coordinator=keel.coordinator, bus=keel.bus,
                                     background=keel.background)
    try:
        await service.delete(profile_id, request.state.tenant_id, operation_id)
    except ProfileDeletionBusyError as exc:
        raise ApiError(409, "profile_deletion_busy", "Work is still draining; retry the same operation.") from exc
    except ProfileDeletionBusy as exc:
        raise ApiError(409, "profile_deletion_busy", "This profile is being deleted.") from exc
    except ProfileDeletionConflict as exc:
        raise ApiError(409, "profile_deletion_conflict", "Another deletion owns this profile.") from exc
    except ProfileDeletionUnavailableError as exc:
        raise ApiError(503, "unavailable", "Profile cleanup is temporarily unavailable.") from exc
    except ProfileTenantMismatch as exc:
        raise ApiError(404, "profile_not_found", "No such profile.") from exc
    return {"deleted": True, "blocked": True}


def create_app(keel: Keel | None = None, lifespan=None) -> FastAPI:
    """Build the HTTP application with authentication, error handlers and all API routes.

    Attach keel immediately when supplied (for example in tests); otherwise lifespan must
    populate app.state.keel during startup. Pass lifespan through to FastAPI.
    """
    app = FastAPI(title="agent-keel", lifespan=lifespan)
    if keel is not None:
        app.state.keel = keel

    def k(request: Request) -> Keel:
        """Get the service dependencies attached to the request's application."""
        return request.app.state.keel

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, _exc: RequestValidationError):
        """Translate FastAPI parameter validation failures into 400 invalid_input."""
        return _error(400, "invalid_input", "A query or path parameter is invalid.")

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, exc: ApiError):
        """Return an explicitly raised API error in the standard JSON envelope."""
        return _error(exc.status, exc.code, exc.message)

    @app.exception_handler(ProfileDeletionBusy)
    async def deletion_busy(_request: Request, _exc: ProfileDeletionBusy):
        """A fenced profile refuses every profile-owned write with a retryable 409."""
        return _error(409, "profile_deletion_busy", "This profile is being deleted.")

    @app.exception_handler(Exception)
    async def unexpected_error(_request: Request, exc: Exception):
        """Log an unexpected exception and return a generic 500 without exposing its details."""
        log.error("unhandled error", exc_info=exc)
        return _error(500, "internal_error", "The service hit an unexpected error.")

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        """Require a ready service and a valid bearer service key, except on /healthz."""
        if getattr(request.app.state, "keel", None) is None:
            return _error(503, "unavailable", "The service is not ready.")
        if request.url.path != "/healthz":
            keel = k(request)
            header = request.headers.get("authorization", "")
            tenant_id = tenant_id_for(tuple(keel.credentials), header)
            if tenant_id is None:
                tenant_id = derived_tenant_id(keel.service_secret, header)
                if tenant_id is not None and tenant_id not in keel.provisioned_tenants:
                    await keel.store.ensure_tenant(tenant_id)
                    keel.provisioned_tenants.add(tenant_id)
            if tenant_id is None:
                return _error(401, "unauthorized", "A valid service key is required.")
            request.state.tenant_id = tenant_id
        return await call_next(request)


    @app.get("/healthz")
    async def healthz(request: Request):
        """Check store connectivity within three seconds; return 503 if it does not answer."""
        try:
            await asyncio.wait_for(k(request).store.ping(), _HEALTH_TIMEOUT_SECONDS)
        except Exception:
            log.warning("health check: the store did not answer", exc_info=True)
            return _error(503, "unavailable", "The store is not answering.")
        return {"status": "ok"}

    @app.post("/v1/models/verify")
    async def verify(request: Request):
        """Probe a model with two tiny calls (text, then a 1x1 image) and report whether it reads images.

        Any tenant's key may ask: the call reads no profile and writes nothing. A refused model is 422 with code
        access_denied, not_found or unsupported; a provider that did not answer is 503 unavailable.
        """
        body = await _json_body(request)
        provider_name, model = body.get("provider"), body.get("model")
        if not isinstance(model, str) or not 0 < len(model) <= 128:
            raise ApiError(400, "invalid_input", "model must be a model id of 1-128 characters.")
        if not isinstance(provider_name, str) or provider_name not in k(request).providers.names():
            raise ApiError(400, "invalid_input", "provider must be one of the configured providers.")
        try:
            vision = await verify_model(k(request).providers.get(provider_name), model)
        except VerifyError as exc:
            log.warning("model verify failed provider=%s model=%s code=%s cause=%r",
                        provider_name, model, exc.code, exc.__cause__)
            raise ApiError(503 if exc.code == "unavailable" else 422, exc.code, exc.message)
        return {"supports_vision": vision}

    async def profile_or_404(request: Request, profile_id: str):
        """Validate profile_id and load the caller's profile, or raise 404 profile_not_found.

        A missing profile and a profile owned by another tenant are the same 404.
        """
        profile = await k(request).store.get_profile(_check_id(profile_id, "profile"))
        if profile is None or profile.tenant_id != request.state.tenant_id:
            record = await k(request).store.get_profile_deletion(profile_id)
            if record is not None and record.tenant_id == request.state.tenant_id:
                raise ApiError(409, "profile_deletion_busy", "This profile is being deleted.")
            raise ApiError(404, "profile_not_found", "No such profile.")
        return profile

    async def session_or_404(request: Request, profile_id: str, session_id: str):
        """Load a session belonging to the profile, or raise 404 session_not_found."""
        session = await k(request).store.get_session(profile_id, session_id)
        if session is None:
            raise ApiError(404, "session_not_found", "No such session.")
        return session

    async def run_or_404(request: Request, profile_id: str, run_id: str):
        """Load a run belonging to the profile, or raise 404 run_not_found."""
        run = await k(request).store.get_run(profile_id, run_id)
        if run is None:
            raise ApiError(404, "run_not_found", "No such run.")
        return run

    @app.put("/v1/profiles/{profile_id}")
    async def put_profile(request: Request, profile_id: str):
        """Create or replace a profile's models, sandbox policy, persona, memory and learning flags, the session
        kinds its memory review skips, and enabled skills.

        Omitted fields reset to empty values, and an omitted memory or learning flag is false. Validate the body and
        sandbox policy before saving, returning 400 invalid_input on invalid configuration and the saved profile on
        success.
        A change of the effective sandbox policy while the profile has runs in progress or unreleased sandbox work is
        409 sandbox_busy, and nothing is applied.
        """
        body = await _json_body(request)
        _check_id(profile_id, "profile")
        models = [] if body.get("models") is None else body["models"]
        if not isinstance(models, list):
            raise ApiError(400, "invalid_input", "models must be a list of {'provider', 'model'}.")
        skills, sandbox, soul = body.get("skills"), body.get("sandbox"), body.get("soul")
        memory, learning = body.get("memory", False), body.get("learning", False)
        skills = [] if skills is None else skills
        sandbox = {} if sandbox is None else sandbox
        soul = "" if soul is None else soul
        if not (isinstance(skills, list) and all(isinstance(x, str) for x in skills)):
            raise ApiError(400, "invalid_input", "skills must be a list of strings.")
        if not isinstance(sandbox, dict):
            raise ApiError(400, "invalid_input", "sandbox must be an object.")
        mount_root = profile_mount_root(k(request).sandbox_mount_root, profile_id)
        if sandbox:
            try:
                requested = parse_policy(sandbox, mount_root)
            except PolicyError as exc:
                raise ApiError(400, "invalid_input", str(exc))
            if requested.dns and k(request).sandbox_resolver_dir is None:
                raise ApiError(400, "invalid_input",
                               "sandbox.dns requires a deployment-configured resolver directory.")
        if not isinstance(soul, str):
            raise ApiError(400, "invalid_input", "soul must be a string.")
        if not isinstance(memory, bool):
            raise ApiError(400, "invalid_input", "memory must be a boolean.")
        if not isinstance(learning, bool):
            raise ApiError(400, "invalid_input", "learning must be a boolean.")
        if learning and not memory:
            raise ApiError(400, "invalid_input", "learning requires memory.")
        skip_kinds = _skip_kinds(body.get("memory_review_skip_kinds"))
        if not all(isinstance(m, dict) and m.get("provider") and m.get("model") for m in models):
            raise ApiError(400, "invalid_input", "models must be a list of {'provider', 'model'}.")
        store = k(request).store
        async with store.db.transaction():
            # Lock order: the global mount-policy lock, then the profile guard that serializes this comparison and
            # update with enqueue, claims and sandbox admission (design section 6).
            await store.db.execute("SELECT pg_advisory_xact_lock(7312100002)")
            async with store.profile_guard(profile_id):
                existing = await store.get_profile(profile_id)
                if existing is not None and existing.tenant_id != request.state.tenant_id:
                    raise ApiError(404, "profile_not_found", "No such profile.")
                policy = parse_policy(sandbox, mount_root) if sandbox else None
                previous = None
                if existing is not None and existing.sandbox:
                    try:
                        previous = parse_policy(existing.sandbox, mount_root)
                    except PolicyError as exc:
                        raise ApiError(409, "sandbox_requires_migration",
                                       "The existing sandbox mount policy needs an operator migration.") from exc
                    new_mounts = policy.mounts if policy is not None else ()
                    if previous.mounts and new_mounts != previous.mounts:
                        raise ApiError(400, "invalid_input", "A profile's sandbox mounts cannot be changed.")
                if sandbox:
                    others = []
                    for other_id, raw in await store.profile_sandboxes():
                        if other_id != profile_id and raw:
                            others.append(parse_policy(raw, "/"))
                    conflict = private_mount_conflict(policy, others)
                    if conflict is not None:
                        raise ApiError(400, "invalid_input", conflict)
                try:
                    await store.assert_sandbox_policy_change_allowed(profile_id, previous=previous, proposed=policy)
                except SandboxBusy as exc:
                    raise ApiError(409, "sandbox_busy", "The sandbox policy cannot change while the profile has "
                                                        "runs or sandbox work in progress.") from exc
                try:
                    profile = await store.upsert_profile(
                        profile_id, models=[{"provider": m["provider"], "model": m["model"]} for m in models],
                        sandbox=sandbox, soul=soul, skills=skills, memory=memory,
                        learning=learning, tenant_id=request.state.tenant_id, memory_review_skip_kinds=skip_kinds)
                except ProfileTenantMismatch:
                    raise ApiError(404, "profile_not_found", "No such profile.")
        return {"id": profile.id, "models": profile.models, "sandbox": profile.sandbox, "soul": profile.soul,
                "skills": profile.skills, "memory": profile.memory, "learning": profile.learning,
                "memory_review_skip_kinds": list(profile.memory_review_skip_kinds), "updated_at": profile.updated_at}

    async def start_command_run(request: Request, profile_id: str, body: dict):
        """Queue a command run: one command in the profile's sandbox, without a model. Tenant, session, capacity and
        guard checks are a model run's; the model checks are replaced by the command's."""
        keel_ = k(request)
        profile = await profile_or_404(request, profile_id)
        sent = [field for field in _MODEL_FIELDS if field in body]
        if sent:
            raise ApiError(400, "invalid_input", f"A command run takes no {sent[0]}.")
        try:
            command = parse_command(body.get("command"), workdir=_workdir(profile),
                                    max_timeout_s=keel_.command_timeout_max_s)
        except CommandError as exc:
            raise ApiError(400, "invalid_input", str(exc)) from exc
        session_id = _check_id(body.get("session_id") or f"ses_{uuid.uuid4().hex}", "session_id")
        session_kind = _check_kind(body.get("session_kind"), "session_kind")
        existing = await keel_.store.get_session(profile_id, session_id)
        if existing is not None and await keel_.store.active_run_for_session(session_id) is not None:
            raise ApiError(409, "session_busy", "This session already has a run in progress.")
        if existing is not None and session_kind is not None and existing.kind not in (None, session_kind):
            raise ApiError(409, "session_kind_conflict", "This session has a different kind.")
        if await keel_.store.count_in_flight() >= keel_.max_running:
            return JSONResponse({"error": {"code": "at_capacity", "message": "Too many runs in progress."}},
                                status_code=429, headers={"Retry-After": "1"})
        try:
            await keel_.store.ensure_session(profile_id, session_id, kind=session_kind)
        except SessionNotFound:
            raise ApiError(404, "session_not_found", "No such session.")
        except SessionKindConflict:
            raise ApiError(409, "session_kind_conflict", "This session has a different kind.")
        try:
            async with keel_.store.profile_guard(profile_id) as exists:
                # Checked again under the guard against the profile as it is now, as a model run's model is.
                current = await keel_.store.get_profile(profile_id) if exists else None
                if current is None or current.tenant_id != request.state.tenant_id:
                    raise ApiError(404, "profile_not_found", "No such profile.")
                try:
                    parse_command(command, workdir=_workdir(current), max_timeout_s=keel_.command_timeout_max_s)
                except CommandError as exc:
                    raise ApiError(400, "invalid_input", str(exc)) from exc
                run = await keel_.store.create_command_run(profile_id=profile_id, session_id=session_id,
                                                           command=command)
        except SessionBusy as exc:
            raise ApiError(409, "session_busy", "This session already has a run in progress.") from exc
        return {"run_id": run.id, "status": run.status, "session_id": session_id}

    @app.post("/v1/profiles/{profile_id}/runs", status_code=202)
    async def start_run(request: Request, profile_id: str):
        """Queue a model run, or with kind "command" a command run, and return its run_id, status and session_id
        with HTTP 202.

        Validate the selected model and text/image input, creating a session when needed and
        storing images as blobs. Reject busy sessions with 409 and capacity exhaustion with 429.
        Clean up newly stored blobs if run creation fails.
        """
        keel_ = k(request)
        body = await _json_body(request)
        kind = "model" if body.get("kind") is None else body["kind"]
        if kind not in ("model", "command"):
            raise ApiError(400, "invalid_input", "kind must be 'model' or 'command'.")
        if kind == "command":
            return await start_command_run(request, profile_id, body)
        if "command" in body:
            raise ApiError(400, "invalid_input", "command is only accepted with kind 'command'.")
        profile = await profile_or_404(request, profile_id)
        provider, model = body.get("provider"), body.get("model")
        if {"provider": provider, "model": model} not in profile.models:
            raise ApiError(400, "model_not_allowed", "That model is not enabled for this profile.")
        if provider not in keel_.providers.names():
            raise ApiError(400, "provider_unavailable", f"The provider {provider!r} is not configured.")
        parts = _input_parts(body)
        if any(p["type"] == "image" for p in parts) and not keel_.providers.get(provider).capabilities(model).vision:
            raise ApiError(400, "model_not_vision_capable", "That model cannot read images.")
        for field in ("instructions", "reasoning_effort"):
            if body.get(field) is not None and not isinstance(body[field], str):
                raise ApiError(400, "invalid_input", f"{field} must be a string.")
        session_id = _check_id(body.get("session_id") or f"ses_{uuid.uuid4().hex}", "session_id")
        session_kind = _check_kind(body.get("session_kind"), "session_kind")
        # Refuse what can be checked before creating anything. A rare race with a profile update that disables the
        # model or deletes the profile is refused under the guard below and can leave the new session empty.
        existing = await keel_.store.get_session(profile_id, session_id)
        if existing is not None and await keel_.store.active_run_for_session(session_id) is not None:
            raise ApiError(409, "session_busy", "This session already has a run in progress.")
        if existing is not None and session_kind is not None and existing.kind not in (None, session_kind):
            raise ApiError(409, "session_kind_conflict", "This session has a different kind.")
        if await keel_.store.count_in_flight() >= keel_.max_running:
            return JSONResponse({"error": {"code": "at_capacity", "message": "Too many runs in progress."}},
                                status_code=429, headers={"Retry-After": "1"})
        try:
            await keel_.store.ensure_session(profile_id, session_id, kind=session_kind)
        except SessionNotFound:
            raise ApiError(404, "session_not_found", "No such session.")
        except SessionKindConflict:
            raise ApiError(409, "session_kind_conflict", "This session has a different kind.")
        blobs = []
        try:
            for index, part in enumerate(parts):
                if part["type"] == "image":
                    blob = await keel_.store.put_blob(profile_id, session_id, part["media_type"], part["data_b64"])
                    blobs.append(blob)
                    parts[index] = part_to_dict(ImagePart(part["media_type"], blob_id=blob))
            async with keel_.store.profile_guard(profile_id) as exists:
                # Final validation and insertion under the profile guard: a concurrent policy update either
                # committed first and is validated against here, or sees this queued run and returns 409.
                current = await keel_.store.get_profile(profile_id) if exists else None
                if current is None or current.tenant_id != request.state.tenant_id:
                    raise ApiError(404, "profile_not_found", "No such profile.")
                if {"provider": provider, "model": model} not in current.models:
                    raise ApiError(400, "model_not_allowed", "That model is not enabled for this profile.")
                run = await keel_.store.create_run(
                    profile_id=profile_id, session_id=session_id, provider=provider, model=model,
                    reasoning_effort=body.get("reasoning_effort"), input_parts=parts,
                    instructions=body.get("instructions"))
        except BaseException as exc:
            # Whatever went wrong after the first blob was written, no blob may be left without a run.
            if blobs:
                try:
                    await keel_.store.delete_blobs(blobs)
                except Exception:
                    log.warning("could not delete the blobs of a refused run", exc_info=True)
            if isinstance(exc, SessionBusy):
                raise ApiError(409, "session_busy", "This session already has a run in progress.") from exc
            raise
        return {"run_id": run.id, "status": run.status, "session_id": session_id}

    @app.get("/v1/profiles/{profile_id}/runs")
    async def list_runs(request: Request, profile_id: str, status: str = "active"):
        """List profile runs matching status: 'active' or a comma-separated list of states."""
        await profile_or_404(request, profile_id)
        statuses = ACTIVE if status == "active" else tuple(s for s in status.split(",") if s)
        runs = await k(request).store.list_runs(profile_id, statuses)
        return {"data": [run_json(run) for run in runs]}

    @app.get("/v1/profiles/{profile_id}/runs/{run_id}")
    async def get_run(request: Request, profile_id: str, run_id: str):
        """Return a profile's run details, or 404 run_not_found when it does not exist."""
        await profile_or_404(request, profile_id)
        return run_json(await run_or_404(request, profile_id, run_id))

    @app.post("/v1/profiles/{profile_id}/runs/{run_id}/stop")
    async def stop_run(request: Request, profile_id: str, run_id: str):
        """Request a run's cancellation and return its current details.

        A queued run is cancelled and its terminal event committed in one store transaction; a running run moves
        to stopping and its worker is woken. The response may still show stopping.
        """
        await profile_or_404(request, profile_id)
        keel_ = k(request)
        transition = await keel_.store.request_stop(profile_id, run_id)
        if transition is None:
            raise ApiError(404, "run_not_found", "No such run.")
        if transition.event is not None:
            await keel_.bus.notify(run_id)
        await keel_.bus.notify("stop:" + run_id)
        return run_json(transition.run)

    @app.get("/v1/profiles/{profile_id}/runs/{run_id}/events")
    async def run_events(request: Request, profile_id: str, run_id: str, after: int = 0):
        """Replay events with sequence numbers greater than after, then stream live events as SSE.

        Negative cursors are treated as zero. Send keepalive comments while idle and close
        after a terminal event; disconnecting the client does not cancel the run.
        """
        await profile_or_404(request, profile_id)
        keel_ = k(request)
        await run_or_404(request, profile_id, run_id)

        async def frames():
            """Yield persisted SSE frames, waiting for notifications and closing after the terminal event."""
            cursor = max(0, after)
            while True:
                waiter = keel_.bus.waiter(run_id)
                events = await keel_.store.events_after(run_id, cursor)
                for event in events:
                    cursor = event.seq
                    yield _sse_frame(event)
                    if event.type in _TERMINAL_EVENTS:
                        return
                if events:
                    continue
                run = await keel_.store.get_run(profile_id, run_id)
                if run is None:
                    return
                if run.status in TERMINAL:
                    # Termination may have committed between the event read above and this state read; a terminal
                    # run accepts no later events, so one final read closes that race without polling.
                    for event in await keel_.store.events_after(run_id, cursor):
                        cursor = event.seq
                        yield _sse_frame(event)
                        if event.type in _TERMINAL_EVENTS:
                            return
                    return
                try:
                    await asyncio.wait_for(waiter.wait(), _KEEPALIVE_SECONDS)
                except TimeoutError:
                    yield ": keepalive\n\n"

        return StreamingResponse(frames(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.delete("/v1/profiles/{profile_id}")
    async def delete_profile(request: Request, profile_id: str):
        """Fence, drain, retire and purge one profile; the fence remains until completion.

        Repeating the request with the same operation id resumes it. A profile
        that was never prepared is fenced and succeeds once no runtime
        resources exist. Success means the profile can no longer be written;
        the consumer must call the completion endpoint when its own data is gone.
        """
        return await _delete_profile(request, profile_id)

    @app.post("/v1/profiles/{profile_id}/deletion/{operation_id}/complete")
    async def complete_profile_deletion(request: Request, profile_id: str, operation_id: str):
        """Release this exact operation's fence; idempotent for a lost-response retry."""
        _check_id(profile_id, "profile")
        operation_id = _operation_id(operation_id)
        profile = await k(request).store.get_profile(profile_id)
        if profile is not None and profile.tenant_id != request.state.tenant_id:
            raise ApiError(404, "profile_not_found", "No such profile.")
        service = ProfileDeletionService(
            k(request).store, coordinator=k(request).coordinator, bus=k(request).bus,
            background=k(request).background)
        try:
            await service.complete(profile_id, request.state.tenant_id, operation_id)
        except ProfileDeletionConflict as exc:
            raise ApiError(409, "profile_deletion_conflict",
                           "This operation does not own the profile's deletion.") from exc
        except ProfileTenantMismatch as exc:
            raise ApiError(404, "profile_not_found", "No such profile.") from exc
        return {"completed": True}

    @app.get("/v1/profiles/{profile_id}/sessions")
    async def list_sessions(request: Request, profile_id: str, limit: int = 100, kind: str | None = None,
                            cursor: str | None = None):
        """List the profile's most recently active sessions, clamping limit to 1–500; only `kind` when given, and
        after `cursor` (a previous page's next_cursor) when given. next_cursor is null on the last page."""
        await profile_or_404(request, profile_id)
        kind = _check_kind(kind, "kind")
        after = _parse_session_cursor(cursor) if cursor is not None else None
        limit = max(1, min(limit, 500))
        sessions = await k(request).store.list_sessions(profile_id, limit + 1, kind=kind, after=after)
        more = len(sessions) > limit
        sessions = sessions[:limit]
        return {"data": [session_json(s) for s in sessions],
                "next_cursor": _session_cursor(sessions[-1]) if more else None}

    @app.get("/v1/profiles/{profile_id}/sessions/{session_id}/messages")
    async def session_messages(request: Request, profile_id: str, session_id: str, limit: int = 200,
                               offset: int = 0, after_id: int | None = None):
        """Return session messages using pagination or an incremental message-id cursor.

        With after_id, return all later messages in ascending id order and ignore limit/offset.
        Otherwise return a page of active messages in chronological order, selecting from the
        newest end with limit clamped to 1–500 and offset to at least zero, plus pagination metadata.
        """
        await profile_or_404(request, profile_id)
        store = k(request).store
        await session_or_404(request, profile_id, session_id)
        if after_id is not None:
            rows = await store.messages_after(session_id, after_id)
            return {"data": [message_json(m) for m in rows]}
        limit, offset = max(1, min(limit, 500)), max(0, offset)
        rows = await store.messages_page(session_id, limit, offset)
        return {"data": [message_json(m) for m in rows],
                "pagination": {"limit": limit, "offset": offset, "returned": len(rows)}}

    @app.get("/v1/profiles/{profile_id}/sessions/{session_id}/boundary")
    async def boundary(request: Request, profile_id: str, session_id: str):
        """Return the session's latest message id as a cursor for incremental history reads."""
        await profile_or_404(request, profile_id)
        await session_or_404(request, profile_id, session_id)
        return {"last_message_id": await k(request).store.last_message_id(session_id)}

    @app.patch("/v1/profiles/{profile_id}/sessions/{session_id}")
    async def rename(request: Request, profile_id: str, session_id: str):
        """Set a sanitized, non-empty user title, a kind, or both, and return the updated session.

        Return 400 for an invalid title or kind or neither, 404 for a missing session, 409 title_in_use if the profile
        already has another session with that title and 409 session_kind_conflict if the session has another kind.
        """
        await profile_or_404(request, profile_id)
        body = await _json_body(request)
        if "title" not in body and "kind" not in body:
            raise ApiError(400, "invalid_input", "A title or a kind is required.")
        kind = _check_kind(body["kind"], "kind") if "kind" in body else None
        if "kind" in body and kind is None:
            raise ApiError(400, "invalid_input", "kind cannot be removed.")
        title = None
        if "title" in body:
            title = sanitize_title(body["title"] or "") if isinstance(body["title"], str) else ""
            if not title:
                raise ApiError(400, "invalid_input", "A title is required.")
        store = k(request).store
        try:
            session = await store.set_session_kind(profile_id, session_id, kind) if kind is not None else None
            if title is not None:
                session = await store.set_title(profile_id, session_id, title, "user")
        except SessionNotFound:
            raise ApiError(404, "session_not_found", "No such session.")
        except TitleInUse:
            raise ApiError(409, "title_in_use", "Another conversation already has that title.")
        except SessionKindConflict:
            raise ApiError(409, "session_kind_conflict", "This session has a different kind.")
        return session_json(session)

    @app.delete("/v1/profiles/{profile_id}/sessions/{session_id}")
    async def delete(request: Request, profile_id: str, session_id: str):
        """Delete a session; return 404 if missing or 409 if it has a run in progress."""
        await profile_or_404(request, profile_id)
        store = k(request).store
        try:
            deleted = await store.delete_session(profile_id, session_id)
        except SessionBusy:
            raise ApiError(409, "session_busy", "Stop the run in progress before deleting the session.")
        if not deleted:
            raise ApiError(404, "session_not_found", "No such session.")
        return {"deleted": True}

    @app.post("/v1/profiles/{profile_id}/sessions/{session_id}/copy", status_code=201)
    async def copy_session(request: Request, profile_id: str, session_id: str):
        """Copy a session into another existing profile of the caller's tenant as a new session that profile owns.

        Body: `to_profile`, the new `session_id`, an optional `kind` and optional `rewrite` pairs applied to the copied
        text after the session id itself is replaced (SqlStore.copy_session says what is copied). Return 201 with the
        new session and `message_ids` (source id → new id); 404 for a missing source session or a target profile that
        is missing or another tenant's, 409 session_busy while the source has a run in flight and 409 session_exists
        when the new id is taken.
        """
        await profile_or_404(request, profile_id)
        _check_id(session_id, "session_id")
        body = await _json_body(request)
        to_profile = _check_id(body.get("to_profile"), "to_profile")
        new_session_id = _check_id(body.get("session_id"), "session_id")
        kind = _check_kind(body.get("kind"), "kind")
        rewrite = _check_rewrite(body.get("rewrite"))
        try:
            result = await k(request).store.copy_session(
                from_profile=profile_id, session_id=session_id, to_profile=to_profile,
                new_session_id=new_session_id, tenant_id=request.state.tenant_id, kind=kind, rewrite=rewrite)
        except SessionNotFound:
            raise ApiError(404, "session_not_found", "No such session.")
        except ProfileTenantMismatch:
            raise ApiError(404, "profile_not_found", "No such profile.")
        except SessionBusy:
            raise ApiError(409, "session_busy", "Wait for the run in progress before copying the session.")
        except SessionExists:
            raise ApiError(409, "session_exists", "A session with that id already exists.")
        return {"session": session_json(result.session),
                "message_ids": {str(old): new for old, new in result.message_ids.items()}}

    def memory_limits(request: Request) -> dict[str, int]:
        executor = k(request).executor
        return {"memory": executor.memory_chars, "user": executor.user_chars}

    async def change_memory(request: Request, profile, entry_id: str, op: dict):
        """Apply one consumer change to an entry the profile owns; map refusals to HTTP errors."""
        store = k(request).store
        item = await store.memory_item(profile.id, entry_id)
        if item is None:
            raise ApiError(404, "memory_not_found", "No such memory entry.")
        try:
            result = await store.apply_memory(profile.id, item.target, memory_limits(request)[item.target],
                                              [{**op, "entry_id": entry_id}], source=MemorySource("consumer"),
                                              profile_incarnation=profile.incarnation)
        except ProfileIncarnationMismatch:
            raise ApiError(404, "profile_not_found", "No such profile.") from None
        if not result["success"]:
            code = result.get("code")
            if code == "not_found":
                raise ApiError(404, "memory_not_found", "No such memory entry.")
            if code == "version_conflict":
                raise ApiError(409, "version_conflict", result["error"])
            raise ApiError(400, "invalid_input", result["error"])
        if op["action"] == "remove":
            return None
        # A replace keeps the entry's id; read it back once and treat a concurrent removal as not found.
        current = await store.memory_item(profile.id, entry_id)
        if current is None:
            raise ApiError(404, "memory_not_found", "No such memory entry.")
        return current

    def version_arg(value) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApiError(400, "invalid_input", "expected_version must be an integer.")
        return value

    @app.get("/v1/profiles/{profile_id}/memory")
    async def get_memory(request: Request, profile_id: str):
        """List the profile's active memory entries per target, with usage against the budget and each entry's
        latest source. Works whether or not memory is enabled."""
        await profile_or_404(request, profile_id)
        items = await k(request).store.memory_items(profile_id)
        body = {}
        for target, limit in memory_limits(request).items():
            mine = [item for item in items if item.target == target]
            body[target] = {"usage": f"{len(joined([item.text for item in mine]))}/{limit}",
                            "entries": [memory_item_json(item) for item in mine]}
        return body

    @app.patch("/v1/profiles/{profile_id}/memory/{entry_id}")
    async def patch_memory(request: Request, profile_id: str, entry_id: str):
        """Replace an entry's text if it is still at expected_version: 404 memory_not_found, 409 version_conflict,
        400 invalid_input for a refused text (secret, injection, budget)."""
        profile = await profile_or_404(request, profile_id)
        body = await _json_body(request)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ApiError(400, "invalid_input", "text must be a non-empty string.")
        op = {"action": "replace", "content": text, "expected_version": version_arg(body.get("expected_version"))}
        return memory_item_json(await change_memory(request, profile, entry_id, op))

    @app.delete("/v1/profiles/{profile_id}/memory/{entry_id}")
    async def delete_memory(request: Request, profile_id: str, entry_id: str, expected_version: int | None = None):
        """Remove an entry if it is still at expected_version. History stays in the ledger."""
        profile = await profile_or_404(request, profile_id)
        if expected_version is None:
            raise ApiError(400, "invalid_input", "expected_version is required.")
        await change_memory(request, profile, entry_id, {"action": "remove", "expected_version": expected_version})
        return {"deleted": True}

    @app.get("/v1/profiles/{profile_id}/memory/reviews")
    async def list_memory_reviews(request: Request, profile_id: str, status: str | None = None, limit: int = 20):
        """List the profile's background memory reviews, newest first: status, bounds, errors and usage."""
        await profile_or_404(request, profile_id)
        if status is not None and status not in REVIEW_STATUSES:
            raise ApiError(400, "invalid_input", f"status must be one of {', '.join(REVIEW_STATUSES)}.")
        if not 1 <= limit <= 100:
            raise ApiError(400, "invalid_input", "limit must be between 1 and 100.")
        jobs = await k(request).store.list_reviews(profile_id, status=status, limit=limit)
        return {"reviews": [review_json(job) for job in jobs]}

    @app.post("/v1/profiles/{profile_id}/memory/reviews/{review_id}/retry")
    async def retry_memory_review(request: Request, profile_id: str, review_id: str):
        """Requeue a failed review. Repeating it, or retrying a pending or running one, starts nothing new."""
        await profile_or_404(request, profile_id)
        try:
            job = await k(request).store.retry_review(profile_id, review_id)
        except ReviewNotRetryable:
            raise ApiError(409, "review_not_retryable", "Only a failed review can be retried.") from None
        except ReviewSourceGone:
            raise ApiError(409, "review_source_gone", "The review's conversation no longer exists.") from None
        if job is None:
            raise ApiError(404, "review_not_found", "No such review.")
        return review_json(job)

    # these import this module's error helpers
    from keel.api_dreams import add_dream_routes
    from keel.api_feedback import add_feedback_routes
    from keel.api_learned import add_learned_routes

    add_learned_routes(app, k, profile_or_404)
    add_feedback_routes(app, k, profile_or_404, run_or_404)
    add_dream_routes(app, k, profile_or_404)
    return app
