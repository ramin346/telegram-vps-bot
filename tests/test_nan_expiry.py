from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot
import nanvps


class Expiry(IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(Path, "home", return_value=self.home):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        self.enterContext(patch.multiple(bot, ADMIN_DB=self.db, SERVER_CIPHER=self.cipher,
                                        MAIN_OWNER_ID=7, create=True))
        self.now = 1800000000
        self.order = dict(orderId="test", status="active", type="vps", server={"ip":"8.8.8.8"})
        self.expire_in(3600)
        self.key = nanvps.save(self.db,self.cipher,7,"nx_test",self.order,"8.8.8.8")
        self.request = self.enterContext(patch.object(nanvps,"request",return_value=self.order))
        self.ctx = SimpleNamespace(bot=AsyncMock(),user_data={})

    def expire_in(self, seconds):
        self.order["expiresAt"] = datetime.fromtimestamp(self.now+seconds,timezone.utc).isoformat()

    async def tick(self, delta=0):
        self.now += delta
        with patch.object(bot.time,"time",return_value=self.now):
            await bot.nan_expiry_job(self.ctx)

    async def test_threshold_dedup_and_renew(self):
        self.expire_in(3660)
        await self.tick()
        send = self.ctx.bot.send_message
        send.assert_not_awaited()
        await self.tick(60)
        send.assert_awaited_once()
        alert = send.await_args.kwargs
        self.assertEqual(alert["chat_id"],7)
        self.assertIn("8.8.8.8",alert["text"])
        self.assertEqual(alert["reply_markup"].inline_keyboard[0][0].callback_data,f"nan:view:{self.key}")
        await self.tick(300)
        send.assert_awaited_once()
        self.expire_in(7200)
        await self.tick(300)
        send.assert_awaited_once()
        await self.tick(3300)
        self.assertEqual(send.await_count,2)

    async def test_failed_delivery_retries(self):
        send = self.ctx.bot.send_message
        send.side_effect = [bot.TelegramError("offline"),None]
        await self.tick()
        await self.tick(60)
        await self.tick(300)
        self.assertEqual(send.await_count,2)

    async def test_no_mid_batch_warning(self):
        with patch.dict(bot.NAN_BATCHES,{"test":{}}):
            await self.tick()
        self.request.assert_not_awaited()
        self.expire_in(8*3600)
        await self.tick(30)
        self.ctx.bot.send_message.assert_not_awaited()

    async def test_toggle_and_removal(self):
        msg = AsyncMock()
        q = SimpleNamespace(message=msg,answer=AsyncMock(),data=f"nan:view:{self.key}")
        update = SimpleNamespace(effective_user=SimpleNamespace(id=7),effective_chat=SimpleNamespace(type="private"),
                                 callback_query=q)
        await bot.nan_button(update,self.ctx)
        for enabled in (False,True):
            q.data = "nx:"+self.ctx.user_data["nanvps"]["nonce"]+":alert"
            await bot.nan_button(update,self.ctx)
            self.assertEqual(bot.nan_alert_enabled(self.key),enabled)
            await self.tick()
            self.assertEqual(self.ctx.bot.send_message.await_count,int(enabled))
        self.db.execute("DELETE FROM nanvps_orders WHERE id=?",(self.key,))
        self.assertFalse(self.db.execute("SELECT * FROM nan_expiry_alerts").fetchall())

    async def test_inactive_order(self):
        self.order["status"]="expired"
        await self.tick()
        await self.tick(300)
        self.request.assert_awaited_once()
        self.ctx.bot.send_message.assert_not_awaited()

    async def test_all_thresholds_and_new_lease(self):
        send = self.ctx.bot.send_message
        await self.tick()
        await self.tick(1799)
        send.assert_awaited_once()
        await self.tick(1)
        await self.tick(1199)
        self.assertEqual(send.await_count,2)
        await self.tick(1)
        await self.tick(300)
        self.assertEqual(send.await_count,3)
        for call, minutes in zip(send.await_args_list, (60,30,10)):
            self.assertIn(f"{minutes} دقیقه", call.kwargs["text"])
        self.expire_in(3900)
        await self.tick(300)
        self.assertEqual(send.await_count,4)

    async def test_late_poll_skips_missed_warnings(self):
        self.expire_in(540)
        await self.tick()
        await self.tick(300)
        await self.tick(300)
        self.ctx.bot.send_message.assert_awaited_once()
        self.assertIn("9 دقیقه", self.ctx.bot.send_message.await_args.kwargs["text"])

    async def test_old_database_and_backup_keep_hour_notice(self):
        import database_backup as backup
        with self.db:
            self.db.execute("DROP TABLE nan_expiry_alerts")
            self.db.execute("CREATE TABLE nan_expiry_alerts(order_id INTEGER PRIMARY KEY,enabled INTEGER,due INTEGER,notified INTEGER)")
            self.db.execute("INSERT INTO nan_expiry_alerts VALUES(?,1,1,?)",(self.key,self.now+3600))
        with patch.object(Path, "home", return_value=self.home):
            bot.init_servers(self.db)
        rows = backup.snapshot(self.db)
        self.assertEqual(rows["nan_expiry_alerts"][0][-1],3600)
        rows["nan_expiry_alerts"] = [rows["nan_expiry_alerts"][0][:4]]
        data = backup.export_file(rows,self.cipher,"test-password")
        restored = backup.restore_file(data,"test-password",self.cipher)
        backup.replace_data(self.db,restored)
        await self.tick()
        self.ctx.bot.send_message.assert_not_awaited()
        await self.tick(1800)
        self.ctx.bot.send_message.assert_awaited_once()
        self.assertIn("30 دقیقه",self.ctx.bot.send_message.await_args.kwargs["text"])
