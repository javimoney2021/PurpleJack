import asyncio
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from core import cache, database
from core.config import COORDINADOR_ROLE_ID, VIEJA_UNAVAILABLE
from modules import tic_tac_toe as ttt


def member(uid, *, bot=False, roles=()):
    return SimpleNamespace(id=uid, mention=f"<@{uid}>", display_name=f"Jugador {uid}", bot=bot, roles=roles)


class TicTacToeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = member(1)
        self.jack = member(9, bot=True)
        self.cog = ttt.TicTacToe(SimpleNamespace(user=self.jack))
        self.match = ttt.Match(self.cog, self.owner, self.jack, 500, "test-session")
        self.match.message = SimpleNamespace(edit=AsyncMock())
        self.match.deadline = asyncio.get_running_loop().time() + 60
        self.cog.active[1] = self.match
        self.addAsyncCleanup(self.stop_timer)

    async def stop_timer(self):
        timer = self.match.timer
        self.match.cancel_timer()
        if timer:
            await asyncio.gather(timer, return_exceptions=True)

    def test_all_win_lines_and_tactics(self):
        for line in ttt.LINES:
            board = tuple(1 if i in line else 0 for i in range(9))
            self.assertEqual(ttt.winning_line(board), line)
        self.assertFalse(ttt.winning_line((1, 2, 1, 1, 2, 2, 2, 1, 1)))
        self.assertEqual(ttt.choose_bot_move((1, 1, 0, 2, 2, 0, 0, 0, 0), 2), 5)
        self.assertEqual(ttt.choose_bot_move((1, 1, 0, 2, 0, 0, 0, 0, 0), 2), 2)
        self.assertEqual(ttt._minimax((0,) * 9, 1), 0)

    def test_shared_embed_includes_thumbnail(self):
        self.assertEqual(self.match.embed("Convocatoria").thumbnail.url, ttt.THUMBNAIL_URL)

    def test_available_cells_are_blue_and_occupied_cells_are_gray(self):
        self.match.board = (1, 0, 0, 0, 2, 0, 0, 0, 0)
        for cell in ttt.Board(self.match).children:
            occupied = cell.index in {0, 4}
            self.assertEqual(cell.disabled, occupied)
            self.assertEqual(cell.style.value, 2 if occupied else 1)

    async def test_player_without_coordinator_role_can_open_match(self):
        self.cog.active.clear()
        ctx = SimpleNamespace(author=self.owner, interaction=SimpleNamespace(id=123, followup=SimpleNamespace(send=AsyncMock())))
        with patch.object(ttt, "get_user", new=AsyncMock(return_value={"balance": 1000})) as get_user, \
             patch.object(ttt.Match, "open", new_callable=AsyncMock) as open_match:
            await self.cog.tres_en_raya(ctx, 1000)
        get_user.assert_awaited_once_with(self.owner.id)
        open_match.assert_awaited_once_with(ctx)
        self.assertIn(self.owner.id, self.cog.active)

    async def test_disabled_game_and_updated_bet_cap(self):
        self.cog.active.clear()
        self.owner.roles = [SimpleNamespace(id=COORDINADOR_ROLE_ID)]
        send = AsyncMock()
        ctx = SimpleNamespace(author=self.owner, interaction=SimpleNamespace(followup=SimpleNamespace(send=send)))
        with patch.dict(ttt.vieja_config, active=False):
            await self.cog.tres_en_raya(ctx, 1000)
        send.assert_awaited_once_with(VIEJA_UNAVAILABLE, ephemeral=True)
        with patch.dict(ttt.vieja_config, active=True, max_bet=1500):
            await self.cog.tres_en_raya(ctx, 999)
            self.assertIn("1000", send.await_args.args[0])
            await self.cog.tres_en_raya(ctx, 1501)
        self.assertIn("1,500", send.await_args.args[0])
        self.assertFalse(self.cog.active)

    async def test_cooldown_is_passed_to_settlement_for_humans_only(self):
        self.match.players = {1: self.owner, 2: self.jack}
        self.match.wagers = {1: "a", 9: "b"}
        with patch.dict(ttt.vieja_config, cooldown_seconds=300), \
             patch.object(ttt.time, "time", return_value=1000), \
             patch.object(ttt, "settle_wager_session", new=AsyncMock(return_value={"ok": True})) as pay:
            await self.match.settle(1, ())
        pay.assert_awaited_once_with("test-session", {"a": 1000}, game_cooldowns={1: 1300}, gift_players=(1,))

    async def test_staff_commands_edit_and_toggle(self):
        from modules.staff import Staff

        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      edit_original_response=AsyncMock())
        staff = Staff(None)
        self.assertTrue(Staff.vieja_edit.checks and Staff.vieja_alternar.checks)
        with patch("modules.staff.edit_vieja_config", new=AsyncMock(return_value={
            "cooldown_seconds": 1200, "max_bet": 1500,
        })) as edit, patch("modules.staff.toggle_vieja_config", new=AsyncMock(return_value=False)):
            await Staff.vieja_edit.callback(staff, interaction, "20", 1500)
            interaction.response.send_message.assert_awaited_once()
            edit.assert_not_awaited()
            await Staff.vieja_edit.callback(staff, interaction, "20m", 1500)
            edit.assert_awaited_once_with(1200, 1500)
            self.assertIn("20m", interaction.edit_original_response.await_args.kwargs["content"])
            await Staff.vieja_alternar.callback(staff, interaction)
        self.assertEqual(interaction.edit_original_response.await_args.kwargs["content"], VIEJA_UNAVAILABLE)

    async def test_only_one_join_and_same_message_becomes_board(self):
        clicks = [SimpleNamespace(user=member(i), response=SimpleNamespace(defer=AsyncMock()),
                                  followup=SimpleNamespace(send=AsyncMock())) for i in (2, 3)]
        result = {"ok": True, "wagers": {1: "a", 2: "b"}}
        with patch("bot.check_player_access", new=AsyncMock(return_value=True)), \
             patch.object(ttt, "reserve_tic_tac_toe_wagers", new=AsyncMock(return_value=result)) as reserve:
            await asyncio.gather(*(self.match.join(click) for click in clicks))
            await self.match.on_clock(0, 0, False)
        reserve.assert_awaited_once_with("test-session", (1, 2), 500, balance_bypass_ids=())
        self.match.message.edit.assert_awaited_once()
        board = self.match.message.edit.await_args.kwargs["view"]
        self.assertEqual([cell.row for cell in board.children], [0]*3 + [1]*3 + [2]*3)
        self.assertIn("ha entrado al 3 en Raya", self.match.message.edit.await_args.kwargs["embed"].description)
        self.assertEqual(self.match.message.edit.await_args.kwargs["embed"].thumbnail.url, ttt.THUMBNAIL_URL)
        self.assertEqual(set(self.cog.active), {1, 2})

    async def test_bot_without_balance_ends_without_settlement(self):
        self.match.view = ttt.Lobby(self.match)
        with patch.object(ttt, "reserve_tic_tac_toe_wagers", new=AsyncMock(return_value={
            "ok": False, "reason": "insufficient_balance", "user_id": 9,
        })), patch.object(ttt, "settle_wager_session", new_callable=AsyncMock) as settle, \
             patch.object(ttt, "clear_user_game_cooldown", new_callable=AsyncMock) as reset:
            await self.match.on_clock(0, 0, False)
        settle.assert_not_awaited()
        reset.assert_awaited_once_with(self.owner.id, database.TIC_TAC_TOE_GAME)
        args = self.match.message.edit.await_args.kwargs
        self.assertIn("<@9> no tiene saldo para jugar... Se lo robaron todo.", args["embed"].description)
        self.assertIn("sin esperar", args["embed"].description)
        self.assertTrue(args["view"].children[0].disabled)
        self.assertFalse(self.cog.active)

    async def test_winning_move_pays_once_and_marks_green(self):
        self.match.players = {1: self.owner, 2: member(2)}
        self.match.wagers = {1: "a", 2: "b"}
        self.match.turn = 1
        self.match.board = (1, 1, 0, 2, 2, 0, 0, 0, 0)
        click = SimpleNamespace(user=self.owner, response=SimpleNamespace(defer=AsyncMock()),
                                followup=SimpleNamespace(send=AsyncMock()))
        with patch("bot.check_player_access", new=AsyncMock(return_value=True)), \
             patch.object(ttt, "settle_wager_session", new=AsyncMock(return_value={"ok": True})) as pay:
            await asyncio.gather(self.match.click(click, 2, 0), self.match.click(click, 2, 0))
        pay.assert_awaited_once_with("test-session", {"a": 1000}, game_cooldowns=None, gift_players=(1, 2))
        self.assertEqual(self.match.message.edit.await_args.kwargs["embed"].description,
                         f"🏆 ¡Felicidades <@1>! Has vencido a <@2> y ganas el pozo de **1,000** {ttt.COIN}.")
        self.assertEqual(self.match.message.edit.await_args.kwargs["embed"].thumbnail.url, ttt.THUMBNAIL_URL)
        board = self.match.message.edit.await_args.kwargs["view"]
        self.assertTrue(all(cell.disabled for cell in board.children))
        self.assertEqual([cell.index for cell in board.children if cell.style.value == 3], [0, 1, 2])

    async def test_turn_timer_pays_opponent_and_tie_refunds_both(self):
        for timeout, payouts in [(True, {"b": 1000}), (False, {"a": 500, "b": 500})]:
            match = ttt.Match(self.cog, self.owner, self.jack, 500, "test-session")
            match.players = {1: self.owner, 2: member(2)}
            match.wagers = {1: "a", 2: "b"}
            match.turn = 1
            match.board = (1, 2, 1, 1, 2, 2, 2, 1, 0)
            with patch.object(ttt, "settle_wager_session", new=AsyncMock(return_value={"ok": True})) as pay:
                if timeout:
                    await match.on_clock(0, 0, False)
                else:
                    await match.move(8)
            pay.assert_awaited_once_with("test-session", payouts, game_cooldowns=None, gift_players=(1, 2))

    async def test_gifts_are_credited_only_for_humans_during_drop(self):
        for active, payouts, humans, expected in (
            (True, {"a": 1000}, (1, 2), {1: 4, 2: 1}),
            (True, {"b": 1000}, (1,), {1: 1}),
            (True, {"a": 500, "b": 500}, (1, 2), {}),
            (False, {"a": 1000}, (1, 2), {}),
        ):
            with self.subTest(active=active, payouts=payouts, humans=humans):
                conn, pool = MagicMock(), MagicMock()
                pool.acquire.return_value.__aenter__.return_value = conn
                rows = [{"id": wid, "user_id": uid, "game": database.TIC_TAC_TOE_GAME, "amount": 500,
                         "source": "balance", "expires_at": float("inf")} for uid, wid in ((1, "a"), (2, "b"))]
                conn.fetch = AsyncMock(side_effect=[rows, [], rows])
                conn.fetchrow = AsyncMock(return_value={"balance": 1000})
                conn.execute = AsyncMock()
                with patch.object(database, "pool", pool), patch.object(database, "get_user", new_callable=AsyncMock), \
                     patch.object(cache, "get_cached", return_value={"balance": 0}), \
                     patch.object(cache, "set_cache"), patch.object(cache, "set_christmas_gift_balance") as sync, \
                     patch.object(database, "christmas_drop_active", return_value=active), \
                     patch.object(database, "_credit_christmas_gifts", new=AsyncMock(side_effect=expected.values())) as credit, \
                     patch("core.christmas_rules.random.randint", return_value=4):
                    result = await database.settle_wager_session("s", payouts, gift_players=humans)
                self.assertEqual(result["gifts"], expected)
                self.assertEqual([call.args[1:] for call in credit.await_args_list], list(expected.items()))
                self.assertEqual([call.args for call in sync.call_args_list], list(expected.items()))

    async def test_human_turn_has_ten_second_limit(self):
        self.match.players = {1: self.owner, 2: self.jack}
        self.match.turn = 1
        with patch.object(self.match, "on_clock", new=AsyncMock()) as clock:
            await self.match.show_turn()
            await self.match.timer
        clock.assert_awaited_once_with(1, 10, False)

    async def test_bot_gets_internal_two_second_delay(self):
        self.match.players = {1: self.owner, 2: self.jack}
        self.match.turn = 2
        with patch.object(self.match, "on_clock", new=AsyncMock()) as clock:
            await self.match.show_turn()
            await self.match.timer
        clock.assert_awaited_once_with(1, 2, True)
        description = self.match.message.edit.await_args.kwargs["embed"].description
        self.assertIn("**Turno:** Jugador 9", description.splitlines())
        self.assertNotIn("segundos", description)

    async def test_database_checks_both_balances_before_debiting(self):
        conn, pool = MagicMock(), MagicMock()
        pool.acquire.return_value.__aenter__.return_value = conn
        conn.fetchval = AsyncMock(side_effect=[False, None])
        conn.fetch = AsyncMock(return_value=[{"id": 1, "balance": 1000}, {"id": 9, "balance": 0}])
        conn.fetchrow = AsyncMock(return_value=None)
        conn.execute = AsyncMock()
        with patch.object(database, "pool", pool):
            result = await database.reserve_tic_tac_toe_wagers("s", (1, 9), 1000)
        self.assertEqual(result, {"ok": False, "reason": "insufficient_balance", "user_id": 9})
        self.assertEqual(conn.fetchrow.await_count, 1)
        self.assertIn("FROM game_cooldowns", conn.fetchrow.await_args.args[0])
        self.assertNotIn("INSERT INTO wagers", conn.execute.await_args.args[0])

    async def test_database_reserves_two_wagers_in_the_same_transaction(self):
        conn, pool = MagicMock(), MagicMock()
        pool.acquire.return_value.__aenter__.return_value = conn
        conn.fetchval = AsyncMock(side_effect=[False, None])
        conn.fetch = AsyncMock(return_value=[{"id": 1, "balance": 0}, {"id": 9, "balance": 1100}])
        conn.fetchrow = AsyncMock(side_effect=[None, {"balance": -1000}, {"balance": 100}])
        conn.execute = AsyncMock()
        with patch.object(database, "pool", pool), patch.object(cache, "set_cache") as sync:
            result = await database.reserve_tic_tac_toe_wagers("s", (9, 1), 1000, balance_bypass_ids=(1,))
        self.assertTrue(result["ok"])
        self.assertEqual(set(result["wagers"]), {1, 9})
        conn.transaction.assert_called_once()
        self.assertEqual([call.args[1:] for call in conn.fetchrow.await_args_list[1:]], [(1, 1000), (9, 1000)])
        self.assertEqual([call.args[1:6] for call in conn.execute.await_args_list[1:]], [
            (result["wagers"][uid], "s", database.TIC_TAC_TOE_GAME, uid, 1000) for uid in (1, 9)
        ])
        self.assertEqual([call.args for call in sync.call_args_list], [(1, {"balance": -1000}), (9, {"balance": 100})])

    async def test_restart_recovery_refunds_once_per_expired_session(self):
        conn, pool = MagicMock(), MagicMock()
        pool.acquire.return_value.__aenter__.return_value = conn
        conn.fetch = AsyncMock(return_value=[
            {"id": wid, "game": database.TIC_TAC_TOE_GAME, "session_id": "s"} for wid in ("a", "b")
        ])
        with patch.object(database, "pool", pool), \
             patch.object(database, "finalize_wager_session", new=AsyncMock(return_value={"count": 2})) as refund, \
             patch.object(database, "refund_wager", new_callable=AsyncMock) as single:
            self.assertEqual(await database.recover_pending_wagers(), 2)
        refund.assert_awaited_once_with("s", refund=True, only_if_expired=True)
        single.assert_not_awaited()
