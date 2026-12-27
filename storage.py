"""Private routing and delivery state. No Telegram drafts or Codex transcripts."""
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

from i18n import tr


PAGE_SIZE = 10

_SECRET = re.compile(
    r"(?ism:-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z))"
    r"|(?i:\b(?:bot)?\d{6,}:[A-Za-z0-9_-]{25,}|\b(?:sk-|ghp_|github_pat_|xox[baprs]-)[\w-]{15,})"
    r"|(?i:\b(?:bearer\s+|[\w-]*(?:passw(?:or)?d|secret|token|api[_-]?key|authorization)"
    r"[\"']?\s*[:=]\s*)[^\n]+)|(?i:[a-z]+://[^/\s:]+:[^/\s@]+@)"
    r"|(?i:\b(?:world|login|character)databaseinfo\s*=.*)")


def safe(text):
    return _SECRET.sub("•••", text).replace("\x00", "")


def name(row):
    title = row.get("name") or tr("Диалог ", "Chat ") + row["id"][-6:]
    directory = Path(row.get("cwd") or "").name
    return safe(" · ".join(filter(None, (directory, " ".join(title.split())))))[:82]


def fingerprint(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()


def after_steer(turn, follow):
    # A legacy rollout represents accepted corrections as ordinary user messages.
    if not follow or turn["id"] != follow["turn"]:
        return None
    match = None
    for item in reversed(turn["items"]):
        kind = item.get("type")
        if kind == "agentMessage" and (item.get("questions") or (item.get("text") or "").strip()):
            match = item
        if kind == "steeringUserMessage":
            if item.get("status") != "accepted" and not item.get("steerAcknowledged"):
                continue
        elif kind != "userMessage":
            continue
        parts = item.get("content") or item.get("input") or []
        if any(p.get("type") == "text" and fingerprint(p["text"]) == follow["hash"] for p in parts):
            return match
    return None


def public_items(turn):
    """Only public assistant messages, plans and optional user-visible summaries."""
    for pos, item in enumerate(turn["items"]):
        kind = item.get("type")
        if kind == "agentMessage":
            text = item.get("text") or ""
            phase = item.get("phase")
            title = {"commentary": "💬 Ход работы", "final_answer": "✅ Ответ",
                     "partial_answer": "✍️ Промежуточный ответ"}.get(phase, "💬 Codex")
            if item.get("questions"):
                title = "❓ Вопрос Codex"
                for question in item["questions"]:
                    text += "\n" + question["title"]
                    text += "".join("\n• " + opt for opt in question.get("options") or [])
        elif kind == "plan":
            title, text = "📋 План", item.get("text") or ""
        elif kind == "reasoning":
            title, text = "💡 Сводка", "\n".join(item.get("summary") or [])
        else:
            continue
        if not text.strip():
            continue
        body = title + "\n\n" + safe(text.strip())
        # Legacy rollouts may renumber item IDs when paging through older turns.
        key = hashlib.sha256(f"{turn['id']}:{pos}:{body}".encode()).hexdigest()
        # Keep the pre-formatting fingerprint stable across UI upgrades.
        yield key, "**" + title + "**" + body[len(title):], item


def visible(turn):
    for key, text, _ in public_items(turn):
        yield key, text


class Store:
    def __init__(self, path, max_topics=10):
        self.max_topics = max_topics
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS dialogs(
           tid TEXT PRIMARY KEY, title TEXT NOT NULL, updated INTEGER NOT NULL,
           topic INTEGER UNIQUE, muted INTEGER NOT NULL DEFAULT 0, scanned INTEGER
        );
        CREATE TABLE IF NOT EXISTS seen(tid TEXT, event TEXT, PRIMARY KEY(tid,event));
        """)
        if "touched" not in {r[1] for r in self.db.execute("PRAGMA table_info(dialogs)")}:
            self.db.execute("ALTER TABLE dialogs ADD COLUMN touched INTEGER NOT NULL DEFAULT 0")

        columns = {r[1] for r in self.db.execute("PRAGMA table_info(seen)")}
        for column in ("topic", "mid", "sent_at", "quiet"):
            if column not in columns:
                self.db.execute(f"ALTER TABLE seen ADD COLUMN {column} INTEGER")

    def get(self, k, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v)))

    def remember(self, tid, title, updated):
        self.db.execute("""INSERT INTO dialogs(tid,title,updated) VALUES(?,?,?)
            ON CONFLICT(tid) DO UPDATE SET title=excluded.title, updated=excluded.updated
            WHERE excluded.updated>=dialogs.updated AND
                (excluded.title<>dialogs.title OR excluded.updated<>dialogs.updated)""",
                        (tid, title, updated))

    def dialog(self, tid):
        return self.db.execute("SELECT rowid AS idx,* FROM dialogs WHERE tid=?", (tid,)).fetchone()

    def find(self, *, index=None, topic=None):
        return self.db.execute("SELECT * FROM dialogs WHERE rowid=? OR topic=?", (index, topic)).fetchone()

    def touch(self, tid):
        # Codex timestamps have second precision. Keep Telegram actions independent of scans.
        self.db.execute("""UPDATE dialogs SET touched=max(?, (SELECT max(touched)+1 FROM dialogs))
                           WHERE tid=?""", (time.time_ns() // 1000, tid))

    def recent(self, offset=0, *, bound=False):
        query = """SELECT rowid AS idx,*,max(updated*1000000,touched) AS activity FROM dialogs"""
        if bound:
            query += " WHERE topic IS NOT NULL AND topic>1"
        query += " ORDER BY activity DESC,rowid DESC"
        if bound:
            return self.db.execute(query).fetchall()
        return self.db.execute(query + " LIMIT ? OFFSET ?", (PAGE_SIZE + 1, offset)).fetchall()

    def unbind(self, tid, topic):
        self.db.execute("UPDATE dialogs SET topic=NULL WHERE tid=? AND topic=?", (tid, topic))
        for key in ("panel:" + str(topic), "label:" + str(topic)):
            self.db.execute("DELETE FROM kv WHERE k=?", (key,))

    def mark(self, tid, event, receipt=None):
        topic, mid, sent_at, quiet = receipt or (None, None, None, None)
        self.db.execute("""INSERT OR IGNORE INTO seen(tid,event,topic,mid,sent_at,quiet)
                           VALUES(?,?,?,?,?,?)""", (tid, event, topic, mid, sent_at, quiet))

    def seen(self, tid, event):
        return self.db.execute("SELECT 1 FROM seen WHERE tid=? AND event=?", (tid, event)).fetchone()
