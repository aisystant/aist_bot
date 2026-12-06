"""Migration 057 drops ory_login_links only when it exists (WP-578 F29, variant G)."""

import asyncio
import importlib

migration = importlib.import_module("db.migrations.057_wp578_drop_ory_login_links")


class _Conn:
    def __init__(self, exists: bool):
        self.exists = exists
        self.executed: list[str] = []

    async def fetchval(self, sql):
        assert "information_schema.tables" in sql and "'ory_login_links'" in sql
        return self.exists

    async def execute(self, sql):
        self.executed.append(sql)


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


def test_existing_table_is_dropped():
    conn = _Conn(exists=True)

    dropped = asyncio.run(migration.migrate_if_needed(_Pool(conn)))

    assert dropped is True
    assert conn.executed == ["DROP TABLE IF EXISTS public.ory_login_links"]


def test_absent_table_sends_no_ddl():
    conn = _Conn(exists=False)

    dropped = asyncio.run(migration.migrate_if_needed(_Pool(conn)))

    assert dropped is False
    assert conn.executed == []
