"""Deliver meeting events to the automations registered in the config file."""

import asyncio
import logging

import httpx

from .config import Subscription

log = logging.getLogger(__name__)
IDEMPOTENCY_MAX_CHARS = 200  # the custom-webhook gateway rejects longer keys


async def deliver(
    client: httpx.AsyncClient,
    subscription: Subscription,
    payload: dict,
    idempotency_key: str,
    *,
    attempts: int = 6,
    backoff: float = 2.0,
) -> bool:
    """POST until the automation accepts it. The idempotency key makes a retry after a lost
    response safe: the automation runs once."""
    headers = {
        "Authorization": f"Bearer {subscription.key}",
        "X-Idempotency-Key": idempotency_key[:IDEMPOTENCY_MAX_CHARS],
    }
    for attempt in range(attempts):
        try:
            response = await client.post(subscription.url, json=payload, headers=headers)
        except httpx.HTTPError as error:
            log.warning("webhook %s failed: %r", subscription.url, error)
        else:
            if response.is_success:
                return True
            log.warning("webhook %s returned %s", subscription.url, response.status_code)
            if response.status_code < 500 and response.status_code not in (408, 429):
                return False
        if attempt + 1 < attempts:
            await asyncio.sleep(backoff * 2**attempt)
    return False


async def publish(
    client: httpx.AsyncClient, subscriptions: list[Subscription], payload: dict, key: str
) -> list[bool]:
    return await asyncio.gather(*(deliver(client, s, payload, key) for s in subscriptions))
