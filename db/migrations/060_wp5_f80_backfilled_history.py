"""Manual WP-5 F80 follow-up; default is a read-only preflight.

Replaces only public._wp5_subscription_evidence. On 2026-12-26 the contract sync
started writing contract_event and backfilled a 'created' snapshot, dated at the
backfill, for contracts that were already running. Every earlier action then
raised "subscription history is insufficient" and the rewards queue stalled for
all accounts. The new body reads the interval of that first 'created' snapshot.

REWARDS_URL must be an owner connection to rewards. --apply requires a new
--rollback file outside the repository. No accrual is run by this script.
"""

import argparse
import asyncio
import hashlib
import os
import sys
from pathlib import Path

import asyncpg

FUNCTION = "public._wp5_subscription_evidence(uuid,timestamptz)"
# sha256 of pg_get_functiondef() of the body installed by 052_wp5_f80.sql.
EXPECTED = "5d1f22dbeae178ce635d3330ba381cc396dd3a62479efaf7c33ed923ea89ac52"
SQL_FILE = Path(__file__).with_suffix(".sql")
REPO_ROOT = Path(__file__).resolve().parents[2]


async def read_baseline(conn):
    """Refuse to overwrite concurrent or unreviewed changes to the function."""
    definition = await conn.fetchval(
        "SELECT pg_get_functiondef($1::regprocedure)", FUNCTION
    )
    actual = hashlib.sha256(definition.strip().encode()).hexdigest()
    if actual != EXPECTED:
        raise RuntimeError(
            f"Function changed or migration already applied: {FUNCTION}; review first"
        )
    return definition


async def read_ownership(conn):
    return await conn.fetchrow(
        "SELECT proowner, proacl::text AS acl FROM pg_proc WHERE oid=$1::regprocedure",
        FUNCTION,
    )


def write_rollback(path, definition):
    path = Path(path).resolve()
    if path.is_relative_to(REPO_ROOT):
        raise RuntimeError("Rollback must be outside the repository")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(f"BEGIN;\n{definition.strip()};\nCOMMIT;\n")


async def migrate(conn, rollback):
    """Preflight when rollback is None, otherwise save it and replace the function."""
    async with conn.transaction(readonly=rollback is None):
        await conn.execute("SET LOCAL statement_timeout='45s'")
        if rollback is not None:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('wp5:f80:migration',0))"
            )
        baseline = await read_baseline(conn)
        if rollback is None:
            print("Baseline verified; no changes made.")
            return
        ownership = await read_ownership(conn)
        write_rollback(rollback, baseline)
        await conn.execute(SQL_FILE.read_text())
        if await read_ownership(conn) != ownership:
            raise RuntimeError("Function owner or grants changed unexpectedly")
    print("Function replaced; no accruals were run.")


async def run(rollback):
    dsn = os.environ.get("REWARDS_URL")
    if not dsn:
        raise RuntimeError("REWARDS_URL is required")
    conn = await asyncpg.connect(dsn, statement_cache_size=0, command_timeout=60)
    try:
        if await conn.fetchval("SELECT current_database()") != "rewards":
            raise RuntimeError("Expected rewards database")
        await migrate(conn, rollback)
    finally:
        await conn.close()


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
