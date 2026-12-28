"""Manual WP-5 F80 follow-up; default is a read-only preflight.

The first-payment gift is exactly the amount of its rule (pilot decision 2026-12-28):
- apply_first_contract_gifts_v1() grants it by the first paid subscription contract,
  because contracts of the learning platform never produce a payment_received event;
- the payment_received path of compute_effective_amount_v4 pays the fixed amount too,
  without the qualification multiplier and caps;
- points_level_v1() gives readers the scale row that pays an account;
- people who paid for a subscription before the contract table existed get a
  first_payment_guard row without points, so a returning payer is not a first one.
  The WP-266 backfill missed them: their payments carry only the learning platform
  number, which is matched here to the account.

This script grants nothing. The projection worker calls the function only once its
FIRST_CONTRACT_GIFT_SINCE variable is set.

Prerequisite in the subscription database: the foreign reader of 052 also needs
the payment reference of a contract (052 grants it on a new setup):
  GRANT SELECT (activating_payment_ref) ON public.contract
   TO rewards_subscription_fdw_reader;

REWARDS_URL must be an owner connection to rewards; PERSONA_URL and
PAYMENT_REGISTRY_URL are only read. --apply requires a new --rollback file outside
the repository.
"""

import argparse
import asyncio
import hashlib
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg

ENGINE = "rewards_points_engine_owner"
COMPUTE = "public.compute_effective_amount_v4(uuid,bigint,text,jsonb,timestamptz)"
# sha256 of pg_get_functiondef() of the body deployed by 061.
EXPECTED = "ad3b2567683066afad937467b07a3b1748bd68122cd20fed25e833ac15d8ab78"
FIXED_BRANCH = "    IF p_event_type = 'referral_attributed' THEN\n"
FIXED_BRANCH_WITH_GIFT = (
    "    IF p_event_type IN ('referral_attributed', 'first_payment_detected') THEN\n"
)
NEW_FUNCTIONS = (
    "public.apply_first_contract_gifts_v1(timestamptz,integer)",
    "public.first_contract_gift_candidates_v1(timestamptz)",
    "public.points_level_v1(uuid)",
)
SQL_FILE = Path(__file__).with_suffix(".sql")
REPO_ROOT = Path(__file__).resolve().parents[2]

# Read before installing, because PL/pgSQL finds a missing column only at the first call.
REQUIRED_COLUMNS = """
SELECT c.account_id, c.contract_id, c.valid_from, c.activating_payment_ref, c.status,
 r.rule_id, r.amount, r.match_condition,
 g.payment_ref, g.occurred_at, g.legacy_id, g.source, g.created_at,
 a.external_id, a.bonuses_eligible, b.earned_total, b.last_event_id, l.use_v4_formula
FROM _foreign_subscription.contract c, _foreign_reference.reward_rules r,
 public.first_payment_guard g, public.applied_events a, public.point_balances b,
 _foreign_reference.loyalty_pool_config l
WHERE FALSE
"""
# Read a real row as the engine: its foreign reader has fewer rights than the owner's,
# and a query that returns nothing never reaches the other database.
CONTRACT_SAMPLE = """
SELECT contract_id, account_id, valid_from, status, activating_payment_ref
FROM _foreign_subscription.contract LIMIT 1
"""
ACCOUNT_NUMBERS = """
SELECT account_id, traits->>'aisystant_suser_id' AS suser_id
FROM public.ory_identity WHERE traits->>'aisystant_suser_id' IS NOT NULL
"""
FIRST_PAYMENTS = """
SELECT DISTINCT ON (suser_id) suser_id::text AS suser_id, id, "timestamp" AS paid_at
FROM public.finance_payments
WHERE purpose = 'SUBSCRIPTION' AND success AND amount > 0
 AND "timestamp" < '2026-06-01T00:00:00Z'
ORDER BY suser_id, "timestamp", id
"""
# The same row shape as the WP-266 backfill of learning platform payers.
GUARD_EARLIER_PAYERS = """
INSERT INTO public.first_payment_guard
 (account_id, payment_ref, occurred_at, legacy_id, source)
SELECT account_id, 'legacy:' || legacy_id, paid_at, legacy_id, 'backfill-etl'
FROM unnest($1::uuid[], $2::bigint[], $3::timestamptz[]) AS p(account_id, legacy_id, paid_at)
ON CONFLICT (account_id) DO NOTHING
RETURNING account_id
"""

OWNER_SETUP = f"""
CREATE SEQUENCE IF NOT EXISTS public.first_contract_gift_seq;
GRANT USAGE ON SEQUENCE public.first_contract_gift_seq TO {ENGINE};
GRANT SELECT ON public.first_payment_guard TO {ENGINE};
GRANT INSERT (account_id, payment_ref, occurred_at, source)
 ON public.first_payment_guard TO {ENGINE};
"""


def patch_compute(definition):
    if definition.count(FIXED_BRANCH) != 1:
        raise RuntimeError("Expected exactly one fixed amount branch; review first")
    return definition.replace(FIXED_BRANCH, FIXED_BRANCH_WITH_GIFT)


async def read_baseline(conn):
    """Refuse to overwrite concurrent or unreviewed changes."""
    definition = await conn.fetchval(
        "SELECT pg_get_functiondef($1::regprocedure)", COMPUTE
    )
    if hashlib.sha256(definition.strip().encode()).hexdigest() != EXPECTED:
        raise RuntimeError(
            "Function changed or migration already applied; review first"
        )
    if await conn.fetchval("SELECT has_schema_privilege($1,'public','CREATE')", ENGINE):
        raise RuntimeError("Engine unexpectedly has CREATE on public; review first")
    return definition


async def require_contract_access(conn):
    """Read a contract as the engine; a refusal aborts the caller's transaction."""
    await conn.execute(f"SET LOCAL ROLE {ENGINE}")
    try:
        await conn.execute(CONTRACT_SAMPLE)
    except asyncpg.InsufficientPrivilegeError:
        raise RuntimeError(
            "The engine cannot read contract.activating_payment_ref; grant it to"
            " rewards_subscription_fdw_reader first, nothing was changed"
        ) from None
    await conn.execute("RESET ROLE")


async def read_attributes(conn):
    """Owner, grants and settings, which replacing the body must not change."""
    return await conn.fetchrow(
        "SELECT proowner, proacl::text AS acl, proconfig, prosecdef, provolatile"
        " FROM pg_proc WHERE oid=$1::regprocedure",
        COMPUTE,
    )


def as_engine(sql):
    """Run as the function owner, without retaining schema CREATE rights."""
    return f"""GRANT CREATE ON SCHEMA public TO {ENGINE};
SET LOCAL ROLE {ENGINE};
{sql}
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM {ENGINE};
"""


async def read_earlier_payers(persona, registry):
    """(account, payment id, time) of the first subscription payment on the platform."""
    numbers = await persona.fetch(ACCOUNT_NUMBERS)
    accounts = {row["suser_id"]: row["account_id"] for row in numbers}
    if len(accounts) != len(numbers):
        raise RuntimeError(
            "A platform number belongs to several accounts; review first"
        )
    payers = [
        (accounts[row["suser_id"]], row["id"], row["paid_at"])
        for row in await registry.fetch(FIRST_PAYMENTS)
        if row["suser_id"] in accounts
    ]
    if not payers:
        raise RuntimeError(
            "No earlier payers found; the payment history is unavailable"
        )
    return payers


def write_rollback(path, definition, installed_at):
    path = Path(path).resolve()
    if path.is_relative_to(REPO_ROOT):
        raise RuntimeError("Rollback must be outside the repository")
    drops = "\n".join(f"DROP FUNCTION {signature};" for signature in NEW_FUNCTIONS)
    restore = as_engine(f"{definition.strip()};\n{drops}")
    # Only constants of this file and a timestamp read from the database are inserted.
    sql = f"""BEGIN;
{restore}DELETE FROM public.first_payment_guard
 WHERE source='backfill-etl' AND created_at='{installed_at.isoformat()}';
-- The sequence stays: a second installation must not reuse the ids of granted gifts.
REVOKE USAGE ON SEQUENCE public.first_contract_gift_seq FROM {ENGINE};
REVOKE SELECT ON public.first_payment_guard FROM {ENGINE};
REVOKE INSERT (account_id, payment_ref, occurred_at, source)
 ON public.first_payment_guard FROM {ENGINE};
COMMIT;
"""  # nosec B608
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(sql)


async def grant_owner_execute(conn):
    """The bot and the preview connect as the database owner, not as the engine."""
    owner = await conn.fetchval("SELECT quote_ident(current_user)")
    return "\n".join(
        f"GRANT EXECUTE ON FUNCTION {signature} TO {owner};"
        for signature in NEW_FUNCTIONS
    )


async def migrate(conn, rollback, payers):
    """Preflight when rollback is None, otherwise save it and install the functions."""
    async with conn.transaction(readonly=rollback is None):
        await conn.execute("SET LOCAL statement_timeout='45s'")
        if rollback is not None:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('wp5:f80:migration',0))"
            )
        definition = await read_baseline(conn)
        patched = patch_compute(definition)
        await conn.execute(REQUIRED_COLUMNS)
        await require_contract_access(conn)
        if rollback is None:
            print(f"Baseline verified, {len(payers)} earlier payers; no changes made.")
            return
        attributes = await read_attributes(conn)
        write_rollback(rollback, definition, await conn.fetchval("SELECT now()"))
        await conn.execute(OWNER_SETUP)
        owner_execute = await grant_owner_execute(conn)
        await conn.execute(
            as_engine(f"{patched};\n{SQL_FILE.read_text()}\n{owner_execute}")
        )
        if await read_attributes(conn) != attributes:
            raise RuntimeError(
                "Function owner, grants or settings changed unexpectedly"
            )
        guarded = await conn.fetch(GUARD_EARLIER_PAYERS, *zip(*payers, strict=True))
    print(
        f"Functions installed, {len(guarded)} earlier payers marked; no gifts granted."
    )


@asynccontextmanager
async def database(variable, name, **settings):
    dsn = os.environ.get(variable)
    if not dsn:
        raise RuntimeError(f"{variable} is required")
    conn = await asyncpg.connect(
        dsn, statement_cache_size=0, command_timeout=60, server_settings=settings
    )
    try:
        if await conn.fetchval("SELECT current_database()") != name:
            raise RuntimeError(f"{variable} must point to the {name} database")
        yield conn
    finally:
        await conn.close()


async def run(rollback):
    read_only = {"default_transaction_read_only": "on"}
    async with (
        database("PERSONA_URL", "persona", **read_only) as persona,
        database("PAYMENT_REGISTRY_URL", "payment_registry", **read_only) as registry,
    ):
        payers = await read_earlier_payers(persona, registry)
    async with database("REWARDS_URL", "rewards") as conn:
        await migrate(conn, rollback, payers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--rollback", help="new file outside repository, required for --apply"
    )
    args = parser.parse_args()
    if args.apply != bool(args.rollback):
        parser.error("--apply and --rollback go together")
    try:
        asyncio.run(run(args.rollback))
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as exc:  # noqa: BLE001 - driver errors can expose the DSN
        print(
            f"Migration failed ({type(exc).__name__}); inspect database state before retrying.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
