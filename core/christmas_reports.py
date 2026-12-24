import asyncio
from collections import Counter
from datetime import date, datetime, timedelta
import logging

import discord

from core.config import BRT, LOG_CHANNEL_ID
from core.database import claim_christmas_gift_report, release_christmas_gift_report

logger = logging.getLogger(__name__)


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
            lines.append(f"¡Felicidades **<@{user.id}>**! Conseguiste **{gifts:,} 🎁** el día de ayer!{tie}")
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
        cutoff = now.replace(hour=0, minute=1, second=0, microsecond=0)
        if now < cutoff:
            await asyncio.sleep((cutoff - now).total_seconds())
            continue
        try:
            await publish_christmas_gift_report(bot, (now - timedelta(days=1)).date())
        except Exception:
            logger.exception("No se pudo publicar el Top 3 de regalos")
            await asyncio.sleep(60)
            continue
        await asyncio.sleep(max(0, (cutoff + timedelta(days=1) - datetime.now(BRT)).total_seconds()))
