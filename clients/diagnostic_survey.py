"""The diagnostic survey for a person without an Aisystant account (WP-602).

learning-context-service answers with the next question or the result for the answers in the request;
it stores and logs nothing, so the call needs no token. Signed-in people go through the gateway
(clients/gateway_mcp.py, diagnostic_step).
"""
from __future__ import annotations

import logging
import os

import aiohttp

logger = logging.getLogger(__name__)

LEARNING_CONTEXT_URL = os.getenv(
    "LEARNING_CONTEXT_URL", "https://learning-context-service-production.up.railway.app"
).rstrip("/")
TIMEOUT_SECONDS = 10


async def anonymous_step(answers: dict[str, int]) -> dict | None:
    """The next screen {kind, show, question?, options?, outcome?}; None when the platform did not answer."""
    url = f"{LEARNING_CONTEXT_URL}/public/diagnostic-step"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)) as session:
            async with session.post(url, json={"answers": answers}) as response:
                if response.status != 200:
                    logger.warning("[diagnostic_survey] step refused: HTTP %s", response.status)
                    return None
                return await response.json()
    except (aiohttp.ClientError, TimeoutError) as error:
        logger.warning("[diagnostic_survey] step failed: %s", type(error).__name__)
        return None
