import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from app import BotRuntime
from config import BotConfig
from strategy import IST
from tests.test_strategy import make_candle


class TestSettingsPersistence(unittest.TestCase):
    def test_settings_survive_restart_without_mode_or_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "s.json"
            BotRuntime(state_path=base).update_config({
                "max_daily_loss_rs": 1500, "lots": 2, "enable_profit_jump_tsl": True, "mode": "LIVE",
                "feed_source": "SAHI", "sahi_key_id": "KEYID", "sahi_secret": "TOPSECRET",
            })
            text = (Path(tmp) / "s_settings.json").read_text()
            self.assertNotIn("TOPSECRET", text)
            self.assertNotIn("KEYID", text)
            self.assertEqual(set(json.loads(text)), {"max_daily_loss_rs", "lots", "enable_profit_jump_tsl"})
            cfg = BotRuntime(state_path=base).config
            self.assertEqual((cfg.max_daily_loss_rs, cfg.lots, cfg.enable_profit_jump_tsl), (1500.0, 2, True))
            self.assertEqual(cfg.mode, "PAPER")

    def test_bad_settings_file_falls_back_to_defaults_loudly(self):
        for content in ("{not json", '{"max_daily_loss_rs": -5}', '["x"]'):
            with self.subTest(content), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "s_settings.json").write_text(content)
                rt = BotRuntime(state_path=Path(tmp) / "s.json")
                self.assertEqual(rt.config.max_daily_loss_rs, BotConfig().max_daily_loss_rs)
                self.assertTrue(any("not applied" in e["message"] for e in rt.events))

    def test_locked_profit_floor_survives_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = BotRuntime(state_path=Path(tmp) / "s.json")
            rt.config.enable_profit_jump_tsl = True
            now = datetime.now(IST)
            rt.strategy.open_position(
                option_type="CE", symbol="X", instrument_id=1, strike=25900, qty=65, lots=1, entry_option_price=160.0,
                signal_candle=make_candle(1, 25900, 25930, 25895, 25925), quality_score=100, now_ist=now)
            rt._handle_option_tick(210.0, now)
            self.assertEqual(rt.strategy.position.locked_profit_rs, 2500.0)
            restored = BotRuntime(state_path=Path(tmp) / "s.json")
            restored.config.feed_source = rt.config.feed_source
            restored._load_persisted_state()
            self.assertEqual(restored.strategy.position.locked_profit_rs, 2500.0)


class TestStopValidation(unittest.TestCase):
    def test_a_stop_is_always_required(self):
        self.assertTrue(BotConfig(sl_on_candle_close=False).validate())
        self.assertFalse(BotConfig(sl_on_candle_close=False, enable_sl_on_touch=True).validate())
        live = dict(mode="LIVE", feed_source="SAHI", sahi_key_id="k", sahi_secret="s")
        self.assertFalse(BotConfig(**live).validate())
        self.assertTrue(BotConfig(**live, broker_catastrophe_sl_pct=0).validate())


if __name__ == "__main__":
    unittest.main()
