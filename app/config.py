"""Settings from environment variables (and a local .env, if there is one)."""
import os
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite")
BUSINESS_DATE = date.fromisoformat(os.environ.get("BUSINESS_DATE", "2026-12-30"))
DATA_DIR = Path(os.environ.get("DATA_DIR", str(ROOT / "data")))
DAILY_LLM_CALL_LIMIT = int(os.environ.get("DAILY_LLM_CALL_LIMIT", "1500"))

RATE_LIMIT_WAIT_SECONDS = 20  # how long a chat waits when Gemini is rate limited
MAX_AGENT_STEPS = 6      # hard cap on model calls per user message
BACKEND_ATTEMPTS = 3     # tries per backend call, including the first
BACKOFF_SECONDS = 0.2    # doubles after each failed try
