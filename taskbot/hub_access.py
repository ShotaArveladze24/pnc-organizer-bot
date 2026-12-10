"""People allowed by Pineapple Hub.

Behind Pineapple Hub (HUB_SECRET set) the hub's Admin menu (Admin → Access) decides who may use the bot:
the list is fetched every minute (`refresh`, a job in bot.py), so a change there reaches the bot within a
minute, removals included, without a restart. TASKBOT_ALLOWED_USERS is used until the hub has answered
once (for example while the hub is starting); if the hub stops answering later, the last list is kept.
Without HUB_SECRET the bot uses TASKBOT_ALLOWED_USERS only, as before.
"""

from __future__ import annotations

import logging
from typing import Optional

import httpx

from .config import Config

log = logging.getLogger(__name__)

REFRESH_SECONDS = 60
_ids: Optional[set[int]] = None  # None until the hub has answered


def is_allowed(cfg: Config, user_id: Optional[int]) -> bool:
    if user_id is None:
        return False
    if cfg.hub_secret and _ids is not None:
        return user_id in _ids
    return user_id in cfg.allowed_users


async def refresh(cfg: Config) -> None:
    global _ids
    if not cfg.hub_secret:
        return
    url = f"{cfg.hub_url.rstrip('/')}/hub/api/apps/{cfg.hub_app_slug}/telegram-ids"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(url, headers={"X-Hub-Secret": cfg.hub_secret})
        response.raise_for_status()
        data = response.json()
        ids = {int(i) for i in data["telegram_ids"]}
        if str(data.get("admin_telegram_id") or "").isdigit():
            ids.add(int(data["admin_telegram_id"]))
    except Exception as exc:  # noqa: BLE001 - keep the last list
        log.warning("Could not read the allowed people from Pineapple Hub: %s", exc)
        return
    if ids != _ids:
        log.info("Pineapple Hub allows %d people to use the bot", len(ids))
    _ids = ids
