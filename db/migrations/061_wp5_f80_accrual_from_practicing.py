"""Manual WP-5 F80 follow-up; default is a read-only preflight.

Points start at Uchenik, stage 2 "Practicing" (pilot decision 2026-12-28):
- below level 5 the student stage decides, for levels 1-3 exactly as for Uchenik.
  Numbers 1-3 used to select the multipliers of stages 1-3 (0, 0.4, 0.6), so a
  first-year student was paid as "Systematic". Without stage evidence it is zero;
- a level missing from the profile is read from the learning platform journal.

The deployed compute_effective_amount_v4 also carries WP-427 changes made outside
this repository, so its reviewed body is patched in place, not replaced by a copy.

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

ENGINE = "rewards_points_engine_owner"
COMPUTE = "public.compute_effective_amount_v4(uuid,bigint,text,jsonb,timestamptz)"
LOOKUP = "public._lookup_qualification_level(uuid)"
# sha256 of pg_get_functiondef() of the bodies deployed on 2026-12-28.
EXPECTED = {
    COMPUTE: "2e8abaa9fb216378f574d5c0ecdc2b6af28c7b3cb944eaf8324d9eabb5a5140e",
    LOOKUP: "85aee6d3ae300859f5940c62bf97d8a0978e284e923031ff9761a4a786e75927",
}
# (deployed text, replacement); each deployed text must occur exactly once.
PATCHES = (
    (
        "    IF v_level IS NULL OR v_level = 4 OR v_level NOT BETWEEN 1 AND 11 THEN\n",
        (
            "    -- Below level 5 the stage decides: points start at stage 2, Practicing.\n"
            "    IF v_level IS NULL OR v_level NOT BETWEEN 5 AND 11 THEN\n"
        ),
    ),
    (
        (
            "    IF v_level BETWEEN 1 AND 3 THEN\n"
            "        v_level := v_level;\n"
            "    ELSIF v_level = 4 THEN\n"
        ),
        "    IF v_level BETWEEN 1 AND 4 THEN\n",
    ),
)
SQL_FILE = Path(__file__).with_suffix(".sql")
REPO_ROOT = Path(__file__).resolve().parents[2]


def patch_compute(definition):
    for deployed, replacement in PATCHES:
        if definition.count(deployed) != 1:
            raise RuntimeError("Expected exactly one level mapping block; review first")
        definition = definition.replace(deployed, replacement)
    return definition


async def read_baseline(conn):
    """Refuse to overwrite concurrent or unreviewed changes to either function."""
    result = {}
    for signature, expected in EXPECTED.items():
        definition = await conn.fetchval(
            "SELECT pg_get_functiondef($1::regprocedure)", signature
        )
        actual = hashlib.sha256(definition.strip().encode()).hexdigest()
        if actual != expected:
            raise RuntimeError(
                f"Function changed or migration already applied: {signature}; review first"
            )
        result[signature] = definition
    return result


async def read_attributes(conn):
    """Owner, grants and settings, which replacing a body must not change."""
    return [
        await conn.fetchrow(
            "SELECT proowner, proacl::text AS acl, proconfig, prosecdef, provolatile"
            " FROM pg_proc WHERE oid=$1::regprocedure",
            signature,
        )
        for signature in EXPECTED
    ]


async def check_zero_row(conn):
    """Stage 1 and missing stage evidence rely on row 1 of the scale paying nothing."""
    multiplier = await conn.fetchval(
        "SELECT qual_mult FROM _foreign_reference.qualification_levels_v4 WHERE level_number=1"
    )
    if multiplier != 0:
        raise RuntimeError("Level 1 of the unified scale is not zero; review first")


def write_rollback(path, baseline):
    path = Path(path).resolve()
    if path.is_relative_to(REPO_ROOT):
        raise RuntimeError("Rollback must be outside the repository")
    sql = f"""BEGIN;
{baseline[LOOKUP].strip()};
GRANT CREATE ON SCHEMA public TO {ENGINE};
SET LOCAL ROLE {ENGINE};
{baseline[COMPUTE].strip()};
RESET ROLE;
REVOKE CREATE ON SCHEMA public FROM {ENGINE};
COMMIT;
"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(sql)


async def replace_compute(conn, definition):
    """Replace compute as its owner, without retaining schema CREATE rights."""
    if await conn.fetchval("SELECT has_schema_privilege($1,'public','CREATE')", ENGINE):
        raise RuntimeError("Engine unexpectedly has CREATE on public; review first")
    await conn.execute(f"GRANT CREATE ON SCHEMA public TO {ENGINE}")
    await conn.execute(f"SET LOCAL ROLE {ENGINE}")
    await conn.execute(definition)
    await conn.execute("RESET ROLE")
    await conn.execute(f"REVOKE CREATE ON SCHEMA public FROM {ENGINE}")


async def migrate(conn, rollback):
    """Preflight when rollback is None, otherwise save it and replace the functions."""
    async with conn.transaction(readonly=rollback is None):
        await conn.execute("SET LOCAL statement_timeout='45s'")
        if rollback is not None:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('wp5:f80:migration',0))"
            )
        baseline = await read_baseline(conn)
        patched = patch_compute(baseline[COMPUTE])
        await check_zero_row(conn)
        if rollback is None:
            print("Baseline verified; no changes made.")
            return
        attributes = await read_attributes(conn)
        write_rollback(rollback, baseline)
        await conn.execute(SQL_FILE.read_text())
        await replace_compute(conn, patched)
        if await read_attributes(conn) != attributes:
            raise RuntimeError(
                "Function owner, grants or settings changed unexpectedly"
            )
    print("Functions replaced; no accruals were run.")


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
