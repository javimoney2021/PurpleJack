import asyncio
from collections import Counter
from datetime import date, datetime, timedelta
import logging

import discord

from core.config import BRT, LOG_CHANNEL_ID
from core.christmas_rules import (
    CHRISTMAS_DROP_CHANNEL_ID, CHRISTMAS_DROP_ROLE_ID, CHRISTMAS_DROP_TRANSITIONS,
)
from core.database import (
    claim_christmas_gift_report, release_christmas_gift_report,
    claim_maintenance_job, complete_maintenance_job,
)

logger = logging.getLogger(__name__)
DROP_NOTICE_RETRY_WINDOW = 300


def _drop_notice_slot(now: datetime):
    """Devuelve el último cambio de hoy y el próximo límite BRT."""
    local = now.astimezone(BRT)
    current = None
    for hour, minute, _, message in CHRISTMAS_DROP_TRANSITIONS:
        boundary = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if boundary > local:
            return current, boundary
        current = (boundary, message)
    first_hour, first_minute, *_ = CHRISTMAS_DROP_TRANSITIONS[0]
    return current, (local + timedelta(days=1)).replace(
        hour=first_hour, minute=first_minute, second=0, microsecond=0,
    )


async def publish_christmas_drop_notice(bot, now: datetime) -> datetime:
    slot, next_boundary = _drop_notice_slot(now)
    if slot is None:
        return next_boundary
    boundary, message = slot
    if message is None or (now - boundary).total_seconds() >= DROP_NOTICE_RETRY_WINDOW:
        return next_boundary
    # Un nombre por franja. Una reserva de 12h cubre todos los reintentos de hoy
    # sin bloquear el mismo aviso a su hora exacta del día siguiente.
    job = f"christmas-drop-{boundary:%H%M}"
    claimed = await claim_maintenance_job(job, 12 * 3600, now=now.timestamp())
    if not claimed["claimed"]:
        return next_boundary
    try:
        channel = bot.get_channel(CHRISTMAS_DROP_CHANNEL_ID) or await bot.fetch_channel(CHRISTMAS_DROP_CHANNEL_ID)
        role = discord.Object(id=CHRISTMAS_DROP_ROLE_ID)
        await channel.send(
            f"{message}\n\n-# <@&{role.id}>",
            allowed_mentions=discord.AllowedMentions(roles=[role], users=False, everyone=False),
        )
    except Exception:
        retry = now + timedelta(seconds=30)
        await complete_maintenance_job(job, next_run_at=retry.timestamp())
        raise
    return next_boundary


async def christmas_drop_notice_worker(bot) -> None:
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            next_boundary = await publish_christmas_drop_notice(bot, datetime.now(BRT))
        except Exception:
            logger.exception("No se pudo publicar el aviso del Drop de Regalos")
            await asyncio.sleep(30)
            continue
        await asyncio.sleep(max(0, (next_boundary - datetime.now(BRT)).total_seconds()))


async def publish_christmas_gift_report(bot, day: date) -> None:
    winners = await claim_christmas_gift_report(day)
    if not winners:
        return
    try:
        channel = bot.get_channel(LOG_CHANNEL_ID) or await bot.fetch_channel(LOG_CHANNEL_ID)
        users = [discord.Object(id=winner["user_id"]) for winner in winners]
        counts = Counter(winner["received"] for winner in winners)
        lines = ["🏆 **Top 3 de regalos del día**"]
        for user, winner in zip(users, winners):
            gifts = winner["received"]
            tie = " 🤝 Empate" if counts[gifts] > 1 else ""
            lines.append(f"¡Felicidades **<@{user.id}>**! Conseguiste **{gifts:,} 🎁** el día de hoy!{tie}")
        await channel.send(
            "\n".join(lines),
            allowed_mentions=discord.AllowedMentions(users=users, roles=False, everyone=False),
        )
    except Exception:
        await release_christmas_gift_report(day)
        raise


async def christmas_gift_report_worker(bot) -> None:
    await bot.wait_until_ready()
    while not bot.is_closed():
        now = datetime.now(BRT)
        cutoff = now.replace(hour=22, minute=0, second=0, microsecond=0)
        if now < cutoff:
            await asyncio.sleep((cutoff - now).total_seconds())
            continue
        try:
            await publish_christmas_gift_report(bot, now.date())
        except Exception:
            logger.exception("No se pudo publicar el Top 3 de regalos")
            await asyncio.sleep(60)
            continue
        await asyncio.sleep(max(0, (cutoff + timedelta(days=1) - datetime.now(BRT)).total_seconds()))
