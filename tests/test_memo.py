import asyncio
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from core import database
from modules import memo


class MemoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.view = memo.MemoView(SimpleNamespace(id=42, nick=None, display_name="Jugador"), 100,
                                  memo.EMOJIS_PARES * 2, "wager")
        self.addCleanup(self.view.stop)
        self.click = SimpleNamespace(user=self.view.author,
                                     response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
                                     followup=SimpleNamespace(send=AsyncMock()))
        self.view._editar_tablero = AsyncMock()

    async def tap(self, *indices):
        for i in indices:
            await self.view._make_callback(i)(self.click)

    async def test_board_uses_only_native_emoji_in_each_cell_state(self):
        def check_board(visible=(), *, closed=False):
            rows = [row["components"] for row in self.view.to_components()]
            self.assertEqual([len(row) for row in rows], [4, 4, 4, 4])
            for idx, cell in enumerate(cell for row in rows for cell in row):
                self.assertEqual(cell["custom_id"], f"memo_{idx}")
                self.assertNotIn("label", cell)
                self.assertEqual(cell["emoji"]["name"], (
                    self.view.tablero[idx] if idx in visible else memo.HIDDEN_EMOJI
                ))
                self.assertEqual(cell["disabled"], closed or idx in visible)

        check_board()
        await self.tap(0)
        check_board((0,))
        await self.tap(8)
        check_board((0, 8))
        self.view._deshabilitar_todo()
        check_board((0, 8), closed=True)

    async def test_third_pair_recovers_one_life_and_disables_matches(self):
        self.view.intentos_fail = 2
        await self.tap(0, 8, 1, 9)
        self.assertEqual(self.view.intentos_fail, 2)
        await self.tap(2, 10)
        self.assertEqual(self.view.intentos_fail, 1)
        self.assertEqual(self.view.pares_ok, 3)
        self.assertTrue(self.view.children[2].disabled)
        self.assertFalse(self.view.children[3].disabled)
        self.assertEqual(self.view._editar_tablero.await_count, 6)

    async def test_concurrent_click_cannot_advance_locked_board(self):
        revealed = asyncio.Event()
        resume = asyncio.Event()

        async def edit(*args, **kwargs):
            revealed.set()
            await resume.wait()

        self.view._editar_tablero.side_effect = edit
        task = asyncio.create_task(self.tap(0))
        await revealed.wait()
        try:
            await self.tap(1)
            self.assertEqual(self.view.seleccion, [0])
        finally:
            resume.set()
            await task

    async def test_valid_click_renews_live_reservation_without_querying_every_move(self):
        self.view._last_wager_renewal -= memo.MEMO_RENEW_EVERY_SECONDS
        with patch.object(memo, "renew_memo_wager", new=AsyncMock(return_value=True)) as renew:
            await self.tap(0, 8)
        renew.assert_awaited_once_with("wager", memo.MEMO_WAGER_LEASE_SECONDS)
        self.assertEqual(self.view.pares_ok, 1)

    async def test_victory_and_last_failed_match_are_settled_once(self):
        for win in (True, False):
            with self.subTest(win=win):
                await self.asyncSetUp()
                self.view.pares_ok = 7 if win else 0
                self.view.intentos_fail = 0 if win else 5
                self.view._programar_eliminacion = AsyncMock()
                self.view._refresh_game_panel = AsyncMock()
                with patch.object(memo, "settle_wager", new=AsyncMock(return_value={"ok": True})) as settle, \
                     patch.object(memo, "lose_wager", new=AsyncMock(return_value={"ok": True})) as lose:
                    await self.tap(0, 8 if win else 1, 2)
                if win:
                    settle.assert_awaited_once_with("wager", 300)
                    lose.assert_not_awaited()
                else:
                    lose.assert_awaited_once_with("wager")
                    settle.assert_not_awaited()
                self.assertTrue(all(button.disabled for button in self.view.children))
                self.view._refresh_game_panel.assert_awaited_once()

    async def test_timeout_refunds_and_reopens_panel(self):
        self.view._refresh_game_panel = AsyncMock()
        with patch.object(memo, "refund_wager", new=AsyncMock(return_value={"ok": True})) as refund:
            await self.view.on_timeout()
            await self.view.on_timeout()
        refund.assert_awaited_once_with("wager")
        self.view._refresh_game_panel.assert_awaited_once()
        self.assertTrue(all(button.disabled for button in self.view.children))

    async def test_renew_sql_does_not_reanimate_expired_wager(self):
        pool, conn = MagicMock(), SimpleNamespace(execute=AsyncMock(return_value="UPDATE 0"))
        pool.acquire.return_value.__aenter__.return_value = conn
        with patch.object(database, "pool", pool), patch.object(database.time, "time", return_value=100):
            self.assertFalse(await database.renew_memo_wager("wager", 180))
        self.assertIn("expires_at>$3", conn.execute.await_args.args[0])
        self.assertEqual(conn.execute.await_args.args[1:], ("wager", 280, 100))
