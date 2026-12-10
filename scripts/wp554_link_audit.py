#!/usr/bin/env python3
"""Read-only audit of "account <-> Telegram" consistency (WP-554 F17).

B = public.users.ory_id (bot DB), C = persona.ory_identity.telegram_id (persona DB, the source of truth).
Prints counts only, never ids or e-mails:

  (i)   B(T)=X and C(X)=T                     consistent
  (ii)  B(T)=X and C(X)!=T or empty           stale index, must be 0
        (ii*) persona has no row for X yet, split by a login proof in T (T's Ory tokens are for X,
              or have no recorded account, which counts as proof for T's B):
              with proof    — reported, allowed: sync_login_link keeps such B until persona knows X
              without proof — failure: sync_login_link clears such B
  (iii) C(X)=T and B(T) empty                 unfinished, allowed (the next read of T fills B)
  (iv)  C(X)=T and B(T)=Y!=X                  conflict, must be 0

Exit code 1 when (ii), (ii*) without proof or (iv) is above zero. Uses the bot's pools
(DATABASE_URL, PERSONA_URL, SECRETS_URL for the token store; token values are never read).

Usage:
    DATABASE_URL=... PERSONA_URL=... python3 scripts/wp554_link_audit.py
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@dataclass(frozen=True)
class AuditCounts:
    consistent: int
    stale: int
    unknown_with_proof: int
    unknown_without_proof: int
    unfinished: int
    conflict: int

    @property
    def failed(self) -> bool:
        return self.stale > 0 or self.unknown_without_proof > 0 or self.conflict > 0


def classify(
    b_by_chat: dict[int, str],
    c_by_chat: dict[int, str],
    persona_accounts: set[str],
    token_by_chat: dict[int, Optional[str]],
) -> AuditCounts:
    """b_by_chat: T -> X from B; c_by_chat: T -> X from C; persona_accounts: accounts persona has rows for;
    token_by_chat: chats holding Ory tokens -> the tokens' account (None when not recorded)."""
    c_by_account = {account: chat for chat, account in c_by_chat.items()}
    consistent = stale = with_proof = without_proof = 0
    for chat, account in b_by_chat.items():
        if c_by_account.get(account) == chat:
            consistent += 1
        elif account in persona_accounts:
            stale += 1
        elif chat in token_by_chat and token_by_chat[chat] in (None, account):
            with_proof += 1
        else:
            without_proof += 1
    unfinished = sum(1 for chat in c_by_chat if chat not in b_by_chat)
    conflict = sum(1 for chat, account in c_by_chat.items() if b_by_chat.get(chat) not in (None, account))
    return AuditCounts(consistent, stale, with_proof, without_proof, unfinished, conflict)


async def load() -> tuple[dict[int, str], dict[int, str], set[str], dict[int, Optional[str]]]:
    from db.connection import get_persona_pool, get_pool, get_secrets_pool

    bot_pool = await get_pool()
    async with bot_pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            b_rows = await conn.fetch(
                "SELECT telegram_id, ory_id::text AS account FROM public.users WHERE ory_id IS NOT NULL"
            )
    b_by_chat = {row["telegram_id"]: row["account"] for row in b_rows}

    persona_pool = await get_persona_pool()
    async with persona_pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            c_rows = await conn.fetch(
                "SELECT telegram_id, account_id::text AS account FROM public.ory_identity "
                "WHERE telegram_id IS NOT NULL"
            )
            known = await conn.fetch(
                "SELECT account_id::text AS account FROM public.ory_identity WHERE account_id = ANY($1::uuid[])",
                list(set(b_by_chat.values())),
            )
    c_by_chat = {row["telegram_id"]: row["account"] for row in c_rows}

    secrets_pool = await get_secrets_pool()
    async with secrets_pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            t_rows = await conn.fetch(
                "SELECT chat_id, ory_id::text AS account FROM public.ory_tokens "
                "WHERE refresh_token IS NOT NULL AND length(refresh_token) > 0"
            )
    token_by_chat = {row["chat_id"]: row["account"] for row in t_rows}
    return b_by_chat, c_by_chat, {row["account"] for row in known}, token_by_chat


def report(counts: AuditCounts) -> str:
    return "\n".join([
        f"(i)   consistent B=C:                 {counts.consistent}",
        f"(ii)  stale B (must be 0):            {counts.stale}",
        f"(ii*) persona row missing, login proof (allowed):    {counts.unknown_with_proof}",
        f"(ii*) persona row missing, no login proof (must be 0): {counts.unknown_without_proof}",
        f"(iii) unfinished, B empty (allowed):  {counts.unfinished}",
        f"(iv)  conflict B!=C (must be 0):      {counts.conflict}",
        "RESULT: " + ("FAIL" if counts.failed else "OK"),
    ])


async def main() -> int:
    counts = classify(*await load())
    print(report(counts))
    return 1 if counts.failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
