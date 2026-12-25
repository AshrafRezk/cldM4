"""Inbound numbers are given out by the operator, on the Mini, before a tenant
can publish on them (docs/voice.md). Tenant-facing refusals are in
test_tenant_isolation.py; this is the upgrade path and the operator CLI."""

from __future__ import annotations

import json
import sqlite3

import pytest

from app import dbtool
from app.config import get_settings
from app.voice.engine import validate_script
from app.voice.store import NumberNotAssigned, VoiceStore
from tests.voice_fixture import intake

NUMBER, OTHER = "+201000000001", "+201000000002"
ACME, GLOBEX, GONE = (f"{n}0000000-0000-4000-8000-000000000000" for n in (1, 2, 3))


def script(*numbers, **overrides):
    return validate_script(intake(inbound_numbers=list(numbers), **overrides))


@pytest.fixture()
def path(tmp_path):
    return str(tmp_path / "voice.db")


# Upgrade -----------------------------------------------------------------------


@pytest.fixture()
def old_db(path):
    """The two tables as the live appliance has them, with a number already ringing."""
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE voice_scripts (tenant_id TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL, "
        "display_name TEXT, definition TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL, "
        "PRIMARY KEY (tenant_id, id));"
        "CREATE TABLE voice_numbers (number TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, script_id TEXT NOT NULL);"
    )
    conn.execute(
        "INSERT INTO voice_scripts VALUES (?, 'intake-ar', 4, 'x', ?, 1, 0)",
        (ACME, json.dumps(script(NUMBER), ensure_ascii=False)),
    )
    conn.execute("INSERT INTO voice_numbers VALUES (?, ?, 'intake-ar')", (NUMBER, ACME))
    conn.commit()
    conn.close()
    return path


def test_a_number_that_rings_today_still_rings_after_the_upgrade(old_db):
    store = VoiceStore(old_db)
    assert store.script_for_number(NUMBER)[:2] == (ACME, 4)
    assert store.assigned_numbers() == [{"number": NUMBER, "tenant_id": ACME, "script_id": "intake-ar"}]
    assert store.upsert_script(ACME, script(NUMBER))["version"] == 5
    with pytest.raises(NumberNotAssigned):
        store.upsert_script(GLOBEX, script(NUMBER))


def test_a_publish_can_be_the_first_thing_after_a_restart(old_db):
    assert VoiceStore(old_db).upsert_script(ACME, script(NUMBER))["version"] == 5


def test_a_restart_does_not_give_a_number_back(old_db):
    """The upgrade step runs at every start; it must not undo the operator."""
    assert VoiceStore(old_db).unassign_number(NUMBER)
    store = VoiceStore(old_db)
    assert store.assigned_numbers() == []
    assert store.script_for_number(NUMBER) is None
    with pytest.raises(NumberNotAssigned):
        store.upsert_script(ACME, script(NUMBER))


# Assigning ---------------------------------------------------------------------


def test_a_refused_publish_changes_nothing(path):
    store = VoiceStore(path)
    store.assign_number(NUMBER, ACME)
    store.upsert_script(ACME, script(NUMBER))
    with pytest.raises(NumberNotAssigned):
        store.upsert_script(ACME, script(NUMBER, OTHER, display_name="new"))
    (listed,) = store.list_scripts(ACME)
    assert (listed["version"], listed["inbound_numbers"]) == (1, [NUMBER])
    assert store.script_for_number(NUMBER)[0] == ACME


def test_moving_a_number_stops_the_old_tenants_calls_first(path):
    store = VoiceStore(path)
    store.assign_number(NUMBER, ACME)
    store.upsert_script(ACME, script(NUMBER))
    assert store.assign_number(NUMBER, GLOBEX) == ACME  # not free: nothing moved
    assert store.script_for_number(NUMBER)[0] == ACME

    store.unassign_number(NUMBER)
    assert store.assign_number(NUMBER, GLOBEX) == GLOBEX
    assert store.script_for_number(NUMBER) is None  # nobody's callers until Globex publishes
    store.upsert_script(GLOBEX, script(NUMBER))
    assert store.script_for_number(NUMBER)[0] == GLOBEX


# Operator CLI ------------------------------------------------------------------


@pytest.fixture()
def cli(path, tmp_path, monkeypatch, capsys):
    """`python -m app.dbtool ...` with Neon replaced by three tenants."""

    class Connection:
        async def fetch(self, _sql):
            return [
                {"id": ACME, "slug": "acme", "deleted_at": None},
                {"id": GLOBEX, "slug": "globex", "deleted_at": None},
                {"id": GONE, "slug": "gone", "deleted_at": "2026-12-01"},
            ]

    class Neon:
        def __init__(self, settings):
            pass

        async def run(self, action, **_kwargs):
            return await action(Connection())

        async def close(self):
            pass

    settings = get_settings()
    monkeypatch.setattr(dbtool, "Neon", Neon)
    monkeypatch.setenv("CLOUDIATOR_ENV_FILE", str(tmp_path / "none.env"))
    import dataclasses

    monkeypatch.setattr(
        dbtool, "get_settings",
        lambda: dataclasses.replace(settings, voice_db=path, database_url="postgresql://x-pooler.test/db"),
    )

    def run(*argv):
        code = dbtool.main(list(argv))
        return code, capsys.readouterr().out

    return run


def test_the_operator_assigns_lists_and_takes_back(cli, path):
    assert cli("list-numbers") == (0, "no numbers\n")
    code, out = cli("assign-number", "--tenant", "acme", NUMBER)
    assert code == 0 and "assigned to acme" in out
    assert "not published" in cli("list-numbers")[1]

    VoiceStore(path).upsert_script(ACME, script(NUMBER))  # the running worker, no restart
    code, out = cli("list-numbers")
    assert out.split() == [NUMBER, "acme", "intake-ar"]

    code, out = cli("assign-number", "--tenant", "globex", NUMBER)
    assert code == 1 and "belongs to acme" in out
    assert cli("assign-number", "--tenant", "acme", NUMBER)[0] == 0  # repeating is harmless

    assert cli("unassign-number", NUMBER)[0] == 0
    assert cli("unassign-number", NUMBER)[0] == 1
    assert cli("assign-number", "--tenant", "globex", NUMBER)[0] == 0


@pytest.mark.parametrize("tenant, number, code", [("acmee", NUMBER, 1), ("gone", NUMBER, 1), ("acme", "0100", 2)])
def test_a_typo_assigns_nothing(cli, tenant, number, code):
    assert cli("assign-number", "--tenant", tenant, number)[0] == code
    assert cli("list-numbers") == (0, "no numbers\n")
