"""Two customers on one Mini: tenant B must not read, list, change or infer
anything of tenant A's.

Every probe is made over HTTP with B's own, fully scoped, valid key, so a pass
means the tenant check stopped it and not a missing scope. Where B names one of
A's ids, the answer must also be the *same* answer as for an id that does not
exist (`refused_alike`): a different status or message would confirm the id.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app import main
from app.auth import hash_secret, mint_secret
from app.jobs import JobStore
from app.usage import UsageOutbox
from app.voice import speech
from app.voice.audio import VoiceAudio
from tests.conftest import FakeNeon, bearer, key_row
from tests.voice_fixture import intake

BASE = "https://api.cloudiator.test"
CAPABILITIES = ["chat", "voice", "image_generation", "tools.docs", "tools.image_ops"]
SECRET = "Acme-Clinic-private"  # appears only in A's data


# Helpers ---------------------------------------------------------------------


@pytest.fixture()
def tenants(install_key):
    """A and B: different tenants, one key each, identical scopes."""

    def tenant():
        record, headers = install_key(capabilities=CAPABILITIES, rpm=6000)
        return SimpleNamespace(record=record, headers=headers, tenant_id=record.tenant_id)

    return tenant(), tenant()


@pytest.fixture()
def job_store(tmp_path, monkeypatch):
    store = JobStore(str(tmp_path / "jobs.db"))
    store.open()
    monkeypatch.setattr(main.jobs, "store", store)
    yield store
    store.close()


@pytest.fixture()
def fake_speech(monkeypatch):
    """No say, no whisper, no ffmpeg."""

    async def transcribe(audio, *, language, settings):
        return SECRET if audio else ""

    async def synthesize(text, **kwargs):
        return b"fallback-audio"

    async def run(args, timeout):
        with open(args[args.index("-i") + 1], "rb") as source, open(args[-1], "wb") as out:
            out.write(source.read())
        return b""

    monkeypatch.setattr(speech, "transcribe", transcribe)
    monkeypatch.setattr(speech, "synthesize", synthesize)
    monkeypatch.setattr(speech, "_run", run)


def refused_alike(theirs, missing, status: int = 404) -> None:
    assert theirs.status_code == status, theirs.text
    assert missing.status_code == status, missing.text
    assert theirs.json() == missing.json()


def local(url: str) -> str:
    assert url.startswith(BASE)
    return url.removeprefix(BASE)


def new_number() -> str:
    return "+2010" + str(uuid.uuid4().int)[:8]


def new_script(**overrides):
    overrides.setdefault("inbound_numbers", [])
    return intake(**{"id": "iso-" + uuid.uuid4().hex[:8], "display_name": SECRET, **overrides})


async def publish(client, script) -> dict:
    response = await client.post("/v1/voice/scripts", json=script)
    assert response.status_code == 200, response.text
    return response.json()


async def mint(client, script_id: str, kind: str = "web-link") -> str:
    response = await client.post(f"/v1/voice/scripts/{script_id}/{kind}")
    assert response.status_code == 200, response.text
    return local(response.json()["url"])


async def say(client, path: str, turn: dict, call_id: str | None = None):
    listen = turn["listen"]
    return await client.post(
        f"{path}/turn",
        params={"call_id": call_id or turn["call_id"], "step": listen["step"], "attempt": listen["attempt"]},
        content=b"RIFFfake",
    )


async def finished_call(make_client, tenant, script) -> dict:
    """A complete browser call for `tenant`; returns the session as its owner sees it."""
    async with make_client(tenant.headers) as client:
        await publish(client, script)
        path = await mint(client, script["id"])
        async with make_client() as caller:
            turn = (await caller.post(f"{path}/start")).json()
            while not turn["done"]:
                turn = (await say(caller, path, turn)).json()
        sessions = (await client.get("/v1/voice/sessions")).json()["data"]
    session = next(s for s in sessions if s["call_sid"] == turn["call_id"])
    assert session["status"] == "ready_to_commit"
    assert SECRET in session["transcript"]
    return session


# Keys and scopes (app/auth.py) -------------------------------------------------


async def test_a_secret_only_opens_the_key_it_was_minted_with(make_client, use_fake_db):
    """Real argon2 rows, cold and warm cache: A's id with B's secret is nobody."""
    id_a, secret_a, _ = mint_secret()
    id_b, secret_b, _ = mint_secret()
    rows = [
        key_row(public_id=pid, secret_hash=hash_secret(secret), capabilities=["voice"])
        for pid, secret in ((id_a, secret_a), (id_b, secret_b))
    ]
    use_fake_db(rows)
    script = new_script()
    async with make_client() as client:
        unknown = await client.get("/v1/voice/scripts", headers=bearer("nosuchkeyid2", secret_b))
        for _ in ("cold cache", "warm cache"):
            for pid, secret in ((id_a, secret_b), (id_b, secret_a)):
                mixed = await client.get("/v1/voice/scripts", headers=bearer(pid, secret))
                refused_alike(mixed, unknown, status=401)
            for pid, secret in ((id_a, secret_a), (id_b, secret_b)):
                assert (await client.get("/v1/voice/scripts", headers=bearer(pid, secret))).status_code == 200

        client.headers.update(bearer(id_a, secret_a))
        await publish(client, script)
        client.headers.update(bearer(id_b, secret_b))
        assert (await client.get("/v1/voice/scripts")).json()["data"] == []


async def test_scopes_do_not_carry_over_between_tenants(make_client, install_key):
    _a, headers_a = install_key(capabilities=["voice", "image_generation"], models=["acme-private:1b"])
    _b, headers_b = install_key(capabilities=["chat"])
    async with make_client(headers_a) as a, make_client(headers_b) as b:
        # A goes first each time, so anything cached from A's request would show up in B's.
        paths_a = (await a.get("/v1/openapi.json")).json()["paths"]
        paths_b = (await b.get("/v1/openapi.json")).json()["paths"]
        assert "/v1/voice/scripts" in paths_a and "/v1/jobs" in paths_a
        assert not [p for p in paths_b if "voice" in p or "jobs" in p or "images" in p]

        for method, path in (
            ("GET", "/v1/voice/scripts"),
            ("GET", "/v1/voice/sessions"),
            ("GET", "/v1/jobs/" + "0" * 32),
        ):
            assert (await a.request(method, path)).status_code in (200, 404)
            denied = await b.request(method, path)
            assert denied.status_code == 403
            assert denied.json()["error"]["code"] == "scope_denied"


async def test_a_private_model_is_neither_listed_nor_confirmed(make_client, install_key, monkeypatch):
    async def tags():
        return [{"name": "acme-private:1b"}, {"name": main.settings.default_model}]

    monkeypatch.setattr(main.ollama, "tags", tags)
    _a, headers_a = install_key(capabilities=["chat"], models=["acme-private:1b"])
    _b, headers_b = install_key(capabilities=["chat"])
    async with make_client(headers_a) as a, make_client(headers_b) as b:
        assert "acme-private:1b" in (await a.get("/v1/models")).text
        assert "acme-private" not in (await b.get("/v1/models")).text

        async def ask(model):
            return await b.post(
                "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            )

        theirs, invented = await ask("acme-private:1b"), await ask("no-such-model:1b")
    assert theirs.status_code == invented.status_code == 403
    assert theirs.text.replace("acme-private:1b", "X") == invented.text.replace("no-such-model:1b", "X")


async def test_one_tenants_rate_limit_is_not_spent_by_the_other(make_client, install_key):
    _a, headers_a = install_key(rpm=1)
    _b, headers_b = install_key(rpm=1)
    async with make_client(headers_a) as a, make_client(headers_b) as b:
        assert (await a.get("/v1/openapi.json")).status_code == 200
        assert (await a.get("/v1/openapi.json")).status_code == 429
        assert (await b.get("/v1/openapi.json")).status_code == 200


# Jobs (app/jobs.py) ------------------------------------------------------------


async def test_a_job_does_not_exist_for_the_other_tenant(make_client, tenants, job_store):
    a, b = tenants
    async with make_client(a.headers) as ca, make_client(b.headers) as cb:
        made = await ca.post("/v1/jobs", json={"kind": "image", "prompt": SECRET})
        assert made.status_code == 202, made.text
        job_id = made.json()["id"]
        artifact_id = main.artifacts.save(b"png", ".png")

        async def probe():
            refused_alike(await cb.get(f"/v1/jobs/{job_id}"), await cb.get(f"/v1/jobs/{'0' * 32}"))

        await probe()  # queued
        job_store.succeed(job_id, {"id": artifact_id})
        await probe()  # finished, with a result to steal
        job_store.fail(job_id, SECRET)
        await probe()  # failed, with an error message to read

        # Nothing lists jobs, and nothing lets a caller change one.
        assert (await cb.get("/v1/jobs")).status_code in (404, 405)
        for method in ("PUT", "PATCH", "DELETE", "POST"):
            assert (await cb.request(method, f"/v1/jobs/{job_id}")).status_code in (404, 405)
        assert (await ca.get(f"/v1/jobs/{job_id}")).json()["status"] == "failed"


@pytest.mark.parametrize("path", ["/v1/jobs", "/v1/images/generations"])
async def test_a_shared_idempotency_key_returns_your_own_job(make_client, tenants, job_store, path):
    """Salesforce orgs derive these from record ids or counters; they will collide."""
    a, b = tenants
    same = {"Idempotency-Key": "case-0001"}
    async with make_client(a.headers) as ca, make_client(b.headers) as cb:
        first = await ca.post(path, json={"kind": "image", "prompt": SECRET}, headers=same)
        other = await cb.post(path, json={"kind": "image", "prompt": "B's"}, headers=same)
        replay = await ca.post(path, json={"kind": "image", "prompt": SECRET}, headers=same)
    # 202 is "created": a 200 would tell B that someone already used that key.
    assert (first.status_code, other.status_code, replay.status_code) == (202, 202, 200)
    assert other.json()["id"] != first.json()["id"] == replay.json()["id"]
    assert job_store.get(other.json()["id"], key_id=b.record.key_id)["payload"]["prompt"] == "B's"


# Artifacts (app/artifacts.py) --------------------------------------------------


async def pdf_artifact(client, monkeypatch):
    made = await client.post("/v1/tools/document", json={"action": "render_pdf", "text": SECRET})
    return made.json()


async def image_artifact(client, monkeypatch):
    made = await client.post("/v1/tools/image", json={"action": "qr_encode", "text": SECRET})
    return made.json()


async def job_artifact(client, monkeypatch):
    """The whole job path with mflux and the Metal slot replaced."""

    async def generate(payload, *, settings, artifacts, scheduler=None):
        artifact_id = artifacts.save(SECRET.encode(), ".png")
        return {"id": artifact_id, "url": artifacts.sign(artifact_id)}

    async def run_exclusive(_name, run):
        return await run()

    monkeypatch.setattr("tools.image_generate.handler.generate", generate)
    monkeypatch.setattr(main.jobs, "scheduler", SimpleNamespace(run_exclusive=run_exclusive))
    made = await client.post("/v1/jobs", json={"kind": "image", "prompt": SECRET})
    assert await main.jobs.process_one()
    return (await client.get(f"/v1/jobs/{made.json()['id']}")).json()["result"]


async def long_reply_artifact(client, monkeypatch):
    """A chat reply over the key's size cap is stored whole as an artifact."""

    async def chat(*args, **kwargs):
        return {"message": {"role": "assistant", "content": SECRET * 100_000}, "done_reason": "stop"}

    async def installed_tags():
        return {main.settings.default_model}

    monkeypatch.setattr(main.ollama, "chat", chat)
    monkeypatch.setattr(main.ollama, "installed_tags", installed_tags)
    reply = await client.post(
        "/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}], "tools": []}
    )
    assert reply.status_code == 200, reply.text
    return reply.json()["artifact"]


@pytest.mark.parametrize("produce", [pdf_artifact, image_artifact, job_artifact, long_reply_artifact])
async def test_only_the_owner_can_resign_an_artifact(
    make_client, tenants, install_key, job_store, monkeypatch, produce
):
    """Salesforce guidance is to store the artifact *id* on a record, so an id is
    not a secret. It must not be enough to get the file with somebody else's key."""
    a, b = tenants
    _second, headers_a2 = install_key(tenant_id=a.tenant_id, capabilities=["chat"])
    async with make_client(a.headers) as ca, make_client(b.headers) as cb, make_client(headers_a2) as ca2:
        artifact = await produce(ca, monkeypatch)
        original = await ca.get(local(artifact["url"]))
        assert original.status_code == 200

        refused_alike(
            await cb.post(f"/v1/artifacts/{artifact['id']}/sign"),
            await cb.post(f"/v1/artifacts/{'0' * 32}/sign"),
        )
        for owner in (ca, ca2):  # any key of the owning tenant may
            signed = await owner.post(f"/v1/artifacts/{artifact['id']}/sign")
            assert signed.status_code == 200, signed.text
            assert (await owner.get(local(signed.json()["url"]))).content == original.content


async def test_an_artifact_without_an_owner_cannot_be_resigned(make_client, tenants):
    """Fails closed: a code path that forgets the owner breaks a link, not the wall."""
    artifact_id = main.artifacts.save(b"orphan", ".txt")
    for tenant in tenants:
        async with make_client(tenant.headers) as client:
            assert (await client.post(f"/v1/artifacts/{artifact_id}/sign")).status_code == 404


async def test_a_signature_opens_one_artifact_only(make_client, tenants, monkeypatch):
    a, b = tenants
    async with make_client(a.headers) as ca, make_client(b.headers) as cb:
        theirs = await pdf_artifact(ca, monkeypatch)
        own = await pdf_artifact(cb, monkeypatch)
        query = local(own["url"]).partition("?")[2]
        refused_alike(
            await cb.get(f"/artifacts/{theirs['id']}?{query}"),
            await cb.get(f"/artifacts/{'0' * 32}?{query}"),
        )
        assert (await cb.get(f"/artifacts/{theirs['id']}")).status_code == 404
        for listing in ("/artifacts", "/artifacts/", "/v1/artifacts"):
            assert (await cb.get(listing)).status_code == 404


# Usage -------------------------------------------------------------------------


@pytest.fixture()
def usage_db(monkeypatch):
    """The worker's real usage SQL, run by DuckDB over rows from both tenants."""
    import duckdb

    con = duckdb.connect()
    con.execute(
        "CREATE TABLE usage_daily (day DATE, key_id TEXT, tenant_id TEXT, calls INT, errors INT, "
        "prompt_tokens INT, completion_tokens INT, bytes_out INT)"
    )
    con.execute(
        "CREATE TABLE usage_events (ts TIMESTAMP, key_id TEXT, tenant_id TEXT, request_id TEXT, route TEXT, "
        "model TEXT, tool TEXT, status INT, latency_ms INT, prompt_tokens INT, completion_tokens INT, "
        "bytes_out INT, error_code TEXT)"
    )

    class Connection:
        async def fetch(self, sql, *args):
            cursor = con.execute(sql, list(args))
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

        async def fetchrow(self, sql, *args):
            rows = await self.fetch(sql, *args)
            return rows[0] if rows else None

    async def run(action, **_kwargs):
        return await action(Connection())

    monkeypatch.setattr(main.db, "run", run)
    yield con
    con.close()


async def test_usage_shows_only_your_own_calls(make_client, tenants, usage_db):
    a, b = tenants
    today, now = date.today() - timedelta(days=1), datetime.now()
    for tenant, calls, request_id in ((a, 7000, SECRET), (b, 3, "b-request")):
        key_id = tenant.record.key_id
        usage_db.execute(
            "INSERT INTO usage_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [today, key_id, tenant.tenant_id, calls, calls, calls, calls, calls],
        )
        usage_db.execute(
            "INSERT INTO usage_events VALUES (?, ?, ?, ?, '/v1/chat/completions', 'm', NULL, 200, 1, 1, 1, 1, NULL)",
            [now, key_id, tenant.tenant_id, request_id],
        )
    everything = {"calls", "errors", "prompt_tokens", "completion_tokens", "bytes_out"}
    async with make_client(a.headers) as ca, make_client(b.headers) as cb:
        assert (await ca.get("/v1/usage")).json()["calls"] == 7000
        # Asking for somebody else's key or tenant changes nothing.
        for params in ({}, {"key_id": a.record.key_id, "tenant_id": a.tenant_id}):
            rollup = (await cb.get("/v1/usage", params=params)).json()
            assert {name: rollup[name] for name in everything} == dict.fromkeys(everything, 3)
            # outbox_depth is the appliance-wide health number, the same one /v1/health publishes.
            assert set(rollup) == everything | {"days", "outbox_depth"}
            events = (await cb.get("/v1/usage/events", params=params)).json()
            assert [event["request_id"] for event in events["data"]] == ["b-request"]
            assert not {"key_id", "tenant_id"} & set(events["data"][0])


async def test_usage_of_a_brand_new_tenant_is_empty(make_client, tenants, usage_db):
    a, b = tenants
    usage_db.execute(
        "INSERT INTO usage_daily VALUES (?, ?, ?, 9, 9, 9, 9, 9)",
        [date.today(), a.record.key_id, a.tenant_id],
    )
    async with make_client(b.headers) as cb:
        assert (await cb.get("/v1/usage")).json()["calls"] == 0
        assert (await cb.get("/v1/usage/events")).json()["data"] == []


async def test_probing_another_tenant_is_billed_to_the_prober(
    make_client, tenants, fake_speech, tmp_path, monkeypatch
):
    a, b = tenants
    session = await finished_call(make_client, a, new_script())
    outbox = UsageOutbox(main.settings, FakeNeon())
    outbox.path = str(tmp_path / "usage.db")
    outbox.open()
    monkeypatch.setattr(main, "outbox", outbox)
    try:
        async with make_client(b.headers) as cb:
            await cb.get(f"/v1/voice/sessions/{session['id']}")
            await cb.post(f"/v1/artifacts/{'0' * 32}/sign")
        rows = [json.loads(p) for (p,) in sqlite3.connect(outbox.path).execute("SELECT payload FROM usage_outbox")]
    finally:
        outbox.close()
    assert len(rows) == 2
    assert {(row["key_id"], row["tenant_id"]) for row in rows} == {(b.record.key_id, b.tenant_id)}


# Voice scripts -----------------------------------------------------------------


async def test_a_script_does_not_exist_for_the_other_tenant(make_client, tenants, fake_speech):
    a, b = tenants
    script = new_script()
    async with make_client(a.headers) as ca, make_client(b.headers) as cb:
        await publish(ca, script)
        before = (await ca.get("/v1/voice/scripts")).json()
        link = await mint(ca, script["id"])

        listed = await cb.get("/v1/voice/scripts")
        assert listed.json()["data"] == []
        for method, path in (
            ("GET", "audio"),
            ("PUT", "recordings/greeting/ar-EG"),
            ("DELETE", "recordings/greeting/ar-EG"),
            ("POST", "web-link"),
            ("POST", "studio-link"),
        ):
            refused_alike(
                await cb.request(method, f"/v1/voice/scripts/{script['id']}/{path}", content=b"audio"),
                await cb.request(method, f"/v1/voice/scripts/no-such-script/{path}", content=b"audio"),
            )
        revoked = await cb.post(f"/v1/voice/scripts/{script['id']}/web-link/revoke")
        assert revoked.json() == {"revoked": 0}

        assert (await ca.get(link)).status_code == 200
        assert (await ca.get("/v1/voice/scripts")).json() == before


async def test_the_same_script_id_is_two_separate_scripts(make_client, tenants, fake_speech):
    """`intake-ar` ships in the setup kit, so two customers will both use it."""
    a, b = tenants
    theirs = new_script()
    own = new_script(id=theirs["id"], display_name="B script")
    own["steps"][0]["say"] = "B greeting"
    async with make_client(a.headers) as ca, make_client(b.headers) as cb:
        for _ in range(3):
            await publish(ca, theirs)
        call_a, studio_a = await mint(ca, theirs["id"]), await mint(ca, theirs["id"], "studio-link")

        # Version 1, not 4: the count would say someone else publishes this id.
        assert (await publish(cb, own))["version"] == 1
        assert (await ca.get("/v1/voice/scripts")).json()["data"][0]["version"] == 3
        call_b, studio_b = await mint(cb, own["id"]), await mint(cb, own["id"], "studio-link")

        # B turning its script off, or revoking its links, leaves A's alone.
        async with make_client() as anon:
            assert SECRET in (await anon.get(call_a)).text and SECRET in (await anon.get(studio_a)).text
            assert SECRET not in (await anon.get(call_b)).text + (await anon.get(studio_b)).text
            lines = (await anon.get(f"{studio_b}/lines")).json()["lines"]
            assert next(line for line in lines if line["key"] == "greeting")["text"] == "B greeting"

            assert (await cb.post(f"/v1/voice/scripts/{own['id']}/web-link/revoke")).json()["revoked"] == 2
            await publish(cb, {**own, "active": False})
            for path in (call_b, studio_b):
                assert (await anon.get(path)).status_code == 404
            for path in (call_a, studio_a):
                assert (await anon.get(path)).status_code == 200


async def test_a_phone_number_cannot_be_taken_from_its_tenant(make_client, tenants, fake_speech):
    a, b = tenants
    number, unassigned = new_number(), new_number()
    main.voice.store.assign_number(number, a.tenant_id)
    script = new_script(inbound_numbers=[number])
    async with make_client(a.headers) as ca, make_client(b.headers) as cb:

        async def refused():
            """A's number and one nobody has: the same answer, so B cannot tell which are in use."""
            for script_id in (script["id"], "other"):
                theirs, nobodys = [
                    await cb.post("/v1/voice/scripts", json=new_script(id=script_id, inbound_numbers=[n]))
                    for n in (number, unassigned)
                ]
                assert theirs.status_code == nobodys.status_code == 409
                assert theirs.json()["error"]["code"] == "number_not_assigned"
                assert theirs.text.replace(number, "N") == nobodys.text.replace(unassigned, "N")

        await refused()  # B is first to try, before A has published
        await publish(ca, script)
        await refused()
        await publish(ca, {**script, "inbound_numbers": []})
        await refused()  # A not using it for now does not free it
        await publish(ca, script)
        assert (await cb.get("/v1/voice/scripts")).json()["data"] == []  # nothing half-published

        main.voice.on_inbound(call_sid="CA" + uuid.uuid4().hex, from_number="+201112223333", to_number=number)
        assert len((await ca.get("/v1/voice/sessions")).json()["data"]) == 1
        assert (await cb.get("/v1/voice/sessions")).json()["data"] == []


# Voice sessions ----------------------------------------------------------------


async def test_a_call_cannot_be_read_listed_or_acked_by_the_other_tenant(make_client, tenants, fake_speech):
    a, b = tenants
    script = new_script()
    session = await finished_call(make_client, a, script)
    async with make_client(b.headers) as cb:
        await publish(cb, new_script(id=script["id"]))  # even with a script of the same id
        for params in ({}, *({"status": s} for s in ("in_progress", "ready_to_commit", "committed", "abandoned"))):
            assert (await cb.get("/v1/voice/sessions", params=params)).json()["data"] == []

        missing = str(uuid.uuid4())
        for wanted in (session["id"], session["call_sid"]):
            refused_alike(await cb.get(f"/v1/voice/sessions/{wanted}"), await cb.get(f"/v1/voice/sessions/{missing}"))
        for body in ({"record_ids": {"Lead": "00Q000000000001"}}, {}):
            refused_alike(
                await cb.post(f"/v1/voice/sessions/{session['id']}/ack", json=body),
                await cb.post(f"/v1/voice/sessions/{missing}/ack", json=body),
            )
    async with make_client(a.headers) as ca:
        assert (await ca.get(f"/v1/voice/sessions/{session['id']}")).json() == session
        ids = {"Lead": "00Q000000000002"}
        acked = await ca.post(f"/v1/voice/sessions/{session['id']}/ack", json={"record_ids": ids})
        assert acked.json()["committed_ids"] == ids
    async with make_client(b.headers) as cb:  # a committed call answers 409 to its owner only
        assert (await cb.post(f"/v1/voice/sessions/{session['id']}/ack", json={"record_ids": ids})).status_code == 404


# Recordings --------------------------------------------------------------------


async def test_recordings_with_the_same_script_id_stay_apart(make_client, tenants, fake_speech):
    a, b = tenants
    script = new_script()
    line = "recordings/greeting/ar-EG"
    async with make_client(a.headers) as ca, make_client(b.headers) as cb, make_client() as anon:
        for client in (ca, cb):
            await publish(client, script)
        studio_a, studio_b = [await mint(c, script["id"], "studio-link") for c in (ca, cb)]

        async def heard(studio):
            clip = (await anon.get(f"{studio}/audio/greeting/ar-EG")).json()
            return clip["source"], clip["audio"]

        saved = await ca.put(f"/v1/voice/scripts/{script['id']}/{line}", content=b"voice of A")
        assert saved.status_code == 200, saved.text
        voice_a = await heard(studio_a)
        assert voice_a[0] == "recording"
        assert (await heard(studio_b))[0] == "fallback"
        assert "recording" not in (await cb.get(f"/v1/voice/scripts/{script['id']}/audio")).text
        assert '"source":"recording"' not in (await anon.get(f"{studio_b}/lines")).text

        # B deletes and overwrites "the same" line, by key and by studio link.
        assert (await cb.delete(f"/v1/voice/scripts/{script['id']}/{line}")).json() == {"deleted": False}
        assert (await anon.delete(f"{studio_b}/{line}")).json() == {"deleted": False}
        assert (await cb.put(f"/v1/voice/scripts/{script['id']}/{line}", content=b"voice of B")).status_code == 200
        assert (await anon.put(f"{studio_b}/{line}", content=b"voice of B")).status_code == 200
        voice_b = await heard(studio_b)
        assert voice_b[0] == "recording" and voice_b != voice_a
        assert await heard(studio_a) == voice_a


# Call and studio links ---------------------------------------------------------


async def test_a_call_link_cannot_touch_the_other_tenants_live_call(make_client, tenants, fake_speech):
    a, b = tenants
    script = new_script()  # the same id for both, so only the tenant tells the calls apart
    async with make_client(a.headers) as ca, make_client(b.headers) as cb, make_client() as anon:
        for client in (ca, cb):
            await publish(client, script)
        link_a, link_b = await mint(ca, script["id"]), await mint(cb, script["id"])
        turn = (await anon.post(f"{link_a}/start")).json()

        missing = "WB" + uuid.uuid4().hex
        refused_alike(await say(anon, link_b, turn), await say(anon, link_b, turn, call_id=missing))
        refused_alike(
            await anon.post(f"{link_b}/hangup", params={"call_id": turn["call_id"]}),
            await anon.post(f"{link_b}/hangup", params={"call_id": missing}),
        )
        # A's caller is still connected and can go on.
        assert turn["call_id"] in main.voice_line.active
        assert (await say(anon, link_a, turn)).status_code == 200


async def test_a_place_in_line_belongs_to_the_link_that_took_it(make_client, tenants, fake_speech):
    a, b = tenants
    async with make_client(a.headers) as ca, make_client(b.headers) as cb, make_client() as anon:
        script_a, script_b = new_script(), new_script()
        await publish(ca, script_a)
        await publish(cb, script_b)
        link_a, link_b = await mint(ca, script_a["id"]), await mint(cb, script_b["id"])
        busy = (await anon.post(f"{link_b}/start")).json()
        ticket = (await anon.post(f"{link_a}/start")).json()["ticket"]

        # What B learns about a shared line is how busy it is, and nothing else.
        assert (await anon.get(f"{link_b}/line")).json() == {"capacity": 1, "active": 1, "waiting": 1}

        refused_alike(
            await anon.post(f"{link_b}/wait", params={"ticket": ticket}),
            await anon.post(f"{link_b}/wait", params={"ticket": "tk_missing"}),
        )
        left, nothing = [
            await anon.post(f"{link_b}/leave", params={"ticket": t}) for t in (ticket, "tk_missing")
        ]
        assert left.json() == nothing.json()
        assert ticket in main.voice_line.waiting

        await anon.post(f"{link_b}/hangup", params={"call_id": busy["call_id"]})
        started = (await anon.post(f"{link_a}/wait", params={"ticket": ticket})).json()
        assert started["call_id"].startswith("WB")
        # The call that ticket opened is A's.
        assert started["call_id"] in (await ca.get("/v1/voice/sessions")).text
        assert started["call_id"] not in (await cb.get("/v1/voice/sessions")).text


async def test_call_and_studio_links_are_not_interchangeable(make_client, tenants, fake_speech):
    a, _b = tenants
    script = new_script()
    async with make_client(a.headers) as ca, make_client() as anon:
        await publish(ca, script)
        call = (await mint(ca, script["id"])).rsplit("/", 1)[1]
        studio = (await mint(ca, script["id"], "studio-link")).rsplit("/", 1)[1]
        # A caller given a call link must not be able to replace the recordings.
        for wrong in (
            f"/v1/voice/studio/{call}",
            f"/v1/voice/studio/st_{call.removeprefix('cl_')}",
            f"/v1/voice/web/{studio}",
            f"/v1/voice/web/cl_{studio.removeprefix('st_')}",
        ):
            assert (await anon.get(wrong)).status_code == 404
        # And neither works as an API key.
        for token in (call, studio):
            denied = await anon.get("/v1/voice/sessions", headers={"Authorization": f"Bearer {token}"})
            assert denied.status_code == 401


# Rendered audio ----------------------------------------------------------------


@pytest.fixture()
def render_engine(monkeypatch, tmp_path):
    """A render engine that is "installed" but whose output the test decides."""
    monkeypatch.setattr(VoiceAudio, "engine", property(lambda self: "voicetut"))
    monkeypatch.setattr(main.voice_audio, "root", tmp_path / "voice-audio")

    def install(render):
        monkeypatch.setattr(main.voice_audio, "_render", render)

    return install


async def test_a_render_failure_is_told_only_to_its_tenant(make_client, tenants, render_engine):
    a, b = tenants
    script_a, script_b = new_script(), new_script()

    async def render(lines):
        if any(SECRET in line["text"] for line in lines):
            raise speech.SpeechUnavailable(f"Azure TTS returned 400 for {SECRET}")

    render_engine(render)
    script_a["steps"][0]["say"] = SECRET

    async def error_seen_by(client, script):
        return (await client.get(f"/v1/voice/scripts/{script['id']}/audio")).json()["last_error"]

    async with make_client(a.headers) as ca, make_client(b.headers) as cb:
        await publish(cb, script_b)
        await main.voice_audio._task
        await publish(ca, script_a)
        await main.voice_audio._task
        assert await error_seen_by(cb, script_b) is None
        assert SECRET in await error_seen_by(ca, script_a)
        # B's next good render does not hide the reason from A either.
        await publish(cb, script_b)
        await main.voice_audio._task
        assert SECRET in await error_seen_by(ca, script_a)


@pytest.mark.xfail(
    strict=True,
    reason="Known gap: rendered clips are cached by text and voice for the whole Mini, so B can "
    "test a guess at the exact wording of one of A's lines. Keying the cache by tenant "
    "re-renders every live script, during which calls answer 'warming_up'; the owner decides when.",
)
async def test_a_rendered_line_does_not_reveal_that_another_tenant_uses_it(make_client, tenants, render_engine):
    a, b = tenants

    async def render(lines):
        for line in lines:
            path = main.voice_audio.rendered_path(line["speaker"], line["language"], line["spoken"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"clip")

    render_engine(render)
    async with make_client(a.headers) as ca, make_client(b.headers) as cb:
        guess = new_script()
        assert (await publish(ca, new_script()))["audio_rendering"] > 0
        await main.voice_audio._task
        published = await publish(cb, guess)
        assert published["audio_rendering"] > 0


# The whole surface -------------------------------------------------------------


def test_every_route_that_takes_an_id_is_covered_here():
    """A new route with an id in it needs a two-tenant test; add it here with one."""
    covered = {
        "/v1/jobs/{job_id}",
        "/v1/artifacts/{artifact_id}/sign",
        "/artifacts/{artifact_id}",
        "/v1/voice/scripts/{script_id}/audio",
        "/v1/voice/scripts/{script_id}/recordings/{step}/{language}",
        "/v1/voice/scripts/{script_id}/studio-link",
        "/v1/voice/scripts/{script_id}/web-link",
        "/v1/voice/scripts/{script_id}/web-link/revoke",
        "/v1/voice/sessions/{session_id}",
        "/v1/voice/sessions/{session_id}/ack",
        "/v1/voice/studio/{token}",
        "/v1/voice/studio/{token}/lines",
        "/v1/voice/studio/{token}/audio/{step}/{language}",
        "/v1/voice/studio/{token}/recordings/{step}/{language}",
        "/v1/voice/web/{token}",
        "/v1/voice/web/{token}/start",
        "/v1/voice/web/{token}/ready",
        "/v1/voice/web/{token}/wait",
        "/v1/voice/web/{token}/leave",
        "/v1/voice/web/{token}/hangup",
        "/v1/voice/web/{token}/line",
        "/v1/voice/web/{token}/turn",
    }
    paths = {getattr(route, "path", "") for route in main.app.routes}
    assert {path for path in paths if re.search(r"\{(?!rest:path)", path)} == covered
