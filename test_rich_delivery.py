"""Telegram table delivery with a local transport stub."""
import unittest
from unittest.mock import AsyncMock, patch

from telegram_api import ApiError, BotAPI, Telegram


TABLE = ("**Проверка**\n> Заголовок\n\n"
         "| Риск | Приоритет |\n|---|---|\n"
         "| Все устройства получают доступ | 🔴 Высокий |\n"
         "| Длинная строка с \x60/lock\x60 | 🟠 Средний |")


class TableDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_native_table_is_owner_only_and_retains_topic_reply_and_buttons(self):
        tg = Telegram(None, 123)
        with patch("telegram_api.asyncio.to_thread", AsyncMock(return_value={"message_id":14})) as send:
            with self.assertRaises(ValueError):
                await BotAPI(None).call("sendRichMessage", chat_id=7)
            mid = await tg.send(9, TABLE, [[("Меню", "menu")]], quiet=True, reply_to=10)
            self.assertEqual(mid, 14)
            send.assert_awaited_once()
            _, method, params = send.await_args.args
            self.assertEqual(method, "sendRichMessage")
            self.assertEqual((params["chat_id"], params["message_thread_id"]), (123, 9))
            self.assertEqual(params["reply_parameters"]["message_id"], 10)
            self.assertEqual(params["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "menu")
            self.assertTrue(params["disable_notification"])
            blocks = params["rich_message"]["blocks"]
            self.assertEqual([x["type"] for x in blocks], ["paragraph", "blockquote", "table"])
            self.assertEqual(blocks[-1]["cells"][1][1]["text"], "🔴 Высокий")
            await tg.call("sendRichMessage", chat_id=7, rich_message=params["rich_message"])
            self.assertEqual(send.await_args.args[2]["chat_id"], 123)

    async def test_explicit_rejection_falls_back_to_readable_text(self):
        for error in (400, 404):
            tg = Telegram(None, 123)
            tg.output = AsyncMock(side_effect=[ApiError({"error_code":error}), {"message_id":17}])
            self.assertEqual(await tg.send(9, TABLE, [[("Меню", "menu")]], reply_to=8), 17)
            self.assertEqual([a.args[0] for a in tg.output.await_args_list],
                             ["sendRichMessage", "sendMessage"])
            data = tg.output.await_args.kwargs
            self.assertIn("Все устройства получают доступ", data["text"])
            self.assertIn("Высокий", data["text"])
            self.assertNotIn("|---|", data["text"])
            self.assertEqual(data["reply_parameters"]["message_id"], 8)
            self.assertIn("reply_markup", data)

    async def test_no_retry_on_uncertain_delivery_or_missing_topic(self):
        for exc in (TimeoutError(), ApiError({"error_code":500}), ApiError({"error_code":403}),
                    ApiError({"error_code":400, "description":"message thread not found"})):
            tg = Telegram(None, 123)
            tg.output = AsyncMock(side_effect=exc)
            with self.assertRaises(type(exc)):
                await tg.send(9, TABLE)
            tg.output.assert_awaited_once()
