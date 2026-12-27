import unittest
from unittest.mock import AsyncMock, patch

import bot
from storage import Store, visible, safe
from telegram_api import Telegram, authorized, chunks


def msg(topic=9, user=123, chat=123, kind="private"):
    return {"message_id": 88, "message_thread_id": topic, "date": bot.now(), "text": "уточнение",
            "chat": {"id": chat, "type": kind}, "from": {"id": user}}


class Privacy(unittest.IsolatedAsyncioTestCase):
    async def test_only_owner_and_private(self):
        for message in (msg(user=5), msg(chat=50), msg(kind="group"), msg(chat=-100, kind="supergroup"),
                        dict(msg(), forward_origin={1:1}), dict(msg(), sender_chat={"id":123})):
            self.assertFalse(authorized({"message":message},123,42))
        for query in ({"from":{"id":123}, "message":msg(user=42,kind="group",chat=-123)},
                      {"from":{"id":124}, "message":msg(user=42)},
                      {"from":{"id":123}, "message":msg(user=111)}):
            self.assertFalse(authorized({"callback_query":query},123,42))
        self.assertTrue(authorized({"message":msg()},123,42))

    async def test_private_destination(self):
        t = Telegram("mock", 123)
        async def local(fn, *args):
            return fn(*args)
        with patch("telegram_api.asyncio.to_thread", local), patch.object(t, "_post", return_value={}) as send:
            await t.call("sendMessage", chat_id=-999, text="ignore")
            self.assertEqual(send.call_args.args[1]["chat_id"], 123)
            with self.assertRaises(ValueError):
                await t.call("setWebhook", url="bad")

    def test_allowed_content(self):
        turn = {"id":"a","items":[{"type":"commandExecution","output":"private"},
                                     {"type":"userMessage","text":"private"},
                                     {"type":"reasoning","summary":["открытая сводка"],"content":["private"]},
                                     {"type":"agentMessage","phase":"commentary","text":"password=" + "private"},
                                     {"type":"agentMessage","phase":"final_answer","text":"Ответ"}]}
        text = str(list(visible(turn)))
        self.assertNotIn("private", text)
        self.assertIn("сводка", text)
        self.assertIn("Ответ", text)
        # Exercise the token filter with a visibly synthetic, non-issued value.
        fake = "0" * 6 + ":" + "example_" * 4
        self.assertNotIn(fake, safe(fake))

    def test_chunks(self):
        inp = "🤖"*4300+"\nпоследняя строка"
        parts = list(chunks(inp))
        self.assertEqual("".join(parts), inp)
        self.assertTrue(all(len(p.encode("utf-16-le")) <= 8192 for p in parts))


class Control(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # A scan can reach the question inbox even when no questions exist.
        for module in ("codex_link", "questions"):
            state = self.enterContext(patch(module + ".STATE"))
            (state / "bridge").glob.return_value = []
        self.enterContext(patch("asyncio.open_unix_connection", side_effect=AssertionError("unexpected IPC")))
        self.tg = AsyncMock()
        self.tg.owner = 123
        self.tg.bot_id = 42
        self.ob = AsyncMock()
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.bot = bot.Bot(self.tg, self.ob, self.store)
        for tid, topic in [("A",9), ("B",10)]:
            self.store.remember(tid, "test", 0)
            self.store.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (topic,tid))

    async def tap(self, topic, data):
        await self.bot.handle({"callback_query":{"id":"a","from":{"id":123},
                             "message":msg(topic=topic,user=42),"data":data}})

    async def test_steer_not_queue(self):
        self.store.put("confirm_send", True)
        binding = ("sock","tid1")
        with patch("bot.active_sessions",AsyncMock(return_value={"A":binding})), \
                patch("bot.live_action",AsyncMock(return_value="stale")) as live:
            await self.bot.handle({"message":msg()})
            key = next(iter(self.bot.drafts))
            await self.tap(10,"steer:"+key)
            live.assert_not_awaited()
            await self.tap(9,"steer:"+key)
            live.assert_awaited_once_with(binding,"steer","A","уточнение")
            await self.tap(9,"enqueue:"+key)
            self.ob.enqueue.assert_not_awaited()

    async def test_queue_requires_click_and_scoped(self):
        self.store.put("confirm_send", True)
        with patch("bot.active_sessions",AsyncMock(return_value={})), \
                patch("bot.ensure_loaded",AsyncMock(return_value="resumed")) as load:
            await self.bot.handle({"message":msg(topic=10)})
            self.ob.enqueue.assert_not_awaited()
            key = next(iter(self.bot.drafts))
            await self.tap(10, "steer:"+key)
            self.ob.enqueue.assert_not_awaited()
            await self.tap(10, "enqueue:"+key)
            await self.tap(10, "enqueue:"+key)
            self.ob.enqueue.assert_awaited_once_with("B","уточнение")
            load.assert_awaited_once_with("B")

    async def test_stale(self):
        key = self.bot.draft(9,"A","write",None,"тест")
        with patch("bot.now", return_value=bot.now()+999):
            await self.tap(9, "enqueue:"+key)
            self.ob.enqueue.assert_not_awaited()

    async def test_no_import_or_duplicates(self):
        def turn(tid, text, age=0):
            return {"id":tid,"startedAt":bot.now()-age,"items":[dict(type="agentMessage",text=text)]}
        data = [turn("a","before", 90), turn("old","old",300)]
        self.ob.turns.return_value = {"data":data}
        row = self.store.dialog("A")
        await self.bot.observe(row,True,bot.now())
        self.tg.send.assert_not_awaited()
        data[0]["items"].append(dict(type="agentMessage",text="after"))
        await self.bot.observe(row,False,bot.now())
        await self.bot.observe(row,False,bot.now())
        self.tg.send.assert_awaited_once()
        self.assertEqual(self.tg.send.call_args.args[0],9)
        self.assertIn("after", self.tg.send.call_args.args[1])
        self.ob.enqueue.assert_not_awaited()

    async def test_no_history_for_old_thread_reopened(self):
        self.ob.turns.return_value={"data":[dict(id="old",startedAt=bot.now()-600,
                        completedAt=bot.now()-500,items=[dict(type="agentMessage",text="past")])]}
        for _ in range(2):
            await self.bot.observe(self.store.dialog("A"),False,bot.now())
        self.tg.send.assert_not_awaited()

    async def test_first_after_steer_is_audible_reply_and_records_receipt(self):
        from formatting import format_parts
        self.tg.send.return_value = 121
        self.store.remember("A", "demo · Пример **А**", 1)
        binding = ("mock", "live")
        key = self.bot.draft(9, "A", "write", binding, "проверь", 77)
        with patch("bot.live_action", AsyncMock(return_value="ok")):
            await self.bot.apply(9, "A", "steer", key)
        marker = self.store.get("follow:A")
        self.assertNotIn("проверь", str(marker))
        self.store.put("head:A", "live")
        # A service restart occurs before the first public response.
        relay = bot.Bot(self.tg, self.ob, self.store)
        turn = {"id":"live","items":[
            dict(type="agentMessage", phase="commentary", text="До"),
            dict(type="userMessage", content=[dict(type="text",text="проверь")]),
            dict(type="reasoning", summary=["Сводка"]),
            dict(type="agentMessage", phase="commentary", text="После"),
            dict(type="agentMessage", phase="commentary", text="Ещё")]}
        self.ob.turns.return_value = {"data":[turn]}
        for _ in range(2):
            await relay.observe(self.store.dialog("A"), False, bot.now())
        calls = self.tg.send.await_args_list
        self.assertEqual([x.args[3] for x in calls], [True, True, False, True])
        self.assertEqual([x.kwargs["reply_to"] for x in calls], [None, None, 77, None])
        rendered = format_parts(calls[2].args[1])[0][0]
        self.assertEqual(rendered, "💬 Ход работы\nПример **А**\n\nПосле")
        self.assertIsNone(self.store.get("follow:A"))
        receipts = self.store.db.execute("SELECT topic,mid,quiet,sent_at FROM seen WHERE quiet=0").fetchall()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(tuple(receipts[0])[:3], (9,121,0))
        self.assertGreater(receipts[0]["sent_at"], 0)
        self.store.remember("A", "demo · Пример В", 2)
        await relay.observe(self.store.dialog("A"), False, bot.now())
        self.assertEqual(self.tg.send.await_count, 4)

    async def test_stale_action_leaves_no_marker(self):
        key = self.bot.draft(9, "A", "write", ("mock","old"), "слово", 77)
        with patch("bot.live_action", AsyncMock(return_value="stale")):
            await self.bot.apply(9, "A", "steer", key)
        self.assertIsNone(self.store.get("follow:A"))
        self.ob.enqueue.assert_not_awaited()

    async def test_final_after_turn_stops_with_lagging_index(self):
        self.store.put("initialized", True)
        self.store.put("head:A", "t")
        self.store.db.execute("UPDATE dialogs SET scanned=0")
        self.tg.send.return_value = 123
        self.ob.threads.return_value = {"data":[]}
        turn = dict(id="t", startedAt=bot.now()-180, items=[])
        self.ob.turns.return_value = {"data":[turn]}
        live = {"A":("sock","t")}
        with patch("bot.active_sessions",AsyncMock(return_value=live)):
            await self.bot.scan()
            live.clear()
            await self.bot.scan()
            turn["items"].append(dict(type="agentMessage",phase="final_answer",text="Финал"))
            await self.bot.scan()
            await self.bot.scan()
        self.tg.send.assert_awaited_once()
        self.assertIn("Финал",self.tg.send.await_args.args[1])
        self.assertEqual(self.tg.send.await_args.args[0],9)

    async def test_retry_does_not_block_another_dialog_or_skip_late_answer(self):
        self.store.put("initialized",True)
        started = bot.now()
        def page(tid, cursor=None):
            return {"data":[dict(id=tid,startedAt=started,items=[
                dict(type="agentMessage",phase="final_answer",text=tid)])]}
        self.ob.turns.side_effect = page
        self.ob.threads.return_value = {"data":[dict(id=i, updatedAt=started, source="vscode")
                                                  for i in ("B","A")]}
        self.tg.send.side_effect = [bot.ApiError({"error_code":500}), 103, 104]
        with patch("bot.active_sessions",AsyncMock(return_value={})):
            with self.assertLogs(level="WARNING"):
                await self.bot.scan()
            self.assertEqual([x.args[0] for x in self.tg.send.await_args_list],[9,10])
            self.ob.threads.return_value = {"data":[]}
            with patch("bot.now",return_value=started+70):
                self.store.put("last_scan",started+65)
                await self.bot.scan()
                await self.bot.scan()
            self.assertEqual([x.args[0] for x in self.tg.send.await_args_list],[9,10,9])
            self.assertFalse(self.bot.retry_scan)

    async def test_manual_load_does_not_add_prompt(self):
        with patch("bot.ensure_loaded", AsyncMock(return_value="resumed")) as load:
            await self.tap(10,"load")
            load.assert_awaited_once_with("B")
        self.ob.enqueue.assert_not_awaited()
        self.assertIn("загружен", self.tg.send.await_args.args[1])

    async def test_first_chunk_only_replies_to_original(self):
        tg = Telegram("mock", 123)
        tg.output = AsyncMock(return_value={"message_id":321})
        await tg.send(9,"Ответ " * 900, reply_to=77)
        first, rest = tg.output.await_args_list
        self.assertFalse(first.kwargs["disable_notification"])
        self.assertEqual(first.kwargs["message_thread_id"],9)
        self.assertEqual(first.kwargs["reply_parameters"], {"message_id":77,"allow_sending_without_reply":True})
        self.assertNotIn("reply_parameters",rest.kwargs)

    async def test_locate_avoids_ambiguous_window_or_duplicate_resume(self):
        from pathlib import Path
        import codex_link
        paths = [Path("/test/1.sock"),Path("/test/2.sock")]
        loaded = {}
        def request(path, data):
            if data["op"] == "list":
                return {"active":{}, "known":[]}
            if data["op"] == "locate":
                return {"ok":True,"status": loaded.get(path,"notLoaded")}
            self.fail("unexpected resume")
        with patch("codex_link.STATE") as state, patch("codex_link.request", side_effect=request):
            (state / "bridge").glob.return_value = paths
            self.assertEqual(await codex_link.ensure_loaded("B"), "ambiguous")
            loaded[paths[1]] = "idle"
            self.assertEqual(await codex_link.ensure_loaded("B"), "idle")
            loaded[paths[0]] = "active"
            self.assertEqual(await codex_link.ensure_loaded("B"), "ambiguous")

    async def test_parallel_topic_names_for_answers_questions_and_history(self):
        from formatting import format_parts
        self.tg.send.return_value = 333
        for tid, topic, title, text, label in (("A",9,"Пример А","Готово.","✅ Ответ"),
                                                 ("B",10,"Пример Б","Продолжить?","🟠 Вопрос от Codex")):
            self.store.remember(tid, "demo · " + title, bot.now())
            turn = dict(id=tid,startedAt=bot.now(),items=[
                dict(type="agentMessage",phase="final_answer",text=text)])
            self.ob.turns.return_value = {"data":[turn]}
            await self.bot.observe(self.store.dialog(tid),False,bot.now())
            event = self.tg.send.await_args
            self.assertEqual(event.args[0], topic)
            self.assertFalse(event.args[3])
            self.assertEqual(format_parts(event.args[1])[0][0], f"{label}\n{title}\n\n{text}")
            if tid == "B":
                self.assertIn("reply", str(event.args[2]))
            await self.tap(topic,"history")
            recent = self.tg.send.await_args
            self.assertEqual(recent.args[0], topic)
            self.assertIn(f"\n{title}\n\n{text}",format_parts(recent.args[1])[0][0])

    async def test_cold_editor_is_distinct_from_rejection_and_wrong_project(self):
        import codex_link
        from pathlib import Path
        known, reason = [], "project"
        async def rpc(path, msg):
            if msg["op"] == "list":
                return {"active": {}, "known": known}
            self.assertEqual(msg["op"], "locate")
            return {"ok":False, "error":reason}
        with patch("codex_link.STATE") as state, patch("codex_link.request", side_effect=rpc):
            (state / "bridge").glob.return_value = [Path("/test/1.sock")]
            self.assertEqual(await codex_link.ensure_loaded("B"), "cold")
            known.append("A")
            self.assertEqual(await codex_link.ensure_loaded("B"), "project")
            reason = "rejected"
            self.assertEqual(await codex_link.ensure_loaded("B"), "rejected")

    async def test_only_unchanged_pending_queue_can_resume(self):
        self.ob.queued.return_value = [{"id":"one"}]
        with patch("bot.ensure_loaded", AsyncMock(side_effect=["cold","busy","resumed"])) as load:
            await self.tap(10,"load")
            self.assertIn("10 минут", self.tg.send.await_args.args[1])
            for _ in range(3):
                await self.bot.retry_loads()
            self.assertFalse(self.bot.pending_loads)
            self.assertEqual(load.await_count, 3)
        self.ob.enqueue.assert_not_awaited()

    async def test_no_retry_after_queue_change_expiry_or_uncertain_resume(self):
        for state, updated, delta in (("cold",[],0),("project",[{"id":"other"}],0),
                                      ("offline",[{"id":"one"}],601),("unconfirmed",[{"id":"one"}],0),
                                      ("ambiguous",[{"id":"one"}],0)):
            self.ob.queued.return_value = [{"id":"one"}]
            with patch("bot.ensure_loaded", AsyncMock(return_value=state)) as load:
                await self.bot.load_dialog("B")
                self.ob.queued.return_value = updated
                with patch("bot.now",return_value=bot.now()+delta):
                    await self.bot.retry_loads()
                self.assertFalse(self.bot.pending_loads)
                load.assert_awaited_once_with("B")
        self.ob.enqueue.assert_not_awaited()
