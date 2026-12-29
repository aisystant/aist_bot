"""Exercise F80 SQL on disposable PostgreSQL, never on application databases.

Run with pytest. PG_BIN may locate PostgreSQL binaries; absent WP5_TEST_DSN,
the fixture creates a temporary Unix-socket-only server and stops it afterwards.
WP5_TEST_DSN optionally names a disposable server via a /tmp Unix socket, using
libpq key=value syntax. Each test creates and drops its own synthetic database.
The tested migration is loaded verbatim; only its FDW relations are local tables.
"""

import asyncio
import hashlib
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import asyncpg
import pytest

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = (
    ROOT / "db/migrations/052_wp5_f80.sql",
    ROOT / "db/migrations/060_wp5_f80_backfilled_history.sql",
)
INSTALLER = ROOT / "db/migrations/060_wp5_f80_backfilled_history.py"
ACCOUNT = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"
OCCURRED = "2026-01-15T12:00:00Z"
INGESTED = "2026-02-15T12:00:00Z"
CONTRACT_FROM = "2026-01-01T00:00:00Z"
CONTRACT_TO = "2026-02-01T00:00:00Z"


def literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, (dict, list)):
        value = json.dumps(value)
    return "'" + str(value).replace("'", "''") + "'"


def clean_pg_env():
    return {key: value for key, value in os.environ.items() if not key.startswith("PG")}


def run(command, **kwargs):
    return subprocess.run(
        [str(part) for part in command],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        env=clean_pg_env(),
        **kwargs,
    )


class Database:
    def __init__(self, psql, dsn):
        self.psql = psql
        self.dsn = dsn

    def execute(self, sql, *, succeeds=True):
        result = run(
            [self.psql, "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-d", self.dsn],
            input=sql,
        )
        if succeeds:
            assert result.returncode == 0, result.stderr
        else:
            assert result.returncode != 0, "The invalid accrual unexpectedly succeeded"
        return result.stdout.strip()

    def query(self, sql):
        return json.loads(
            self.execute(f"SELECT coalesce(json_agg(t), '[]') FROM ({sql}) t;")
        )

    def event(
        self,
        event_id=1,
        *,
        owner=ACCOUNT,
        event_type="practice",
        occurred=OCCURRED,
        external_id=None,
    ):
        self.execute(
            "INSERT INTO _foreign_learning.domain_event VALUES "
            f"({event_id},{literal(owner)},{literal(event_type)},"
            f"{literal(external_id)},{literal(occurred)});"
        )

    def profile(self, rcs=None, *, indicators=None, qualification=4):
        self.execute(
            "INSERT INTO _foreign_indicators.calculated_profile VALUES "
            f"({literal(ACCOUNT)},{literal(rcs)},{literal(indicators)},{qualification});"
        )

    def twin(self, qualification, *, estimate=False):
        key = "3_4_qualification_estimate" if estimate else "3_4_qualification"
        data = {"3_derived": {key: qualification}}
        self.execute(
            f"INSERT INTO _foreign_indicators.digital_twins VALUES ({literal(ACCOUNT)},{literal(data)});"
        )

    def contract(
        self, *, status="active", start=CONTRACT_FROM, end=CONTRACT_TO, owner=ACCOUNT
    ):
        contract_id = str(uuid.uuid4())
        self.execute(
            "INSERT INTO _foreign_subscription.contract VALUES "
            f"({literal(contract_id)},{literal(owner)},{literal(start)},{literal(end)},{literal(status)});"
        )
        return contract_id

    def lifecycle(
        self,
        contract_id,
        *,
        event_id=1,
        at=CONTRACT_FROM,
        status="active",
        snapshot=None,
        kind="updated",
    ):
        if snapshot is None:
            snapshot = {
                "valid_from": CONTRACT_FROM,
                "valid_to": CONTRACT_TO,
                "status": status,
            }
        self.execute(
            "INSERT INTO _foreign_subscription.contract_event VALUES "
            f"({event_id},{literal(contract_id)},{literal(kind)},{literal(at)},{literal(snapshot)});"
        )

    def apply(
        self,
        event_id=1,
        *,
        owner=ACCOUNT,
        event_type="practice",
        ingested=INGESTED,
        payload=None,
        succeeds=True,
        fail_upsert=False,
        session_timezone="UTC",
    ):
        # The worker deliberately executes compute and UPSERT as separate commands
        # in one transaction (db.apply_projection), to avoid trigger-cascade 21000.
        # Its narrow role can update points but cannot write earned_total directly.
        sql = rf"""
        BEGIN;
        SET LOCAL TIME ZONE {literal(session_timezone)};
        SET LOCAL ROLE projection_writer_rewards;
        SELECT public.compute_effective_amount_v4(
          {literal(owner)}::uuid, {event_id}, {literal(event_type)}, {literal(payload or {})}::jsonb,
          {literal(ingested)}::timestamptz) AS delta \gset
        INSERT INTO public.point_balances(account_id,points,last_updated,last_event_id)
        VALUES ({literal(owner)}, :delta, {literal(ingested)}, {event_id})
        ON CONFLICT(account_id) DO UPDATE SET
          points=point_balances.points+EXCLUDED.points,
          last_updated=EXCLUDED.last_updated,last_event_id=EXCLUDED.last_event_id;
        {"SELECT 1/0;" if fail_upsert else ""}
        COMMIT;
        """
        return self.execute(sql, succeeds=succeeds)

    def balances(self):
        return self.query(
            "SELECT points,earned_total FROM public.point_balances ORDER BY account_id"
        )

    def applied(self):
        return self.query("SELECT * FROM public.applied_events ORDER BY event_id")


SCHEMA = """
CREATE SCHEMA _foreign_learning;
CREATE SCHEMA _foreign_indicators;
CREATE SCHEMA _foreign_subscription;
CREATE SCHEMA _foreign_reference;
CREATE TABLE _foreign_learning.domain_event (
 id bigint PRIMARY KEY,account_id uuid,event_type text,external_id text,occurred_at timestamptz);
CREATE TABLE _foreign_learning.stage_transitions (
 account_id uuid,to_stage smallint,occurred_at timestamptz);
CREATE TABLE _foreign_indicators.calculated_profile (
 account_id uuid PRIMARY KEY,rcs_current jsonb,indicators jsonb,qualification_level int);
CREATE TABLE _foreign_indicators.digital_twins (user_id text PRIMARY KEY,data jsonb);
CREATE TABLE _foreign_subscription.contract (
 contract_id uuid PRIMARY KEY,account_id uuid,valid_from timestamptz,valid_to timestamptz,status text);
CREATE TABLE _foreign_subscription.contract_event (
 event_id bigint PRIMARY KEY,contract_id uuid,event_type text,occurred_at timestamptz,snapshot jsonb);
CREATE TABLE _foreign_reference.reward_rules (
 rule_id uuid PRIMARY KEY,trigger_event text,reward_kind text,amount numeric,effort_minutes int,
 is_marker boolean,max_per_day int,group_mult int,rarity_mult numeric,streak_eligible boolean,
 valid_from timestamptz,valid_to timestamptz,match_condition jsonb);
CREATE TABLE _foreign_reference.qualification_levels_v4 (
 level_number int PRIMARY KEY,qual_mult numeric,action_cap numeric);
CREATE TABLE _foreign_reference.loyalty_pool_config (
 use_v4_formula boolean,k int,valid_to timestamptz);
CREATE TABLE public.applied_events (
 event_id bigint PRIMARY KEY,account_id uuid,event_type text,base_amount numeric,
 dom_mult numeric,qual_mult numeric,streak_mult numeric,daily_cap numeric,
 raw_amount numeric,effective numeric,cap_truncated boolean,bonuses_eligible boolean,
 applied_at timestamptz,payload_snapshot jsonb,rule_id uuid,external_id text);
CREATE UNIQUE INDEX idx_applied_events_external_id_unique
 ON public.applied_events(external_id) WHERE external_id IS NOT NULL;
CREATE TABLE public.point_balances (
 account_id uuid PRIMARY KEY,points numeric NOT NULL DEFAULT 0,
 earned_total numeric NOT NULL DEFAULT 0,last_updated timestamptz,last_event_id bigint,
 CHECK(earned_total>=points));
INSERT INTO _foreign_reference.loyalty_pool_config VALUES (true,10,NULL);
INSERT INTO _foreign_reference.qualification_levels_v4
 SELECT n,n::numeric,1000 FROM generate_series(1,12) n;
INSERT INTO _foreign_reference.reward_rules
 SELECT gen_random_uuid(),event_type,'points',10,NULL,true,NULL,1,1,false,'2020-01-01',NULL,NULL
 FROM unnest(ARRAY['practice','referral_attributed','first_payment_detected']) event_type;

-- These supporting functions match the production definitions inspected for F80.
CREATE FUNCTION public._lookup_qualification_level(p_account_id uuid)
RETURNS integer LANGUAGE plpgsql STABLE AS $$
DECLARE v_level int;
BEGIN
 SELECT qualification_level INTO v_level FROM _foreign_indicators.calculated_profile
 WHERE account_id=p_account_id;
 RETURN COALESCE(v_level,4);
END $$;
CREATE FUNCTION public._compute_streak_mult(p_account_id uuid,p_ingested_at timestamptz DEFAULT now())
RETURNS numeric LANGUAGE plpgsql AS $$
DECLARE v_active_days int;
BEGIN
 WITH daily_totals AS (
  SELECT DATE(applied_at) AS day FROM applied_events WHERE account_id=p_account_id
  AND applied_at>=p_ingested_at-INTERVAL '28 days' AND applied_at<p_ingested_at
  GROUP BY DATE(applied_at) HAVING SUM(effective)>0)
 SELECT COUNT(*) INTO v_active_days FROM daily_totals;
 RETURN CASE WHEN v_active_days>=28 THEN 2.2 WHEN v_active_days>=14 THEN 1.7
             WHEN v_active_days>=7 THEN 1.3 ELSE 1.0 END;
END $$;
CREATE FUNCTION public.trg_point_balances_track_earned()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='INSERT' THEN
   NEW.earned_total:=GREATEST(NEW.earned_total,NEW.points,0::numeric);
 ELSIF TG_OP='UPDATE' THEN
   IF NEW.points>OLD.points THEN
     NEW.earned_total:=OLD.earned_total+(NEW.points-OLD.points);
   ELSIF current_user='rewards_points_engine_owner' AND NEW.points=OLD.points
         AND NEW.earned_total>OLD.earned_total THEN
     NULL;
   ELSE NEW.earned_total:=OLD.earned_total;
   END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER trg_point_balances_earned_track
 BEFORE INSERT OR UPDATE OF points,earned_total ON public.point_balances
 FOR EACH ROW EXECUTE FUNCTION public.trg_point_balances_track_earned();
"""

GRANTS = """
ALTER FUNCTION public.compute_effective_amount_v4(uuid,bigint,text,jsonb,timestamptz)
 OWNER TO rewards_points_engine_owner;
GRANT USAGE ON SCHEMA public,_foreign_learning,_foreign_indicators,_foreign_subscription,
 _foreign_reference TO rewards_points_engine_owner;
GRANT SELECT ON ALL TABLES IN SCHEMA _foreign_learning,_foreign_indicators,
 _foreign_subscription,_foreign_reference TO rewards_points_engine_owner;
GRANT SELECT,INSERT,UPDATE ON public.applied_events,public.point_balances TO rewards_points_engine_owner;
GRANT USAGE ON SCHEMA public TO projection_writer_rewards;
GRANT SELECT ON public.point_balances TO projection_writer_rewards;
GRANT INSERT(account_id,points,last_updated,last_event_id),
 UPDATE(points,last_updated,last_event_id) ON public.point_balances TO projection_writer_rewards;
GRANT EXECUTE ON FUNCTION public.compute_effective_amount_v4(uuid,bigint,text,jsonb,timestamptz)
 TO projection_writer_rewards;
"""


def pg_binary_directory():
    configured = os.environ.get("PG_BIN")
    if configured:
        return Path(configured)
    homebrew = Path("/opt/homebrew/opt/postgresql@16/bin")
    if (homebrew / "postgres").exists():
        return homebrew
    if shutil.which("postgres"):
        return Path(shutil.which("postgres")).parent
    return Path(shutil.which("psql") or str(homebrew / "psql")).parent


def validate_local_dsn(dsn):
    fields = dict(part.split("=", 1) for part in shlex.split(dsn))
    allowed = {"host", "port", "dbname", "user", "connect_timeout"}
    if set(fields) - allowed:
        raise ValueError(
            "WP5_TEST_DSN accepts only local host, port, dbname, user, connect_timeout"
        )
    socket = Path(fields.get("host", ""))
    temp_roots = {Path("/tmp").resolve(), Path("/private/tmp").resolve()}
    if not socket.is_absolute() or not any(
        socket.resolve().is_relative_to(root) for root in temp_roots
    ):
        raise ValueError(
            "WP5_TEST_DSN must use a Unix socket under /private/tmp (or /tmp)"
        )
    return dsn


@pytest.fixture(scope="module")
def pg_server():
    binaries = pg_binary_directory()
    if not (binaries / "psql").exists():
        pytest.skip(
            "PostgreSQL client unavailable; set PG_BIN to PostgreSQL 16 binaries"
        )
    supplied_dsn = os.environ.get("WP5_TEST_DSN")
    if supplied_dsn:
        yield Database(binaries / "psql", validate_local_dsn(supplied_dsn))
        return
    if not (binaries / "initdb").exists():
        pytest.skip("PostgreSQL server unavailable; set PG_BIN or local WP5_TEST_DSN")
    with tempfile.TemporaryDirectory(prefix="wp5-f80-", dir="/tmp") as temp:
        directory = Path(temp)
        data = directory / "data"
        initialized = run(
            [
                binaries / "initdb",
                "-D",
                data,
                "-A",
                "trust",
                "-U",
                "wp5_test",
                "--no-locale",
            ]
        )
        assert initialized.returncode == 0, initialized.stderr
        started = run(
            [
                binaries / "pg_ctl",
                "-D",
                data,
                "-l",
                directory / "postgres.log",
                "-o",
                f"-k {directory} -c listen_addresses='' -c fsync=off",
                "-w",
                "start",
            ]
        )
        assert started.returncode == 0, (
            started.stderr + (directory / "postgres.log").read_text()
        )
        try:
            yield Database(
                binaries / "psql", f"host={directory} user=wp5_test dbname=postgres"
            )
        finally:
            stopped = run(
                [binaries / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"]
            )
            assert stopped.returncode == 0, stopped.stderr


@pytest.fixture
def db(pg_server):
    pg_server.execute("""
    DO $$ BEGIN
      IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='rewards_points_engine_owner') THEN
        CREATE ROLE rewards_points_engine_owner NOLOGIN;
      END IF;
      IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='projection_writer_rewards') THEN
        CREATE ROLE projection_writer_rewards NOLOGIN;
      END IF;
    END $$;
    """)
    name = "wp5_f80_test_" + uuid.uuid4().hex
    pg_server.execute(f'CREATE DATABASE "{name}";')
    database = Database(pg_server.psql, pg_server.dsn + f" dbname={name}")
    try:
        database.execute(SCHEMA)
        for migration in MIGRATIONS:
            migration_sql = migration.read_text()
            assert migration_sql.rstrip().endswith(";"), (
                "Migration must terminate its final SQL statement"
            )
            database.execute(migration_sql)
        database.execute(GRANTS)
        yield database
    finally:
        pg_server.execute(f'DROP DATABASE "{name}" WITH (FORCE);')


@pytest.mark.parametrize("subscribed", [False, True])
@pytest.mark.parametrize("event_type", ["practice", "referral_attributed"])
def test_worker_credits_earned_and_only_subscriber_bonuses(db, subscribed, event_type):
    db.profile({"stage": 3})
    if subscribed:
        db.contract()
    for event_id in (1, 2):
        db.event(event_id, event_type=event_type)
        db.apply(event_id, event_type=event_type)
    earned = 60 if event_type == "practice" else 20
    assert db.balances() == [
        {"points": earned if subscribed else 0, "earned_total": earned}
    ]
    assert len(db.applied()) == 2
    assert all(row["bonuses_eligible"] is subscribed for row in db.applied())


@pytest.mark.parametrize("status", ["active", "expired"])
@pytest.mark.parametrize(
    "occurred,eligible",
    [
        ("2025-12-31T23:59:59Z", False),
        (CONTRACT_FROM, True),
        ("2026-01-31T23:59:59Z", True),
        (CONTRACT_TO, False),
    ],
)
def test_subscription_uses_event_occurrence_half_open_interval(
    db, status, occurred, eligible
):
    db.contract(status=status)
    db.event(occurred=occurred)
    db.apply()
    assert db.balances() == [{"points": 10 if eligible else 0, "earned_total": 10}]
    row = db.applied()[0]
    assert row["bonuses_eligible"] is eligible
    assert row["payload_snapshot"]["subscription"]["eligible"] is eligible
    assert row["payload_snapshot"]["stage_source"] == "initial_no_evidence"


@pytest.mark.parametrize(
    "source", ["transition", "profile", "nested", "legacy", "twin", "estimate"]
)
def test_stage_source_precedence_and_provenance(db, source):
    db.twin({"stage": 2}, estimate=source == "estimate")
    if source == "transition":
        db.profile({"stage": 3})
        db.execute(
            f"INSERT INTO _foreign_learning.stage_transitions VALUES ({literal(ACCOUNT)},4,'2025-01-01');"
        )
        expected, provenance = 4, "confirmed_transition"
    elif source == "profile":
        db.profile({"stage": 99, "stage_id": "STG.Student.Systematic"})
        expected, provenance = 3, "profile_rcs"
    elif source == "nested":
        db.profile(indicators={"3_derived": {"3_4_qualification": {"stage": 3}}})
        expected, provenance = 3, "profile_qualification"
    elif source == "legacy":
        db.profile(indicators={"3_4_qualification": {"stage": 3}})
        expected, provenance = 3, "profile_legacy"
    elif source == "twin":
        expected, provenance = 2, "twin_confirmed"
    else:
        expected, provenance = 1, "initial_no_evidence"
    db.event()
    db.apply()
    row = db.applied()[0]
    assert row["effective"] == expected * 10
    assert row["payload_snapshot"]["stage"] == expected
    assert row["payload_snapshot"]["stage_source"] == provenance


def test_transition_max_excludes_future_promotions(db):
    db.execute(f"""INSERT INTO _foreign_learning.stage_transitions VALUES
      ({literal(ACCOUNT)},4,'2024-01-01'),({literal(ACCOUNT)},2,'2025-01-01'),
      ({literal(ACCOUNT)},5,'9999-01-01');""")
    db.event()
    db.apply()
    assert db.applied()[0]["effective"] == 40


@pytest.mark.parametrize(
    "invalid", [{"stage": 0}, {"stage": 9}, {"stage": "bad"}, {"stage_id": "unknown"}]
)
def test_malformed_stage_aborts_without_silent_stage_one(db, invalid):
    db.profile(invalid)
    db.event()
    db.apply(succeeds=False)
    assert db.applied() == []
    assert db.balances() == []


def test_other_qualification_uses_its_level_without_student_evidence(db):
    db.profile({"stage": "invalid"}, qualification=6)
    db.contract()
    db.event()
    db.apply()
    row = db.applied()[0]
    assert row["effective"] == 70
    assert row["payload_snapshot"]["stage_source"] == "qualification_level"


@pytest.mark.parametrize(
    "invalid", ["owner", "event_type", "time", "missing", "journal_unavailable"]
)
def test_invalid_source_rolls_back_without_claiming_event(db, invalid):
    if invalid != "missing":
        db.event(
            owner=OTHER if invalid == "owner" else ACCOUNT,
            event_type="other" if invalid == "event_type" else "practice",
            occurred=None if invalid == "time" else OCCURRED,
        )
    if invalid == "journal_unavailable":
        db.execute("DROP TABLE _foreign_learning.domain_event;")
    db.apply(succeeds=False)
    assert db.applied() == []
    assert db.balances() == []


@pytest.mark.parametrize("event_type", ["practice", "referral_attributed"])
@pytest.mark.parametrize("subscribed", [False, True])
def test_replay_and_semantic_duplicate_do_not_repeat_credits(
    db, event_type, subscribed
):
    if subscribed:
        db.contract()
    db.event(event_type=event_type, external_id="same-activity")
    db.apply(event_type=event_type)
    before = db.balances()
    db.apply(event_type=event_type)
    db.event(2, event_type=event_type, external_id="same-activity")
    db.apply(2, event_type=event_type)
    assert db.balances() == before
    assert len(db.applied()) == 1


@pytest.mark.parametrize("event_type", ["practice", "referral_attributed"])
def test_unrelated_unique_violation_aborts_transaction_and_can_retry(db, event_type):
    db.contract()
    db.execute(
        "CREATE UNIQUE INDEX unexpected_account_unique ON public.applied_events(account_id);"
    )
    db.event(event_type=event_type, external_id="first-activity")
    db.apply(event_type=event_type)
    before_balances, before_applied = db.balances(), db.applied()
    db.event(2, event_type=event_type, external_id="different-activity")
    db.apply(2, event_type=event_type, succeeds=False)
    assert db.balances() == before_balances
    assert db.applied() == before_applied
    db.execute("DROP INDEX public.unexpected_account_unique;")
    db.apply(2, event_type=event_type)
    assert db.balances() == [{"points": 20, "earned_total": 20}]
    assert len(db.applied()) == 2


def test_moscow_session_preserves_utc_daily_cap(db):
    db.contract()
    db.execute("""UPDATE _foreign_reference.qualification_levels_v4 SET action_cap=10;
      UPDATE _foreign_reference.loyalty_pool_config SET k=1;""")
    # These instants are on different Moscow calendar days, but the same UTC day.
    for event_id, ingested in (
        (1, "2026-02-15T20:30:00Z"),
        (2, "2026-02-15T22:30:00Z"),
    ):
        db.event(event_id)
        db.apply(event_id, ingested=ingested, session_timezone="Europe/Moscow")
    assert [row["effective"] for row in db.applied()] == [10, 0]
    assert db.balances() == [{"points": 10, "earned_total": 10}]


def test_delayed_event_uses_historical_subscription_and_current_stage(db):
    db.contract(status="expired")
    db.profile({"stage": 2})
    db.execute(f"""INSERT INTO _foreign_learning.stage_transitions VALUES
      ({literal(ACCOUNT)},2,'2026-01-01'),({literal(ACCOUNT)},4,'2026-02-10');""")
    db.event(occurred=OCCURRED)
    db.apply(ingested=INGESTED)
    assert db.balances() == [{"points": 40, "earned_total": 40}]
    snapshot = db.applied()[0]["payload_snapshot"]
    assert snapshot["stage"] == 4
    assert snapshot["stage_source"] == "confirmed_transition"
    assert snapshot["subscription"]["eligible"] is True
    assert snapshot["subscription"]["status"] == "expired"


@pytest.mark.parametrize(
    "relation",
    ["_foreign_learning.stage_transitions", "_foreign_subscription.contract_event"],
)
def test_unreadable_authoritative_source_aborts_instead_of_falling_back(db, relation):
    db.profile({"stage": 3})
    db.contract()
    db.event()
    db.execute(f"REVOKE SELECT ON {relation} FROM rewards_points_engine_owner;")
    db.apply(succeeds=False)
    assert db.applied() == []
    assert db.balances() == []


def test_worker_transaction_failure_leaves_retry_possible(db):
    db.contract()
    db.event()
    db.apply(succeeds=False, fail_upsert=True)
    assert db.applied() == []
    assert db.balances() == []
    db.apply()
    assert db.balances() == [{"points": 10, "earned_total": 10}]


@pytest.mark.parametrize("status", ["paused", "cancelled", "pending"])
def test_current_ambiguous_contract_requires_lifecycle(db, status):
    db.contract(status=status)
    db.event()
    db.apply(succeeds=False)
    assert db.applied() == []
    assert db.balances() == []


@pytest.mark.parametrize(
    "occurred,eligible", [(OCCURRED, True), ("2026-01-20T00:00:00Z", False)]
)
def test_cancelled_contract_uses_historical_lifecycle(db, occurred, eligible):
    contract_id = db.contract(status="cancelled")
    db.lifecycle(contract_id, status="active")
    db.lifecycle(contract_id, event_id=2, at="2026-01-20T00:00:00Z", status="cancelled")
    db.event(occurred=occurred)
    db.apply()
    assert db.balances() == [{"points": 10 if eligible else 0, "earned_total": 10}]


JOURNAL_START = "2026-01-26T06:00:00Z"


@pytest.mark.parametrize(
    "occurred,eligible", [(OCCURRED, True), ("2025-12-31T23:59:59Z", False)]
)
@pytest.mark.parametrize("status", ["active", "expired"])
def test_action_before_backfilled_journal_uses_opening_interval(
    db, status, occurred, eligible
):
    contract_id = db.contract(status=status)
    db.lifecycle(contract_id, at=JOURNAL_START, status=status, kind="created")
    db.event(occurred=occurred)
    db.apply()
    assert db.balances() == [{"points": 10 if eligible else 0, "earned_total": 10}]
    evidence = db.applied()[0]["payload_snapshot"]["subscription"]
    assert evidence["eligible"] is eligible
    if eligible:
        assert evidence["source"] == "opening_snapshot"


def test_opening_record_wins_over_later_changes_for_earlier_action(db):
    contract_id = db.contract(status="cancelled")
    db.lifecycle(contract_id, at=JOURNAL_START, kind="created")
    db.lifecycle(contract_id, event_id=2, at="2026-01-28T00:00:00Z", status="cancelled")
    db.event()
    db.apply()
    assert db.balances() == [{"points": 10, "earned_total": 10}]


@pytest.mark.parametrize(
    "kind,status",
    [
        ("updated", "active"),
        ("created", "paused"),
        ("created", "cancelled"),
        ("created", "pending"),
    ],
)
@pytest.mark.parametrize("start", [CONTRACT_FROM, "2026-01-20T00:00:00Z"])
def test_unprovable_opening_record_still_refuses_earlier_action(
    db, kind, status, start
):
    contract_id = db.contract(status=status)
    snapshot = {"valid_from": start, "valid_to": CONTRACT_TO, "status": status}
    db.lifecycle(contract_id, at=JOURNAL_START, kind=kind, snapshot=snapshot)
    db.event()
    db.apply(succeeds=False)
    assert db.applied() == []
    assert db.balances() == []


@pytest.mark.parametrize(
    "snapshot",
    [
        "null",
        {"status": "active", "valid_from": CONTRACT_FROM},
        {"status": "active", "valid_from": "invalid", "valid_to": CONTRACT_TO},
    ],
)
def test_incomplete_opening_record_refuses_earlier_action(db, snapshot):
    contract_id = db.contract()
    db.lifecycle(contract_id, at=JOURNAL_START, kind="created", snapshot=snapshot)
    db.event()
    db.apply(succeeds=False)
    assert db.applied() == []
    assert db.balances() == []


def test_opening_record_proves_despite_unprovable_overlap(db):
    unprovable = db.contract(status="paused")
    db.lifecycle(unprovable, at=JOURNAL_START, kind="created", status="paused")
    proven = db.contract()
    db.lifecycle(proven, event_id=2, at=JOURNAL_START, kind="created")
    db.event()
    db.apply()
    assert db.balances() == [{"points": 10, "earned_total": 10}]
    evidence = db.applied()[0]["payload_snapshot"]["subscription"]
    assert evidence["contract_id"] == proven


def test_proven_contract_wins_over_ambiguous_overlap(db):
    db.contract(status="cancelled")
    db.contract(status="expired")
    db.event()
    db.apply()
    assert db.balances() == [{"points": 10, "earned_total": 10}]


@pytest.mark.parametrize(
    "bad_snapshot",
    [
        {"status": "active"},
        {"status": "active", "valid_from": "invalid", "valid_to": CONTRACT_TO},
    ],
)
def test_incomplete_lifecycle_never_silently_denies_bonus(db, bad_snapshot):
    contract_id = db.contract()
    db.lifecycle(contract_id, snapshot=bad_snapshot)
    db.event()
    db.apply(succeeds=False)
    assert db.applied() == []


@pytest.mark.parametrize("cap_kind", ["daily", "event_count"])
def test_daily_and_action_caps_and_maximum_count_still_apply(db, cap_kind):
    db.contract()
    db.profile({"stage": 3})
    db.execute("UPDATE _foreign_reference.qualification_levels_v4 SET action_cap=25;")
    if cap_kind == "daily":
        db.execute("UPDATE _foreign_reference.loyalty_pool_config SET k=1;")
    else:
        db.execute("UPDATE _foreign_reference.reward_rules SET max_per_day=1;")
    for event_id in (1, 2):
        db.event(event_id)
        db.apply(event_id)
    assert [row["effective"] for row in db.applied()] == [25, 0]
    assert all(row["cap_truncated"] for row in db.applied())
    assert db.balances() == [{"points": 25, "earned_total": 25}]


def test_streak_multiplier_preserves_existing_formula(db):
    db.contract()
    db.execute(f"""INSERT INTO public.applied_events(event_id,account_id,effective,applied_at)
      SELECT -n,{literal(ACCOUNT)},1,{literal(INGESTED)}::timestamptz-make_interval(days=>n)
      FROM generate_series(1,7) n;
      UPDATE _foreign_reference.reward_rules SET streak_eligible=true;""")
    db.event()
    db.apply()
    row = next(row for row in db.applied() if row["event_id"] == 1)
    assert row["streak_mult"] == 1.3
    assert row["effective"] == 13
    assert db.balances() == [{"points": 13, "earned_total": 13}]


@pytest.mark.parametrize("subscribed", [False, True])
def test_live_payment_derived_welcome_and_referral_have_distinct_claims(db, subscribed):
    if subscribed:
        db.contract(owner=ACCOUNT)
        db.contract(owner=OTHER)
    db.event(17, event_type="payment_received", external_id="payment-17")
    db.apply(-34, event_type="first_payment_detected")
    db.apply(
        -35,
        owner=OTHER,
        event_type="referral_attributed",
        payload={"referred_account_id": ACCOUNT},
    )
    assert (
        db.balances() == [{"points": 10 if subscribed else 0, "earned_total": 10}] * 2
    )
    applied = db.applied()
    assert {row["event_id"] for row in applied} == {-34, -35}
    assert all(row["external_id"] is None for row in applied)
    db.apply(-34, event_type="first_payment_detected")
    db.apply(
        -35,
        owner=OTHER,
        event_type="referral_attributed",
        payload={"referred_account_id": ACCOUNT},
    )
    assert (
        db.balances() == [{"points": 10 if subscribed else 0, "earned_total": 10}] * 2
    )


@pytest.mark.parametrize(
    "event_id,event_type,owner,payload",
    [
        (-35, "first_payment_detected", ACCOUNT, {}),
        (-34, "referral_attributed", OTHER, {"referred_account_id": ACCOUNT}),
        (-34, "first_payment_detected", OTHER, {}),
        (-35, "referral_attributed", OTHER, {}),
        (-35, "referral_attributed", ACCOUNT, {"referred_account_id": ACCOUNT}),
        (-2000000000034, "first_payment_detected", ACCOUNT, {}),
    ],
)
def test_invalid_derived_payment_identity_never_claims_event(
    db, event_id, event_type, owner, payload
):
    db.event(17, event_type="payment_received")
    db.apply(
        event_id, event_type=event_type, owner=owner, payload=payload, succeeds=False
    )
    assert db.applied() == []
    assert db.balances() == []


def test_already_applied_legacy_negative_id_remains_idempotent(db):
    db.execute(f"""INSERT INTO public.applied_events(event_id,account_id,effective)
      VALUES (-2000000000034,{literal(ACCOUNT)},10);""")
    db.apply(-2000000000034, event_type="first_payment_detected")
    assert len(db.applied()) == 1
    assert db.balances() == [{"points": 0, "earned_total": 0}]


@pytest.mark.parametrize("source", ["rcs", "nested", "legacy", "twin"])
def test_explicit_profiler_estimate_is_not_confirmed_stage(db, source):
    estimate = {"stage": 4, "rcs_version": "v5", "stage_source": "profiler"}
    if source == "rcs":
        db.profile(estimate)
    elif source == "nested":
        db.profile(indicators={"3_derived": {"3_4_qualification": estimate}})
    elif source == "legacy":
        db.profile(indicators={"3_4_qualification": estimate})
    else:
        db.twin(estimate)
    db.event()
    db.apply()
    row = db.applied()[0]
    assert row["effective"] == 10
    assert row["payload_snapshot"]["stage_source"] == "initial_no_evidence"


def test_payment_hook_rolls_back_welcome_when_referral_fails(db):
    db.contract()
    db.event(17, event_type="payment_received")
    db.execute(
        rf"""
      BEGIN;
      SET LOCAL ROLE projection_writer_rewards;
      SELECT public.compute_effective_amount_v4({literal(ACCOUNT)},-34,
        'first_payment_detected','{{}}',{literal(INGESTED)}) AS welcome_delta \gset
      INSERT INTO point_balances(account_id,points,last_updated,last_event_id)
        SELECT {literal(ACCOUNT)},:welcome_delta,{literal(INGESTED)},17 WHERE :welcome_delta>0
        ON CONFLICT(account_id) DO UPDATE SET points=point_balances.points+EXCLUDED.points;
      SELECT public.compute_effective_amount_v4({literal(OTHER)},-35,
        'referral_attributed','{{}}',{literal(INGESTED)});
      COMMIT;
    """,
        succeeds=False,
    )
    assert db.applied() == []
    assert db.balances() == []


def test_dsn_refuses_network_or_credential_sources(monkeypatch):
    for dsn in (
        "host=127.0.0.1 dbname=production",
        "host=/private/tmp service=live",
        "hostaddr=127.0.0.1",
    ):
        with pytest.raises(ValueError):
            validate_local_dsn(dsn)
    with tempfile.TemporaryDirectory(prefix="wp5-dsn-", dir="/tmp") as temp:
        explicit = f"host={temp} dbname=postgres"
        assert validate_local_dsn(explicit) == explicit
        with monkeypatch.context() as local:
            local.chdir(temp)
            for relative in ("host=. dbname=postgres", "dbname=postgres"):
                with pytest.raises(ValueError):
                    validate_local_dsn(relative)


@pytest.fixture
def installer():
    spec = importlib.util.spec_from_file_location("wp5_f80_060", INSTALLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def before(db):
    """The state 060 meets in production: 052 installed, journal backfilled."""
    db.execute(MIGRATIONS[0].read_text())
    contract_id = db.contract()
    db.lifecycle(contract_id, at=JOURNAL_START, kind="created")
    db.event()
    return db


def install(installer, database, rollback, *data):
    async def call():
        fields = dict(part.split("=", 1) for part in shlex.split(database.dsn))
        conn = await asyncpg.connect(
            host=fields["host"], user=fields["user"], database=fields["dbname"]
        )
        try:
            await installer.migrate(conn, rollback, *data)
        finally:
            await conn.close()

    asyncio.run(call())


def test_preflight_accepts_the_deployed_body_and_changes_nothing(installer, before):
    install(installer, before, None)
    before.apply(succeeds=False)


def test_apply_unblocks_accrual_and_rollback_restores_the_body(
    installer, before, tmp_path
):
    rollback = tmp_path / "rollback.sql"
    install(installer, before, rollback)
    before.apply()
    assert before.balances() == [{"points": 10, "earned_total": 10}]
    with pytest.raises(RuntimeError, match="already applied"):
        install(installer, before, tmp_path / "second.sql")

    before.execute(rollback.read_text())
    before.event(2)
    before.apply(2, succeeds=False)
    install(installer, before, None)


def test_rollback_file_inside_the_repository_is_refused(installer, before):
    with pytest.raises(RuntimeError, match="outside the repository"):
        install(installer, before, ROOT / "rollback.sql")
    before.apply(succeeds=False)


# 061: points start at Uchenik stage 2.
SCALE_MULTIPLIERS = {1: 0, 2: 0.4, 3: 0.6, 4: 0.8, 5: 1, 6: 1.3, 12: 5}


@pytest.fixture
def levels_installer(db, monkeypatch):
    """061 against the repository bodies: the deployed hashes are replaced by theirs."""
    spec = importlib.util.spec_from_file_location(
        "wp5_f80_061", ROOT / "db/migrations/061_wp5_f80_accrual_from_practicing.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db.execute("ALTER TABLE _foreign_learning.domain_event ADD COLUMN payload jsonb;")
    for level, multiplier in SCALE_MULTIPLIERS.items():
        db.execute(
            f"UPDATE _foreign_reference.qualification_levels_v4 SET qual_mult={multiplier} WHERE level_number={level};"
        )
    monkeypatch.setattr(
        module, "EXPECTED", {name: digest(db, name) for name in module.EXPECTED}
    )
    return module


@pytest.fixture
def levels_installed(db, levels_installer, tmp_path):
    install(levels_installer, db, tmp_path / "rollback.sql")
    return db


def digest(database, signature):
    body = database.query(
        f"SELECT pg_get_functiondef({literal(signature)}::regprocedure) AS body"
    )[0]["body"]
    return hashlib.sha256(body.strip().encode()).hexdigest()


def grant(database, event_id, level, at="2026-01-01T00:00:00Z"):
    database.execute(
        "INSERT INTO _foreign_learning.domain_event(id,account_id,event_type,occurred_at,payload) VALUES "
        f"({event_id},{literal(ACCOUNT)},'qualification_granted',{literal(at)},{literal(json.dumps({'level_number': level}))});"
    )


def confirmed_stage(database, value):
    database.execute(
        f"INSERT INTO _foreign_learning.stage_transitions VALUES ({literal(ACCOUNT)},{value},'2026-01-01');"
    )


def credited(database):
    database.event()
    database.apply()
    return float(database.applied()[0]["effective"])


@pytest.mark.parametrize("source", ["profile", "journal"])
@pytest.mark.parametrize(
    ("level", "amount"), [(1, 0), (2, 0), (3, 0), (4, 0), (5, 13), (11, 50)]
)
def test_level_decides_from_profile_or_journal(levels_installed, source, level, amount):
    if source == "profile":
        levels_installed.profile(qualification=level)
    else:
        grant(levels_installed, 100, level)
    assert credited(levels_installed) == amount


@pytest.mark.parametrize(("value", "amount"), [(1, 0), (2, 4), (3, 6), (4, 8), (5, 10)])
@pytest.mark.parametrize("known", [True, False])
def test_uchenik_is_paid_by_stage_from_practicing(
    levels_installed, value, amount, known
):
    if known:
        grant(levels_installed, 100, 4)
    confirmed_stage(levels_installed, value)
    assert credited(levels_installed) == amount


@pytest.mark.parametrize("level", [1, 2, 3])
@pytest.mark.parametrize(("value", "amount"), [(1, 0), (2, 4), (4, 8)])
def test_confirmed_stage_pays_below_uchenik(levels_installed, level, value, amount):
    levels_installed.profile(qualification=level)
    confirmed_stage(levels_installed, value)
    assert credited(levels_installed) == amount


def test_stage_does_not_change_levels_above_uchenik(levels_installed):
    levels_installed.profile(qualification=5)
    confirmed_stage(levels_installed, 2)
    assert credited(levels_installed) == 13


def test_changed_mapping_text_is_refused(levels_installer):
    with pytest.raises(RuntimeError, match="exactly one"):
        levels_installer.patch_compute("BEGIN END")


def test_profile_level_wins_over_journal(levels_installed):
    levels_installed.profile(qualification=5)
    grant(levels_installed, 100, 11)
    assert credited(levels_installed) == 13


def test_profile_without_level_uses_latest_valid_grant(levels_installed):
    levels_installed.profile(qualification="NULL")
    grant(levels_installed, 100, 5, "2026-01-02T00:00:00Z")
    grant(levels_installed, 101, 11, "2026-01-01T00:00:00Z")
    grant(levels_installed, 102, "broken", "2026-01-03T00:00:00Z")
    grant(levels_installed, 103, 12, "2026-01-04T00:00:00Z")
    assert credited(levels_installed) == 13


def test_worker_role_still_credits_and_ownership_is_kept(levels_installed):
    levels_installed.profile(qualification=5)
    levels_installed.contract()
    assert credited(levels_installed) == 13
    assert levels_installed.balances() == [{"points": 13, "earned_total": 13}]
    assert levels_installed.query(
        "SELECT has_schema_privilege('rewards_points_engine_owner','public','CREATE') AS can_create"
    ) == [{"can_create": False}]


def test_levels_preflight_changes_nothing(db, levels_installer):
    install(levels_installer, db, None)
    db.profile(qualification=3)
    assert credited(db) == 6


def test_rollback_restores_both_bodies_and_second_run_refuses(
    db, levels_installer, tmp_path
):
    before = [digest(db, name) for name in levels_installer.EXPECTED]
    rollback = tmp_path / "rollback.sql"
    install(levels_installer, db, rollback)
    assert all(
        old != digest(db, name)
        for old, name in zip(before, levels_installer.EXPECTED, strict=True)
    )
    with pytest.raises(RuntimeError, match="already applied"):
        install(levels_installer, db, tmp_path / "second.sql")
    db.execute(rollback.read_text())
    assert [digest(db, name) for name in levels_installer.EXPECTED] == before


def test_nonzero_first_row_is_refused(db, levels_installer, tmp_path):
    db.execute(
        "UPDATE _foreign_reference.qualification_levels_v4 SET qual_mult=0.2 WHERE level_number=1;"
    )
    with pytest.raises(RuntimeError, match="not zero"):
        install(levels_installer, db, tmp_path / "rollback.sql")


# 062: a fixed gift by the first paid contract.
EARLIER_PAYER = "00000000-0000-0000-0000-000000000003"
PAYERS = [(uuid.UUID(EARLIER_PAYER), 41, datetime(2024, 3, 1, tzinfo=timezone.utc))]
GIFT_SINCE = "2026-06-01T00:00:00Z"
GIFT_START = "2026-07-01T00:00:00Z"
GIFT_END = "2026-08-01T00:00:00Z"
GIFT_SCHEMA = """
ALTER TABLE _foreign_subscription.contract ADD COLUMN activating_payment_ref text DEFAULT 'lms:1';
CREATE TABLE public.first_payment_guard (
 account_id uuid PRIMARY KEY,payment_ref text NOT NULL,occurred_at timestamptz,legacy_id bigint,
 source text NOT NULL CHECK (source IN ('live','backfill-worker','backfill-etl','manual')),
 created_at timestamptz NOT NULL DEFAULT now());
UPDATE _foreign_reference.reward_rules SET amount=100,is_marker=false,max_per_day=1
 WHERE trigger_event='first_payment_detected';
UPDATE _foreign_reference.qualification_levels_v4 SET action_cap=10;
"""


@pytest.fixture
def gift_installer(levels_installed, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "wp5_f80_062", ROOT / "db/migrations/062_wp5_f80_first_contract_gift.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    levels_installed.execute(GIFT_SCHEMA)
    monkeypatch.setattr(module, "EXPECTED", digest(levels_installed, module.COMPUTE))
    return module


@pytest.fixture
def gifts(levels_installed, gift_installer, tmp_path):
    install(gift_installer, levels_installed, tmp_path / "gift-rollback.sql", PAYERS)
    return levels_installed


def guard(database):
    """Guard rows other than those of the installer."""
    return database.query(
        "SELECT account_id,payment_ref,source FROM first_payment_guard WHERE source<>'backfill-etl'"
    )


def grant_gifts(database, since=GIFT_SINCE, limit=100, *, succeeds=True):
    """Call the function exactly as the worker does, under its narrow role."""
    result = database.execute(
        "SET ROLE projection_writer_rewards;"
        f"SELECT public.apply_first_contract_gifts_v1({literal(since)},{limit});",
        succeeds=succeeds,
    )
    return json.loads(result) if succeeds else None


def test_gift_is_the_full_amount_once_and_guarded(gifts):
    contract_id = gifts.contract(start=GIFT_START, end=GIFT_END)
    assert grant_gifts(gifts) == {"credited": 1, "failed": 0}
    assert gifts.balances() == [{"points": 100, "earned_total": 100}]
    row = gifts.applied()[0]
    assert row["event_id"] < -3000000000000
    assert (row["event_type"], row["effective"], row["qual_mult"]) == (
        "first_payment_detected",
        100,
        1.0,
    )
    assert row["external_id"] == f"first-contract:{contract_id}"
    assert guard(gifts) == [
        {"account_id": ACCOUNT, "payment_ref": "lms:1", "source": "live"}
    ]
    assert grant_gifts(gifts) == {"credited": 0, "failed": 0}
    assert gifts.balances() == [{"points": 100, "earned_total": 100}]


def test_gift_adds_to_an_existing_wallet_and_keeps_its_last_event(gifts):
    gifts.execute(
        "INSERT INTO point_balances(account_id,points,earned_total,last_event_id) "
        f"VALUES ({literal(ACCOUNT)},5,40,77);"
    )
    gifts.contract(start=GIFT_START, end=GIFT_END)
    grant_gifts(gifts)
    assert gifts.query(
        "SELECT points,earned_total,last_event_id FROM point_balances"
    ) == [{"points": 105, "earned_total": 140, "last_event_id": 77}]


@pytest.mark.parametrize(
    "obstacle",
    [
        "contract_before_start_date",
        "contract_not_started",
        "unpaid",
        "cancelled",
        "pending",
        "cancelled_earlier",
        "unpaid_earlier",
        "guarded",
        "may_gift",
    ],
)
def test_no_gift(gifts, obstacle):
    dates = {"start": GIFT_START, "end": GIFT_END}
    if obstacle == "contract_before_start_date":
        gifts.contract()
    if obstacle == "cancelled_earlier":
        gifts.contract(status="cancelled")
    if obstacle == "unpaid_earlier":
        gifts.contract()
        gifts.execute(
            "UPDATE _foreign_subscription.contract SET activating_payment_ref=NULL;"
        )
    if obstacle == "contract_not_started":
        dates = {"start": "2999-01-01", "end": "2999-02-01"}
    status = obstacle if obstacle in ("cancelled", "pending") else "active"
    gifts.contract(status=status, **dates)
    if obstacle == "unpaid":
        gifts.execute(
            "UPDATE _foreign_subscription.contract SET activating_payment_ref=NULL;"
        )
    if obstacle == "guarded":
        gifts.execute(
            "INSERT INTO first_payment_guard(account_id,payment_ref,source) "
            f"VALUES ({literal(ACCOUNT)},'x','live');"
        )
    if obstacle == "may_gift":
        gifts.execute(
            "INSERT INTO applied_events(event_id,account_id,event_type,effective) "
            f"VALUES (5,{literal(ACCOUNT)},'subscription_first_purchased',100);"
        )
    assert grant_gifts(gifts) == {"credited": 0, "failed": 0}
    assert gifts.balances() == []


def test_unprovable_contract_does_not_block_others_and_is_retried(gifts):
    broken = gifts.contract(start=GIFT_START, end=GIFT_END)
    gifts.lifecycle(broken, snapshot={"status": "active"}, kind="created")
    gifts.contract(start="2026-07-02", end=GIFT_END, owner=OTHER)
    assert grant_gifts(gifts) == {"credited": 1, "failed": 1}
    assert [row["account_id"] for row in gifts.applied()] == [OTHER]
    assert [row["account_id"] for row in guard(gifts)] == [OTHER]
    gifts.execute("DELETE FROM _foreign_subscription.contract_event;")
    assert grant_gifts(gifts) == {"credited": 1, "failed": 0}


def test_gift_without_subscription_evidence_leaves_the_balance_alone(gifts):
    contract_id = gifts.contract(start=GIFT_START, end=GIFT_END)
    paused = {"status": "paused", "valid_from": GIFT_START, "valid_to": GIFT_END}
    gifts.lifecycle(contract_id, at=GIFT_START, snapshot=paused, kind="created")
    assert grant_gifts(gifts) == {"credited": 1, "failed": 0}
    assert gifts.balances() == [{"points": 0, "earned_total": 100}]


def test_limit_is_respected(gifts):
    for owner in (ACCOUNT, OTHER):
        gifts.contract(start=GIFT_START, end=GIFT_END, owner=owner)
    assert grant_gifts(gifts, limit=1) == {"credited": 1, "failed": 0}
    assert len(gifts.applied()) == 1


def test_failed_contract_does_not_use_up_the_limit(gifts):
    broken = gifts.contract(start=GIFT_START, end=GIFT_END)
    gifts.lifecycle(broken, snapshot={"status": "active"}, kind="created")
    gifts.contract(start="2026-07-02", end=GIFT_END, owner=OTHER)
    assert grant_gifts(gifts, limit=1) == {"credited": 1, "failed": 1}


def test_returning_payer_gets_no_gift(gifts):
    gifts.contract(start=GIFT_START, end=GIFT_END, owner=EARLIER_PAYER)
    assert grant_gifts(gifts) == {"credited": 0, "failed": 0}
    assert gifts.query("SELECT payment_ref,legacy_id FROM first_payment_guard") == [
        {"payment_ref": "legacy:41", "legacy_id": 41}
    ]


def test_guest_pass_neither_earns_nor_uses_up_the_gift(gifts):
    gifts.contract(start=GIFT_START, end=GIFT_END)
    gifts.execute(
        "UPDATE _foreign_subscription.contract SET activating_payment_ref='guest-pass:1';"
    )
    assert grant_gifts(gifts) == {"credited": 0, "failed": 0}
    paid = gifts.contract(start="2026-08-01", end="2026-09-01")
    assert grant_gifts(gifts) == {"credited": 1, "failed": 0}
    assert gifts.applied()[0]["external_id"] == f"first-contract:{paid}"


def test_conditional_rule_does_not_set_the_gift(gifts):
    gifts.execute(
        "CREATE TEMP TABLE r AS SELECT * FROM _foreign_reference.reward_rules "
        "WHERE trigger_event='first_payment_detected';"
        "UPDATE r SET rule_id=gen_random_uuid(),amount=7,valid_from='2026-03-01',"
        "match_condition='{\"automatic\": true}';"
        "INSERT INTO _foreign_reference.reward_rules SELECT * FROM r;"
    )
    gifts.contract(start=GIFT_START, end=GIFT_END)
    grant_gifts(gifts)
    assert [row["effective"] for row in gifts.applied()] == [100]


def connect(database):
    fields = dict(part.split("=", 1) for part in shlex.split(database.dsn))
    return asyncpg.connect(
        host=fields["host"], user=fields["user"], database=fields["dbname"]
    )


@pytest.mark.parametrize("commits", [True, False])
def test_gift_waits_for_the_payment_hook_of_the_same_account(gifts, commits):
    gifts.contract(start=GIFT_START, end=GIFT_END)

    async def race():
        hook, scan = await connect(gifts), await connect(gifts)
        transaction = hook.transaction()
        await transaction.start()
        await hook.execute(
            "INSERT INTO first_payment_guard(account_id,payment_ref,source) VALUES ($1,'p:1','live')",
            uuid.UUID(ACCOUNT),
        )
        gift = asyncio.create_task(
            scan.fetchval(
                f"SELECT apply_first_contract_gifts_v1('{GIFT_SINCE}',10)::text"
            )
        )
        await asyncio.sleep(0.3)
        assert not gift.done()
        # The hook takes the account lock second, as compute does; this must not deadlock.
        await hook.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('wp547:account:'||$1,0))",
            ACCOUNT,
        )
        await (transaction.commit() if commits else transaction.rollback())
        result = json.loads(await asyncio.wait_for(gift, 10))
        await hook.close()
        await scan.close()
        return result

    assert asyncio.run(race()) == {"credited": 0 if commits else 1, "failed": 0}
    assert len(guard(gifts)) == 1


def test_simultaneous_scans_pay_once(gifts):
    for owner in (ACCOUNT, OTHER):
        gifts.contract(start=GIFT_START, end=GIFT_END, owner=owner)

    async def scans():
        connections = [await connect(gifts) for _ in range(4)]
        results = await asyncio.gather(
            *(
                conn.fetchval(
                    f"SELECT apply_first_contract_gifts_v1('{GIFT_SINCE}',10)::text"
                )
                for conn in connections
            )
        )
        for conn in connections:
            await conn.close()
        return [json.loads(result)["credited"] for result in results]

    assert sum(asyncio.run(scans())) == 2
    assert gifts.balances() == [{"points": 100, "earned_total": 100}] * 2


@pytest.mark.parametrize(
    "since,limit", [(None, 1), (GIFT_SINCE, 0), ("2026-05-31T23:59:59Z", 1)]
)
def test_missing_date_or_limit_is_refused(gifts, since, limit):
    grant_gifts(gifts, since, limit, succeeds=False)


@pytest.mark.parametrize(
    "switch_off",
    [
        "UPDATE _foreign_reference.reward_rules SET valid_to='2026-01-01';",
        "UPDATE _foreign_reference.loyalty_pool_config SET use_v4_formula=false;",
    ],
)
def test_switched_off_points_are_refused_without_using_up_the_gift(gifts, switch_off):
    gifts.contract(start=GIFT_START, end=GIFT_END)
    gifts.execute(switch_off)
    grant_gifts(gifts, succeeds=False)
    assert guard(gifts) == []


def test_payment_event_pays_the_same_fixed_gift(gifts):
    gifts.profile(qualification=11)
    gifts.event(17, event_type="payment_received")
    gifts.apply(-34, event_type="first_payment_detected")
    row = gifts.applied()[0]
    assert (row["effective"], row["qual_mult"], row["cap_truncated"]) == (
        100,
        1.0,
        False,
    )


@pytest.mark.parametrize("level", [None, 1, 3, 4, 5, 11, 12])
@pytest.mark.parametrize("stage", [None, 2, 5])
def test_reader_level_equals_the_paying_level(gifts, level, stage):
    if level:
        gifts.profile(qualification=level)
    if stage:
        confirmed_stage(gifts, stage)
    credited(gifts)
    paying = gifts.applied()[0]["payload_snapshot"]["level"]
    assert gifts.query(f"SELECT points_level_v1({literal(ACCOUNT)}) AS level") == [
        {"level": paying}
    ]


def test_only_the_intended_roles_can_run_the_new_functions(gifts, gift_installer):
    gifts.execute("CREATE ROLE wp5_stranger;")
    try:
        rights = {
            signature: [
                gifts.query(
                    f"SELECT has_function_privilege({literal(role)},{literal(signature)},'EXECUTE') AS ok"
                )[0]["ok"]
                for role in ("projection_writer_rewards", "wp5_stranger")
            ]
            for signature in gift_installer.NEW_FUNCTIONS
        }
    finally:
        gifts.execute("DROP ROLE wp5_stranger;")
    assert list(rights.values()) == [[True, False], [False, False], [False, False]]


def test_gift_preflight_changes_nothing(levels_installed, gift_installer):
    install(gift_installer, levels_installed, None, PAYERS)
    assert digest(levels_installed, gift_installer.COMPUTE) == gift_installer.EXPECTED
    assert levels_installed.query("SELECT * FROM first_payment_guard") == []


def test_engine_without_access_to_the_payment_reference_is_refused(
    levels_installed, gift_installer, tmp_path
):
    engine = gift_installer.ENGINE
    levels_installed.execute(f"""REVOKE SELECT ON _foreign_subscription.contract FROM {engine};
    GRANT SELECT (contract_id,account_id,valid_from,valid_to,status)
     ON _foreign_subscription.contract TO {engine};""")
    rollback = tmp_path / "gift-rollback.sql"
    for path in (None, rollback):
        with pytest.raises(RuntimeError, match="activating_payment_ref"):
            install(gift_installer, levels_installed, path, PAYERS)
    assert not rollback.exists()
    assert digest(levels_installed, gift_installer.COMPUTE) == gift_installer.EXPECTED


def test_earlier_payers_are_matched_by_the_platform_number(gift_installer):
    class Source:
        def __init__(self, *rows):
            self.rows = rows

        async def fetch(self, _sql):
            return self.rows

    numbers = Source({"suser_id": "7", "account_id": ACCOUNT})
    paid = Source(
        {"suser_id": "7", "id": 41, "paid_at": "t"},
        {"suser_id": "8", "id": 42, "paid_at": "t"},
    )
    read = gift_installer.read_earlier_payers
    assert asyncio.run(read(numbers, paid)) == [(ACCOUNT, 41, "t")]
    with pytest.raises(RuntimeError, match="history is unavailable"):
        asyncio.run(read(numbers, Source()))
    shared = Source(*numbers.rows, {"suser_id": "7", "account_id": OTHER})
    with pytest.raises(RuntimeError, match="several accounts"):
        asyncio.run(read(shared, paid))


def test_gift_rollback_restores_everything(levels_installed, gift_installer, tmp_path):
    rollback = tmp_path / "gift-rollback.sql"
    levels_installed.execute(
        "INSERT INTO first_payment_guard(account_id,payment_ref,source) "
        f"VALUES ({literal(OTHER)},'legacy:1','backfill-etl');"
    )
    install(gift_installer, levels_installed, rollback, PAYERS)
    levels_installed.contract(start=GIFT_START, end=GIFT_END)
    grant_gifts(levels_installed)
    with pytest.raises(RuntimeError, match="already applied"):
        install(gift_installer, levels_installed, tmp_path / "second.sql", PAYERS)
    levels_installed.execute(rollback.read_text())
    assert digest(levels_installed, gift_installer.COMPUTE) == gift_installer.EXPECTED
    # Granted gifts keep their guard; of the payer rows only the installer's own go.
    assert {
        row["account_id"]
        for row in levels_installed.query("SELECT account_id FROM first_payment_guard")
    } == {ACCOUNT, OTHER}
    # A second installation proves that nothing was left behind and ids are not reused.
    install(gift_installer, levels_installed, tmp_path / "again.sql", PAYERS)
    assert levels_installed.query(
        "SELECT nextval('first_contract_gift_seq') AS id"
    ) == [{"id": 2}]


def test_points_screen_shows_the_cap_of_the_paying_level(gifts, monkeypatch):
    from db.queries import rewards

    gifts.execute(
        "ALTER TABLE _foreign_reference.loyalty_pool_config ADD COLUMN valid_from timestamptz;"
        "UPDATE _foreign_reference.qualification_levels_v4 SET action_cap=level_number*10;"
    )
    gifts.profile(qualification=4)
    confirmed_stage(gifts, 2)

    async def cap():
        fields = dict(part.split("=", 1) for part in shlex.split(gifts.dsn))
        async with asyncpg.create_pool(
            host=fields["host"],
            user=fields["user"],
            database=fields["dbname"],
            min_size=1,
        ) as pool:

            async def rewards_pool():
                return pool

            monkeypatch.setattr(rewards, "get_rewards_pool", rewards_pool)
            return await rewards.get_user_daily_cap(ACCOUNT)

    assert asyncio.run(cap()) == 200


# 063: one completed lesson is credited once.
LESSON = 6  # effective points of one lesson at Student stage 3


@pytest.fixture
def copies_installer(gifts, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "wp5_063", ROOT / "db/migrations/063_wp5_lesson_copies.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    gifts.execute(
        "INSERT INTO _foreign_reference.reward_rules SELECT gen_random_uuid(),event_type,"
        "'points',10,NULL,true,2,1,1,false,'2020-01-01',NULL,NULL"
        " FROM unnest(ARRAY['lesson_completed','task_submitted']) event_type;"
    )
    gifts.profile({"stage": 3})
    gifts.contract()
    monkeypatch.setattr(module, "EXPECTED", digest(gifts, module.COMPUTE))
    return module


@pytest.fixture
def lessons(gifts, copies_installer, tmp_path):
    install(copies_installer, gifts, tmp_path / "copies-rollback.sql")
    return gifts


def record_lesson(
    database,
    event_id,
    *,
    owner=ACCOUNT,
    occurred=OCCURRED,
    course="7",
    event_type="lesson_completed",
):
    payload = {"lesson_id": event_id} | (
        {} if course is None else {"course_id": course}
    )
    database.execute(
        "INSERT INTO _foreign_learning.domain_event"
        "(id,account_id,event_type,external_id,occurred_at,payload) VALUES "
        f"({event_id},{literal(owner)},{literal(event_type)},'lesson-{event_id}',"
        f"{literal(occurred)},{literal(payload)});"
    )


def credit_lessons(database, *event_ids, event_type="lesson_completed", owner=ACCOUNT):
    """Apply in the given order; return {event id: (points, original's id)}."""
    for event_id in event_ids:
        database.apply(event_id, event_type=event_type, owner=owner)
    return {
        row["event_id"]: (
            row["effective"],
            row["payload_snapshot"]["copy_of_event_id"],
        )
        for row in database.applied()
    }


def test_copies_were_paid_before_063(gifts, copies_installer):
    record_lesson(gifts, 1)
    record_lesson(gifts, 2)
    for event_id in (1, 2):
        gifts.apply(event_id, event_type="lesson_completed")
    assert [row["effective"] for row in gifts.applied()] == [LESSON, LESSON]


def test_copies_are_recorded_with_zero_and_replay_changes_nothing(lessons):
    for event_id in (1, 2, 3):
        record_lesson(lessons, event_id)
    expected = {1: (LESSON, None), 2: (0, 1), 3: (0, 1)}
    assert credit_lessons(lessons, 1, 2, 3) == expected
    assert credit_lessons(lessons, 3, 2, 1) == expected
    assert lessons.balances() == [{"points": LESSON, "earned_total": LESSON}]


def test_first_record_decides_whatever_the_order_of_crediting(lessons):
    record_lesson(lessons, 1)
    record_lesson(lessons, 2)
    assert credit_lessons(lessons, 2, 1) == {1: (LESSON, None), 2: (0, 1)}


def test_first_record_that_gets_its_owner_late_is_a_copy_of_the_credited_one(lessons):
    record_lesson(lessons, 1, owner=None)
    record_lesson(lessons, 2)
    assert credit_lessons(lessons, 2) == {2: (LESSON, None)}
    lessons.execute(
        f"UPDATE _foreign_learning.domain_event SET account_id={literal(ACCOUNT)} WHERE id=1;"
    )
    assert credit_lessons(lessons, 1) == {1: (0, 2), 2: (LESSON, None)}


def test_copy_of_a_lesson_credited_zero_is_not_paid_later(lessons):
    lessons.execute(
        "UPDATE _foreign_indicators.calculated_profile SET rcs_current='{\"stage\":1}';"
    )
    record_lesson(lessons, 1)
    assert credit_lessons(lessons, 1) == {1: (0, None)}
    lessons.execute(
        "UPDATE _foreign_indicators.calculated_profile SET rcs_current='{\"stage\":3}';"
    )
    record_lesson(lessons, 2)
    assert credit_lessons(lessons, 2) == {1: (0, None), 2: (0, 1)}


def test_copies_take_no_place_in_the_daily_limit(lessons):
    for event_id in (1, 2, 3):
        record_lesson(lessons, event_id)
    for event_id, minute in ((4, "05"), (5, "10")):
        record_lesson(lessons, event_id, occurred=f"2026-01-15T12:{minute}:00Z")
    record_lesson(lessons, 6)
    assert credit_lessons(lessons, 1, 2, 3, 4, 5, 6) == {
        1: (LESSON, None),
        2: (0, 1),
        3: (0, 1),
        4: (LESSON, None),
        5: (0, None),
        6: (0, 1),
    }
    reached = {
        row["event_id"]: row["payload_snapshot"]["max_per_day_reached"]
        for row in lessons.applied()
    }
    assert reached == {1: False, 2: False, 3: False, 4: False, 5: True, 6: False}


@pytest.mark.parametrize(
    "difference",
    [
        {"occurred": "2026-01-15T12:00:01Z"},
        {"course": "8"},
        {"course": None},
        {"owner": OTHER},
        {"event_type": "task_submitted"},
    ],
)
def test_other_records_do_not_make_a_lesson_a_copy(lessons, difference):
    record_lesson(lessons, 1, **difference)
    record_lesson(lessons, 2)
    assert credit_lessons(lessons, 2) == {2: (LESSON, None)}


def test_lessons_without_a_course_and_other_types_are_paid_as_before(lessons):
    for event_id in (1, 2):
        record_lesson(lessons, event_id, course=None)
    for event_id in (3, 4):
        record_lesson(lessons, event_id, event_type="task_submitted")
    # A lesson of the same course and moment must not make the tasks copies.
    record_lesson(lessons, 0)
    credit_lessons(lessons, 1, 2)
    result = credit_lessons(lessons, 3, 4, event_type="task_submitted")
    assert result == {event_id: (LESSON, None) for event_id in (1, 2, 3, 4)}


def test_copies_preflight_changes_nothing_and_rollback_restores(
    gifts, copies_installer, tmp_path
):
    before = digest(gifts, copies_installer.COMPUTE)
    install(copies_installer, gifts, None)
    assert digest(gifts, copies_installer.COMPUTE) == before
    rollback = tmp_path / "new-rollback.sql"
    install(copies_installer, gifts, rollback)
    assert digest(gifts, copies_installer.COMPUTE) != before
    with pytest.raises(RuntimeError, match="already applied"):
        install(copies_installer, gifts, tmp_path / "second.sql")
    gifts.execute(rollback.read_text())
    assert digest(gifts, copies_installer.COMPUTE) == before
    assert gifts.query(
        "SELECT has_schema_privilege('rewards_points_engine_owner','public','CREATE') AS can_create"
    ) == [{"can_create": False}]


def test_copies_installer_refuses_unknown_text_and_unreadable_events(
    gifts, copies_installer, tmp_path
):
    with pytest.raises(RuntimeError, match="exactly one"):
        copies_installer.patch_compute("BEGIN END")
    gifts.execute(
        "REVOKE SELECT ON _foreign_learning.domain_event FROM rewards_points_engine_owner;"
    )
    with pytest.raises(RuntimeError, match="cannot read the payload"):
        install(copies_installer, gifts, tmp_path / "new-rollback.sql")
    assert not (tmp_path / "new-rollback.sql").exists()
