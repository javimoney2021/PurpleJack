from discord.ext import commands
import random
import time

from core.database import get_user, resolve_christmas_basic_action
from core.christmas_rules import gift_notice
from core.config import game_config, COIN
from core import cache as _cache_mod
from core.cd_boost import resolve_cd_boost, send_cd_boost_notice

WORK_MESSAGES = [
    "🔧 Trabajaste duro y ganaste **{monto}** " + COIN,
    "🔧 Encontraste fallas graves en el Motor Superior de la nave, obtienes **{monto}** " + COIN,
    "⛽ Llenaste el combustible exitosamente, ganas **{monto}** " + COIN,
    "🗑️ La basura espacial ya estaba causando problemas, gracias por encargarte, obtienes **{monto}** " + COIN,
    "☄️ Meteoritos a la vista! Gracias por encargarte de ellos, ganas **{monto}** " + COIN,
    "🪣 Alcantarillas limpias, impostores a la vista, obtienes por la limpieza de ductos, **{monto}** " + COIN,
    "⚡ Has reparado el cableado exitosamente y la nave ha vuelto a funcionar, ganas **{monto}** " + COIN,
    "🛡️ Los Escudos de la nave han sido reparados, por tu trabajo obtienes **{monto}** " + COIN,
    "👻 Buen trabajo has atrapado al fantasma merodeando en la nave, ganas **{monto}** " + COIN,
    "🚀 Saboteadora a la vista, por descubrirla y echarla de la nave obtienes **{monto}** " + COIN,
    "📡 Las Comunicaciones vuelven a estar estables gracias a tu labor, ganas **{monto}** " + COIN,
    "💧 Hey! Buen trabajo en la sala de calderas necesitabamos agua, obtienes **{monto}** " + COIN,
]

CRIME_SUCCESS = [
    "🔥 El crimen cometido en **Castillo Magico** salió bien 🔫 Ganaste **{monto}** " + COIN,
    "🔥 Un Bandido experto en robar Roles 🥸 Ganaste **{monto}** " + COIN,
    "🔥 No todos los Payasos son buenos, este se robo tu sonrisa 🤡 Ganaste **{monto}** " + COIN,
    "🔥 Has conseguido con exito acceder a la boveda del tesoro 💰 Ganaste **{monto}** " + COIN,
    "🔥 Has liberado el Dragón en **Isla Dracónica** y ha eliminado a todos los tripulantes 🐉 Ganas **{monto}** " + COIN,
    "🔥 Eliminaste un tripulante desde dentro de tu portal de **Vigilante** 🌀 Ganaste **{monto}** " + COIN,
    "🔥 Como **Ejecutora** te vengaste exitosamente de varios tripulantes 🪓 Ganas **{monto}** " + COIN,
    "🔥 Que arda la Nave, como **Pirómano** obtienes la victoria 🔥 Ganas **{monto}** " + COIN,
]

CRIME_FAIL = [
    "🚔 El Sheriff se lleva el MVP 🤠 Pierdes **-{monto}** " + COIN,
    "🚔 Fallas al intentar secuestar al Alcalde 😭 Pierdes **-{monto}** " + COIN,
    "🚔 Te encuentran Irrumpiendo el sistema electrico 💡 Pierdes **-{monto}** " + COIN,
    "🚔 Te pillaron eliminando evidencias en **Sala de Seguridad** 🎥 Pierdes **-{monto}** " + COIN,
    "🚔 Te has autoeliminado al liberar al **Dragón** en **Isla Dracónica** 🐉 Pierdes **-{monto}** " + COIN,
    "🚔 Te han capturado siendo **Influencer** 📸 Pierdes **-{monto}** " + COIN,
    "🚔 Con las manos en la masa, pierdes tu transformación de **Kaiju** frente a la tripulación 🦖 Perdiste **-{monto}** " + COIN,
    "🚔 Invocaste a un tripulante como **Emperatriz**, pero ha huido de ti 👑 Pierdes **-{monto}** " + COIN,
]


class BasicGames(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def work(self, ctx):
        now = int(time.time())
        cooldown, cd_boost = await resolve_cd_boost(
            ctx.author.id,
            game_config["work"]["cooldown"],
        )

        # Leer cooldown desde cache si ya existe, sin hit a DB
        cached = _cache_mod.get_cached(ctx.author.id)
        if cached:
            last = cached.get("cooldown_work", 0)
        else:
            # Primera vez: get_user crea la fila en DB y popula el cache
            user = await get_user(ctx.author.id)
            last = user.get("cooldown_work", 0)

        if now - last < cooldown:
            remaining = cooldown - (now - last)
            return await ctx.message.reply(
                f"⏳ Podrás volver a usar **/work** <t:{int(now + remaining)}:R>"
            )

        amount = random.randint(game_config["work"]["min"], game_config["work"]["max"])
        msg = random.choice(WORK_MESSAGES).format(monto=amount)

        result = await resolve_christmas_basic_action(ctx.author.id, "work", now, cooldown, amount, True)
        if "expires_at" in result:
            return await ctx.message.reply(f"⏳ Podrás volver a usar **/work** <t:{int(result['expires_at'])}:R>")

        nick = ctx.author.nick or ctx.author.display_name
        response = await ctx.message.reply(f"{nick} {msg}{gift_notice('work', result['gifts'])}", mention_author=False)
        await send_cd_boost_notice(response, ctx.author, cd_boost)

    async def crime(self, ctx):
        now = int(time.time())
        cooldown, cd_boost = await resolve_cd_boost(
            ctx.author.id,
            game_config["crime"]["cooldown"],
        )

        cached = _cache_mod.get_cached(ctx.author.id)
        if cached:
            last = cached.get("cooldown_crime", 0)
        else:
            user = await get_user(ctx.author.id)
            last = user.get("cooldown_crime", 0)

        if now - last < cooldown:
            remaining = cooldown - (now - last)
            nick = ctx.author.nick or ctx.author.display_name
            return await ctx.message.reply(
                f"**{nick}** ⏳ Podrás volver a cometer un crimen <t:{int(now + remaining)}:R>.",
                delete_after=30,
            )

        amount = random.randint(game_config["crime"]["min"], game_config["crime"]["max"])
        success = random.random() <= game_config["crime"]["ganar_prob"]

        nick = ctx.author.nick or ctx.author.display_name
        result = await resolve_christmas_basic_action(ctx.author.id, "crime", now, cooldown, amount, success)
        if "expires_at" in result:
            return await ctx.message.reply(
                f"**{nick}** ⏳ Podrás volver a cometer un crimen <t:{int(result['expires_at'])}:R>.",
                delete_after=30,
            )
        msg = random.choice(CRIME_SUCCESS if success else CRIME_FAIL).format(monto=amount)
        response = await ctx.message.reply(f"{nick} {msg}{gift_notice('crime', result['gifts'])}", mention_author=False)
        await send_cd_boost_notice(response, ctx.author, cd_boost)


async def setup(bot):
    await bot.add_cog(BasicGames(bot))
