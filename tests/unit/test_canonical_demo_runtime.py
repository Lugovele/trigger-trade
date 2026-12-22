"""Stage A launcher: start refusals, cycle stops, secrets and process role (no network, no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import logging
from pathlib import Path
import threading

import pytest

from tests.unit.canonical_demo_support import (
    FAKE_KEY,
    FAKE_SECRET,
    FakeDemoVenue,
    demo_env,
    guarded_transport,
    write_rules,
)
from triggertrade.config import ApiCredentials
from triggertrade.exchanges.bybit import BybitDemoReadClient
from triggertrade.execution.bybit_canonical import BybitCanonicalPort, BybitVenueFactsCache, ReadOnlyBybitReader
from triggertrade.market_data.bybit_live_source import BybitLiveMarketSource
from triggertrade.rules.trading import DirectionMode
from triggertrade.services import canonical_demo_runtime as launcher
from triggertrade.services import canonical_schema_ownership as ownership
from triggertrade.services.canonical_demo_runtime import (
    CanonicalDemoOptions,
    CanonicalDemoProcess,
    CanonicalDemoRefused,
    build_canonical_demo_process,
)
from triggertrade.services.process_roles import RuntimeProcessRole, resolve_process_role, run_process_role


STAGE_A = CanonicalDemoOptions(bybit_demo=True, observe_only=True)
SOURCES = (
    Path(launcher.__file__),
    Path(ownership.__file__),
)


@pytest.fixture
def rules_db(tmp_path):
    path = tmp_path / "settings.sqlite3"
    write_rules(path)
    return path


@pytest.fixture
def no_database(monkeypatch):
    """Every refusal below happens before the schema is claimed."""

    def fail(**kwargs):
        raise AssertionError("the schema must not be claimed")

    monkeypatch.setattr(launcher, "claim_canonical_schema", fail)


def _refused(env, options=STAGE_A, *, venue=None, caplog=None) -> CanonicalDemoRefused:
    venue = venue or FakeDemoVenue()
    with pytest.raises(CanonicalDemoRefused) as info:
        build_canonical_demo_process(env, options, transport=guarded_transport(venue))
    text = str(info.value) + (caplog.text if caplog is not None else "")
    assert FAKE_KEY not in text and FAKE_SECRET not in text
    return info.value


# Start refusals -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "overrides", "reason"),
    [
        (CanonicalDemoOptions(bybit_demo=False, observe_only=True), {}, "BYBIT_DEMO_FLAG_MISSING"),
        (STAGE_A, {"TRIGGERTRADE_CANONICAL_CHAIN_DEMO": None}, "DEMO_NOT_ENABLED"),
        (STAGE_A, {"TRIGGERTRADE_CANONICAL_CHAIN_DEMO": "true"}, "DEMO_NOT_ENABLED"),
        (CanonicalDemoOptions(bybit_demo=True, observe_only=False), {}, "OBSERVE_ONLY_REQUIRED"),
        (STAGE_A, {"TRIGGERTRADE_TRADING_MODE": "live"}, "LIVE_TRADING_CONFIGURED"),
        (STAGE_A, {"TRIGGERTRADE_LIVE_TRADING_ENABLED": "true"}, "LIVE_TRADING_CONFIGURED"),
        (STAGE_A, {"BYBIT_BASE_URL": "https://api.bybit.com"}, "DEMO_ENV_REFUSED"),
        (STAGE_A, {"TRIGGERTRADE_MARKET": "spot"}, "DEMO_ENV_REFUSED"),
        (STAGE_A, {"BYBIT_API_KEY": None}, "CREDENTIALS_MISSING"),
        (STAGE_A, {"BYBIT_API_SECRET": "PASTE_YOUR_DEMO_API_SECRET_HERE"}, "CREDENTIALS_MISSING"),
        (STAGE_A, {"TRIGGERTRADE_POSTGRES_DSN": None}, "POSTGRES_DSN_MISSING"),
        (STAGE_A, {"TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA": None}, "CANONICAL_SCHEMA_REFUSED"),
        (STAGE_A, {"TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA": "public"}, "CANONICAL_SCHEMA_REFUSED"),
        (STAGE_A, {"TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA": "PUBLIC"}, "CANONICAL_SCHEMA_REFUSED"),
        (STAGE_A, {"TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA": "bad-name;"}, "CANONICAL_SCHEMA_REFUSED"),
        (
            STAGE_A,
            {"TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA": "Shared_Schema", "TRIGGERTRADE_POSTGRES_SCHEMA": "shared_schema"},
            "CANONICAL_SCHEMA_REFUSED",
        ),
        (CanonicalDemoOptions(bybit_demo=True, observe_only=True, set_version="SET-NOPE"), {}, "SET_VERSION_UNKNOWN"),
    ],
)
def test_start_is_refused(rules_db, no_database, caplog, options, overrides, reason):
    caplog.set_level(logging.DEBUG)
    venue = FakeDemoVenue()
    refusal = _refused(demo_env(rules_db, **overrides), options, venue=venue, caplog=caplog)
    assert refusal.reason_code == reason
    # Nothing reaches the venue before the local checks pass.
    assert sum(venue.calls.values()) == 0


def test_start_is_refused_without_a_current_rules_version(tmp_path, no_database, caplog):
    refusal = _refused(demo_env(tmp_path / "empty.sqlite3"), caplog=caplog)
    assert refusal.reason_code == "RULES_UNAVAILABLE"


def test_start_is_refused_for_rules_with_one_direction(tmp_path, no_database, caplog):
    path = tmp_path / "long.sqlite3"
    write_rules(path, direction=DirectionMode.LONG_ONLY)
    assert _refused(demo_env(path), caplog=caplog).reason_code == "RULES_NOT_LONG_SHORT"


def test_start_is_refused_when_btc_is_the_only_coin(tmp_path, no_database, caplog):
    path = tmp_path / "btc.sqlite3"
    write_rules(path, coins=())
    assert _refused(demo_env(path), caplog=caplog).reason_code == "NO_COINS"


@pytest.mark.parametrize("value", ["0", "1", None, True, False, 1.0, 2])
def test_start_is_refused_unless_the_venue_states_the_key_access(rules_db, no_database, caplog, value):
    caplog.set_level(logging.DEBUG)
    venue = FakeDemoVenue()
    venue.read_only = value
    assert _refused(demo_env(rules_db), venue=venue, caplog=caplog).reason_code == "KEY_NOT_ACCEPTED"
    assert venue.methods.keys() == {"GET"}


def test_start_is_refused_when_the_key_check_cannot_be_read(rules_db, no_database, caplog):
    caplog.set_level(logging.DEBUG)
    venue = FakeDemoVenue()
    venue.outage.add("/v5/user/query-api")
    assert _refused(demo_env(rules_db), venue=venue, caplog=caplog).reason_code == "KEY_NOT_ACCEPTED"


def test_start_is_refused_with_clock_skew(rules_db, no_database, caplog):
    caplog.set_level(logging.DEBUG)
    venue = FakeDemoVenue()
    venue.skew_ms = 5000
    refusal = _refused(demo_env(rules_db), venue=venue, caplog=caplog)
    assert refusal.reason_code == "CLOCK_SKEW"
    assert "CLOCK_SKEW_TOO_LARGE" in str(refusal)


def test_start_is_refused_when_the_schema_is_owned(rules_db, monkeypatch, caplog):
    from triggertrade.config import ConfigError

    def owned(**kwargs):
        raise ConfigError("canonical schema tt_canonical_unit is owned by another running process")

    monkeypatch.setattr(launcher, "claim_canonical_schema", owned)
    assert _refused(demo_env(rules_db), caplog=caplog).reason_code == "SCHEMA_NOT_OWNED"


@pytest.mark.parametrize(("value", "access"), [(1, "READ_ONLY"), (0, "READ_WRITE")])
def test_a_read_only_or_read_write_key_passes_and_is_reported(rules_db, monkeypatch, caplog, value, access):
    caplog.set_level(logging.INFO)

    def owned(**kwargs):
        from triggertrade.config import ConfigError

        raise ConfigError("owned")

    monkeypatch.setattr(launcher, "claim_canonical_schema", owned)
    venue = FakeDemoVenue()
    venue.read_only = value
    assert _refused(demo_env(rules_db), venue=venue, caplog=caplog).reason_code == "SCHEMA_NOT_OWNED"
    assert "demo credentials: present" in caplog.text
    assert f"key access: {access}" in caplog.text
    assert venue.methods.keys() == {"GET"}
    assert FAKE_KEY not in caplog.text and FAKE_SECRET not in caplog.text


def test_main_returns_refusal_code_without_secrets(rules_db, caplog):
    caplog.set_level(logging.DEBUG)
    code = launcher.main(["--bybit-demo"], env=demo_env(rules_db))
    assert code == launcher.EXIT_REFUSED
    assert "OBSERVE_ONLY_REQUIRED" in caplog.text
    assert FAKE_KEY not in caplog.text and FAKE_SECRET not in caplog.text


# Schema ownership helpers ---------------------------------------------------------------------


def test_lock_key_is_stable_and_schema_specific():
    assert ownership.canonical_lock_key("tt_a") == ownership.canonical_lock_key("tt_a")
    assert ownership.canonical_lock_key("tt_a") != ownership.canonical_lock_key("tt_b")
    key = ownership.canonical_lock_key("tt_a")
    assert -(2**63) <= key < 2**63
    high, low = ownership._lock_parts(key)
    assert ((high << 32) | low) == key & 0xFFFFFFFFFFFFFFFF


def test_canonical_schema_env_rules():
    base = {"TRIGGERTRADE_POSTGRES_SCHEMA": "ordinary"}
    assert ownership.canonical_schema_from_env({**base, "TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA": "tt_demo"}) == "tt_demo"
    for value in ("", "public", "Public", "ORDINARY", "x y"):
        with pytest.raises(Exception):
            ownership.canonical_schema_from_env({**base, "TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA": value})
    # Without an ordinary schema the ordinary worker uses public.
    with pytest.raises(Exception):
        ownership.canonical_schema_from_env({"TRIGGERTRADE_CANONICAL_POSTGRES_SCHEMA": "public"})


class _Lock:
    def __init__(self, held=True):
        self._held = held
        self.closed = False

    def held(self):
        return self._held

    def close(self):
        self.closed = True


class _Loop:
    def __init__(self):
        self.runs = 0

    def run_once(self):
        from triggertrade.services.canonical_loop import LoopReport

        self.runs += 1
        return LoopReport()


class _Store:
    def __init__(self):
        self.records = []

    def record_heartbeat(self, heartbeat):
        self.records.append(heartbeat)
        return heartbeat


def _process(venue: FakeDemoVenue, *, lock=None, now=None):
    clock = {"now": now or datetime.now(UTC)}
    client = BybitDemoReadClient(
        credentials=ApiCredentials(api_key=FAKE_KEY, api_secret=FAKE_SECRET),
        linear_symbols={"SOLUSDT", "BTCUSDT"},
        transport=guarded_transport(venue),
    )
    reader = ReadOnlyBybitReader(client)
    facts = BybitVenueFactsCache(reader, symbols=("SOLUSDT", "BTCUSDT"), clock=lambda: clock["now"])
    source = BybitLiveMarketSource(
        client=client, symbols=("SOLUSDT",), instruments=facts.instrument, clock=lambda: clock["now"]
    )
    port = BybitCanonicalPort(reader=reader, facts=facts, symbols=("SOLUSDT", "BTCUSDT"), clock=lambda: clock["now"])
    store = _Store()
    process = CanonicalDemoProcess(
        lock=lock or _Lock(),
        client=client,
        reader=reader,
        facts=facts,
        source=source,
        port=port,
        store=store,
        clock=lambda: clock["now"],
        key_checked_at=clock["now"],
    )
    process.loop = _Loop()
    return process, store, clock


def test_a_lost_lock_stops_the_process_and_is_never_retaken():
    lock = _Lock(held=False)
    process, store, _ = _process(FakeDemoVenue(), lock=lock)
    cycle = process.run_once()
    assert cycle.stopped_reason == "SCHEMA_LOCK_LOST"
    assert process.loop.runs == 0 and lock.closed
    assert store.records[-1].status == "BLOCKED"
    lock._held = True
    assert process.run_once().stopped_reason == "SCHEMA_LOCK_LOST"
    assert process.loop.runs == 0
    assert process.exit_code == launcher.EXIT_STOPPED


def test_clock_skew_skips_the_cycle_but_not_the_process():
    venue = FakeDemoVenue()
    venue.skew_ms = 3000
    process, store, _ = _process(venue)
    cycle = process.run_once()
    assert (cycle.ran, cycle.skipped_reason, cycle.stopped_reason) == (False, "CLOCK_SKEW_TOO_LARGE", None)
    assert process.loop.runs == 0 and store.records[-1].status == "DEGRADED"
    venue.skew_ms = 0
    assert process.run_once().ran and process.loop.runs == 1


def test_key_is_rechecked_hourly_and_a_failure_stops_the_cycles(caplog):
    caplog.set_level(logging.DEBUG)
    venue = FakeDemoVenue()
    process, _, clock = _process(venue)
    process.run_once()
    assert venue.calls["/v5/user/query-api"] == 0
    clock["now"] += timedelta(minutes=61)
    process.run_once()
    assert venue.calls["/v5/user/query-api"] == 1
    clock["now"] += timedelta(minutes=61)
    venue.read_only = 0
    assert process.run_once().ran
    clock["now"] += timedelta(minutes=61)
    venue.read_only = None
    cycle = process.run_once()
    assert cycle.stopped_reason == "KEY_NOT_ACCEPTED"
    assert process.loop.runs == 3
    assert FAKE_KEY not in caplog.text and FAKE_SECRET not in caplog.text


def test_an_unexpected_loop_failure_stops_the_process_without_its_text(caplog):
    caplog.set_level(logging.DEBUG)
    lock = _Lock()
    process, store, _ = _process(FakeDemoVenue(), lock=lock)

    class Broken:
        def run_once(self):
            raise RuntimeError(f"boom {FAKE_KEY}")

    process.loop = Broken()
    assert process.run_once().stopped_reason == "LOOP_FAILURE"
    assert lock.closed and store.records[-1].status == "BLOCKED"
    assert FAKE_KEY not in caplog.text and "boom" not in caplog.text


def test_run_forever_stops_on_the_stop_event_and_closes_the_lock():
    lock = _Lock()
    process, _, _ = _process(FakeDemoVenue(), lock=lock)
    stop = threading.Event()
    stop.set()
    assert process.run_forever(stop) == launcher.EXIT_OK
    assert lock.closed and process.loop.runs == 0
    process2, _, _ = _process(FakeDemoVenue())
    assert process2.run_forever(threading.Event(), max_cycles=1) == launcher.EXIT_OK
    assert process2.loop.runs == 1


def test_heartbeat_counters_hold_no_balances_ids_or_keys():
    venue = FakeDemoVenue()
    process, store, _ = _process(venue)
    process.run_once()
    metadata = store.records[-1].metadata
    assert metadata["transport_post_calls"] == "0"
    assert int(metadata["transport_get_calls"]) > 0
    assert "port_submit_refusals" in metadata
    text = repr(metadata)
    assert FAKE_KEY not in text and FAKE_SECRET not in text
    assert not any(word in name for name in metadata for word in ("balance", "wallet", "uid", "key", "account"))
    assert all(isinstance(value, str) for value in metadata.values())


# Source rules (SEC-033) -----------------------------------------------------------------------


@pytest.mark.parametrize("path", SOURCES, ids=lambda item: item.name)
def test_new_modules_never_log_exception_text(path):
    source = path.read_text(encoding="utf-8")
    assert "exc_info" not in source
    assert ".exception(" not in source
    assert "print(" not in source


# Process role ---------------------------------------------------------------------------------


class _FakeProcess:
    def __init__(self):
        self.stop = None
        self.max_cycles = "unset"

    def run_forever(self, stop, *, max_cycles=None):
        self.stop, self.max_cycles = stop, max_cycles
        return 0


def test_process_role_is_resolved():
    assert resolve_process_role({"TRIGGERTRADE_PROCESS_ROLE": "canonical-chain-demo"}).role is (
        RuntimeProcessRole.CANONICAL_CHAIN_DEMO
    )
    assert resolve_process_role({"TRIGGERTRADE_ROLE": "canonical_chain_demo"}).role is (
        RuntimeProcessRole.CANONICAL_CHAIN_DEMO
    )


def test_process_role_runs_the_injected_process():
    fake = _FakeProcess()
    seen = {}

    def factory(env):
        seen["env"] = env
        return fake

    code = run_process_role(
        {"TRIGGERTRADE_PROCESS_ROLE": "canonical-chain-demo"},
        max_cycles=2,
        canonical_demo_factory=factory,
        install_signal_handlers=False,
    )
    assert code == 0 and fake.max_cycles == 2 and isinstance(fake.stop, threading.Event)
    assert seen["env"]["TRIGGERTRADE_PROCESS_ROLE"] == "canonical-chain-demo"


def test_process_role_uses_the_launcher_builder_in_stage_a(monkeypatch):
    fake = _FakeProcess()
    seen = {}

    def build(env, options, **kwargs):
        seen["options"] = options
        return fake

    monkeypatch.setattr(launcher, "build_canonical_demo_process", build)
    assert run_process_role({"TRIGGERTRADE_PROCESS_ROLE": "canonical-chain-demo"}, install_signal_handlers=False) == 0
    assert seen["options"].bybit_demo and seen["options"].observe_only


def test_process_role_refuses_like_the_launcher(rules_db, no_database, caplog):
    env = demo_env(rules_db, TRIGGERTRADE_PROCESS_ROLE="canonical-chain-demo", TRIGGERTRADE_CANONICAL_CHAIN_DEMO=None)
    with caplog.at_level(logging.ERROR):
        assert run_process_role(env, install_signal_handlers=False) == launcher.EXIT_REFUSED
    assert "DEMO_NOT_ENABLED" in caplog.text


def test_process_role_failure_at_start_shows_no_exception_text(caplog, capsys):
    def factory(env):
        raise RuntimeError("postgres://u:SECRET@h/db")

    with caplog.at_level(logging.DEBUG):
        code = run_process_role(
            {"TRIGGERTRADE_PROCESS_ROLE": "canonical-chain-demo"},
            canonical_demo_factory=factory,
            install_signal_handlers=False,
        )
    captured = capsys.readouterr()
    assert code == launcher.EXIT_REFUSED
    assert "SECRET" not in caplog.text and "SECRET" not in captured.out and "SECRET" not in captured.err
    assert "RuntimeError" in caplog.text


def test_process_role_refusal_shows_its_reason_and_exits_refused(caplog):
    def factory(env):
        raise CanonicalDemoRefused("DEMO_NOT_ENABLED", "TRIGGERTRADE_CANONICAL_CHAIN_DEMO must be enabled")

    with caplog.at_level(logging.DEBUG):
        code = run_process_role(
            {"TRIGGERTRADE_PROCESS_ROLE": "canonical-chain-demo"},
            canonical_demo_factory=factory,
            install_signal_handlers=False,
        )
    assert code == launcher.EXIT_REFUSED and "refused to start" in caplog.text


def test_process_role_failure_while_running_shows_no_exception_text(caplog, capsys):
    class _Failing:
        def run_forever(self, stop, *, max_cycles=None):
            raise RuntimeError("postgres://u:SECRET@h/db")

    with caplog.at_level(logging.DEBUG):
        code = run_process_role(
            {"TRIGGERTRADE_PROCESS_ROLE": "canonical-chain-demo"},
            canonical_demo_factory=lambda env: _Failing(),
            install_signal_handlers=False,
        )
    captured = capsys.readouterr()
    assert code == launcher.EXIT_STOPPED
    assert "SECRET" not in caplog.text and "SECRET" not in captured.out and "SECRET" not in captured.err
