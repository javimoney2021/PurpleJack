import discord
from discord.ext import commands
import random
import time

from core.database import (
    get_user,
    update_balance,
    update_bank,
    transfer_balance,
    get_command_cooldown,
    get_rob_victim_protection,
    set_command_cooldown,
)
from core.config import rob_config, COIN, ROB_VICTIM_PROTECTION_SECONDS
from core.christmas_rules import GRINCH_ROLE_ID
from core import cache
from core.cache import get_rob_cooldown, set_rob_cooldown
from core.cd_boost import resolve_cd_boost, send_cd_boost_notice

SABOTEADOR_EXITO_PROB = 0.60
SABOTEADOR_ROBO_PORCENTAJE = 0.20
SABOTEADOR_FALLO_PORCENTAJE = 0.15


def _gift_rob_notice(is_grinch: bool, transfer: dict) -> str:
    if not is_grinch:
        return ""
    if transfer.get("gift_status") == "cooldown":
        return "\nEl Árbol de Navidad de este usuario se quedó sin regalos, ¡inténtalo más tarde!"
    gifts = transfer.get("gifts", 0)
    return f"\n🎄 Te llevaste **{gifts} 🎁**." if gifts else "\nSin regalos a robar."


def _format_rob_cooldown(seconds: int) -> str:
    """Muestra solo las unidades significativas (omite '0h' si quedan minutos)."""
    horas   = seconds // 3600
    minutos = (seconds % 3600) // 60
    segs    = seconds % 60
    if horas > 0:
        return f"{horas}h {minutos}m {segs}s"
    if minutos > 0:
        return f"{minutos}m {segs}s"
    return f"{segs}s"


async def _reply_recent_victim(ctx, target: discord.Member) -> None:
    await ctx.message.reply(
        f"🥺 {ctx.author.mention}, {target.mention} fue víctima de la delincuencia recientemente, "
        "un poquito de porfavor...",
        mention_author=False,
    )


class Rob(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _set_rob_cooldown(self, user_id: int):
        cooldown_seconds, cd_boost = await resolve_cd_boost(
            user_id,
            rob_config["cooldown"],
        )
        expira_en = time.time() + cooldown_seconds
        set_rob_cooldown(user_id, expira_en)
        await set_command_cooldown("user", user_id, "rob", expira_en)
        return cd_boost

    async def rob(self, ctx, target_input: discord.Member | None = None):
        if not rob_config["activa"]:
            return await ctx.send(
                "🔫 Las calles están llenas de Sheriffs y Veteranos, "
                "está siendo imposible atracar a alguien."
            )

        if not isinstance(target_input, discord.Member):
            return await ctx.send(
                "❌ Usa /rob y elige un objetivo del Top 10 en el selector privado."
            )
        target = target_input
        if getattr(target, "bot", False) is True and target.id != getattr(getattr(self.bot, "user", None), "id", None):
            return await ctx.send("No puedes robar a otro bot.")

        if target == ctx.author:
            return await ctx.send(
                f"❌ {ctx.author.mention} No puedes robarte a ti mismo."
            )

        author_id = ctx.author.id
        target_id = target.id
        is_grinch = any(role.id == GRINCH_ROLE_ID for role in ctx.author.roles)

        # Verificar cooldown del atacante
        cooldown_ts = get_rob_cooldown(author_id)
        now = time.time()
        if cooldown_ts <= now:
            cooldown_ts = await get_command_cooldown("user", author_id, "rob")
        if cooldown_ts > now:
            remaining = int(cooldown_ts - now)
            return await ctx.send(
                f"⏳ {ctx.author.mention} Espera **{_format_rob_cooldown(remaining)}** "
                f"para robar de nuevo."
            )

        protected_until = await get_rob_victim_protection(target_id)
        if protected_until > now:
            return await _reply_recent_victim(ctx, target)

        author_user = await get_user(author_id)
        target_user = await get_user(target_id)

        # Un Saboteador solo activa sus reglas especiales al atacar a un Veterano.
        robo_saboteador = False
        veterano_cfg = cache.get_veterano_config()
        if veterano_cfg:
            target_roles_ids = {r.id for r in target.roles}
            proteccion_veterano = next(
                (cfg for rol_id, cfg in veterano_cfg.items() if rol_id in target_roles_ids),
                None,
            )
            if proteccion_veterano:
                attacker_role_ids = {r.id for r in ctx.author.roles}
                es_saboteador = bool(
                    attacker_role_ids & cache.get_saboteador_role_ids()
                )
                if es_saboteador:
                    robo_saboteador = True
                else:
                    await update_bank(author_id, -proteccion_veterano["monto"])
                    cd_boost = await self._set_rob_cooldown(author_id)
                    response_message = await ctx.send(
                        f"🖐️ {ctx.author.mention} intentó robar a {target.mention}, "
                        f"pero su protección de Veterano lo impidió. {proteccion_veterano['msj']}"
                    )
                    await send_cd_boost_notice(
                        response_message,
                        ctx.author,
                        cd_boost,
                    )
                    return

        # Verificar balance mínimo del objetivo
        if target_user["balance"] < 5000:
            cd_boost = await self._set_rob_cooldown(author_id)
            response_message = await ctx.message.reply(
                f"😳 {ctx.author.mention}, {target.mention} no tiene ni para una Tarjeta de Rol. "
                f"Atrévete a por los más grandes."
            )
            await send_cd_boost_notice(response_message, ctx.author, cd_boost)
            return

        if robo_saboteador:
            success = random.random() <= SABOTEADOR_EXITO_PROB
            if success:
                monto_robo = int(target_user["balance"] * SABOTEADOR_ROBO_PORCENTAJE)
                transfer = await transfer_balance(
                    target_id,
                    author_id,
                    monto_robo,
                    track_sender_event=False,
                    victim_protection_seconds=ROB_VICTIM_PROTECTION_SECONDS,
                    steal_christmas_gifts=is_grinch,
                )
                if not transfer["ok"]:
                    if transfer.get("reason") == "victim_protected":
                        return await _reply_recent_victim(ctx, target)
                    return await ctx.send(
                        f"⚠️ {ctx.author.mention}, el saldo de {target.mention} cambió durante "
                        "el robo. Inténtalo de nuevo."
                    )
                response_message = await ctx.message.reply(
                    f"😈 {ctx.author.mention} le has sacado **{monto_robo:,}** {COIN} "
                    f"exitosamente a {target.mention}, superando su protección de Veterano. "
                    "¡Huye antes de que llegue la policía!" + _gift_rob_notice(is_grinch, transfer),
                    mention_author=False,
                )
            else:
                penalizacion = int(target_user["balance"] * SABOTEADOR_FALLO_PORCENTAJE)
                await update_balance(author_id, -penalizacion)
                response_message = await ctx.message.reply(
                    f"☠️ {ctx.author.mention} Robo fallido 🤡 pierdes "
                    f"**{penalizacion:,}** {COIN} al intentar robar a {target.mention}. "
                    "¿Cómo se te ocurre robar delante de un Veterano...?",
                    mention_author=False,
                )
        else:
            # Robo normal: probabilidad configurable, porcentajes económicos fijos.
            success = random.random() <= rob_config["exito_prob"]
            if success:
                monto_robo = int(target_user["balance"] * 0.15)
                transfer = await transfer_balance(
                    target_id,
                    author_id,
                    monto_robo,
                    track_sender_event=False,
                    victim_protection_seconds=ROB_VICTIM_PROTECTION_SECONDS,
                    steal_christmas_gifts=is_grinch,
                )
                if not transfer["ok"]:
                    if transfer.get("reason") == "victim_protected":
                        return await _reply_recent_victim(ctx, target)
                    return await ctx.send(
                        f"⚠️ {ctx.author.mention}, el saldo de {target.mention} cambió durante "
                        "el robo. Inténtalo de nuevo."
                    )
                response_message = await ctx.message.reply(
                    f"✅ {ctx.author.mention} le has sacado **{monto_robo:,}** {COIN} "
                    f"exitosamente a {target.mention}. "
                    "¡Huye antes de que llegue la policía!" + _gift_rob_notice(is_grinch, transfer)
                )
            else:
                penalizacion = int(target_user["balance"] * 0.08)
                await update_balance(author_id, -penalizacion)
                response_message = await ctx.message.reply(
                    f"🚔 {ctx.author.mention} Robo fallido 🤡 pierdes "
                    f"**{penalizacion:,}** {COIN} al intentar robar a {target.mention}. "
                    "¿Cómo se te ocurre robar delante de un sheriff...?"
                )

        cd_boost = await self._set_rob_cooldown(author_id)
        await send_cd_boost_notice(response_message, ctx.author, cd_boost)


async def setup(bot):
    await bot.add_cog(Rob(bot))
