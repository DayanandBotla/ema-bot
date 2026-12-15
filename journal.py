"""
Durable, append-only journals for later analysis (never rotated or deleted by the bot):

- trades.jsonl     one line per closed trade: P&L, exit reason, quotes vs fills, charges,
                   and the signal features captured at entry
- trades.csv       the same trades flattened to the most useful columns
- decisions.jsonl  one line per evaluated 22/44 crossover and per bar of an armed follow-up
                   window: every check, shadow filter and follow-up rule value, and whether
                   the signal was TAKEN, REJECTED, SKIPPED (with why) or a WINDOW bar
- bars.jsonl       every closed 5-min NIFTY bar the bot used on the SAHI feed (warm-up history
                   and live), so analyze_journal.py can replay rule variants offline
"""
from __future__ import annotations

import csv
import json
import logging
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger("sahi_sniper.journal")

TRADE_CSV_COLUMNS = [
    "date_ist", "mode", "feed", "trade_id", "option_type", "symbol", "strike", "expiry_date", "qty", "lots",
    "entry_time_ist", "exit_time_ist", "signal_close", "entry_ltp", "entry_bid", "entry_ask", "entry_fill",
    "entry_slippage_vs_ltp", "exit_ltp", "exit_bid", "exit_ask", "exit_fill", "exit_slippage_vs_ltp",
    "charges_rs", "pnl_rs", "exit_reason", "quality_score",
]


class Journal:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self._lock = threading.Lock()

    def _append_jsonl(self, name: str, record: dict) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record, default=str, ensure_ascii=False)
            with self._lock, open(self.directory / name, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception as exc:  # journaling must never break trading, but must be visible
            logger.error("Journal write to %s failed: %s", name, exc)

    def record_decision(self, record: dict) -> None:
        self._append_jsonl("decisions.jsonl", record)

    def record_bars(self, records: list[dict]) -> None:
        if not records:
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            text = "".join(json.dumps(r, default=str, ensure_ascii=False) + "\n" for r in records)
            with self._lock, open(self.directory / "bars.jsonl", "a", encoding="utf-8") as f:
                f.write(text)
        except Exception as exc:
            logger.error("Journal write to bars.jsonl failed: %s", exc)

    def record_trade(self, record: dict) -> None:
        self._append_jsonl("trades.jsonl", record)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / "trades.csv"
            new = not path.exists()
            ctx: dict[str, Any] = record.get("context") or {}
            row = {k: record.get(k, ctx.get(k)) for k in TRADE_CSV_COLUMNS}
            row["charges_rs"] = (ctx.get("charges") or {}).get("total_rs")
            with self._lock, open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=TRADE_CSV_COLUMNS)
                if new:
                    w.writeheader()
                w.writerow(row)
        except Exception as exc:
            logger.error("Trade CSV write failed: %s", exc)
