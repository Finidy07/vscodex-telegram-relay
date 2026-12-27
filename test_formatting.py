import unittest

from formatting import format_parts, literal


class FormattingTest(unittest.TestCase):
    def checked(self, source, expected, limit=3800):
        chunks = format_parts(source, limit)
        self.assertEqual("".join(text for text, _ in chunks), expected)
        found = []
        for text, entities in chunks:
            raw = text.encode("utf-16-le")
            self.assertTrue(text.strip())
            self.assertLessEqual(len(raw), 2 * limit)
            self.assertLessEqual(len(entities), 100)
            previous = 0
            for entity in entities:
                begin = entity["offset"]
                end = begin + entity["length"]
                self.assertGreaterEqual(begin, previous)
                self.assertGreater(end, begin)
                self.assertLessEqual(end * 2, len(raw))
                span = raw[begin * 2:end * 2].decode("utf-16-le")
                self.assertEqual(span, span.rstrip())
                found.append((entity["type"], span))
                previous = end
        return found

    def test_native_offsets(self):
        src = "# 🌙 Задачи\n- **Дело 🐱** и `id`\n> Ответ\n[сайт](https://example.org/a?q=1#h)"
        expected = "🌙 Задачи\n• Дело 🐱 и id\nОтвет\nсайт"
        spans = self.checked(src, expected)
        self.assertEqual(spans, [("bold", "🌙 Задачи"), ("bold", "Дело 🐱"), ("code", "id"),
                                 ("blockquote", "Ответ"), ("text_link", "сайт")])
        self.assertEqual(format_parts(src)[0][1][-1]["url"], "https://example.org/a?q=1#h")

    def test_literal_and_dynamic_header(self):
        title = r"**A** \path [item](https://example.org) ++ ~ ✨ `text`"
        text = f"{title}\n# Имя\n- Команда\n> Цитата\n```sql\nhello\n```"
        self.assertEqual(self.checked(literal(text), text), [])
        self.assertEqual(self.checked("**" + literal(title) + "**", title), [("bold", title)])

    def test_links(self):
        links = ["file:///tmp/x", "tg://user?id=1", "javascript:test", "http:bad", "https://",
                 "https://example.org:90000", "https://user@127.0.0.1", "https://example.com\\oops",
                 "https://[bad", "https://exa mple.org", "https://example.org/%xy"]
        for url in links:
            source = f"[link]({url})"
            self.assertEqual(self.checked(source, source), [], url)
        self.assertEqual(self.checked("[🌐](http://example.org)", "🌐"), [("text_link", "🌐")])

    def test_pre_split(self):
        code = 'print("**💡**")\n# comment\n' * 500
        source = "```python\n" + code + "\n```"
        spans = self.checked(source, code, 71)
        self.assertTrue(all(kind == "pre" for kind, _ in spans))
        for _, entities in format_parts(source, 71):
            self.assertEqual(entities[0]["language"], "python")

    def test_stress(self):
        word = "а😀中🏝️" * 1700
        spans = self.checked("**" + word + "**", word)
        self.assertEqual("".join(s for _, s in spans), word)
        self.assertTrue(all(kind == "bold" for kind, _ in spans))
        src = "**😀** " * 402
        self.assertEqual(len(self.checked(src, "😀 " * 402)), 402)
        self.assertEqual(format_parts(""), [])
        self.assertEqual(format_parts("\n  "), [])
        with self.assertRaises(ValueError):
            format_parts("😀", 1)

    def test_dialog_headers_use_native_quote_for_literal_topic(self):
        import ui
        from storage import visible
        topic = '📁 Пример · **тема** [разбор](https://example.org) `код`'
        for phase, label in (("commentary", "💬 Ход работы"), ("final_answer", "✅ Ответ"),
                             ("partial_answer", "✍️ Промежуточный ответ")):
            with self.subTest(phase=phase):
                turn = dict(id="1", items=[dict(type="agentMessage", phase=phase, text="Проверка **готова**")])
                key, raw = next(visible(turn))
                text = ui.dialog_message({"title": "demo · " + topic}, raw)
                spans = self.checked(text, f"{label}\n{topic}\n\nПроверка готова")
                self.assertEqual(spans, [("bold", label), ("blockquote", topic), ("bold", "готова")])
                self.assertEqual(next(visible(turn))[0], key)

    def test_dialog_history_keeps_headings_and_tail(self):
        import ui
        row = {"title": "Тема " + "А" * 140}
        topic = ui.shorten(row["title"], 70)
        first = "**💬 Ход работы**\n\n" + "а" * 8000 + "конец"
        last = "**✅ Ответ**\n\nГотово"
        history = ui.history(row, [first, last])
        self.assertEqual(len(history), 6000)
        rendered = "".join(text for text, _ in format_parts(history))
        self.assertTrue(rendered.startswith("💬 Ход работы\n" + topic + "\n\n…"))
        self.assertTrue(rendered.endswith("конец\n\n✅ Ответ\n" + topic + "\n\nГотово"))
        self.assertEqual(ui.history(row, []), "Ответов пока нет.")


if __name__ == "__main__":
    unittest.main()
