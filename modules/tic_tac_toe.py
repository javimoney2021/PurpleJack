import asyncio
from functools import lru_cache
import logging
import random
import time

import discord
from discord.ext import commands

from core.christmas_rules import gift_notice
from core.config import COIN, COORDINADOR_ROLE_ID, JUGAR_MIN_BET, VIEJA_UNAVAILABLE, vieja_config
from core.database import (
    clear_user_game_cooldown,
    TIC_TAC_TOE_GAME, get_user, refund_wager_session, renew_tic_tac_toe_wagers,
    reserve_tic_tac_toe_wagers, settle_wager_session,
)

logger = logging.getLogger(__name__)
JOIN_SECONDS = 10
TURN_SECONDS = 10
BOT_THINK_SECONDS = 2
THUMBNAIL_URL = (
    "https://pub-a09b3609b6b34dfab5c7aa7742cd1a8a.r2.dev/"
    "Purple%20jack%20Harcode/Vieja.png"
)
LINES = ((0, 1, 2), (3, 4, 5), (6, 7, 8), (0, 3, 6), (1, 4, 7),
         (2, 5, 8), (0, 4, 8), (2, 4, 6))
SYMBOLS = ("▫️", "❌", "🔵")
NO_MENTIONS = discord.AllowedMentions.none()


def is_coordinator(member):
    return not member.bot and any(role.id == COORDINADOR_ROLE_ID for role in getattr(member, "roles", ()))


def winning_line(board):
    return next((line for line in LINES if board[line[0]] and
                 board[line[0]] == board[line[1]] == board[line[2]]), ())


def _place(board, index, mark):
    return board[:index] + (mark,) + board[index + 1:]


@lru_cache(maxsize=8192)
def _minimax(board, mark):
    line = winning_line(board)
    if line:
        score = 1 + board.count(0)
        return score if board[line[0]] == mark else -score
    if 0 not in board:
        return 0
    return max(-_minimax(_place(board, i, mark), 3 - mark)
               for i, cell in enumerate(board) if not cell)


def choose_bot_move(board, mark):
    open_cells = [i for i, cell in enumerate(board) if not cell]
    for tactical_mark in (mark, 3 - mark):
        moves = [i for i in open_cells if winning_line(_place(board, i, tactical_mark))]
        if moves:
            return random.choice(moves)
    scores = {i: -_minimax(_place(board, i, mark), 3 - mark) for i in open_cells}
    best = max(scores.values())
    options = [i for i, score in scores.items() if score == best]
    alternatives = [i for i, score in scores.items() if score < best]
    return random.choice(alternatives if alternatives and random.random() < .10 else options)


class Square(discord.ui.Button):
    def __init__(self, index, mark, *, finished=False, green=False):
        disabled = finished or bool(mark)
        style = (discord.ButtonStyle.success if green else
                 discord.ButtonStyle.secondary if disabled else discord.ButtonStyle.primary)
        super().__init__(row=index // 3, emoji=SYMBOLS[mark], disabled=disabled, style=style)
        self.index = index

    async def callback(self, interaction):
        await self.view.match.click(interaction, self.index, self.view.version)


class Board(discord.ui.View):
    def __init__(self, match, line=()):
        super().__init__(timeout=120)
        self.match = match
        self.version = match.version
        for i, mark in enumerate(match.board):
            self.add_item(Square(i, mark, finished=match.done, green=i in line))
        if match.done:
            self.stop()


class Lobby(discord.ui.View):
    def __init__(self, match):
        super().__init__(timeout=30)
        self.match = match

    @discord.ui.button(label="Entrar", style=discord.ButtonStyle.primary)
    async def enter(self, interaction, button):
        await self.match.join(interaction)


class Match:
    def __init__(self, cog, owner, bot_user, bet, session_id):
        self.cog, self.owner, self.bot_user = cog, owner, bot_user
        self.bet, self.session_id = bet, session_id
        self.lock = asyncio.Lock()
        self.board = (0,) * 9
        self.version = 0
        self.players = {}
        self.wagers = {}
        self.turn = 0
        self.done = False
        self.message = self.view = self.timer = None
        self.deadline = 0
        self.intro = ""

    def embed(self, description):
        embed = discord.Embed(title="🎮 3 en Raya", description=description, color=discord.Color.gold())
        return embed.set_thumbnail(url=THUMBNAIL_URL)

    async def open(self, ctx):
        self.view = Lobby(self)
        self.message = await ctx.send(embed=self.embed(
            f"🎮 {self.owner.mention} ha iniciado una partida de 3 en Raya.\n"
            f"**Apuesta por jugador:** {self.bet:,} {COIN}\n"
            "Pulsa **Entrar** en los próximos 10 segundos."
        ), view=self.view, allowed_mentions=NO_MENTIONS)
        self.deadline = asyncio.get_running_loop().time() + JOIN_SECONDS
        self.timer = asyncio.create_task(self.on_clock(0, JOIN_SECONDS, False))

    async def join(self, interaction):
        from bot import check_player_access

        user = interaction.user
        if user.id == self.owner.id or user.bot:
            return await interaction.response.send_message("No puedes entrar en esta partida.", ephemeral=True)
        if not await check_player_access(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            if self.done or self.players or asyncio.get_running_loop().time() >= self.deadline:
                message = "La convocatoria ya se cerró."
            elif user.id in self.cog.active:
                message = "Ya participas en un 3 en Raya."
            else:
                self.cog.active[user.id] = self
                try:
                    message = await self.start(user)
                except Exception:
                    await self.abort()
                    message = "No pude iniciar la partida."
                finally:
                    if not self.players and self.cog.active.get(user.id) is self:
                        self.cog.active.pop(user.id)
            await interaction.followup.send(message or "Entraste a la partida.", ephemeral=True)

    async def start(self, rival):
        if not vieja_config["active"]:
            await self.finish(VIEJA_UNAVAILABLE)
            return VIEJA_UNAVAILABLE
        bypass_ids = tuple(user.id for user in (self.owner, rival) if is_coordinator(user))
        result = await reserve_tic_tac_toe_wagers(
            self.session_id, (self.owner.id, rival.id), self.bet, balance_bypass_ids=bypass_ids,
        )
        if not result["ok"]:
            if result["reason"] == "cooldown":
                cooldown_notice = f"3 en Raya estará disponible <t:{int(result['expires_at'])}:R>."
                if result["user_id"] == self.owner.id:
                    await self.finish(cooldown_notice, cooldowns={self.owner.id: result["expires_at"]})
                return cooldown_notice
            if result.get("user_id") == self.owner.id:
                await self.finish("El creador ya no puede cubrir la apuesta o está en otra partida.")
                return "La partida fue cancelada."
            if rival.id == self.bot_user.id:
                if result["reason"] == "insufficient_balance" and result.get("user_id") == rival.id:
                    await clear_user_game_cooldown(self.owner.id, TIC_TAC_TOE_GAME)
                    text = (f"En estos momentos {rival.mention} no tiene saldo para jugar... Se lo robaron todo.\n"
                            "Puedes volver a intentar con otro rival sin esperar.")
                else:
                    text = "PurpleJack no está disponible para jugar en este momento."
                await self.finish(text)
                return text
            return "No puedes cubrir la apuesta o ya estás en otra partida."

        self.wagers = result["wagers"]
        self.players = dict(enumerate(random.sample([self.owner, rival], 2), 1))
        self.turn = random.choice((1, 2))
        self.intro = f"🎮 El jugador {rival.mention} ha entrado al 3 en Raya VS {self.owner.mention}.\n"
        await self.show_turn()
        return None

    async def replace_view(self, embed, view):
        old_view = self.view
        await self.message.edit(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
        self.view = view
        if old_view:
            old_view.stop()

    def player_lines(self):
        return " · ".join(f"{SYMBOLS[i]} {user.mention}" for i, user in self.players.items())

    def cancel_timer(self):
        if self.timer and self.timer is not asyncio.current_task():
            self.timer.cancel()
        self.timer = None

    async def show_turn(self):
        self.cancel_timer()
        self.version += 1
        current = self.players[self.turn]
        nick = discord.utils.escape_markdown(discord.utils.escape_mentions(current.display_name))
        await self.replace_view(self.embed(
            f"{self.intro}{self.player_lines()}\n**Turno:** {nick}\n"
            f"**Pozo:** {self.bet * 2:,} {COIN}"
        ), Board(self))
        self.intro = ""
        self.deadline = asyncio.get_running_loop().time() + TURN_SECONDS
        bot_turn = current.id == self.bot_user.id
        self.timer = asyncio.create_task(self.on_clock(self.version, BOT_THINK_SECONDS if bot_turn else TURN_SECONDS, bot_turn))

    async def click(self, interaction, index, version):
        allowed = any(interaction.user.id == user.id for user in self.players.values())
        if not allowed:
            return await interaction.response.send_message("No participas en esta partida.", ephemeral=True)
        from bot import check_player_access
        if not await check_player_access(interaction):
            return
        await interaction.response.defer()
        async with self.lock:
            if (self.done or version != self.version or self.players[self.turn].id != interaction.user.id
                    or self.board[index] or asyncio.get_running_loop().time() >= self.deadline):
                return await interaction.followup.send("No puedes marcar esa casilla en este turno.", ephemeral=True)
            try:
                await self.move(index)
            except Exception:
                await self.abort()

    async def on_clock(self, version, delay, bot_turn):
        await asyncio.sleep(delay)
        async with self.lock:
            if self.done or version != self.version:
                return
            try:
                if not self.players:
                    await self.start(self.bot_user)
                elif bot_turn and asyncio.get_running_loop().time() < self.deadline:
                    await self.move(choose_bot_move(self.board, self.turn))
                else:
                    await self.settle(3 - self.turn, (), inactivity=True)
            except Exception:
                await self.abort()

    async def move(self, index):
        self.board = _place(self.board, index, self.turn)
        line = winning_line(self.board)
        if line or 0 not in self.board:
            await self.settle(self.turn if line else None, line)
            return
        if not await renew_tic_tac_toe_wagers(self.session_id):
            await self.cancel("La partida venció.")
            return
        self.turn = 3 - self.turn
        await self.show_turn()

    async def settle(self, winner, line, *, inactivity=False):
        if winner is None:
            payouts = {wid: self.bet for wid in self.wagers.values()}
            text = f"🤝 Empate. Ambos recuperan **{self.bet:,}** {COIN}."
        else:
            user = self.players[winner]
            loser = self.players[3 - winner]
            payouts = {self.wagers[user.id]: self.bet * 2}
            text = (f"🏆 ¡Felicidades {user.mention}! Has vencido a {loser.mention} "
                    f"y ganas el pozo de **{self.bet * 2:,}** {COIN}.")
            if inactivity:
                text += " El rival perdió por inactividad."
        cooldown_seconds = vieja_config["cooldown_seconds"]
        expires_at = time.time() + cooldown_seconds
        cooldowns = {uid: expires_at for uid in self.wagers if uid != self.bot_user.id} if cooldown_seconds else {}
        humans = tuple(uid for uid in self.wagers if uid != self.bot_user.id)
        result = await settle_wager_session(self.session_id, payouts, game_cooldowns=cooldowns or None,
                                            gift_players=humans)
        if not result["ok"]:
            await self.cancel("La partida ya no está activa.")
            return
        for uid, amount in result.get("gifts", {}).items():
            text += f"\n<@{uid}> · {gift_notice(TIC_TAC_TOE_GAME, amount).strip()}"
        await self.finish(text, line, cooldowns=cooldowns)

    async def finish(self, text, line=(), *, cooldowns=None):
        self.done = True
        self.cancel_timer()
        for uid, game in tuple(self.cog.active.items()):
            if game is self:
                self.cog.active.pop(uid)
        if self.message:
            view = Board(self, line) if self.players else self.view
            if not self.players and view:
                for child in view.children:
                    child.disabled = True
            try:
                await self.replace_view(self.embed(text), view)
            except discord.HTTPException:
                logger.warning("No se pudo mostrar el cierre de 3 en Raya %s", self.session_id)
            finally:
                if view:
                    view.stop()
                if self.view:
                    self.view.stop()
        from modules.player_panels import notify_game_finished
        cooldowns = cooldowns or {}
        for uid in {self.owner.id, *cooldowns}:
            await notify_game_finished(uid, TIC_TAC_TOE_GAME, cooldowns.get(uid, 0))

    async def abort(self):
        logger.exception("Error en 3 en Raya %s", self.session_id)
        await self.cancel("Partida cancelada.")

    async def cancel(self, reason):
        try:
            refunded = await refund_wager_session(self.session_id)
            text = reason + (" Apuestas devueltas." if refunded else "")
        except Exception:
            logger.exception("El recuperador reintentará el reembolso de %s", self.session_id)
            text = "Partida cancelada. Las apuestas pendientes se devolverán automáticamente."
        await self.finish(text)


class TicTacToe(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.active = {}
        self.closing = False

    async def tres_en_raya(self, ctx, bet):
        owner = ctx.author
        if not vieja_config["active"]:
            return await ctx.interaction.followup.send(VIEJA_UNAVAILABLE, ephemeral=True)
        coordinator = is_coordinator(owner)
        if self.closing:
            return await ctx.interaction.followup.send("El juego no admite nuevas partidas en este momento.", ephemeral=True)
        if owner.id in self.active:
            return await ctx.interaction.followup.send("Ya participas en un 3 en Raya.", ephemeral=True)
        if not JUGAR_MIN_BET <= bet <= vieja_config["max_bet"]:
            return await ctx.interaction.followup.send(
                f"La apuesta debe estar entre {JUGAR_MIN_BET} y **{vieja_config['max_bet']:,}** {COIN}.", ephemeral=True,
            )
        bot_user = self.bot.user
        match = Match(self, owner, bot_user, bet, f"tres-en-raya:{ctx.interaction.id}")
        self.active[owner.id] = match
        try:
            if not coordinator and (await get_user(owner.id))["balance"] < bet:
                self.active.pop(owner.id, None)
                return await ctx.interaction.followup.send("No tienes saldo para cubrir la apuesta.", ephemeral=True)
            async with match.lock:
                if self.closing or match.done:
                    self.active.pop(owner.id, None)
                    return await ctx.interaction.followup.send("El juego se está cerrando.", ephemeral=True)
                await match.open(ctx)
        except Exception:
            self.active.pop(owner.id, None)
            raise

    async def cancel_active(self):
        self.closing = True
        for match in set(self.active.values()):
            async with match.lock:
                if not match.done:
                    try:
                        await match.cancel("Partida cancelada por reinicio.")
                    except Exception:
                        logger.exception("No se pudo cerrar 3 en Raya antes del reinicio")


async def setup(bot):
    await bot.add_cog(TicTacToe(bot))
