import json
import unittest
from dataclasses import fields, replace
from pathlib import Path

from config import BotConfig

PROFILES = sorted((Path(__file__).resolve().parent.parent / "profiles").glob("*.json"))


class TestProfiles(unittest.TestCase):
    def test_every_profile_is_valid_and_sets_no_mode_or_credentials(self):
        self.assertTrue(PROFILES)
        names = {f.name for f in fields(BotConfig)}
        for path in PROFILES:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertLessEqual(set(saved), names, path.name)
            self.assertFalse(set(saved) & {"mode", "feed_source", "sahi_key_id", "sahi_secret", "sahi_totp_secret"})
            self.assertEqual(replace(BotConfig(), **saved).validate(), [], path.name)


if __name__ == "__main__":
    unittest.main()
