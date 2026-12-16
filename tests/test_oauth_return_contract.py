"""Contract of the six OAuth return addresses of the bot (WP-262 F3b, before the connection service).

Linear, digital twin, GitHub, Google Calendar, WakaTime and Ory all come back to the bot with
`code` and `state` (or an `error`). When the logic moves to the connection service, these
observable rules must stay the same, so they are pinned here once for all six returns:

1. A provider error is a 400 and nothing else happens (the state is not read, no code is
   exchanged), and the provider's text never reaches the page as markup (absent or escaped).
2. A missing or empty `code` or `state` is a 400 and nothing else happens.
3. An unknown or expired `state` is a 400 and no code is exchanged.
4. A failed code exchange is a 500 page that shows neither the code nor the state.
5. The exchange gets the person from the validated state, never from other query parameters.

This is a characterisation of today's behaviour, not a wish list: a failing case here means the
behaviour changed, and the change has to be a decision.
"""

from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp.test_utils import make_mocked_request

import oauth_server

PERSON = 4242
CODE = "code-SECRET-123"
STATE = "state-SECRET-456"
PROVIDER_TEXT = "<script>alert('provider')</script>"


@dataclass(frozen=True)
class Return:
    name: str
    handler: str
    client: str
    async_validate: bool
    # How the exchange is called once the state is valid: (code, state, person) as used by the handler.
    exchange_args: tuple[str, ...]


RETURNS = [
    Return("linear", "linear_callback_handler", "linear_oauth", True, ("code", "person")),
    Return("twin", "twin_callback_handler", "digital_twin", False, ("code", "state")),
    Return("github", "github_callback_handler", "github_oauth", True, ("code", "person")),
    Return(
        "google-calendar",
        "google_calendar_callback_handler",
        "google_calendar_oauth",
        False,
        ("code", "state", "person"),
    ),
    Return("wakatime", "wakatime_callback_handler", "wakatime_oauth", True, ("code", "person")),
    Return("ory", "ory_callback_handler", "ory_oauth", True, ("code", "person")),
]
IDS = [r.name for r in RETURNS]


def _request(query: str):
    return make_mocked_request("GET", f"/auth/callback?{query}")


def _wire(ret: Return, validated: Any, exchanged: Any):
    """Replace the two outgoing calls of a return; give back the two spies."""
    client = getattr(oauth_server, ret.client)
    validate = (AsyncMock if ret.async_validate else MagicMock)(return_value=validated)
    exchange = AsyncMock(return_value=exchanged)
    return (
        patch.object(client, "validate_state", validate),
        patch.object(client, "exchange_code", exchange),
        validate,
        exchange,
    )


async def _call(ret: Return, query: str, validated: Any = PERSON, exchanged: Any = None):
    patch_validate, patch_exchange, validate, exchange = _wire(ret, validated, exchanged)
    with patch_validate, patch_exchange:
        response = await getattr(oauth_server, ret.handler)(_request(query))
    return response, validate, exchange


@pytest.mark.parametrize("ret", RETURNS, ids=IDS)
async def test_a_provider_error_is_a_400_and_nothing_else_happens(ret: Return) -> None:
    response, validate, exchange = await _call(
        ret, f"error=access_denied&error_description={PROVIDER_TEXT}&state={STATE}&code={CODE}"
    )
    assert response.status == 400
    validate.assert_not_called()
    exchange.assert_not_called()
    assert PROVIDER_TEXT not in response.text
    assert "<script" not in response.text
    assert "access_denied" not in response.text
    assert CODE not in response.text
    assert STATE not in response.text


@pytest.mark.parametrize("ret", RETURNS, ids=IDS)
@pytest.mark.parametrize(
    "query",
    ["", f"state={STATE}", f"code={CODE}", f"code=&state={STATE}", f"code={CODE}&state="],
    ids=["nothing", "no-code", "no-state", "empty-code", "empty-state"],
)
async def test_a_missing_or_empty_code_or_state_is_a_400(ret: Return, query: str) -> None:
    response, validate, exchange = await _call(ret, query)
    assert response.status == 400
    validate.assert_not_called()
    exchange.assert_not_called()


@pytest.mark.parametrize("ret", RETURNS, ids=IDS)
@pytest.mark.parametrize("unknown", [None, 0], ids=["none", "zero"])
async def test_an_unknown_state_is_a_400_and_no_code_is_exchanged(ret: Return, unknown: Any) -> None:
    response, validate, exchange = await _call(ret, f"code={CODE}&state={STATE}", validated=unknown)
    assert response.status == 400
    validate.assert_called_once_with(STATE)
    exchange.assert_not_called()
    assert CODE not in response.text
    assert STATE not in response.text


@pytest.mark.parametrize("ret", RETURNS, ids=IDS)
async def test_a_failed_exchange_is_a_500_that_hides_the_code_and_the_state(ret: Return) -> None:
    response, validate, exchange = await _call(ret, f"code={CODE}&state={STATE}", exchanged=None)
    assert response.status == 500
    validate.assert_called_once_with(STATE)
    exchange.assert_awaited_once()
    assert CODE not in response.text
    assert STATE not in response.text


@pytest.mark.parametrize("ret", RETURNS, ids=IDS)
async def test_the_exchange_gets_the_person_from_the_validated_state_only(ret: Return) -> None:
    other = 999
    query = f"code={CODE}&state={STATE}&user_id={other}&telegram_user_id={other}&chat_id={other}"
    _, validate, exchange = await _call(ret, query, exchanged=None)
    available = {"code": CODE, "state": STATE, "person": PERSON}
    expected = tuple(available[name] for name in ret.exchange_args)
    exchange.assert_awaited_once_with(*expected)
    assert other not in exchange.await_args.args
    assert str(other) not in exchange.await_args.args
