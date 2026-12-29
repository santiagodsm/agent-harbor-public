"""Authenticated HTTP API for the workers (FastAPI).

Bound to every IPv4 interface (WP4: LAN + Tailscale + loopback). Every request is first checked
against the source allowlist (loopback, home LAN subnet, tailnet; agent_harbor.netpolicy) and
refused with 403 otherwise; every /v1 request then needs a worker bearer token. Each worker has
its own token; the token IS the identity. Names in request bodies are never trusted.
"""

import asyncio
import hmac
import logging
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from agent_harbor import lanes
from agent_harbor.agents import identity_payload
from agent_harbor.ask import AskIn, RiskyMatchIn
from agent_harbor.audit_sampler import AuditSampler
from agent_harbor.config import AGENT_LABELS, PROTOCOL_VERSION
from agent_harbor.coordinator import browser_api, channel_api, engine_api, fast_api, stream_hub
from agent_harbor.coordinator.service import Coordinator
from agent_harbor.db.repository import FINAL_TASK_STATES, LeaseRejected
from agent_harbor.netpolicy import SourceAllowlist, coordinator_proof, token_kid
from agent_harbor.usage import api as usage_api

log = logging.getLogger("agent_harbor.api")


class RegisterIn(BaseModel):
    protocol_version: int
    hostname: str | None = Field(default=None, max_length=200)
    platform: str | None = Field(default=None, max_length=200)
    claude_version: str | None = Field(default=None, max_length=50)
    capabilities: dict = Field(default_factory=dict)


class ProjectListingIn(BaseModel):
    """WP4 /projects: the project directories a worker has (names only, under its root)."""

    root: str = Field(max_length=500)
    names: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(max_length=500)


class PersonalToolIn(BaseModel):
    """Task 0074: one of the worker agent's own tools, for /status full."""

    name: str = Field(max_length=64)
    kind: str = Field(max_length=10)
    enabled: bool
    # release 2 review S2: content fingerprint (personal_tools.content_fingerprint); older workers omit it
    hash: str | None = Field(default=None, max_length=20)
    files: int | None = None
    bytes: int | None = None


class HeartbeatIn(BaseModel):
    claude_version: str | None = Field(default=None, max_length=50)
    projects: ProjectListingIn | None = None
    personal_tools: list[PersonalToolIn] | None = Field(default=None, max_length=100)


class ProgressIn(BaseModel):
    fencing_token: int
    note: str | None = Field(default=None, max_length=500)
    pid: int | None = None


class FindingIn(BaseModel):
    severity: Literal["blocker", "major", "minor", "nit"] = "minor"
    file: str | None = Field(default=None, max_length=500)
    line: int | None = None
    message: str = Field(max_length=4000)


class ReviewReportIn(BaseModel):
    """The reviewer's verdict on one exact commit. Who reviewed is the bearer token, never a field."""

    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    branch: str = Field(max_length=200)
    verdict: Literal["approve", "request_changes"]
    tests_passed: bool
    findings: list[FindingIn] = Field(default_factory=list, max_length=100)
    summary: str | None = Field(default=None, max_length=20_000)
    test_command: str = Field(max_length=500)
    test_exit_code: int | None = None
    test_output_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # parsed from the pytest summary line (None: unparseable); evidence only, never pass/fail
    test_passed_count: int | None = Field(default=None, ge=0, le=10_000_000)
    test_failed_count: int | None = Field(default=None, ge=0, le=10_000_000)
    test_skipped_count: int | None = Field(default=None, ge=0, le=10_000_000)
    review_branch: str = Field(max_length=200, pattern=r"^review/[a-z0-9][a-z0-9._/-]*$")
    review_branch_pushed: bool = False


class ProvenanceIn(BaseModel):
    source_kind: Literal[
        "task_brief",
        "summary",
        "recent_messages",
        "session",
        "context_file",
        "decisions_file",
        "referenced_file",
        "dependency_result",
        "handoff",
    ]
    source_ref: str = Field(max_length=500)
    project: str | None = Field(default=None, max_length=100)
    revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    bytes_used: int = Field(default=0, ge=0, le=10_000_000)
    truncated: bool = False


class DocumentIn(BaseModel):
    path: Literal["CONTEXT.md", "DECISIONS.md"]
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    content: str = Field(max_length=64_000)


class TimelineIn(BaseModel):
    """Task 0131: the newest rows of the topic the model was shown (chat_timeline.advance clamps)."""

    message_id: int = Field(default=0, ge=0)
    outbound_id: int = Field(default=0, ge=0)


class ContextReportIn(BaseModel):
    """What the worker's context builder used (Phase 4 provenance). Data, never instructions."""

    timeline: TimelineIn | None = None  # task 0131: topic timeline cursors to advance

    revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    provenance: list[ProvenanceIn] = Field(default_factory=list, max_length=100)
    documents: list[DocumentIn] = Field(default_factory=list, max_length=10)


class SummaryIn(BaseModel):
    """Rollover: the worker summarized `from_session_id` and continued in a fresh session."""

    from_session_id: str = Field(max_length=100)
    text: str = Field(max_length=20_000)


class ChildIn(BaseModel):
    key: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,19}$")
    prompt: str = Field(min_length=1, max_length=8_000)
    worker: Literal["mini-worker", "macbook-worker", "any"] = "any"
    depends_on: list[str] = Field(default_factory=list, max_length=10)


class ArtifactIn(BaseModel):
    path: str = Field(max_length=500)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class LocalValidationIn(BaseModel):
    ok: bool
    reasons: list[Annotated[str, Field(max_length=300)]] = Field(default_factory=list, max_length=10)


class LocalReportIn(BaseModel):
    """What a `local` task's worker ran: route, class, model, guard and validator outcome."""

    route: Literal["local", "cloud"] | None = None
    cls: str | None = Field(default=None, alias="class", max_length=40)
    model: str | None = Field(default=None, max_length=200)
    backend: str | None = Field(default=None, max_length=20)
    guard: dict | None = None
    validation: LocalValidationIn | None = None
    latency_ms: int | None = Field(default=None, ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, max_length=500)
    answer_excerpt: str | None = Field(default=None, max_length=600)
    escalated_from: int | None = None

    model_config = {"populate_by_name": True, "protected_namespaces": ()}


class ToolCountIn(BaseModel):  # task 0100 (F1): a tool name and how often it was called
    name: str = Field(max_length=120)
    count: int = Field(ge=0, le=1_000_000)


class FailureReportIn(BaseModel):
    """Task 0100 (F1): what the run_failure record needs from the worker (no arguments, no
    secrets: tool names and counts only)."""

    subtype: str | None = Field(default=None, max_length=100)
    terminal_reason: str | None = Field(default=None, max_length=100)
    num_turns: int | None = Field(default=None, ge=0, le=100_000)
    turn_limit: int | None = Field(default=None, ge=0, le=1_000)
    exit_code: int | None = Field(default=None, ge=-1_000, le=1_000)
    last_message: str | None = Field(default=None, max_length=4_000)
    tools: list[ToolCountIn] | None = Field(default=None, max_length=60)
    last_tool: str | None = Field(default=None, max_length=120)


class CliUsageIn(BaseModel):
    """Task 0136 (WP7): token usage of a `claude -p` run from its result object (notional ledger row)."""

    model: str | None = Field(default=None, max_length=100)
    input_tokens: int | None = Field(default=None, ge=0, le=1_000_000_000)
    output_tokens: int | None = Field(default=None, ge=0, le=1_000_000_000)
    cache_read_tokens: int | None = Field(default=None, ge=0, le=1_000_000_000)
    cache_write_5m_tokens: int | None = Field(default=None, ge=0, le=1_000_000_000)
    cache_write_1h_tokens: int | None = Field(default=None, ge=0, le=1_000_000_000)
    web_searches: int | None = Field(default=None, ge=0, le=100_000)


class CompleteIn(BaseModel):
    fencing_token: int
    status: Literal["completed", "failed"]
    result: str | None = Field(default=None, max_length=200_000)
    error: str | None = Field(default=None, max_length=5_000)
    session_id: str | None = Field(default=None, max_length=100)
    cost_usd: float | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    claude_version: str | None = Field(default=None, max_length=50)
    model: str | None = Field(default=None, max_length=100)
    branch: str | None = Field(default=None, max_length=200)
    base_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    review: ReviewReportIn | None = None
    context_tokens: int | None = Field(default=None, ge=0, le=100_000_000)
    context: ContextReportIn | None = None
    summary: SummaryIn | None = None
    children: list[ChildIn] | None = Field(default=None, max_length=10)
    artifacts: list[ArtifactIn] | None = Field(default=None, max_length=50)
    local: LocalReportIn | None = None
    ask: AskIn | None = None  # task 0033: the session asked the owner (the task is parked)
    risky: list[RiskyMatchIn] | None = Field(default=None, max_length=50)  # risky-actions matches
    failure: FailureReportIn | None = None  # task 0100 (F1): facts for the failure record
    usage: CliUsageIn | None = None  # task 0136 (WP7): tokens for the usage ledger


class OutcomeIn(CompleteIn):
    fencing_token: int | None = None  # taken from the journal entry


class Checkpoint(BaseModel):
    name: str = Field(max_length=100)
    detail: str | None = Field(default=None, max_length=500)
    ts: str | None = Field(default=None, max_length=40)


class JournalEntryIn(BaseModel):
    execution_id: int
    task_id: int
    fencing_token: int
    attempt: int | None = None
    state: Literal["leased", "running", "finished"]
    pid: int | None = None
    pid_alive: bool = False
    checkpoints: list[Checkpoint] = Field(default_factory=list, max_length=200)
    outcome: OutcomeIn | None = None


class SpawnIn(BaseModel):
    """Child tasks from the worker holding the parent's current lease."""

    execution_id: int
    fencing_token: int
    children: list[ChildIn] = Field(min_length=1, max_length=10)
    aggregate: bool = True


class AgentMessageIn(BaseModel):
    """A structured message from the worker holding the task's current lease (execution and
    fencing token, like /progress): a worker whose lease expired, was cancelled or finished
    cannot keep posting into later executions' context."""

    task_id: int
    execution_id: int
    fencing_token: int
    type: Literal["handoff", "finding", "question", "answer", "plan", "result", "note"]
    payload: dict
    receiver: Literal["mini-worker", "macbook-worker"] | None = None


MESSAGE_FIELDS = ("agent_message_id", "correlation_id", "sender", "receiver", "task_id", "type", "created_at")


class ReplayIn(BaseModel):
    entries: list[JournalEntryIn] = Field(default_factory=list, max_length=500)


def create_app(
    service: Coordinator,
    worker_tokens: dict[str, str],
    sampler: AuditSampler | None = None,
    allowlist: SourceAllowlist | None = None,
    bot_tokens: dict[str, str] | None = None,
) -> FastAPI:
    """worker_tokens maps bearer token -> agent_id. An empty mapping authenticates nobody.
    allowlist: source networks admitted at all (default: cfg.allowed_sources).
    bot_tokens: {"personal": ..., "family": ...} for the browser viewer's initData check (task
    0111); none = every /v1/browser/verify is refused."""
    sampler = sampler or AuditSampler()
    app = FastAPI(title="Agent Harbor coordinator", docs_url=None, redoc_url=None, openapi_url=None)
    db, cfg = service.db, service.cfg
    tokens = [(t.encode(), a) for t, a in worker_tokens.items() if t]
    kids = {token_kid(t): t for t in worker_tokens if t}
    sources = allowlist or SourceAllowlist(cfg.allowed_sources)

    def identify(request: Request) -> str | None:
        header = request.headers.get("authorization", "")
        scheme, _, presented = header.partition(" ")
        agent = None
        if scheme.lower() == "bearer" and presented:
            p = presented.strip().encode()
            for tok, a in tokens:  # compare against every token; constant time per comparison
                if hmac.compare_digest(p, tok):
                    agent = a
        return agent

    @app.middleware("http")
    async def require_worker_token(request: Request, call_next):
        # 1. Source allowlist (WP4), before anything else, on every path including /healthz. The
        # peer address is the TCP peer (uvicorn runs with proxy_headers off), never a header.
        client = request.client.host if request.client else None
        if not sources.allows(client):
            admitted, suppressed = sampler.admit(f"api-src:{client}")
            if admitted:  # bounded like bad-token floods
                meta: dict = {"reason": "source address not in the allowlist"}
                if suppressed:
                    meta["suppressed"] = suppressed
                db.audit(f"api:{client}", f"api.{request.url.path[:100]}", "rejected", metadata=meta)
                log.warning(
                    "refused %s %s from %s: source not allowed",
                    request.method,
                    request.url.path[:100],
                    client,
                )
            return JSONResponse({"detail": "forbidden"}, status_code=403)
        # 2. Authenticate before routing or body parsing: nothing under /v1 is reachable without a token.
        if request.url.path.startswith("/v1/") or request.url.path == "/v1":
            agent = identify(request)
            if agent is None:
                client = request.client.host if request.client else "?"
                admitted, suppressed = sampler.admit(f"api:{client}")
                if admitted:  # bounded: bad-token floods cannot grow agent.sqlite
                    meta: dict = {"reason": "missing or invalid bearer token"}
                    if suppressed:
                        meta["suppressed"] = suppressed
                    db.audit(f"api:{client}", f"api.{request.url.path[:100]}", "rejected", metadata=meta)
                return JSONResponse(
                    {"detail": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
                )
            request.state.agent = agent
        return await call_next(request)

    def worker_identity(request: Request) -> str:
        agent = getattr(request.state, "agent", None)
        if agent is None:  # unreachable behind the middleware; fail closed anyway
            raise HTTPException(status_code=401, detail="unauthorized")
        return agent

    Worker = Annotated[str, Depends(worker_identity)]

    @app.get("/healthz")
    async def healthz() -> dict:
        # "incidents": this coordinator reads the selfheal incident spool (task 0015). selfheal's
        # notify() spools only when it sees it; an older coordinator (rollback) means Pushover.
        # "engine_tick_age_s" (task 0040): seconds since the engine scheduler's last tick (None
        # before the first one or without an engine). Read-only, no I/O.
        engine = getattr(service, "engine", None)
        return {"ok": True, "incidents": 1, "engine_tick_age_s": engine.tick_age_s() if engine else None}

    @app.get("/proof")
    async def proof(
        kid: Annotated[str, Query(pattern=r"^[0-9a-f]{16}$")],
        nonce: Annotated[str, Query(pattern=r"^[0-9a-f]{32,64}$")],
    ) -> dict:
        """WP4 LAN path: prove to a worker that this server holds its token, before the worker
        sends that token over plain HTTP (agent_harbor.netpolicy). Reveals only an HMAC over the
        worker's own random nonce."""
        tok = kids.get(kid)
        if tok is None:
            raise HTTPException(status_code=404, detail="unknown key id")
        return {"proof": coordinator_proof(tok, nonce)}

    @app.post("/v1/register")
    async def register(body: RegisterIn, agent: Worker) -> dict:
        if body.protocol_version != PROTOCOL_VERSION:
            db.audit(agent, "api.register", "rejected", metadata={"protocol_version": body.protocol_version})
            raise HTTPException(status_code=409, detail=f"protocol {PROTOCOL_VERSION} required")
        before = db.capabilities(agent).get("personal_tools")  # S2: compare across a worker restart too
        db.register_agent(
            agent,
            AGENT_LABELS.get(agent, agent),
            body.hostname,
            body.platform,
            body.protocol_version,
            body.claude_version,
            body.capabilities,
        )
        db.audit(
            agent,
            "api.register",
            "ok",
            entity=f"agent:{agent}",
            metadata={"hostname": body.hostname, "claude_version": body.claude_version},
        )
        if isinstance(body.capabilities.get("personal_tools"), list):
            service.note_personal_tools(agent, before, body.capabilities["personal_tools"])
        return {
            "agent_id": agent,
            "protocol_version": PROTOCOL_VERSION,
            "lease_seconds": cfg.lease_seconds,
            "heartbeat_timeout_s": cfg.heartbeat_timeout_s,
        }

    @app.post("/v1/heartbeat")
    async def heartbeat(body: HeartbeatIn, agent: Worker) -> dict:
        if not db.heartbeat(agent, body.claude_version):
            raise HTTPException(status_code=409, detail="register first")
        if body.projects is not None:
            from agent_harbor.project_topics import save_machine_listing

            save_machine_listing(db, agent, body.projects.root, body.projects.names)
        if body.personal_tools is not None:  # task 0074: sent only when the listing changed
            new = [t.model_dump(exclude_none=True) for t in body.personal_tools]
            before = db.capabilities(agent).get("personal_tools")
            db.set_capability(agent, "personal_tools", new)
            service.note_personal_tools(agent, before, new)
        return {"ok": True}

    @app.post("/v1/lease/next")
    async def lease_next(
        agent: Worker,
        wait: Annotated[float, Query(ge=0, le=lanes.MAX_WAIT_S)] = 0,
        hold: Annotated[str | None, Query(pattern=r"^memory$")] = None,
    ) -> dict:
        """Task 0130 (WP1): `wait` > 0 long-polls: the request returns as soon as a task is leased
        (woken by LaneWaker when one is committed), else after `wait` seconds with no task. The
        batch worker keeps wait=0 and its own poll sleep. `hold=memory` (a lane agent only): it
        cannot start Claude now; the batch worker serves the lane until it asks again."""
        if db.agent(agent) is None:
            raise HTTPException(status_code=409, detail="register first")
        db.heartbeat(agent)
        if db.replay_required(agent):  # the journal comes first after any absence
            return {"task": None, "replay_required": True}
        if hold is not None:
            if not lanes.is_lane_agent(agent):
                raise HTTPException(status_code=422, detail="only a lane agent can hold")
            return {"task": None, "held_until": lanes.hold(db, agent, hold)}
        handles = None
        if wait > 0:
            ev, handles = service.waker.register(lanes.lanes_for(agent))
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + wait
            while True:
                lease = db.lease_next(agent, cfg.lease_seconds)
                left = deadline - loop.time()
                if lease is not None or handles is None or left <= 0:
                    break
                try:
                    await asyncio.wait_for(ev.wait(), timeout=left)
                except TimeoutError:
                    lease = None
                    break
                ev.clear()  # woken: try again (a task committed after this clear wakes us again)
        finally:
            if handles is not None:
                service.waker.unregister(handles)
        if lease is not None:
            # WP3: who the worker is in chat (agents.json), for its Claude session's system prompt.
            # task 0130: the chat lane is Shelly (its host's identity)
            lease = dict(lease) | {"agent": identity_payload(lanes.host_of(agent))}
            lease = engine_api.lease_fields(service, agent, lease, worker_tokens)  # task 0048: engine ticket
            lease = stream_hub.lease_fields(service, lease)  # task 0134 (WP5): `stream` for chat turns
            lease = fast_api.lease_fields(service, agent, lease)  # task 0135: chat lane fast path
            db.audit(
                agent,
                "api.lease",
                "ok",
                entity=f"task:{lease['task_id']}",
                metadata={"execution_id": lease["execution_id"], "fencing_token": lease["fencing_token"]},
            )
        return {"task": lease}

    @app.post("/v1/executions/{execution_id}/progress")
    async def progress(execution_id: int, body: ProgressIn, agent: Worker) -> dict:
        try:
            expires, resumed = db.extend_lease(
                agent, execution_id, body.fencing_token, cfg.lease_seconds, body.pid
            )
        except LeaseRejected as e:
            db.audit(
                agent,
                "api.progress",
                "rejected",
                entity=f"execution:{execution_id}",
                metadata={"reason": str(e)},
            )
            raise HTTPException(status_code=409, detail=f"lease rejected: {e}") from None
        return {"ok": True, "lease_expires_at": expires, "resumed": resumed}

    @app.post("/v1/executions/{execution_id}/complete")
    async def complete(execution_id: int, body: CompleteIn, agent: Worker) -> dict:
        try:
            info = service.accept_completion(
                agent, execution_id, body.model_dump(by_alias=True), via="complete"
            )
        except LeaseRejected as e:
            db.audit(
                agent,
                "api.complete",
                "superseded",
                entity=f"execution:{execution_id}",
                metadata={"reason": str(e), "fencing_token": body.fencing_token},
            )
            raise HTTPException(status_code=409, detail=f"superseded: {e}") from None
        if info.get("duplicate"):
            db.audit(agent, "api.complete", "duplicate", entity=f"execution:{execution_id}")
            raise HTTPException(status_code=409, detail="duplicate: this completion was already accepted")
        db.audit(
            agent,
            "api.complete",
            body.status,
            entity=f"task:{info['task_id']}",
            metadata={
                "execution_id": execution_id,
                "cost_usd": body.cost_usd,
                "num_turns": body.num_turns,
                "claude_version": body.claude_version,
                "commit_sha": body.commit_sha,
            },
        )
        return {"ok": True, "task_id": info["task_id"], "status": info["status"]}

    @app.post("/v1/journal/replay")
    async def journal_replay(body: ReplayIn, agent: Worker) -> dict:
        if db.agent(agent) is None:
            raise HTTPException(status_code=409, detail="register first")
        db.heartbeat(agent)
        entries = [e.model_dump(by_alias=True) for e in body.entries]
        results = service.replay(agent, entries)
        return {"ok": True, "results": results}

    @app.post("/v1/tasks/{task_id}/children")
    async def spawn_children(task_id: int, body: SpawnIn, agent: Worker) -> dict:
        """A task spawns child tasks (dependencies by key). Only the holder of its current lease."""
        from agent_harbor.coordinator.collab import InvalidChildren

        try:
            ids = service.spawn_from_worker(
                agent,
                task_id,
                body.execution_id,
                body.fencing_token,
                [c.model_dump() for c in body.children],
                body.aggregate,
            )
        except LeaseRejected as e:
            db.audit(agent, "api.spawn", "rejected", entity=f"task:{task_id}", metadata={"reason": str(e)})
            raise HTTPException(status_code=409, detail=f"lease rejected: {e}") from None
        except InvalidChildren as e:
            raise HTTPException(status_code=422, detail=str(e)) from None
        return {"ok": True, "children": ids}

    @app.post("/v1/agent-messages")
    async def post_agent_message(body: AgentMessageIn, agent: Worker) -> dict:
        """A structured message about a task whose current lease this worker holds (a non-final
        task). Sender = the token."""
        if agent not in db.task_participants(body.task_id):
            raise HTTPException(status_code=404, detail="no such task for this worker")
        try:
            e = db.check_lease(agent, body.execution_id, body.fencing_token)
            if e["task_id"] != body.task_id:
                raise LeaseRejected("execution belongs to another task")
            t = db.task(body.task_id)
            if t is None or t["status"] in FINAL_TASK_STATES:
                raise LeaseRejected(f"task is {t['status'] if t else 'gone'}")
        except LeaseRejected as exc:
            db.audit(
                agent,
                "api.agent_message",
                "rejected",
                entity=f"task:{body.task_id}",
                metadata={"reason": str(exc)},
            )
            raise HTTPException(status_code=409, detail=f"lease rejected: {exc}") from None
        try:
            mid = db.add_agent_message(
                agent, body.type, body.payload, task_id=body.task_id, receiver=body.receiver
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from None
        db.audit(agent, "api.agent_message", "ok", entity=f"task:{body.task_id}", metadata={"id": mid})
        return {"ok": True, "agent_message_id": mid}

    @app.get("/v1/tasks/{task_id}/agent-messages")
    async def get_agent_messages(task_id: int, agent: Worker) -> dict:
        """Messages in this task's spawn tree, for a worker that took part in that tree."""
        family = db.task_family(task_id)
        if not any(agent in db.task_participants(t) for t in family):
            raise HTTPException(status_code=404, detail="no such task for this worker")
        rows = db.agent_messages(family, receiver=agent)
        return {"messages": [{k: r[k] for k in MESSAGE_FIELDS} | {"payload": r["payload"]} for r in rows]}

    @app.get("/v1/tasks/{task_id}/evidence")
    async def evidence(task_id: int, agent: Worker) -> dict:
        """Coordinator-visible facts for the drills: only for tasks this worker executed, or whose
        change it took part in (author, reviewer, follow-up)."""
        ev = db.task_evidence(task_id)
        if not ev or agent not in ev["participants"]:
            raise HTTPException(status_code=404, detail="no such task for this worker")
        return ev

    stream_hub.register(app, service, worker_identity)  # task 0134 (WP5): POST /v1/executions/{id}/stream
    engine_api.register(app, service, worker_tokens)  # task 0048 (W14): POST /engine/v1/call
    channel_api.register(app, service, sampler)  # task 0064: /channel/v1 (localhost, channel tokens)
    browser_api.register(app, service, bot_tokens)  # task 0111: /v1/browser/verify and /grant
    usage_api.register(app, service, worker_identity)  # task 0136: /v1/usage/calls, /budget
    fast_api.register(app, service)  # task 0135 (WP6): POST /v1/executions/{id}/llm_calls
    return app
