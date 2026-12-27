"""Opt-in integration test using two bundled app servers and disposable local state."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from codex_link import Observer, executable, request


@unittest.skipUnless(os.getenv("RUN_LOCAL_MOCK") == "1", "requires bundled Codex and localhost")
class RealQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        binary = executable()
        home = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        cli = home / ".vscode-server/extensions/openai.chatgpt-test-linux-x64/bin/linux-x86_64/codex"
        cli.parent.mkdir(parents=True)
        cli.symlink_to(binary)
        profile = home / ".codex"
        profile.mkdir()
        waiting = asyncio.Event()
        release = asyncio.Event()
        requests = []

        async def mock(reader, writer):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                headers = dict(line.lower().split(b": ", 1) for line in head.split(b"\r\n")[1:] if line)
                body = await reader.readexactly(int(headers.get(b"content-length", 0)))
                if not head.startswith(b"POST /v1/responses "):
                    writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                    return
                requests.append(body)
                waiting.set()
                await release.wait()
                sse = (b'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_mock"}}\n\n'
                       b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_mock","output":[]}}\n\n')
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n" + sse)
                await writer.drain()
            finally:
                writer.close()

        server = await asyncio.start_server(mock, "127.0.0.1", 0)
        await self.enterAsyncContext(server)
        self.addCleanup(release.set)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1"
        self.enterContext(patch.dict(os.environ, {
            "PATH": "/usr/bin:/bin", "HOME": str(home), "CODEX_HOME": str(profile),
            "TMPDIR": str(home), "OPENAI_BASE_URL": url, "NO_PROXY": "127.0.0.1",
            "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
        }, clear=True))
        (profile / "config.toml").write_text(f"""
model_provider = "mock"
model = "gpt-5.4"
check_for_update_on_startup = false
sandbox_mode = "read-only"
approval_policy = "never"
[analytics]
enabled = false
[feedback]
enabled = false
[model_providers.mock]
name = "mock"
base_url = "{url}"
wire_api = "responses"
requires_openai_auth = false
""")
        owner, observer = Observer(Path(__file__).resolve().with_name("vscode-bridge")), Observer(binary)
        for client in (owner, observer):
            await client.open()
            self.addAsyncCleanup(client.close)
        self.sock = home / ".local/state/vscodex-telegram-relay/bridge" / f"{owner.proc.pid}.sock"
        started = await owner._call("thread/start", cwd=str(home), modelProvider="mock",
                                    sandbox="read-only", approvalPolicy="on-request")
        self.thread = started["thread"]["id"]
        self.started = started
        self.owner, self.observer = owner, observer
        self.waiting, self.release, self.requests = waiting, release, requests

    async def test_real_queue(self):
        owner, observer, thread = self.owner, self.observer, self.thread
        waiting, release, requests = self.waiting, self.release, self.requests
        await owner._call("turn/start", threadId=thread, input=[{"type": "text", "text": "first_mock"}])
        await asyncio.wait_for(waiting.wait(), 10)
        submitted = await observer.enqueue(thread, "second_mock")
        self.assertIn(submitted, [q["id"] for q in await owner.queued(thread)])
        self.assertEqual(len(requests), 1)
        release.set()
        async with asyncio.timeout(10):
            while len(requests) == 1:
                await asyncio.sleep(.1)
        self.assertIn(b"second_mock", requests[1])
        async with asyncio.timeout(10):
            while True:
                result = await owner._call("thread/read", threadId=thread, includeTurns=True)
                turns = result["thread"]["turns"]
                if len(turns) == 2 and turns[-1]["status"] == "completed":
                    break
                await asyncio.sleep(.1)
        # The idle owner polls the database periodically.
        self.assertTrue(await observer.enqueue(thread, "idle_mock"))
        async with asyncio.timeout(20):
            while len(requests) < 3:
                await asyncio.sleep(.1)
        self.assertIn(b"idle_mock", requests[2])
        self.assertEqual(await owner.queued(thread), [])

    async def test_unloaded_queue(self):
        await self.unloaded_queue(cold=False)

    async def test_unloaded_queue_after_reload(self):
        await self.unloaded_queue(cold=True)

    async def unloaded_queue(self, cold):
        # A previous window finished work. A different window knows only the project.
        import bot
        from storage import Store

        owner, observer, tid = self.owner, self.observer, self.thread
        await owner._call("turn/start", threadId=tid, input=[{"type":"text","text":"prev_mock"}],
                          model="gpt-5.4", effort="high")
        await asyncio.wait_for(self.waiting.wait(), 10)
        self.release.set()
        async with asyncio.timeout(10):
            while (await owner._call("thread/read", threadId=tid))["thread"]["status"]["type"] != "idle":
                await asyncio.sleep(.1)
        await owner.close()
        editor = Observer(owner.binary)
        await editor.open()
        self.addAsyncCleanup(editor.close)
        sock = self.sock.with_name(str(editor.proc.pid) + ".sock")
        self.enterContext(patch("codex_link.STATE", sock.parent.parent))
        self.assertEqual(await request(sock, {"op":"locate","threadId":tid}),
                         {"ok":False,"error":"project"})

        async def open_project():
            await editor._call("thread/start", cwd=str(Path.home()), modelProvider="mock",
                               sandbox="read-only", approvalPolicy="on-request")
            self.assertNotIn(tid, (await request(sock, {"op":"list"}))["known"])
            self.assertEqual(await request(sock, {"op":"locate","threadId":tid}),
                             {"ok":True,"status":"notLoaded"})

        if not cold:
            await open_project()
        self.assertEqual(len(self.requests), 1)
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.remember(tid, "Project", bot.now())
        store.db.execute("UPDATE dialogs SET topic=14")
        client = bot.Bot(AsyncMock(), observer, store)
        key = client.draft(14, tid, "write", None, "after_resume_mock")
        result = await client.apply(14, tid, "enqueue", key)
        if cold:
            self.assertIn("10 минут", result)
            self.assertIn(tid, client.pending_loads)
            await client.apply(14, tid, "enqueue", key)
            await client.retry_loads()
            self.assertEqual(len(self.requests), 1)
            self.assertEqual(len(await observer.queued(tid)), 1)
        else:
            self.assertIn("Диалог загружен", result)
            await client.apply(14, tid, "enqueue", key)
        if cold:
            await open_project()
        await client.retry_loads()
        await client.retry_loads()
        self.assertFalse(client.pending_loads)
        async with asyncio.timeout(20):
            while len(self.requests) == 1 or (await editor._call(
                    "thread/read", threadId=tid))["thread"]["status"]["type"] != "idle":
                await asyncio.sleep(.1)
        self.assertEqual(await observer.queued(tid), [])
        self.assertIn(tid, (await request(sock, {"op":"list"}))["known"])
        self.assertIn(b"after_resume_mock", self.requests[1])
        self.assertEqual(json.loads(self.requests[1])["reasoning"]["effort"], "high")
        self.assertEqual(await request(sock, {"op":"resume", "threadId":tid}), {"ok":True,"status":"idle"})
        self.assertEqual(len(self.requests), 2)

    async def test_real_model_selection(self):
        # Compare the picker with the bundled CLI's catalog for the isolated provider.
        raw = {}
        cursor = None
        while True:
            page = await self.owner._call("model/list", limit=100, cursor=cursor, includeHidden=False)
            raw.update((entry["model"], entry) for entry in page["data"] if not entry["hidden"])
            cursor = page.get("nextCursor")
            if not cursor:
                break
        catalog = await request(self.sock, {"op": "models", "threadId": self.thread})
        self.assertIs(catalog.get("ok"), True, catalog)
        models = catalog["models"]
        self.assertTrue(models)
        self.assertEqual({m["model"] for m in models},
                         {m for m, info in raw.items() if info["supportedReasoningEfforts"]})
        for option in models:
            model = raw[option["model"]]
            self.assertEqual(option["displayName"], model["displayName"])
            self.assertEqual(option["defaultEffort"], model["defaultReasoningEffort"])
            self.assertEqual(option["isDefault"], model["isDefault"])
            self.assertEqual(option["efforts"], [e["reasoningEffort"]
                                                  for e in model["supportedReasoningEfforts"]])

        # Force both overrides to matter: avoid the source model, picker default and effort default.
        candidates = [(m["model"], effort) for m in models
                      if not m["isDefault"] and m["model"] != self.started["model"]
                      for effort in ("high", "medium", "low", "xhigh")
                      if effort in m["efforts"] and effort != m["defaultEffort"]]
        self.assertTrue(candidates, "Expected a non-default model and reasoning level")
        model, effort = candidates[0]
        params = dict(op="new", threadId=self.thread, text="selection_mock", model=model, effort=effort)
        for invalid in ({"model": "not-in-the-catalog"}, {"effort": "unsupported-effort"}):
            rejected = await request(self.sock, {**params, **invalid})
            self.assertEqual(rejected, {"ok": False, "error": "unavailable"})
        self.assertFalse(self.requests)

        result = await request(self.sock, params)
        self.assertIs(result.get("ok"), True, result)
        self.assertNotEqual(result["threadId"], self.thread)
        await asyncio.wait_for(self.waiting.wait(), 10)
        self.release.set()
        self.assertEqual(len(self.requests), 1)
        body = json.loads(self.requests[0])
        self.assertEqual(body["model"], model)
        self.assertEqual(body["reasoning"]["effort"], effort)
        self.assertIn(b"selection_mock", self.requests[0])

    async def test_ultra_from_telegram_to_provider(self):
        import bot
        from storage import Store

        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.remember(self.thread, "Test", 1)
        store.db.execute("UPDATE dialogs SET topic=14")
        tg = AsyncMock()
        tg.panel.return_value = 81
        client = bot.Bot(tg, self.observer, store)
        row = store.dialog(self.thread)
        self.enterContext(patch("codex_link.STATE", self.sock.parent.parent))
        catalog = await request(self.sock, {"op":"models","threadId":self.thread})
        model = next(m for m in catalog["models"] if "ultra" in m["efforts"])

        async def tap(label):
            rows = tg.panel.await_args.args[2]
            key = next(data for buttons in rows for text,data in buttons if text == label)
            await client.buttons(14, row, key, 81)

        await client.buttons(14, row, "new")
        await tap(model["displayName"])
        await tap("⚡ Ultra" + ("  ★" if model["defaultEffort"] == "ultra" else ""))
        tg.owner, tg.bot_id = 123, 42
        await client.handle({"message":{"message_thread_id":14, "date":bot.now(),
            "chat":{"type":"private","id":123},"from":{"id":123},"text":"ultra_mock",
            "reply_to_message":{"message_thread_id":14,"message_id":81,"from":{"id":42}}}})
        self.assertIn("Ultra", tg.panel.await_args.args[1])
        self.assertFalse(self.requests)
        await tap("Создать и запустить")
        self.assertIn("Диалог запущен", tg.panel.await_args.args[1])
        await asyncio.wait_for(self.waiting.wait(), 10)
        live = await request(self.sock, {"op":"list"})
        tid, = live["active"]
        current = (await self.owner._call("thread/read",threadId=tid))["thread"]
        self.release.set()
        body = json.loads(self.requests[0])
        self.assertEqual(body["model"], model["model"])
        # Ultra is a Codex mode. The provider receives the model's multi-agent effort.
        self.assertEqual(current["model"], model["model"])
        self.assertEqual(current["reasoningEffort"], "ultra")
        self.assertIn(b"proactive multi-agent", self.requests[0].lower())
        self.assertIn(body["reasoning"]["effort"], model["efforts"])
        if model["model"] == "gpt-6.3-astra":
            self.assertEqual(body["reasoning"]["effort"], "xhigh")
        self.assertIn(b"ultra_mock", self.requests[0])

    async def test_real_compaction(self):
        # Hold the local provider open while the editor emits the live item.
        await self.owner._call("turn/start", threadId=self.thread, input=[{"type": "text", "text": "first_mock"}])
        await asyncio.wait_for(self.waiting.wait(), 10)
        self.release.set()
        async with asyncio.timeout(10):
            while self.thread in (await request(self.sock, {"op": "list"}))["active"]:
                await asyncio.sleep(.05)
        self.release.clear()
        try:
            await self.owner._call("thread/compact/start", threadId=self.thread)
            async with asyncio.timeout(10):
                while True:
                    state = await request(self.sock, {"op": "list"})
                    if self.thread in state.get("compactions", {}):
                        break
                    await asyncio.sleep(.05)
            self.assertEqual(state["compactions"][self.thread]["turnId"], state["active"][self.thread])
        finally:
            self.release.set()
        async with asyncio.timeout(10):
            while self.thread in (await request(self.sock, {"op": "list"}))["active"]:
                await asyncio.sleep(.05)
        self.assertNotIn("compactions", await request(self.sock, {"op": "list"}))

    async def test_real_bridge(self):
        self.assertEqual(self.started["approvalPolicy"], "on-request")
        self.assertEqual(self.started["sandbox"], {"type": "readOnly", "networkAccess": False})
        initial = await request(self.sock, {"op": "list"})
        self.assertIn(self.thread, initial["known"])
        self.assertFalse(initial["active"])
        catalog = await request(self.sock, {"op": "models", "threadId": self.thread})
        self.assertIs(catalog.get("ok"), True, catalog)
        default = next(m for m in catalog["models"] if m["isDefault"])
        new = await request(self.sock, {"op": "new", "threadId": self.thread, "text": "bridge_mock",
                                        "model": default["model"], "effort": default["defaultEffort"]})
        self.assertIs(new.get("ok"), True, new)
        tid = new["threadId"]
        self.assertNotEqual(tid, self.thread)
        await asyncio.wait_for(self.waiting.wait(), 10)
        self.assertIn(b"bridge_mock", self.requests[0])
        during = await request(self.sock, {"op": "list"})
        self.assertIn(tid, during["known"])
        turn = during["active"][tid]
        pair = {"threadId": tid, "turnId": turn}
        steer = await request(self.sock, {"op": "steer", "text": "steer_mock", **pair})
        self.assertEqual(steer, {"ok": True})
        stop = await request(self.sock, {"op": "stop", **pair})
        self.assertEqual(stop, {"ok": True})
        async with asyncio.timeout(5):
            while tid in (await request(self.sock, {"op": "list"}))["active"]:
                await asyncio.sleep(.05)
        last = await self.owner._call("thread/read", threadId=tid, includeTurns=True)
        self.assertEqual(last["thread"]["turns"][-1]["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
