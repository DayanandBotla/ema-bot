"""
Optional Telegram alerts and an external heartbeat, configured in .env:

- TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID: trades, errors, starts and stops are sent as messages.
- HEARTBEAT_URL: an https URL pinged every minute while the bot is healthy. Use a dead-man's-switch
  service that alerts you when pings stop: a crashed server cannot send its own alert.

Sending happens on a background thread and never blocks or breaks trading.
"""
from __future__ import annotations

import logging
import os
import queue
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable

logger = logging.getLogger("sahi_sniper.alerts")

REPEAT_AFTER_SEC = 600.0


class Alerter:
    def __init__(self, token: str = "", chat_id: str = "") -> None:
        self._token = token
        self._chat_id = chat_id
        self._queue: queue.Queue[str] = queue.Queue(maxsize=200)
        self._last_sent: dict[str, float] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @classmethod
    def from_env(cls) -> "Alerter":
        return cls(os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip())

    @property
    def enabled(self) -> bool:
        return bool(self._token and self._chat_id)

    def notify(self, text: str, dedupe: bool = True) -> bool:
        """Queues a message. The same error (ignoring its numbers) is sent at most once per 10 minutes."""
        if not self.enabled:
            return False
        with self._lock:
            if dedupe:
                key = re.sub(r"\d+", "#", text)
                now = time.monotonic()
                if now - self._last_sent.get(key, float("-inf")) < REPEAT_AFTER_SEC:
                    return False
                self._last_sent[key] = now
            try:
                self._queue.put_nowait(text)
            except queue.Full:
                logger.warning("Alert queue full; message dropped.")
                return False
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name="alerts")
                self._thread.start()
        return True

    def _run(self) -> None:
        while True:
            text = self._queue.get()
            for attempt in range(3):
                if self._send(text):
                    break
                time.sleep(5.0 * (attempt + 1))
            time.sleep(1.0)  # Telegram allows about one message per second per chat

    def _send(self, text: str) -> bool:
        data = urllib.parse.urlencode({"chat_id": self._chat_id, "text": text[:4000]}).encode()
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{self._token}/sendMessage", data, timeout=10):
                return True
        except Exception as exc:  # the URL holds the token, so log only the error type
            logger.warning("Telegram alert failed: %s", type(exc).__name__)
            return False


def run_heartbeat(url: str, healthy: Callable[[], bool], stop: threading.Event, interval_sec: float = 60.0) -> None:
    """Pings `url` while healthy() is true; staying silent is what raises the alarm at the other end."""
    if not url.startswith("https://"):
        logger.error("HEARTBEAT_URL must start with https://; heartbeat disabled.")
        return
    while True:
        if healthy():
            try:
                urllib.request.urlopen(url, timeout=10).close()
            except Exception as exc:
                logger.warning("Heartbeat ping failed: %s", type(exc).__name__)
        if stop.wait(interval_sec):
            return
