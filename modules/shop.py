from discord.ext import commands
import discord
import logging
import asyncio
from core.database import (
    update_bank, get_all_items, get_item_by_name, purchase_item,
    get_inventory, consume_inventory_item, claim_pending_item_use_logs,
    mark_item_use_log_sent, mark_item_use_log_failed,
    claim_expired_cd_boost_notifications,
    mark_cd_boost_notification_sent,
    retirar_items_vencidos,
)
from core import cache
from core.config import (
    COIN, LOG_CHANNEL_ID, TARJETA_CREDITO_ROL_ID, STAFF_ROLE_ID,
    INVENTORY_ITEM_MAX_QUANTITY,
)
import time
import re

logger = logging.getLogger(__name__)

# ── CONFIG ─────────────────────────────────────────────
ITEMS_PER_PAGE = 5
INVENTORY_ITEMS_PER_PAGE = 8
PURPLE = 0x9B59B6
SHOP_EXPIRE_SECONDS = 150
SHOP_EXPIRED_MESSAGE = "Tienda Caducó, consulte la tienda nuevamente"
ITEM_EXPIRATION_CHANNEL_ID = 1503028597005222091
ITEM_EXPIRATION_WORKER_SECONDS = 2 * 60 * 60
ITEM_EXPIRATION_BATCH_SIZE = 500
_item_use_locks = {}


def _log_worker_failure(task: asyncio.Task, name: str) -> None:
    """Hace visible la muerte inesperada de un worker en los logs."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error("El worker %s terminó inesperadamente.", name, exc_info=error)


def _get_item_use_lock(user_id: int, item_id: int) -> asyncio.Lock:
    key = (user_id, item_id)
    lock = _item_use_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _item_use_locks[key] = lock
    return lock


async def _dispatch_item_use_logs(bot, event_ids=None, limit: int = 25) -> int:
    """
    Envía logs reservados desde el outbox persistente.
    Los fallos quedan en Aiven y se reintentan con espera progresiva.
    """
    pending = await claim_pending_item_use_logs(limit=limit, event_ids=event_ids)
    sent = 0
    for event in pending:
        try:
            channel = bot.get_channel(event["channel_id"])
            if channel is None:
                channel = await bot.fetch_channel(event["channel_id"])
            if not hasattr(channel, "send"):
                raise RuntimeError(f"El canal {event['channel_id']} no permite mensajes")

            if event["allow_mentions"]:
                allowed_mentions = discord.AllowedMentions(
                    everyone=False,
                    roles=True,
                    users=True,
                    replied_user=False,
                )
            else:
                allowed_mentions = discord.AllowedMentions.none()

            await asyncio.wait_for(
                channel.send(
                    event["content"],
                    allowed_mentions=allowed_mentions,
                ),
                timeout=10,
            )
            await mark_item_use_log_sent(event["id"])
            sent += 1
        except asyncio.CancelledError:
            raise
        except Exception as error:
            retry_after = min(900, 5 * (2 ** min(event["attempts"], 8)))
            try:
                await mark_item_use_log_failed(
                    event["id"],
                    f"{type(error).__name__}: {error}",
                    retry_after,
                )
            except Exception:
                logger.exception(
                    "No se pudo actualizar el reintento del log de uso %s",
                    event["id"],
                )
            logger.warning(
                "Log de uso pendiente %s no enviado al canal %s; "
                "se reintentará en %ss: %s",
                event["id"],
                event["channel_id"],
                retry_after,
                error,
            )
    return sent


async def _dispatch_cd_boost_expirations(bot, limit: int = 25) -> int:
    """Descarta los avisos de fin de CD Boost: ya no se publican.

    Se marcan como enviados para que no queden pendientes acumulados en la
    base de datos ni se reintenten indefinidamente.
    """
    pending = await claim_expired_cd_boost_notifications(limit=limit)
    for event in pending:
        try:
            await mark_cd_boost_notification_sent(
                event["user_id"],
                event["notification_id"],
            )
        except Exception:
            logger.exception(
                "No se pudo descartar el aviso cd_boost de %s",
                event["user_id"],
            )
    return 0


# ── CONFIRMACION DE COMPRA ─────────────────────────────

class ConfirmBuyView(discord.ui.View):
    def __init__(self, author_id, item, bot, unidades: int = 1):
        super().__init__(timeout=30)
        self.author_id = author_id
        self.item = item
        self.bot = bot
        self.unidades = unidades  # cantidad elegida en el modal

    @discord.ui.button(label="Comprar", style=discord.ButtonStyle.success)
    async def confirmar(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message("❌ No es tu confirmación.", ephemeral=True)

        from bot import check_restricted_interaction
        if not await check_restricted_interaction(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        for item in self.children:
            item.disabled = True

        purchase_completed = False
        result_shown = False
        try:
            tiene_tarjeta = any(r.id == TARJETA_CREDITO_ROL_ID for r in interaction.user.roles)
            purchase = await purchase_item(
                interaction.user.id,
                self.item["id"],
                self.unidades,
                use_bank=tiene_tarjeta,
            )

            if not purchase["ok"]:
                reason = purchase["reason"]
                item_fresh = purchase.get("item") or self.item
                precio_unitario = purchase.get("precio_unitario", item_fresh.get("precio", 0))
                total = purchase.get("total", precio_unitario * self.unidades)

                if reason == "not_found":
                    return await interaction.edit_original_response(
                        content="❌ El item ya no existe en la tienda.", view=self
                    )
                if reason == "out_of_stock":
                    return await interaction.edit_original_response(
                        content=f"❌ **{item_fresh['nombre']}** sin stock.", view=self
                    )
                if reason == "insufficient_stock":
                    return await interaction.edit_original_response(
                        content=f"❌ Solo hay **{purchase['available']}** unidad/es disponibles de **{item_fresh['nombre']}**.",
                        view=self
                    )
                if reason == "inventory_cap":
                    return await interaction.edit_original_response(
                        content=(
                            f"No puedes tener mas de x{INVENTORY_ITEM_MAX_QUANTITY} "
                            "de un mismo item en tu Inventario. "
                            "Consumelos antes de comprar mas !"
                        ),
                        view=self,
                    )
                if reason == "limit":
                    disponibles = purchase["available"]
                    limite = purchase["limit"]
                    if disponibles <= 0:
                        return await interaction.edit_original_response(
                            content=f"🫤 Has alcanzado el limite de compra de **{limite}** unidad/es de **{item_fresh['nombre']}** Por usuario.",
                            view=self
                        )
                    return await interaction.edit_original_response(
                        content=f"🫤 Solo puedes comprar **{disponibles}** unidad/es más de **{item_fresh['nombre']}** (límite: {limite} por usuario).",
                        view=self
                    )
                if reason == "insufficient_bank":
                    return await interaction.edit_original_response(
                        content=f"❌ No tienes suficiente banco. Necesitas **{total}** {COIN} ({self.unidades}x {precio_unitario}).",
                        view=self
                    )
                if reason == "insufficient_balance":
                    return await interaction.edit_original_response(
                        content=f"❌ {interaction.user.mention} No tienes suficiente balance. Necesitas **{total}** {COIN} ({self.unidades}x {precio_unitario}),\nO una 💳 **Tarjeta de Crédito para usar el dinero de tu Banco directamente**",
                        view=self
                    )
                return await interaction.edit_original_response(
                    content="❌ No se pudo procesar la compra.", view=self
                )

            item_fresh = purchase["item"]
            purchase_completed = True
            precio_unitario = purchase["precio_unitario"]
            total = purchase["total"]
            cantidad_compra = purchase["cantidad_compra"]

            icono = item_fresh["icono"] if item_fresh["icono"] else "🔹"
            nombre_display = interaction.user.nick or interaction.user.display_name

            if tiene_tarjeta:
                cashback = int(total * 0.08)
                await update_bank(interaction.user.id, cashback)
                await interaction.edit_original_response(
                    content=(
                        f"✅ **{nombre_display}** Has comprado **{cantidad_compra}x {icono} {item_fresh['nombre']}** "
                        f"por **{total}** {COIN} exitosamente. Usa /consultar → Inventario para verificarlo.\n"
                        f"💳 Por poseer **Tarjeta de Credito** Recibes: **{cashback}** {COIN} de Cashback depositado en tu banco."
                    ),
                    view=self
                )
            else:
                await interaction.edit_original_response(
                    content=(
                        f"✅ **{nombre_display}** Has comprado **{cantidad_compra}x {icono} {item_fresh['nombre']}** "
                        f"por **{total}** {COIN} exitosamente. Usa /consultar → Inventario para verificarlo."
                    ),
                    view=self
                )
            result_shown = True

            # ── Log de compra ──────────────────────────
            log_channel = self.bot.get_channel(LOG_CHANNEL_ID)
            if log_channel:
                nombre_log = interaction.user.nick or interaction.user.display_name
                await log_channel.send(
                    f"🛒 **{nombre_log}** compró {cantidad_compra}x {icono} **{item_fresh['nombre']}** por **{total}** {COIN}"
                )

        except Exception:
            logger.exception("ERROR ConfirmBuyView confirmar para usuario %s", interaction.user.id)
            try:
                if purchase_completed:
                    if not result_shown:
                        await interaction.followup.send(
                            "✅ La compra fue procesada, pero no pude actualizar la confirmación. "
                            "Abre **/consultar** → **Inventario** para comprobarla antes de comprar otra vez.",
                            ephemeral=True,
                        )
                else:
                    await interaction.edit_original_response(
                        content="❌ Error al procesar la compra.", view=self,
                    )
            except discord.HTTPException:
                logger.warning("No se pudo avisar del resultado de compra a %s", interaction.user.id)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.danger)
    async def cancelar(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message("❌ No es tu confirmación.", ephemeral=True)
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content="🚫 Compra cancelada.",
            view=self
        )


# ── MODAL DE CANTIDAD ──────────────────────────────────

class QuantityModal(discord.ui.Modal):
    def __init__(self, item, author_id, bot):
        super().__init__(title=f"Comprar {item['nombre'][:40]}")
        self.item = item
        self.author_id = author_id
        self.bot = bot

        # Calcular máximo según stock (∞ → sin límite superior en el campo)
        stock = item["stock"]
        placeholder = "Ej: 1" if stock == -1 else f"Máx disponible: {stock}"

        self.cantidad_input = discord.ui.TextInput(
            label=f"¿Cuántas unidades deseas adquirir?",
            placeholder=placeholder,
            min_length=1,
            max_length=4,
            required=True
        )
        self.add_item(self.cantidad_input)

    async def on_submit(self, interaction: discord.Interaction):
        from bot import check_player_access
        if not await check_player_access(interaction):
            return
        # ── Validar que sea un número entero positivo ──────────
        try:
            unidades = int(self.cantidad_input.value.strip())
        except ValueError:
            return await interaction.response.send_message(
                "❌ Ingresa un número entero válido.", ephemeral=True
            )

        if unidades <= 0:
            return await interaction.response.send_message(
                "❌ La cantidad debe ser mayor a 0.", ephemeral=True
            )

        # ── Validar contra el stock disponible ─────────────────
        stock = self.item["stock"]
        if stock != -1 and unidades > stock:
            return await interaction.response.send_message(
                f"❌ Solo hay **{stock}** unidad/es disponibles de **{self.item['nombre']}**.",
                ephemeral=True
            )

        icono = self.item["icono"] if self.item["icono"] else "🔹"
        precio_unitario = self.item["precio"]
        total = precio_unitario * unidades

        await interaction.response.send_message(
            content=(
                f"{interaction.user.mention} 🛒 ¿Confirmas la compra de "
                f"**{unidades}x {icono} {self.item['nombre']}**?\n"
                f"💰 Precio unitario: **{precio_unitario}** {COIN}  •  "
                f"**Total: {total} {COIN}**"
            ),
            view=ConfirmBuyView(self.author_id, self.item, self.bot, unidades=unidades),
            ephemeral=True
        )


# ── BOTON DE COMPRA (accesorio en Section) ─────────────

class BuyButton(discord.ui.Button):
    def __init__(self, item, author_id, bot, emoji=None):
        match = re.search(r'<a?:(\w+):(\d+)>', COIN)
        coin_emoji = discord.PartialEmoji(name=match.group(1), id=int(match.group(2))) if match else None

        super().__init__(
            style=discord.ButtonStyle.success if item["stock"] != 0 else discord.ButtonStyle.secondary,
            label=f"{item['precio']}",
            emoji=coin_emoji,
            disabled=item["stock"] == 0,
            custom_id=f"buy_{item['id']}"
        )
        self.item = item
        self.author_id = author_id
        self.bot = bot

    async def callback(self, interaction: discord.Interaction):
        view: TiendaLayout = self.view
        if view and view.is_shop_expired():
            return await view.send_expired_message(interaction)
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message(
                "❌ Este panel no fue generado por ti.", ephemeral=True
            )

        inventory = await get_inventory(interaction.user.id)
        owned = next(
            (
                item.get("cantidad", 0)
                for item in inventory
                if item["id"] == self.item["id"]
            ),
            0,
        )
        if owned >= INVENTORY_ITEM_MAX_QUANTITY:
            return await interaction.response.send_message(
                f"No puedes tener mas de x{INVENTORY_ITEM_MAX_QUANTITY} "
                "de un mismo item en tu Inventario. "
                "Consumelos antes de comprar mas !",
                ephemeral=True,
            )

        # ── Abrir modal de cantidad antes de confirmar ─────────
        await interaction.response.send_modal(
            QuantityModal(self.item, self.author_id, self.bot)
        )


# ── BOTONES DE PAGINACION ──────────────────────────────

class PrevButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label="◀ Anterior",
            custom_id="tienda_prev"
        )

    async def callback(self, interaction: discord.Interaction):
        view: TiendaLayout = self.view
        if view.is_shop_expired():
            return await view.send_expired_message(interaction)
        if interaction.user.id != view.author_id:
            return await interaction.response.send_message(
                "❌ Este panel no fue generado por ti.", ephemeral=True
            )
        if view.page > 0:
            view.page -= 1
        await view._update(interaction)


class NextButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label="Siguiente ▶",
            custom_id="tienda_next"
        )

    async def callback(self, interaction: discord.Interaction):
        view: TiendaLayout = self.view
        if view.is_shop_expired():
            return await view.send_expired_message(interaction)
        if interaction.user.id != view.author_id:
            return await interaction.response.send_message(
                "❌ Este panel no fue generado por ti.", ephemeral=True
            )
        total_pages = (len(view.items) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
        if view.page < total_pages - 1:
            view.page += 1
        await view._update(interaction)


# ── TIENDA V2 LAYOUT ───────────────────────────────────

class TiendaLayout(discord.ui.LayoutView):
    def __init__(self, items, author_id, bot):
        super().__init__(timeout=3600)
        self.items = items
        self.author_id = author_id
        self.bot = bot
        self.page = 0
        self.expires_at = time.time() + SHOP_EXPIRE_SECONDS
        self._build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        from bot import check_player_access
        return await check_player_access(interaction)

    def is_shop_expired(self) -> bool:
        return time.time() >= self.expires_at

    async def send_expired_message(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            SHOP_EXPIRED_MESSAGE,
            ephemeral=True
        )

    def _build(self):
        self.clear_items()

        total_pages = (len(self.items) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
        start = self.page * ITEMS_PER_PAGE
        page_items = self.items[start:start + ITEMS_PER_PAGE]

        container = discord.ui.Container(accent_color=PURPLE)

        container.add_item(discord.ui.TextDisplay(
            f"## 🛒 TIENDA - NAVE SUS\n"
            f"<@{self.author_id}> Compra el item de tu preferencia o abre **/consultar** → **Info** para ver sus detalles.\n"
        ))
        container.add_item(discord.ui.Separator())

        for item in page_items:
            icono = item["icono"] if item["icono"] else "🔹"
            if item["stock"] == -1:
                stock_txt = "∞"
            elif item["stock"] == 0:
                stock_txt = "❌ Agotado"
            else:
                stock_txt = str(item["stock"])

            match = re.search(r'<a?:(\w+):(\d+)>', icono)
            if match:
                emoji_obj = discord.PartialEmoji(name=match.group(1), id=int(match.group(2)))
            else:
                emoji_obj = icono if icono else None

            section = discord.ui.Section(
                discord.ui.TextDisplay(
                    f"{icono} **{item['nombre']}**\n"
                    f"{item.get('descripcion', '')}  •  Stock: **{stock_txt}**"
                ),
                accessory=BuyButton(item, self.author_id, self.bot, emoji=emoji_obj)
            )
            container.add_item(section)

        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"-# Página {self.page + 1}/{total_pages}  •  Las compras se descuentan del balance principal."
        ))

        self.add_item(container)

        nav_row = discord.ui.ActionRow()
        prev = PrevButton()
        prev.disabled = self.page == 0
        next_ = NextButton()
        next_.disabled = self.page >= total_pages - 1
        nav_row.add_item(prev)
        nav_row.add_item(next_)
        self.add_item(nav_row)

    async def _update(self, interaction: discord.Interaction):
        self._build()
        await interaction.response.edit_message(view=self)

    async def on_timeout(self):
        pass


# ── BOTON DE USAR ITEM (inventario) ───────────────────

class UseButton(discord.ui.Button):
    def __init__(self, item, author_id, guild, bot):
        super().__init__(
            style=discord.ButtonStyle.primary,
            label="Usar",
            emoji="💠",
            custom_id=f"use_{item['id']}"
        )
        self.item = item
        self.author_id = author_id
        self.guild = guild
        self.bot = bot

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message(
                "❌ Este panel no fue generado por ti.", ephemeral=True
            )

        use_lock = _get_item_use_lock(
            interaction.user.id,
            self.item["id"],
        )
        if use_lock.locked():
            return await interaction.response.send_message(
                f"⏳ Ya estoy procesando el uso de **{self.item['nombre']}**. "
                "Espera la confirmación antes de intentarlo otra vez.",
                ephemeral=True,
            )

        await use_lock.acquire()
        role = None
        member = None
        assigned_new_role = False
        consumed = False
        role_lock = None
        role_lock_acquired = False
        try:
            await interaction.response.defer(ephemeral=True)
            items = await get_inventory(interaction.user.id)
            item = next((i for i in items if i["id"] == self.item["id"]), None)

            if not item:
                return await interaction.followup.send(
                    f"❌ Ya no tienes **{self.item['nombre']}** en tu inventario.", ephemeral=True
                )

            # ── Verificar límite de uso diario ─────────
            limite_uso = item.get("limite_uso", 0)
            if limite_uso and limite_uso > 0:
                from core.database import get_usos_diarios
                usos_hoy = await get_usos_diarios(interaction.user.id, item["id"])
                if usos_hoy >= limite_uso:
                    icono = item["icono"] if item["icono"] else "🔹"
                    return await interaction.followup.send(
                        f"⏳ Solo puedes utilizar **{limite_uso}** de {icono} **{item['nombre']}** cada día.",
                        ephemeral=True
                    )

            role = None
            if item.get("rol_id"):
                role = self.guild.get_role(int(item["rol_id"]))
                if not role:
                    return await interaction.followup.send(
                        f"❌ El rol configurado para **{item['nombre']}** ya no existe. "
                        "El item no fue consumido; avisa al Staff.",
                        ephemeral=True
                    )

                role_lock = cache.get_role_assignment_lock(
                    interaction.user.id,
                    self.guild.id,
                    role.id,
                )
                await role_lock.acquire()
                role_lock_acquired = True

                if role.is_default() or role.managed:
                    return await interaction.followup.send(
                        f"❌ Discord no permite asignar el rol configurado para "
                        f"**{item['nombre']}**. El item no fue consumido; avisa al Staff.",
                        ephemeral=True,
                    )

                bot_member = self.guild.me
                if bot_member is None and self.bot.user is not None:
                    try:
                        bot_member = await self.guild.fetch_member(self.bot.user.id)
                    except discord.HTTPException:
                        bot_member = None
                if (
                    bot_member is None
                    or not bot_member.guild_permissions.manage_roles
                    or role.position >= bot_member.top_role.position
                ):
                    return await interaction.followup.send(
                        f"❌ No puedo otorgar {role.mention} por permisos o jerarquía. "
                        f"**{item['nombre']} no fue consumido.** Avisa al Staff.",
                        ephemeral=True,
                    )

                try:
                    member = await self.guild.fetch_member(interaction.user.id)
                except discord.HTTPException as e:
                    logger.warning(
                        "No se pudo refrescar el miembro %s para usar item %s: %s",
                        interaction.user.id,
                        item["id"],
                        e,
                    )
                    return await interaction.followup.send(
                        f"❌ No pude verificar tu cuenta en el servidor. "
                        f"**{item['nombre']} no fue consumido.** Intenta usarlo nuevamente.",
                        ephemeral=True,
                    )

                member_role_ids = {r.id for r in member.roles}
                contrarol_id = item.get("contrarol_id")
                if contrarol_id is not None and int(contrarol_id) in member_role_ids:
                    return await interaction.followup.send(
                        f"❌ Actualmente posees <@&{contrarol_id}>, no es compatible con este item, "
                        "úsalo cuando ya no lo tengas.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
                    )

                role_was_present = role.id in member_role_ids
                duration = item.get("duracion", 0) or 0
                active_role_expirations = [
                    cargo["expira_en"]
                    for cargo in cache.get_cargos_cache().get(interaction.user.id, [])
                    if cargo.get("guild_id") == self.guild.id
                    and cargo.get("rol_id") == role.id
                    and cargo.get("expira_en", 0) > time.time()
                ]
                if role_was_present and not active_role_expirations:
                    return await interaction.followup.send(
                        f"ℹ️ Ya posees {role.mention}. "
                        f"**{item['nombre']} no fue consumido.**",
                        ephemeral=True,
                    )

                restricted_role_ids = cache.get_restricted_item_role_ids()
                if role.id in restricted_role_ids:
                    conflicting_role = next(
                        (
                            member_role
                            for member_role in member.roles
                            if member_role.id != role.id and member_role.id in restricted_role_ids
                        ),
                        None,
                    )
                    if conflicting_role is not None:
                        now = time.time()
                        expirations = [
                            cargo["expira_en"]
                            for cargo in cache.get_cargos_cache().get(interaction.user.id, [])
                            if cargo.get("guild_id") == self.guild.id
                            and cargo.get("rol_id") == conflicting_role.id
                            and cargo.get("expira_en", 0) > now
                        ]
                        if expirations:
                            expires_at = int(max(expirations))
                            message = (
                                f"❌ Actualmente ya posees {conflicting_role.mention} "
                                f"<t:{expires_at}:R> Podrás activar uno nuevo."
                            )
                        else:
                            message = (
                                f"❌ Actualmente ya posees {conflicting_role.mention}. "
                                "Debes retirar ese rol antes de activar uno nuevo."
                            )
                        return await interaction.followup.send(message, ephemeral=True)

                if not role_was_present:
                    try:
                        await member.add_roles(
                            role,
                            reason=f"Uso de item {item['nombre']} en Purple Jack",
                        )
                        assigned_new_role = True
                    except discord.Forbidden:
                        return await interaction.followup.send(
                            f"❌ No tengo permisos o jerarquía para otorgar {role.mention}. "
                            f"**{item['nombre']} no fue consumido.** Avisa al Staff.",
                            ephemeral=True,
                        )
                    except discord.HTTPException as e:
                        logger.warning(
                            "Discord no pudo asignar rol %s por item %s a %s: %s",
                            role.id,
                            item["id"],
                            interaction.user.id,
                            e,
                        )
                        return await interaction.followup.send(
                            f"❌ Discord no confirmó la entrega de {role.mention}. "
                            f"**{item['nombre']} no fue consumido.** Intenta usarlo nuevamente.",
                            ephemeral=True,
                        )

                member_check = None
                verification_error = None
                for attempt in range(3):
                    try:
                        member_check = await self.guild.fetch_member(
                            interaction.user.id
                        )
                        if role.id in {r.id for r in member_check.roles}:
                            break
                    except discord.HTTPException as error:
                        verification_error = error
                    if attempt < 2:
                        await asyncio.sleep(0.75)

                if (
                    member_check is None
                    or role.id not in {r.id for r in member_check.roles}
                ):
                    if assigned_new_role:
                        try:
                            await member.remove_roles(
                                role,
                                reason=(
                                    f"Rollback: no se verificó uso de item "
                                    f"{item['nombre']}"
                                ),
                            )
                        except discord.HTTPException as rollback_error:
                            logger.error(
                                "No se pudo revertir rol %s de %s tras fallo de "
                                "verificación: %s",
                                role.id,
                                interaction.user.id,
                                rollback_error,
                            )
                    logger.warning(
                        "Rol %s no verificable para usuario %s tras item %s: %s",
                        role.id,
                        interaction.user.id,
                        item["id"],
                        verification_error,
                    )
                    return await interaction.followup.send(
                        f"❌ No pude verificar fidedignamente la entrega de {role.mention}. "
                        f"**{item['nombre']} no fue consumido.** Intenta utilizarlo nuevamente.",
                        ephemeral=True,
                    )

            duration = item.get("duracion", 0) or 0
            icono = item["icono"] if item["icono"] else "🔹"
            nombre_log = interaction.user.nick or interaction.user.display_name
            consumption = await consume_inventory_item(
                interaction.user.id,
                item["id"],
                daily_limit=limite_uso or 0,
                guild_id=self.guild.id if role else None,
                role_id=role.id if role else None,
                role_duration=duration if role else 0,
                log_guild_id=self.guild.id,
                general_log_channel_id=LOG_CHANNEL_ID,
                log_user_display_name=discord.utils.escape_markdown(nombre_log),
                log_user_mention=interaction.user.mention,
                staff_role_id=STAFF_ROLE_ID,
            )
            if not consumption["ok"]:
                if role and assigned_new_role:
                    try:
                        await member.remove_roles(
                            role,
                            reason=(
                                f"Rollback: no se consumió item {item['nombre']}"
                            ),
                        )
                    except discord.HTTPException as rollback_error:
                        logger.error(
                            "No se pudo revertir rol %s de %s tras fallo de "
                            "consumo: %s",
                            role.id,
                            interaction.user.id,
                            rollback_error,
                        )
                if consumption["reason"] == "daily_limit":
                    return await interaction.followup.send(
                        f"⏳ Alcanzaste el límite diario de **{item['nombre']}**. "
                        "El item no fue consumido.",
                        ephemeral=True,
                    )
                if consumption["reason"] == "expired":
                    return await interaction.followup.send(
                        f"⌛ **{item['nombre']}** venció y ya no puede utilizarse. "
                        "El item no fue consumido.",
                        ephemeral=True,
                    )
                return await interaction.followup.send(
                    f"❌ Ya no tienes **{item['nombre']}** disponible en tu inventario. "
                    "El rol no fue activado por este uso.",
                    ephemeral=True,
                )
            consumed = True

            # El outbox fue creado en la misma transacción del consumo. Se intenta
            # entregar antes de tocar el panel; cualquier fallo queda para reintento.
            try:
                await _dispatch_item_use_logs(
                    self.bot,
                    event_ids=consumption.get("log_event_ids"),
                    limit=2,
                )
            except Exception:
                logger.exception(
                    "No se pudieron despachar inmediatamente los logs del uso "
                    "de item %s; permanecen pendientes en Aiven",
                    item["id"],
                )

            mensaje = item["mensaje_uso"] if item["mensaje_uso"] else f"Usaste {icono} **{item['nombre']}**."
            if role and consumption.get("expires_at"):
                mensaje += (
                    f"\n{role.mention} activo hasta "
                    f"<t:{int(consumption['expires_at'])}:F>."
                )
            if consumption.get("cd_boost"):
                mensaje += (
                    "\n⚡ Cooldowns de **/work, /crime, Dados (/jugar) y /rob** "
                    "reducidos al **50%** hasta "
                    f"<t:{int(consumption['cd_boost']['expires_at'])}:F>."
                )

            # El consumo ya fue confirmado: una falla visual no debe parecer
            # un fallo del artículo ni provocar un segundo uso por confusión.
            if not await _refresh_inventory_after_use(self.view, interaction.user.id):
                mensaje += (
                    "\nEl artículo se aplicó, pero el panel ya no pudo actualizarse. "
                    "Abre **/consultar** → **Inventario** para ver el estado actual."
                )
            await interaction.followup.send(
                content=f"{interaction.user.mention} {mensaje}",
                ephemeral=True,
            )

        except Exception:
            logger.exception(
                "ERROR usando item %s para usuario %s",
                self.item["id"],
                interaction.user.id,
            )
            if role and assigned_new_role and not consumed and member:
                try:
                    await member.remove_roles(
                        role,
                        reason=f"Rollback por error usando item {self.item['nombre']}",
                    )
                except discord.HTTPException as rollback_error:
                    logger.error(
                        "No se pudo revertir rol %s de %s: %s",
                        role.id,
                        interaction.user.id,
                        rollback_error,
                    )
            try:
                if consumed:
                    await interaction.followup.send(
                        f"✅ **{self.item['nombre']} fue utilizado correctamente**. "
                        "Abre **/consultar** → **Inventario** para comprobar el estado actual.",
                        ephemeral=True,
                    )
                else:
                    await interaction.followup.send(
                        f"❌ Ocurrió un error al usar **{self.item['nombre']}**. "
                        "El item no fue consumido; intenta utilizarlo nuevamente.",
                        ephemeral=True,
                    )
            except Exception:
                pass
        finally:
            if role_lock_acquired:
                role_lock.release()
            use_lock.release()


# ── INVENTARIO LAYOUT ──────────────────────────────────

async def _refresh_inventory_after_use(view: "InventarioLayout", user_id: int) -> bool:
    """Refresca el mensaje original sin afectar el consumo ya confirmado."""
    try:
        items = await get_inventory(user_id)
        message = view.message
        if message is None:
            return False
        if items:
            view.items = items
            view._build()
            await message.edit(view=view)
        else:
            view.stop()
            await message.delete()
        return True
    except discord.NotFound:
        return False  # Panel efímero eliminado o vencido; el uso ya quedó aplicado.
    except discord.HTTPException as error:
        logger.warning("No se pudo refrescar el inventario de %s: %s", user_id, error)
        return False
    except Exception:
        logger.exception("No se pudo refrescar el inventario de %s tras usar un item", user_id)
        return False

class InventoryPrevButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label="◀ Anterior",
            custom_id="inventario_prev",
        )

    async def callback(self, interaction: discord.Interaction):
        view: InventarioLayout = self.view
        if interaction.user.id != view.author_id:
            return await interaction.response.send_message(
                "❌ Este panel no fue generado por ti.", ephemeral=True
            )
        if view.page > 0:
            view.page -= 1
        await view._update(interaction)


class InventoryNextButton(discord.ui.Button):
    def __init__(self):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label="Siguiente ▶",
            custom_id="inventario_next",
        )

    async def callback(self, interaction: discord.Interaction):
        view: InventarioLayout = self.view
        if interaction.user.id != view.author_id:
            return await interaction.response.send_message(
                "❌ Este panel no fue generado por ti.", ephemeral=True
            )
        total_pages = max(
            1,
            (len(view.items) + INVENTORY_ITEMS_PER_PAGE - 1)
            // INVENTORY_ITEMS_PER_PAGE,
        )
        if view.page < total_pages - 1:
            view.page += 1
        await view._update(interaction)

class InventarioLayout(discord.ui.LayoutView):
    def __init__(self, items, author_id, guild, bot):
        super().__init__(timeout=60)
        self.items = items
        self.author_id = author_id
        self.guild = guild
        self.bot = bot
        self.message: discord.Message | discord.WebhookMessage | None = None
        self.page = 0
        self._build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        from bot import check_player_access
        return await check_player_access(interaction)

    def _build(self):
        try:
            self.clear_items()

            total_pages = max(
                1,
                (len(self.items) + INVENTORY_ITEMS_PER_PAGE - 1)
                // INVENTORY_ITEMS_PER_PAGE,
            )
            self.page = min(max(self.page, 0), total_pages - 1)
            start = self.page * INVENTORY_ITEMS_PER_PAGE
            page_items = self.items[start:start + INVENTORY_ITEMS_PER_PAGE]

            container = discord.ui.Container(accent_color=PURPLE)

            container.add_item(discord.ui.TextDisplay(
                f"## 🎒 INVENTARIO\n"
                f"<@{self.author_id}> Estos son los items que tienes actualmente.\n"
            ))
            container.add_item(discord.ui.Separator())

            for item in page_items:
                icono = item["icono"] if item["icono"] else "🔹"
                cantidad = item.get("cantidad", 1)
                vencimiento = ""
                expira_en = item.get("expira_en")
                if expira_en:
                    dias = max(0, int((float(expira_en) - time.time() + 86399) // 86400))
                    vencimiento = f"  Vence ➜ **{dias}d**"

                texto = discord.ui.TextDisplay(
                    f"{icono} **{item['nombre']}** x{cantidad}{vencimiento}"
                )

                if item["utilizable"]:
                    container.add_item(discord.ui.Section(
                        texto,
                        accessory=UseButton(item, self.author_id, self.guild, self.bot)
                    ))
                else:
                    container.add_item(texto)

            container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay(
                f"-# Página **{self.page + 1}/{total_pages}**  •  "
                f"Total: **{len(self.items)}** tipo(s) de item  •  "
                "Usa 💠 para consumir un item usable."
            ))

            self.add_item(container)

            if total_pages > 1:
                nav_row = discord.ui.ActionRow()
                previous = InventoryPrevButton()
                previous.disabled = self.page == 0
                next_button = InventoryNextButton()
                next_button.disabled = self.page >= total_pages - 1
                nav_row.add_item(previous)
                nav_row.add_item(next_button)
                self.add_item(nav_row)

        except Exception as e:
            logger.error(f"ERROR InventarioLayout._build: {e}")
            raise

    async def _update(self, interaction: discord.Interaction):
        self._build()
        await interaction.response.edit_message(view=self)

    async def on_timeout(self):
        pass


# ── SHOP COG ───────────────────────────────────────────


def format_tiempo_restante(segundos: int) -> str:
    if segundos <= 0:
        return "Expirado"

    dias = segundos // 86400
    horas = (segundos % 86400) // 3600
    minutos = (segundos % 3600) // 60

    if dias >= 1:
        return f"{dias} día{'s' if dias != 1 else ''}"
    if horas >= 1:
        return f"{horas} hora{'s' if horas != 1 else ''}"
    return f"{minutos} minuto{'s' if minutos != 1 else ''}"


class Shop(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._item_use_log_task = None
        self._item_expiration_task = None

    async def cog_load(self):
        # discord.py 2.7 lanza RuntimeError en wait_until_ready() si se llama
        # antes de login(). Los workers se crean en on_ready; en una recarga
        # con el bot ya conectado se arrancan aquí para no esperar otro evento.
        if self.bot.is_ready():
            self._ensure_workers()

    def _ensure_workers(self):
        from settings import TEST_MODE
        if TEST_MODE:
            return
        if self._item_use_log_task is None or self._item_use_log_task.done():
            self._item_use_log_task = asyncio.create_task(
                self._item_use_log_worker(),
                name="item-use-log-outbox",
            )
            self._item_use_log_task.add_done_callback(
                lambda task: _log_worker_failure(task, "item-use-log-outbox")
            )
        if self._item_expiration_task is None or self._item_expiration_task.done():
            self._item_expiration_task = asyncio.create_task(
                self._item_expiration_worker(),
                name="item-expiration-worker",
            )
            self._item_expiration_task.add_done_callback(
                lambda task: _log_worker_failure(task, "item-expiration-worker")
            )

    @commands.Cog.listener()
    async def on_ready(self):
        self._ensure_workers()

    def cog_unload(self):
        if self._item_use_log_task is not None:
            self._item_use_log_task.cancel()
        if self._item_expiration_task is not None:
            self._item_expiration_task.cancel()

    async def _item_use_log_worker(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                sent = await _dispatch_item_use_logs(self.bot, limit=25)
                sent += await _dispatch_cd_boost_expirations(self.bot, limit=25)
                await asyncio.sleep(5 if sent else 20)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error procesando logs pendientes de uso de items")
                await asyncio.sleep(20)

    async def _item_expiration_worker(self):
        """Limpia lotes vencidos cada 2h y repone los artículos recuperables."""
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                retiradas = 0
                repuestas = 0
                detalles = []
                while True:
                    resultado = await retirar_items_vencidos(ITEM_EXPIRATION_BATCH_SIZE)
                    retiradas += resultado["unidades_retiradas"]
                    repuestas += resultado["stock_repuesto"]
                    detalles.extend(resultado.get("detalles") or [])
                    if resultado["lotes"] < ITEM_EXPIRATION_BATCH_SIZE:
                        break

                if retiradas > 3:
                    channel = self.bot.get_channel(ITEM_EXPIRATION_CHANNEL_ID)
                    if channel is None:
                        channel = await self.bot.fetch_channel(ITEM_EXPIRATION_CHANNEL_ID)
                    if hasattr(channel, "send"):
                        await channel.send(
                            "Varios items vencidos fueron retirados y reestablecidos al Stock en **/tienda** 😉"
                        )
                await self._publicar_vencimientos(detalles)
                if retiradas:
                    logger.info(
                        "Retirados %s item(s) vencidos; %s unidad(es) repuestas al stock.",
                        retiradas,
                        repuestas,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error procesando vencimientos de inventario")
            await asyncio.sleep(ITEM_EXPIRATION_WORKER_SECONDS)

    async def _publicar_vencimientos(self, detalles):
        """Publica en el canal de logs los ítems vencidos y devueltos al stock."""
        if not detalles:
            return

        channel = self.bot.get_channel(LOG_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(LOG_CHANNEL_ID)
            except Exception:
                logger.exception(
                    "No se pudo obtener el canal de logs de vencimientos"
                )
                return
        if not hasattr(channel, "send"):
            logger.warning(
                "El canal de logs de vencimientos (%s) no permite mensajes",
                LOG_CHANNEL_ID,
            )
            return

        agrupados = {}
        for detalle in detalles:
            cantidad = int(detalle.get("cantidad") or 0)
            if cantidad <= 0:
                continue
            item_id = detalle.get("item_id")
            actual = agrupados.get(item_id)
            if actual is None:
                agrupados[item_id] = {
                    "item_id": item_id,
                    "nombre": detalle.get("nombre") or f"Ítem {item_id}",
                    "cantidad": cantidad,
                }
            else:
                actual["cantidad"] += cantidad

        for detalle in agrupados.values():
            cantidad = int(detalle["cantidad"])
            nombre = detalle["nombre"]
            if cantidad == 1:
                mensaje = (
                    f"{cantidad} {nombre} ha vencido en el inventario de alguien "
                    "y ha sido devuelto a la tienda para ser comprado nuevamente!"
                )
            else:
                mensaje = (
                    f"{cantidad} {nombre} han vencido en el inventario de alguien "
                    "y han sido devueltos a la tienda para ser comprados nuevamente!"
                )
            try:
                await asyncio.wait_for(
                    channel.send(
                        mensaje,
                        allowed_mentions=discord.AllowedMentions.none(),
                    ),
                    timeout=10,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "No se pudo publicar el vencimiento del ítem %s",
                    detalle.get("item_id"),
                )

    async def info(self, ctx, *, nombre: str = None):
        if nombre is None:
            return await ctx.send("❌ Abre **/consultar** → **Info** e indica el nombre del artículo.")

        item = await get_item_by_name(nombre)
        if not item:
            return await ctx.send(f"❌ Item `{nombre}` no encontrado en la tienda.")

        icono = item["icono"] if item["icono"] else "🔹"

        if item["stock"] == -1:
            stock_txt = "∞ Ilimitado"
        elif item["stock"] == 0:
            stock_txt = "❌ Agotado"
        else:
            stock_txt = str(item["stock"])

        usable_txt = "✅ Sí" if item["utilizable"] else "❌ No"

        embed = discord.Embed(
            title=f"{icono} {item['nombre']}",
            description=item.get("descripcion_larga") or "*Sin descripción disponible.*",
            color=discord.Color.purple()
        )
        embed.add_field(name="💰 Precio", value=f"{item['precio']} {COIN}", inline=True)
        embed.add_field(name="📦 Stock", value=stock_txt, inline=True)
        embed.add_field(name="🎯 Usable", value=usable_txt, inline=True)
        if item.get("caduca_dias", 0):
            embed.add_field(
                name="⌛ Vencimiento",
                value=f"{item['caduca_dias']} día(s) desde la compra.",
                inline=True,
            )
        if item.get("cd_boost"):
            embed.add_field(
                name="⚡ CD Boost",
                value="Reduce 50% los cooldowns compatibles durante 180 minutos.",
                inline=False,
            )

        duracion = item.get("duracion", 0)
        if item["rol_id"] and duracion is not None:
            if duracion == 0:
                dur_txt = "Permanente"
            elif duracion >= 86400:
                dur_txt = f"{int(duracion // 86400)} día(s)"
            elif duracion >= 3600:
                dur_txt = f"{int(duracion // 3600)} hora(s)"
            else:
                dur_txt = f"{int(duracion // 60)} minuto(s)"
            embed.add_field(name="⏳ Duración del Cargo", value=dur_txt, inline=True)

        await ctx.send(embed=embed)

    async def tiempo_restante(self, ctx):
        cargos = cache.get_cargos_cache().get(ctx.author.id, [])
        ahora = time.time()

        roles_activos = []
        for cargo in cargos:
            expira_en = cargo.get("expira_en", 0)
            if expira_en <= ahora:
                continue

            guild = self.bot.get_guild(cargo.get("guild_id", ctx.guild.id)) if self.bot else ctx.guild
            role = guild.get_role(int(cargo["rol_id"])) if guild else None
            if role or cargo.get("rol_id"):
                roles_activos.append((role, int(expira_en - ahora), cargo.get("rol_id")))

        if not roles_activos:
            embed = discord.Embed(
                title="🟢 ROLES - TIEMPO RESTANTE",
                description="No tienes roles temporales activos en este momento.",
                color=discord.Color.green()
            )
            return await ctx.reply(embed=embed)

        lines = [
            "🟢 **ROLES - TIEMPO RESTANTE**",
            ""
        ]
        for role, segundos, rol_id in roles_activos:
            role_mention = role.mention if role else f"<@&{rol_id}>"
            lines.append(f"➔ {role_mention} - {format_tiempo_restante(segundos)}")

        embed = discord.Embed(
            description="\n".join(lines),
            color=discord.Color.green()
        )

        await ctx.reply(embed=embed)

    async def inventario(self, ctx):
        try:
            items = await get_inventory(ctx.author.id)
            if not items:
                return await ctx.send(f"🎒 {ctx.author.mention} Tu inventario está vacío.")

            import asyncio
            view = InventarioLayout(items, ctx.author.id, ctx.guild, self.bot)
            msg = await ctx.send(view=view)
            view.message = msg

            async def auto_delete():
                await asyncio.sleep(60)
                try:
                    await msg.delete()
                except Exception:
                    pass

            asyncio.create_task(auto_delete())

        except Exception as e:
            logger.error(f"ERROR inventario command: {e}")
            await ctx.send(f"❌ Error al abrir inventario: `{e}`")


async def setup(bot):
    await bot.add_cog(Shop(bot))
