"""Manual WP-5 follow-up; default is a read-only preflight.

One completed lesson is credited once (pilot decision 2026-12-29). The learning
platform stores a completion under the lesson number of every version of the course:
same account, course and moment, different external_id. compute_effective_amount_v4
credited each of them. Now a lesson_completed event is a copy when such a sibling
- has a smaller id: the first record decides, even if it was credited zero; or
- has already been credited: the first record can get its owner after the copy.
A copy is recorded with zero, names the sibling in payload_snapshot.copy_of_event_id
and does not take a place in the daily limit of lessons.

Earlier credits stay as they are. The deployed body is patched in place, because it
also carries WP-427 changes made outside this repository.

REWARDS_URL must be an owner connection to rewards. --apply requires a new
--rollback file outside the repository.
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
# sha256 of pg_get_functiondef() of the deployed body: 062 plus the WP-427 changes.
EXPECTED = "5f77145f98c4245b1434c8a540d7ad2392bd26e2e360eb8c13be00de035f81bf"
REPO_ROOT = Path(__file__).resolve().parents[2]

# (deployed text, its replacement); each text must occur exactly once.
PATCHES = (
    (
        "    v_occurred_at timestamptz;\n",
        (
            "    v_occurred_at timestamptz;\n"
            "    v_course_id text;\n"
            "    v_copy_of_event_id bigint;\n"
        ),
    ),
    (
        (
            "    SELECT external_id, occurred_at, account_id, event_type\n"
            "    INTO v_external_id, v_occurred_at, v_event_account, v_event_type\n"
        ),
        (
            "    SELECT external_id, occurred_at, account_id, event_type, payload->>'course_id'\n"
            "    INTO v_external_id, v_occurred_at, v_event_account, v_event_type, v_course_id\n"
        ),
    ),
    (
        "    IF v_rule_id IS NULL THEN\n        RETURN 0;\n    END IF;\n",
        """    IF v_rule_id IS NULL THEN
        RETURN 0;
    END IF;

    -- WP-5: one completion is stored under the lesson number of every course version.
    IF p_event_type = 'lesson_completed' THEN
        SELECT min(s.id) INTO v_copy_of_event_id
        FROM _foreign_learning.domain_event s
        WHERE s.account_id = p_account_id
          AND s.event_type = 'lesson_completed'
          AND s.occurred_at = v_occurred_at
          AND s.payload->>'course_id' = v_course_id
          AND s.id <> p_event_id
          AND (s.id < p_event_id OR EXISTS (
              SELECT 1 FROM public.applied_events a
              WHERE a.event_id = s.id AND a.effective > 0));
    END IF;
""",
    ),
    (
        "              AND event_type = p_event_type\n",
        (
            "              AND event_type = p_event_type\n"
            "              AND payload_snapshot->>'copy_of_event_id' IS NULL\n"
        ),
    ),
    (
        "            v_max_per_day_reached := v_today_count >= v_max_per_day;\n",
        (
            "            v_max_per_day_reached := v_copy_of_event_id IS NULL\n"
            "                AND v_today_count >= v_max_per_day;\n"
        ),
    ),
    (
        "    v_effective := ROUND(v_effective, 2);\n",
        (
            "    v_effective := ROUND(v_effective, 2);\n"
            "    IF v_copy_of_event_id IS NOT NULL THEN\n"
            "        v_effective := 0;\n"
            "    END IF;\n"
        ),
    ),
    (
        "                'daily_total_cap', v_daily_total_cap",
        (
            "                'copy_of_event_id', v_copy_of_event_id,\n"
            "                'daily_total_cap', v_daily_total_cap"
        ),
    ),
)

# PL/pgSQL finds a missing column or right only at the first call, so read one real
# event as the engine before installing.
SOURCE_SAMPLE = """
SELECT id, account_id, event_type, occurred_at, payload->>'course_id'
FROM _foreign_learning.domain_event LIMIT 1
"""


def patch_compute(definition):
    for old, new in PATCHES:
        if definition.count(old) != 1:
            raise RuntimeError(f"Expected exactly one {old.strip()!r}; review first")
        definition = definition.replace(old, new)
    return definition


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


async def require_source_access(conn):
    """Read an event as the engine; a refusal aborts the caller's transaction."""
    await conn.execute(f"SET LOCAL ROLE {ENGINE}")
    try:
        await conn.execute(SOURCE_SAMPLE)
    except asyncpg.InsufficientPrivilegeError:
        raise RuntimeError(
            "The engine cannot read the payload of learning events; nothing was changed"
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


def write_rollback(path, definition):
    path = Path(path).resolve()
    if path.is_relative_to(REPO_ROOT):
        raise RuntimeError("Rollback must be outside the repository")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(f"BEGIN;\n{as_engine(definition.strip() + ';')}COMMIT;\n")


async def migrate(conn, rollback):
    """Preflight when rollback is None, otherwise save it and replace the function."""
    async with conn.transaction(readonly=rollback is None):
        await conn.execute("SET LOCAL statement_timeout='45s'")
        if rollback is not None:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('wp5:f80:migration',0))"
            )
        definition = await read_baseline(conn)
        patched = patch_compute(definition)
        await require_source_access(conn)
        if rollback is None:
            print("Baseline verified; no changes made.")
            return
        attributes = await read_attributes(conn)
        write_rollback(rollback, definition)
        await conn.execute(as_engine(f"{patched};"))
        if await read_attributes(conn) != attributes:
            raise RuntimeError(
                "Function owner, grants or settings changed unexpectedly"
            )
    print("Function replaced; earlier credits were not changed.")


async def run(rollback):
    dsn = os.environ.get("REWARDS_URL")
    if not dsn:
        raise RuntimeError("REWARDS_URL is required")
    conn = await asyncpg.connect(dsn, statement_cache_size=0, command_timeout=60)
    try:
        if await conn.fetchval("SELECT current_database()") != "rewards":
            raise RuntimeError("REWARDS_URL must point to the rewards database")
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
