"""Optional RFC 6238 authenticator for the single paired Telegram account."""
import asyncio
import base64
import hmac
import re
import time

import settings


def match(secret, code, timestamp):
    """Return the matching 30-second counter, allowing one step of clock drift."""
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    key = base64.b32decode(secret)
    current = timestamp // 30
    found = None
    for counter in range(max(0, current - 1), current + 2):
        digest = hmac.digest(key, counter.to_bytes(8, "big"), "sha1")
        offset = digest[-1] & 15
        value = int.from_bytes(digest[offset:offset+4], "big") & 0x7fffffff
        if hmac.compare_digest(code, f"{value % 1_000_000:06d}"):
            found = counter
    return found


def enroll(store, secret, counter):
    # The setup code is already spent. No OTP or key goes into SQLite.
    store.put("totp", {"last": counter, "failures": 0, "retry": 0})
    settings.private_write(settings.TOTP_SECRET, secret + "\n")


class Session:
    """Only the counter and throttling survive a restart. Start locked every time."""
    def __init__(self, store, hours):
        self.store = store
        self.hours = hours
        self.secret = settings.private_read(settings.TOTP_SECRET)
        if not re.fullmatch(r"[A-Z2-7]{32}", self.secret) or not store.get("totp"):
            raise settings.SetupError("TOTP needs local setup. Run configure.py --totp enable.")
        self.expires = self.deadline = 0
        self.operations = set()

    def remaining(self):
        left = min(self.expires - time.time(), self.deadline - time.monotonic())
        if left <= 0:
            self.expires = self.deadline = 0
            return 0
        return left

    def lock(self):
        self.expires = self.deadline = 0
        # Interrupt suspended operations, including rate-limited Telegram sends.
        for timeout in self.operations:
            if not timeout.expired():
                timeout.reschedule(0)

    def verify(self, code, sent_at):
        now = int(time.time())
        state = self.store.get("totp")
        if state["retry"] > now:
            return False
        counter = match(self.secret, code, now)
        if counter is None or counter <= state["last"] or not now - 60 <= sent_at <= now + 30:
            state["failures"] += 1
            if state["failures"] >= 5:
                state.update(failures=0, retry=now + 300)
            self.store.put("totp", state)
            return False
        self.store.put("totp", {"last": counter, "failures": 0, "retry": 0})
        self.expires = now + self.hours * 3600
        self.deadline = time.monotonic() + self.hours * 3600
        return True

    async def run(self, operation, *args):
        """Bound each foreground or background operation by this session's deadline."""
        left = self.remaining()
        if not left:
            return
        timeout = asyncio.timeout(left)
        try:
            async with timeout:
                self.operations.add(timeout)
                return await operation(*args)
        except TimeoutError:
            if not timeout.expired():
                raise
        finally:
            self.operations.discard(timeout)
