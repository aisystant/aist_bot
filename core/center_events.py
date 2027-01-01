"""Write operator events to the Notification Center (Loki) instead of the pilot's chat."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time

import aiohttp

logger = logging.getLogger(__name__)

GITHUB_INSTALLATION_SOURCE = "github-installation"
_GITHUB_LOGIN = re.compile(r"[A-Za-z0-9-]{1,39}(?:\[bot\])?")
# The sender gives up after 10 s and two Center attempts take up to 8 s of it.
_LOGIN_TIMEOUT_SECONDS = 2

_INSTALLATION_ACTIONS = {
    "added": "добавление репозитория",
    "removed": "удаление репозитория",
    "deleted": "удаление установки",
    "suspend": "приостановка установки",
    "unsuspend": "возобновление установки",
}


async def push_center_event(source: str, event: dict) -> bool:
    """True only after the Center accepted the event. A retry uses the same Loki timestamp."""
    url = os.getenv("REINDEX_CENTER_LOKI_URL", "").strip().rstrip("/")
    user = os.getenv("REINDEX_CENTER_LOKI_USER", "").strip()
    token = os.getenv("REINDEX_CENTER_LOKI_TOKEN", "").strip()
    if not (url and user and token):
        logger.warning("Center credentials are incomplete, source=%s", source)
        return False
    url = url.removesuffix("/loki/api/v1/push") + "/loki/api/v1/push"
    payload = {
        "streams": [
            {
                "stream": {
                    "job": "notification-center",
                    "source": source,
                    "severity": "warning",
                    "needs_decision": "false",
                },
                "values": [
                    [str(time.time_ns()), json.dumps(event, ensure_ascii=False)]
                ],
            }
        ]
    }
    timeout = aiohttp.ClientTimeout(total=4)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for _attempt in range(2):
            try:
                async with session.post(
                    url, json=payload, auth=aiohttp.BasicAuth(user, token)
                ) as response:
                    if response.status in (200, 204):
                        return True
                    logger.warning(
                        "Center write refused, source=%s status=%s", source, response.status
                    )
                    if response.status < 500 and response.status != 429:
                        break
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                logger.warning(
                    "Center write failed, source=%s: %s", source, type(error).__name__
                )
    return False


async def fetch_github_login(github_user_id: object) -> str:
    """Public login of a GitHub account id; empty when it cannot be resolved."""
    if not str(github_user_id).isdecimal():
        return ""
    timeout = aiohttp.ClientTimeout(total=_LOGIN_TIMEOUT_SECONDS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"https://api.github.com/user/{github_user_id}",
                headers={"Accept": "application/vnd.github+json"},
            ) as response:
                if response.status != 200:
                    logger.warning("GitHub login lookup refused: %s", response.status)
                    return ""
                login = str((await response.json()).get("login") or "")
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
        logger.warning("GitHub login lookup failed: %s", type(error).__name__)
        return ""
    return login if _GITHUB_LOGIN.fullmatch(login) else ""


def render_installation_orphaned(body: dict, login: str) -> str:
    """Plain text of the event; the digest turns «Что делать» into a task for the agent."""
    installation_id = str(body.get("installation_id", "?"))[:40]
    github_user_id = body.get("github_user_id")
    if login:
        account = f"учётная запись GitHub {login}"
    elif github_user_id:
        account = f"номер учётной записи GitHub {str(github_user_id)[:40]}, имя узнать не удалось"
    else:
        account = "учётная запись GitHub неизвестна"
    action = _INSTALLATION_ACTIONS.get(body.get("action"), "изменение установки")
    text = (
        f"GitHub-установка {installation_id} не связана ни с одним пользователем "
        f"({account}). Событие: {action}."
    )
    if body.get("action") == "deleted":
        return f"{text} Установки больше нет, действие не нужно."
    return (
        f"⚠️ {text} Что делать: попросите агента найти владельца установки "
        "и подготовить ему просьбу подключить GitHub заново."
    )


async def write_installation_orphaned(body: dict, correlation_id: str) -> bool:
    login = await fetch_github_login(body.get("github_user_id"))
    return await push_center_event(
        GITHUB_INSTALLATION_SOURCE,
        {
            "schema_version": 1,
            "event": "notification",
            "title": "GitHub-установка без владельца",
            "detail": render_installation_orphaned(body, login),
            "correlation_id": correlation_id,
        },
    )
