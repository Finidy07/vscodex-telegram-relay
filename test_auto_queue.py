"""Telegram input, queue receipts and their single-use actions without a running editor."""
import unittest
from unittest.mock import AsyncMock, patch

import bot
import i18n
from questions import Card
from storage import Store


class AutoQueue(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(bot.Bot.select_language, i18n.language())
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        for tid, topic in (("A", 9), ("B", 10)):
            self.store.remember(tid, "Example", bot.now())
            self.store.db.execute("UPDATE dialogs SET topic=? WHERE tid=?", (topic, tid))
        self.binding = ("window", "turn")
        self.active = self.enterContext(patch("bot.active_sessions", return_value={"A": self.binding}))
        self.live = self.enterContext(patch("bot.live_action", return_value="ok"))
        self.load = self.enterContext(patch("bot.ensure_loaded", return_value="resumed"))
        self.tg = AsyncMock(owner=42, bot_id=2, username="RelayBot")
        self.tg.send.return_value = self.tg.panel.return_value = 55
        self.editor = AsyncMock()
        self.editor.enqueue.return_value = "ours"
        self.editor.queued.return_value = [
            {"id": key, "input": [{"type": "text", "text": "hello"}]} for key in ("other", "ours")]
        self.editor.remove_queued.return_value = True
        self.client = bot.Bot(self.tg, self.editor, self.store)
        self.client.home = 7

    async def dispatch(self, text, topic=9, *, tap=False, source=55):
        message = {"message_thread_id": topic, "date": bot.now(), "message_id": source if tap else 54,
                   "chat": {"type": "private", "id": 42}, "from": {"id": 2 if tap else 42}}
        if tap:
            await self.client.handle({"callback_query": {"id": "c", "from": {"id": 42},
                                                        "message": message, "data": text}})
        else:
            await self.client.handle({"message": dict(message, text=text)})

    async def submit(self, topic=9):
        self.tg.send.reset_mock()
        await self.dispatch("hello", topic)
        return {key.partition(":")[0]: key for send in self.tg.send.await_args_list
                if len(send.args) >= 3 for row in send.args[2] for _, key in row}

    async def test_idle_queues_directly_and_withdraws_only_the_matching_submission(self):
        actions = await self.submit(10)
        self.editor.enqueue.assert_awaited_once_with("B", "hello")
        self.load.assert_awaited_once_with("B")
        self.assertNotIn("promote", actions)
        await self.dispatch(actions["withdraw"], 10, tap=True)
        await self.dispatch(actions["withdraw"], 10, tap=True)
        self.editor.remove_queued.assert_awaited_once_with("B", "ours")
        self.live.assert_not_awaited()

    async def test_confirmation_setting_switches_between_drafts_and_auto_queue(self):
        await self.dispatch("confirm_send", 7, tap=True)
        self.assertTrue(self.store.get("confirm_send"))
        actions = await self.submit()
        self.assertTrue({"steer", "enqueue", "cancel"} <= actions.keys())
        self.editor.enqueue.assert_not_awaited()
        await self.dispatch("confirm_send", 7, tap=True)
        self.assertIn("withdraw", await self.submit())
        self.editor.enqueue.assert_awaited_once_with("A", "hello")

    async def test_promotion_is_scoped_to_topic_and_single_use(self):
        actions = await self.submit()
        await self.dispatch(actions["promote"], 10, tap=True)
        await self.dispatch(actions["promote"], tap=True, source=99)
        await self.dispatch(actions["withdraw"] + "x", tap=True)
        self.editor.remove_queued.assert_not_awaited()
        self.live.assert_not_awaited()
        await self.dispatch(actions["promote"], tap=True)
        await self.dispatch(actions["promote"], tap=True)
        await self.dispatch(actions["withdraw"], tap=True)
        self.editor.remove_queued.assert_awaited_once_with("A", "ours")
        self.live.assert_awaited_once_with(self.binding, "steer", "A", "hello")
        self.editor.enqueue.assert_awaited_once_with("A", "hello")

    async def test_expired_buttons_leave_the_queue_and_task_untouched(self):
        actions = await self.submit()
        with patch("bot.now", return_value=bot.now() + bot.LIFETIME + 1):
            for op in ("withdraw", "promote"):
                await self.dispatch(actions[op], tap=True)
        self.editor.remove_queued.assert_not_awaited()
        self.live.assert_not_awaited()

    async def test_new_turn_cannot_take_the_previous_turn_correction(self):
        actions = await self.submit()
        self.active.return_value = {"A": ("window", "next-turn")}
        await self.dispatch(actions["promote"], tap=True)
        self.editor.remove_queued.assert_not_awaited()
        self.live.assert_not_awaited()
        await self.dispatch(actions["withdraw"], tap=True)
        self.editor.remove_queued.assert_awaited_once_with("A", "ours")

    async def test_hide_actions_when_taken_by_editor(self):
        actions = await self.submit()
        await self.client.refresh_tickets()
        self.tg.clear_buttons.assert_not_awaited()
        self.editor.queued.return_value = []
        await self.client.refresh_tickets()
        self.tg.clear_buttons.assert_awaited_once_with(55)
        await self.dispatch(actions["promote"], tap=True)
        self.live.assert_not_awaited()
        self.editor.remove_queued.assert_not_awaited()

    async def test_turn_changes_during_removal_or_steering_reply_is_lost(self):
        for result, count in (("stale", 2), ("timeout", 1)):
            self.editor.enqueue.reset_mock()
            self.live.return_value = result
            actions = await self.submit()
            await self.dispatch(actions["promote"], tap=True)
            await self.dispatch(actions["promote"], tap=True)
            self.assertEqual(self.editor.enqueue.await_count, count)
            self.editor.enqueue.assert_awaited_with("A", "hello")

    async def test_missing_or_unconfirmed_removal_never_steers_or_resubmits(self):
        self.editor.remove_queued.side_effect = [False, TimeoutError()]
        for _ in range(2):
            actions = await self.submit()
            await self.dispatch(actions["promote"], tap=True)
        self.assertEqual(self.editor.remove_queued.await_count, 2)
        self.assertEqual(self.editor.enqueue.await_count, 2)
        self.live.assert_not_awaited()

    async def test_edited_or_consumed_submission_is_left_alone(self):
        queued = self.editor.queued.return_value
        queued[1]["input"][0]["text"] = "changed"
        self.editor.queued.side_effect = [queued, queued[:1]]
        for op in ("withdraw", "promote"):
            actions = await self.submit()
            await self.dispatch(actions[op], tap=True)
        self.editor.remove_queued.assert_not_awaited()
        self.live.assert_not_awaited()

    async def test_commands_and_blank_text_are_neither_prompts_nor_answers(self):
        inputs = ("/menu", "/settings@relaybot", "/status", "/model some-name", " /unexpected arg ",
                  "/unknown@otherbot", "/unknown\nhello", "  \t\n")
        for text in inputs:
            await self.dispatch(text)
        self.editor.enqueue.assert_not_awaited()
        card = Card("A", "turn", [{"title": "Choose a value"}], topic=9, mid=55)
        self.client.inbox.cards[card.key] = card
        await self.dispatch(f"q:{card.key}:0:text", tap=True)
        for text in inputs:
            await self.dispatch(text)
            self.assertIn(9, self.client.inbox.typing)
            self.assertFalse(card.answers)
        await self.dispatch("answer")
        self.assertEqual(card.answers, ["answer"])
        self.editor.enqueue.assert_not_awaited()
        self.live.assert_not_awaited()
