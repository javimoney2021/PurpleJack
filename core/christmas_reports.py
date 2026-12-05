import asyncio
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
    sent = False
    try:
        channel = bot.get_channel(LOG_CHANNEL_ID) or await bot.fetch_channel(LOG_CHANNEL_ID)
        users = [discord.Object(id=winner["user_id"]) for winner in winners]
        gifts = winners[0]["received"]
        tied = len(users) > 1
        # Evita exceder los límites de longitud y menciones de Discord.
        for start in range(0, len(users), 75):
            batch = users[start:start + 75]
            mentions = " ".join(f"<@{user.id}>" for user in batch)
            prefix = "🤝 ¡Empate! " if tied else ""
            verb = "lograron" if tied else "lograste"
            await channel.send(
                f"{prefix}¡Felicidades {mentions}, {verb} obtener **{gifts} 🎁** el día de hoy!",
                allowed_mentions=discord.AllowedMentions(users=batch, roles=False, everyone=False),
            )
            sent = True
    except Exception:
        if not sent:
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
            logger.exception("No se pudo publicar el máximo receptor de regalos")
            await asyncio.sleep(60)
            continue
        await asyncio.sleep(max(0, (cutoff + timedelta(days=1) - datetime.now(BRT)).total_seconds()))
