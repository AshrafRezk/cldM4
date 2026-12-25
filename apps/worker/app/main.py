"""Cloudiator worker — Phases A–F plus voice intake.

Bound to 127.0.0.1:8080, single process, one Metal slot. Chat, embeddings, and
models are OpenAI-compatible. OCR and maps are library tools: FastAPI runs the
tool loop, Ollama only proposes calls. Neon is never on the critical path of a
chat.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from . import __version__
from .admin import AccessVerifier, AdminGuard
from .artifacts import ArtifactStore
from .artifacts import janitor_loop as artifact_janitor_loop
from .auth import (
    Authenticator,
    KeyCache,
    KeyRecord,
    RateLimiter,
    clamp_max_tokens,
    effective_context,
    enforce_model_scope,
    require_capability,
)
from .config import get_settings
from .cors import allowed_origins, cors_headers
from .context_guard import enforce_context, estimate_prompt_tokens, prewarm_encoder
from .db import DatabaseUnavailable, Neon, pooled_endpoint
from .errors import CloudiatorError, mini_offline, model_not_found, not_supported
from .gates import BootRefused, run_boot_gates
from .logging_setup import configure_logging, scrub
from .maps import MapsClient
from .research import (
    ResearchClient,
    cite_answer,
    inject_research_notes,
    last_user_text,
    parse_research_option,
    research_requested,
)
from .ollama import OllamaClient, normalize_tag
from .openapi_filter import build_for_key, normalize_target
from .scheduler import Scheduler
from .ssrf import prepare_messages_for_ollama, validate_image_inputs
from .jobs import JobRunner, public_job
from .tool_loop import ToolRunner, default_chat_tools, load_registry, run_tool_loop
from .tool_routes import register_tool_routes
from .voice.assistant import VoiceAssistant
from .voice import speech as voice_speech
from .voice.audio import VoiceAudio
from .voice.engine import VoiceEngine
from .voice.line import CallLine
from .voice.routes import register_voice_routes
from .voice.studio import register_studio_routes
from .voice.refine import Refiner as VoiceRefiner
from .voice.web import register_web_routes
from .voice.store import VoiceStore
from .translation import (
    build_options,
    chat_response_to_openai,
    embeddings_response_to_openai,
    enforce_max_response_bytes,
    models_response_to_openai,
    normalize_embeddings_input,
    resolve_max_tokens,
    resolve_num_ctx,
    resolve_stream_downgrade,
    validate_chat_params,
)
from .usage import UsageEvent, UsageOutbox

log = logging.getLogger("cloudiator.worker")

USAGE_EVENTS_LIMIT = 100
USAGE_ROLLUP_DAYS = 30
JANITOR_SECONDS = 60.0

# Endpoint families that will never exist in v1. A 404 with an OpenAI-shaped
# body makes SDKs surface a readable error instead of an HTML page (PLAN.md §10).
UNSUPPORTED_PATHS = (
    "/v1/assistants",
    "/v1/threads",
    "/v1/fine_tuning",
    "/v1/files",
    "/v1/images/edits",
    "/v1/images/variations",
    "/v1/moderations",
    "/v1/batches",
)

settings = get_settings()
ollama = OllamaClient(
    settings.ollama_host,
    default_model=settings.default_model,
    embed_model=settings.embed_model,
    chat_timeout=float(settings.sync_deadline_seconds),
    embeddings_timeout=float(settings.embeddings_timeout_seconds),
)
scheduler = Scheduler(settings, ollama)
db = Neon(settings)
key_cache = KeyCache(settings.key_cache_ttl_seconds)
authenticator = Authenticator(settings, db, key_cache)
rate_limiter = RateLimiter()
outbox = UsageOutbox(settings, db)
access = AccessVerifier(settings)
admin_guard = AdminGuard(settings, access)
artifacts = ArtifactStore(settings)
maps_client = MapsClient(settings)
research_client = ResearchClient(settings)
tool_registry = load_registry()
tool_runner = ToolRunner(
    settings,
    tool_registry,
    maps_client,
    artifacts=artifacts,
    scheduler=scheduler,
    research=research_client,
)
jobs = JobRunner(settings, scheduler, artifacts)
voice = VoiceEngine(
    VoiceStore(settings.voice_db),
    public_base_url=settings.public_base_url,
    ttl_days=settings.voice_session_ttl_days,
)
voice_audio = VoiceAudio(settings)
voice_refiner = VoiceRefiner(settings, voice)
voice.refine = voice_refiner.enabled
voice_assistant = VoiceAssistant(settings, ollama=ollama, scheduler=scheduler)
voice_line = CallLine(
    capacity=max(1, settings.voice_max_active_calls), idle_seconds=settings.voice_call_idle_seconds
)


class HealthLimiter:
    """Health is unauthenticated, so it gets its own small bucket (PLAN.md §10)."""

    def __init__(self, rpm: int) -> None:
        self.capacity = max(1, rpm)
        self.tokens = float(self.capacity)
        self.refill_per_second = self.capacity / 60.0
        self.updated = time.monotonic()

    def allow(self) -> bool:
        now = time.monotonic()
        self.tokens = min(
            float(self.capacity), self.tokens + (now - self.updated) * self.refill_per_second
        )
        self.updated = now
        if self.tokens < 1.0:
            return False
        self.tokens -= 1.0
        return True


health_limiter = HealthLimiter(settings.health_rpm)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    try:
        await run_boot_gates(settings)
    except BootRefused as exc:
        log.error("refusing to boot: %s", exc)
        raise
    log.info(
        "cloudiator worker %s starting: model=%s embedder=%s num_ctx=%s",
        __version__,
        settings.default_model,
        settings.embed_model,
        resolve_num_ctx(settings),
    )
    _warn_about_phase_b_configuration()
    prewarm_encoder()
    try:
        outbox.open()
    except Exception as exc:  # noqa: BLE001
        # Losing usage metrics is not a reason to stop serving inference; losing
        # them silently is. Health carries the reason (PLAN.md §11).
        scheduler.mark_degraded(
            "usage_outbox", f"cannot open {settings.queue_db}: {exc}. Usage is not being recorded"
        )
    await scheduler.poll_once()
    scheduler.start()
    outbox.start()
    try:
        jobs.open()
        if os.environ.get("CLOUDIATOR_JOBS", "1") != "0":
            jobs.start()
    except Exception as exc:  # noqa: BLE001
        scheduler.mark_degraded("jobs", f"cannot open {settings.queue_db}: {exc}")
    # Scripts published before a voice engine (or a speaker) existed still get
    # natural audio; lines that already have a clip are skipped.
    try:
        queued = sum(voice_audio.schedule(script, tenant) for tenant, script in voice.store.active_scripts())
        if queued:
            log.info("voice: %d script lines queued for rendering", queued)
    except Exception as exc:  # noqa: BLE001
        log.warning("voice: could not queue renders at boot: %s", exc)
    stt_warm = None
    if voice_speech.stt_engine(settings) == "egyptian":
        # Load the Egyptian speech model now, not on the first caller's answer.
        stt_warm = asyncio.create_task(_warm_speech(), name="warm-speech")
    warm = asyncio.create_task(_warm_models(), name="warm-models")
    janitor = asyncio.create_task(_janitor(), name="cache-janitor")
    if voice_refiner.enabled:
        voice_refiner.start()  # also releases calls left "refining" by a restart
    artifact_janitor = asyncio.create_task(artifact_janitor_loop(artifacts), name="artifact-janitor")
    try:
        yield
    finally:
        warm.cancel()
        janitor.cancel()
        await voice_refiner.stop()
        artifact_janitor.cancel()
        await scheduler.stop()
        await jobs.stop()
        jobs.close()
        if stt_warm is not None:
            stt_warm.cancel()
        await voice_speech.egyptian_client(settings).close()
        await outbox.stop()
        outbox.close()
        await ollama.aclose()
        await access.aclose()
        await db.close()


def _warn_about_phase_b_configuration() -> None:
    """Loud on the ways Phase B is configured wrong but still boots."""
    if not settings.database_url:
        log.warning(
            "DATABASE_URL is not set: no key can be looked up, so every request that is not "
            "already cached gets a 503. Put the pooled Neon URL in ~/Cloudiator/.env"
        )
    elif not pooled_endpoint(settings.database_url):
        log.warning(
            "DATABASE_URL is not the pooled Neon endpoint (no '-pooler' in the host). A "
            "long-lived process against a direct endpoint loses its connection on every "
            "idle suspend (PLAN.md §11)"
        )
    if not access.configured:
        log.warning(
            "CF_ACCESS_TEAM_DOMAIN / CF_ACCESS_AUD are not set: /v1/admin/* accepts nothing "
            "but the loopback break-glass token until they are (PLAN.md §12)"
        )


async def _janitor() -> None:
    """Drop expired key-cache entries and idle rate buckets.

    Both are keyed on caller-supplied ids, so without this a key-guessing flood
    leaves its footprint resident until each entry is next touched.
    """
    while True:
        await asyncio.sleep(JANITOR_SECONDS)
        try:
            key_cache.purge_expired()
            rate_limiter.purge_idle()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the janitor outlives its failures
            log.exception("cache janitor pass failed")


async def _warm_speech() -> None:
    try:
        await voice_speech.egyptian_client(settings)._ensure()
    except Exception as exc:  # noqa: BLE001
        log.warning("egyptian speech model did not preload (calls fall back to whisper.cpp): %s", exc)


async def _warm_models() -> None:
    """Best effort: a cold first call spends 5-15s of the caller's budget."""
    for action, label in ((ollama.reload_hot_model, "hot model"), (ollama.warm_embedder, "embedder")):
        try:
            await action()
            log.info("warmed %s", label)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            model = ollama.default_model if label == "hot model" else ollama.embed_model
            log.warning("could not warm %s (%s): %s", label, model, exc)


app = FastAPI(
    title="Cloudiator worker",
    version=__version__,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    """X-Request-Id on every response (PLAN.md §10) plus the usage row.

    The usage write is local and best effort: it goes to the SQLite outbox, never
    to Neon, and a failure here can never fail the request (PLAN.md §11).
    """
    request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
    request.state.request_id = request_id
    cors = cors_headers(request.headers.get("origin"), allowed_origins(settings))

    if request.method == "OPTIONS":
        return Response(status_code=204, headers={"X-Request-Id": request_id, **cors})

    request.state.usage = UsageEvent(route=request.url.path, status=0, request_id=request_id)
    started = time.monotonic()
    response = await call_next(request)
    response.headers["X-Request-Id"] = request_id
    for name, value in cors.items():
        response.headers[name] = value

    event: UsageEvent = request.state.usage
    event.status = response.status_code
    event.latency_ms = int((time.monotonic() - started) * 1000)
    try:
        event.bytes_out = int(response.headers.get("content-length") or 0)
    except ValueError:
        event.bytes_out = None
    outbox.record(event)
    return response


def _error_response(request: Request, exc: CloudiatorError) -> JSONResponse:
    headers = exc.headers()
    headers["X-Request-Id"] = getattr(request.state, "request_id", str(uuid.uuid4()))
    event = getattr(request.state, "usage", None)
    if event is not None:
        event.error_code = exc.code
    return JSONResponse(status_code=exc.status_code, content=exc.body(), headers=headers)


@app.exception_handler(CloudiatorError)
async def cloudiator_error_handler(request: Request, exc: CloudiatorError) -> JSONResponse:
    return _error_response(request, exc)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return _error_response(
        request,
        CloudiatorError(400, "invalid_request_error", "The request body is not valid JSON."),
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("unhandled error on %s", request.url.path)
    return _error_response(
        request,
        CloudiatorError(
            500,
            "internal_error",
            "The appliance failed to handle this request.",
            error_type="server_error",
        ),
    )


def require_key(*capabilities: str):
    """Authenticate, rate limit, then check scope — in that order.

    Scope is re-checked on every tool call later (PLAN.md §9); this is only the
    request-entry check. The 401/403/429 bodies are OpenAI-shaped because Apex
    parses them with JSON.deserialize.
    """

    async def dependency(request: Request) -> KeyRecord:
        record = await authenticator.authenticate(request.headers.get("authorization"))
        rate_limiter.check(record.key_id, record.rpm)
        for capability in capabilities:
            require_capability(record, capability)
        event = getattr(request.state, "usage", None)
        if event is not None:
            event.key_id = record.key_id
            event.tenant_id = record.tenant_id
        return record

    return dependency


async def require_admin(request: Request) -> str:
    return await admin_guard.identify(request)


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise CloudiatorError(400, "invalid_request_error", "Body must be JSON.") from exc
    if not isinstance(body, dict):
        raise CloudiatorError(400, "invalid_request_error", "Body must be a JSON object.")
    return body


async def _resolve_model(requested: Any, *, fallback: str, key: KeyRecord) -> str:
    model = requested or fallback
    if not isinstance(model, str):
        raise not_supported("model must be a string", param="model")
    # Scope first: a 403 for an out-of-scope model does not reveal what is on disk.
    enforce_model_scope(key, model, settings)
    try:
        installed = await ollama.installed_tags()
    except CloudiatorError:
        # Ollama unreachable: let the call itself produce mini_offline.
        return model
    if normalize_tag(model) not in installed:
        raise model_not_found(model)
    return model


@app.get("/v1/health")
async def health(request: Request) -> JSONResponse:
    if not health_limiter.allow():
        raise CloudiatorError(
            429,
            "insufficient_quota",
            "Health is rate limited.",
            error_type="rate_limit_error",
            retry_after=1,
        )
    snapshot = scheduler.snapshot()
    body = {
        "ok": not snapshot["degraded"],
        "version": __version__,
        "state": snapshot["state"],
        "free_mb": snapshot["free_mb"],
        "loaded": snapshot["loaded"],
        "queue_depth": snapshot["queue_depth"],
        "pressure": snapshot["pressure"],
        "swap_used_mb": snapshot["swap_used_mb"],
        "free_disk_gb": snapshot["free_disk_gb"],
        # Last known Neon state. No round trip here: a suspended compute must not
        # page anyone about a healthy Mini (PLAN.md §10). /v1/health/deep does it.
        "db": db.state(),
        "outbox_depth": outbox.depth(),
        "degraded": snapshot["degraded"],
    }
    return JSONResponse(content=body)


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request, key: KeyRecord = Depends(require_key("chat"))
) -> JSONResponse:
    started = time.monotonic()
    body = await _json_body(request)
    validate_chat_params(body)
    stream_downgraded = resolve_stream_downgrade(body, force_no_stream=key.force_no_stream)

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise not_supported("messages must be a non-empty array", param="messages")

    model = await _resolve_model(body.get("model"), fallback=settings.default_model, key=key)
    request.state.usage.model = model

    image_urls = validate_image_inputs(messages, settings=settings)
    if image_urls and not (settings.vision_model or settings.default_model_has_vision):
        raise CloudiatorError(
            404,
            "model_not_found",
            f"{model} does not accept image inputs on this appliance. Extract text from images "
            "with the OCR tools instead.",
            param="model",
        )
    prepared = await prepare_messages_for_ollama(messages, settings=settings)

    # The key's own caps sit under the appliance-wide ones: a Salesforce key is
    # 512 tokens in a 4096 context whatever the request asked for.
    num_ctx = effective_context(key, resolve_num_ctx(settings))
    max_tokens = clamp_max_tokens(resolve_max_tokens(body, settings), key)
    tools = _chat_tools(body, key)
    prompt_tokens = estimate_prompt_tokens(prepared, tools or None)
    enforce_context(prompt_tokens, max_tokens, num_ctx)

    research_bundle = await _attach_research(body, prepared, key)
    if research_bundle is not None:
        # The sources are already in the prompt. A tool loop would spend the
        # budget calling web_research again instead of writing the cited answer.
        tools = []
        prepared = inject_research_notes(prepared, research_bundle)
        prompt_tokens = estimate_prompt_tokens(prepared, None)
        enforce_context(prompt_tokens, max_tokens, num_ctx)
        request.state.usage.tool = "web_research"

    options = build_options(body, num_ctx=num_ctx, max_tokens=max_tokens)
    response_format = (body.get("response_format") or {}).get("type")

    if tools:
        payload, iterations = await run_tool_loop(
            messages=prepared,
            tools=tools,
            model=model,
            options=options,
            response_format=response_format,
            key=key,
            prompt_tokens=prompt_tokens,
            ollama=ollama,
            scheduler=scheduler,
            runner=tool_runner,
            settings=settings,
            started=started,
        )
    else:
        async with scheduler.chat_slot():
            remaining = settings.sync_deadline_seconds - (time.monotonic() - started)
            if remaining <= 1:
                raise _deadline_error()
            try:
                raw = await asyncio.wait_for(
                    ollama.chat(
                        model,
                        prepared,
                        options=options,
                        tools=None,
                        response_format=response_format,
                    ),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                raise _deadline_error() from None
        payload = chat_response_to_openai(raw, model=model, estimated_prompt_tokens=prompt_tokens)
        iterations = 0

    usage = payload["usage"]
    request.state.usage.prompt_tokens = usage["prompt_tokens"]
    request.state.usage.completion_tokens = usage["completion_tokens"]
    if research_bundle is not None:
        message = payload["choices"][0]["message"]
        message["content"] = cite_answer(message.get("content") or "", research_bundle.get("references") or [])
        message.pop("tool_calls", None)
        payload["research"] = research_bundle
    if key.force_no_stream:
        payload = enforce_max_response_bytes(
            payload, max_bytes=key.max_response_bytes, artifacts=artifacts.for_tenant(key.tenant_id)
        )
    response = JSONResponse(content=payload)
    response.headers["x-cloudiator-tool-iterations"] = str(iterations)
    if stream_downgraded:
        response.headers["x-cloudiator-stream-downgraded"] = "true"
    if research_bundle is not None:
        response.headers["x-cloudiator-research"] = "1"
    return response


async def _attach_research(body: dict[str, Any], messages: list[dict[str, Any]], key: KeyRecord):
    """Look up free public sources before the model runs, when the caller asked."""
    if not research_requested(body):
        return None
    require_capability(key, "tools.research")
    spec = parse_research_option(body)
    if spec is None:
        return None
    query = spec.query if spec.query is not None else last_user_text(messages)
    return await research_client.lookup(query, spec.sources, truncate=spec.query is None)


def _chat_tools(body: dict[str, Any], key: KeyRecord) -> list[dict[str, Any]]:
    """Client tools if sent, otherwise the scoped defaults. Canonical key order."""
    from .tool_loop import canonical_tools

    supplied = body.get("tools")
    if supplied is None:
        return default_chat_tools(tool_registry, key)
    if not isinstance(supplied, list) or not supplied:
        return []
    schemas = []
    for tool in supplied:
        if isinstance(tool, dict) and isinstance(tool.get("function"), dict):
            schemas.append(tool["function"])
        elif isinstance(tool, dict):
            schemas.append(tool)
    return canonical_tools(schemas)


def _deadline_error() -> CloudiatorError:
    return CloudiatorError(
        504,
        "request_timeout",
        f"The appliance did not finish within {settings.sync_deadline_seconds}s. Cloudflare "
        "returns an HTML 524 past ~100s, so the worker fails first. Use POST /v1/jobs for long "
        "work.",
        error_type="server_error",
        param="POST /v1/jobs",
    )


@app.post("/v1/embeddings")
async def embeddings(
    request: Request, key: KeyRecord = Depends(require_key("embeddings"))
) -> JSONResponse:
    body = await _json_body(request)
    inputs = normalize_embeddings_input(body.get("input"))
    model = await _resolve_model(body.get("model"), fallback=settings.embed_model, key=key)
    request.state.usage.model = model

    # Slot 2 is the embedder. Embeddings never take metal_lock (PLAN.md §8 rule 2).
    vectors = await ollama.embeddings(model, inputs)
    prompt_tokens = estimate_prompt_tokens([{"role": "user", "content": text} for text in inputs])
    payload = embeddings_response_to_openai(vectors, model=model, prompt_tokens=prompt_tokens)
    request.state.usage.prompt_tokens = prompt_tokens
    return JSONResponse(content=payload)


@app.get("/v1/models")
async def models(key: KeyRecord = Depends(require_key())) -> JSONResponse:
    """Live `ollama tags` intersected with the key's scope (PLAN.md §10).

    Never from env: advertising a model that is not on disk means a caller can
    start a multi-gigabyte download inside an HTTP request.
    """
    try:
        tags = await ollama.tags()
    except CloudiatorError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise mini_offline("Could not list models from Ollama.") from exc
    allowed = key.allowed_models(settings)
    scoped = [
        tag
        for tag in tags
        if normalize_tag(tag.get("name") or tag.get("model") or "") in allowed
    ]
    return JSONResponse(content=models_response_to_openai(scoped))


@app.get("/v1/openapi.json")
async def openapi_for_key(
    request: Request, key: KeyRecord = Depends(require_key())
) -> JSONResponse:
    """The contract for this key only (PLAN.md §10).

    `?target=salesforce` emits the restricted OpenAPI 3.0.3 subset External
    Services imports; the plain document is 3.1 for generic clients.
    """
    target = normalize_target(request.query_params.get("target"))
    document = build_for_key(
        sorted(key.capabilities),
        target=target,
        public_base_url=settings.public_base_url,
        version=__version__,
    )
    return JSONResponse(content=document)


@app.get("/v1/usage")
async def usage_rollup(key: KeyRecord = Depends(require_key())) -> JSONResponse:
    """Reads the daily rollup, not raw events (docs/schema.md retention)."""
    try:
        rollup = await db.fetch_usage_rollup(key.key_id, USAGE_ROLLUP_DAYS)
    except DatabaseUnavailable as exc:
        raise _usage_unavailable() from exc
    body = {"days": USAGE_ROLLUP_DAYS, "outbox_depth": outbox.depth(), **rollup}
    return JSONResponse(content=body)


@app.get("/v1/usage/events")
async def usage_events(key: KeyRecord = Depends(require_key())) -> JSONResponse:
    try:
        events = await db.fetch_usage_events(key.key_id, USAGE_EVENTS_LIMIT)
    except DatabaseUnavailable as exc:
        raise _usage_unavailable() from exc
    return JSONResponse(content={"data": events, "outbox_depth": outbox.depth()})


def _usage_unavailable() -> CloudiatorError:
    return mini_offline(
        "Usage history lives in Neon and Neon is unreachable right now. Inference is "
        "unaffected; rows are queued locally and flush when it returns."
    )


@app.post("/v1/admin/cache/flush")
async def admin_flush_cache(identity: str = Depends(require_admin)) -> JSONResponse:
    """Make a revocation immediate instead of waiting out the 60s cache."""
    flushed = key_cache.flush()
    log.info("key cache flushed by %s (%d entries)", identity, flushed)
    return JSONResponse(content={"flushed": flushed, "ttl_seconds": key_cache.ttl})


@app.get("/v1/health/deep")
async def health_deep(identity: str = Depends(require_admin)) -> JSONResponse:
    """The round trips /v1/health refuses to make (PLAN.md §10)."""
    snapshot = scheduler.snapshot()
    neon: dict[str, Any] = {"state": db.state(), "configured": db.configured}
    if db.configured:
        try:
            neon["ping_ms"] = round(await db.ping(), 1)
        except DatabaseUnavailable as exc:
            # A connection error can carry the whole DSN, and this body ends up
            # pasted into tickets.
            neon["error"] = scrub(str(exc))
    neon["pooled_endpoint"] = pooled_endpoint(settings.database_url)

    models_on_disk: Any
    try:
        models_on_disk = sorted(await ollama.installed_tags())
    except Exception as exc:  # noqa: BLE001 - deep health reports, never raises
        models_on_disk = {"error": str(exc)}

    return JSONResponse(
        content={
            "identity": identity,
            "version": __version__,
            "neon": neon,
            "outbox": {
                "depth": outbox.depth(),
                "dropped": outbox.dropped(),
                "flushed": outbox.flushed,
                "path": outbox.path,
            },
            "key_cache": key_cache.stats(),
            "models_on_disk": models_on_disk,
            "scheduler": snapshot,
        }
    )


def _unsupported_error(path: str) -> CloudiatorError:
    return not_supported(
        f"{path} is not part of this appliance's API. GET /v1/models lists what exists.",
        param=path,
        status_code=404,
    )


def _register_unsupported_paths(application: FastAPI) -> None:
    methods = ["GET", "POST", "PUT", "PATCH", "DELETE"]
    for path in UNSUPPORTED_PATHS:

        def make_exact(family: str):
            async def handler() -> JSONResponse:
                raise _unsupported_error(family)

            return handler

        def make_wildcard(family: str):
            async def handler(rest: str) -> JSONResponse:
                raise _unsupported_error(family)

            return handler

        application.add_api_route(
            path, make_exact(path), methods=methods, include_in_schema=False
        )
        application.add_api_route(
            path + "/{rest:path}",
            make_wildcard(path),
            methods=methods,
            include_in_schema=False,
        )


register_tool_routes(app, artifacts=artifacts, runner=tool_runner, require_key=require_key)
register_voice_routes(
    app, engine=voice, audio=voice_audio, assistant=voice_assistant, settings=settings, require_key=require_key
)
register_studio_routes(app, engine=voice, audio=voice_audio, require_key=require_key)
register_web_routes(
    app, engine=voice, audio=voice_audio, line=voice_line, assistant=voice_assistant,
    settings=settings, require_key=require_key, refiner=voice_refiner,
)


@app.post("/v1/jobs")
async def create_job(request: Request, key=Depends(require_key("image_generation"))) -> JSONResponse:
    """Enqueue FLUX. A repeat Idempotency-Key within 24h returns the original job."""
    body = await _json_body(request)
    if body.get("kind") != "image":
        raise CloudiatorError(400, "not_supported", "kind must be image.", param="kind")
    if body.get("n", 1) != 1:
        raise not_supported("n > 1 is not supported.", param="n")
    from tools.image_generate.handler import image_request

    payload = image_request(body)
    job, created = jobs.store.enqueue(
        key_id=key.key_id,
        tenant_id=key.tenant_id,
        kind="image",
        payload=payload,
        idempotency_key=_idempotency_key(request),
    )
    return JSONResponse(status_code=202 if created else 200, content=public_job(job))


@app.get("/v1/jobs/{job_id}")
async def get_job(job_id: str, key=Depends(require_key("image_generation"))) -> JSONResponse:
    job = jobs.store.get(job_id, key_id=key.key_id)
    if job is None:
        raise CloudiatorError(404, "job_not_found", "Job not found.")
    return JSONResponse(content=public_job(job, artifacts=artifacts))


@app.post("/v1/images/generations")
async def image_generations(
    request: Request, key=Depends(require_key("image_generation"))
) -> JSONResponse:
    """OpenAI image route. Always a job: FLUX is past the 90s sync deadline.

    Salesforce keys cannot sync-wait. A browser key cannot either; the measured
    1024² generate is about two minutes.
    """
    body = await _json_body(request)
    if body.get("n", 1) != 1:
        raise not_supported("n > 1 is not supported.", param="n")
    from tools.image_generate.handler import image_request

    payload = image_request(
        {
            "prompt": body.get("prompt"),
            "size": body.get("size"),
            "seed": body.get("seed"),
        }
    )
    job, created = jobs.store.enqueue(
        key_id=key.key_id,
        tenant_id=key.tenant_id,
        kind="image",
        payload=payload,
        idempotency_key=_idempotency_key(request),
    )
    return JSONResponse(status_code=202 if created else 200, content=public_job(job))


def _idempotency_key(request: Request) -> str | None:
    raw = request.headers.get("idempotency-key")
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    if len(value) > 200:
        raise CloudiatorError(
            400, "invalid_request_error", "Idempotency-Key is too long.", param="Idempotency-Key"
        )
    return value
_register_unsupported_paths(app)
