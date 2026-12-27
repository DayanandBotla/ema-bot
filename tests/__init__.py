import os
import tempfile

# Keep test runs from writing journals into the real logs/ folder.
os.environ.setdefault("EMA_BOT_JOURNAL_DIR", tempfile.mkdtemp(prefix="ema_bot_test_journal_"))
os.environ.setdefault("EMA_BOT_STATE_DIR", tempfile.mkdtemp(prefix="ema-state-"))  # never touch the real state files
