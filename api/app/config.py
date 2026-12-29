"""Settings come from environment variables. Names match the old API where the meaning is the same."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _origins(raw: str) -> frozenset[str]:
    return frozenset(o.strip().lower().rstrip("/") for o in raw.split(",") if o.strip() and o.strip() != "*")


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=lambda: os.environ.get("DATABASE_URL", ""), repr=False)
    # Offline copy used by the tests instead of a database.
    data_file: str = field(default_factory=lambda: os.environ.get("DATA_FILE", ""))
    # Preview: unchecked links, old prices and unreviewed photos are shown, and nothing may be indexed.
    preview: bool = field(default_factory=lambda: _flag("PREVIEW"))
    # The owner chose to show photos whose usage rights are not recorded. Set to 0 to hide them.
    show_unreviewed_photos: bool = field(default_factory=lambda: os.environ.get("SHOW_UNREVIEWED_PHOTOS", "1").strip() != "0")
    cors_origins: frozenset[str] = field(default_factory=lambda: _origins(
        os.environ.get("CORS_ORIGINS") or "https://specmob.com,https://www.specmob.com"))
    internal_api_key: str = field(default_factory=lambda: os.environ.get("INTERNAL_API_KEY", ""), repr=False)
    admin_api_key: str = field(default_factory=lambda: os.environ.get("ADMIN_API_KEY", ""), repr=False)
    analytics_salt: str = field(default_factory=lambda: os.environ.get("ANALYTICS_SALT", ""), repr=False)
    rate_limit_per_minute: int = field(default_factory=lambda: int(os.environ.get("RATE_LIMIT_REQUESTS", "180")))
    reload_hours: float = field(default_factory=lambda: float(os.environ.get("RELOAD_HOURS", "6")))


settings = Settings()

# A list or a "most compared" pair needs this many separate visitors before it is shown.
MIN_COMPARE_SESSIONS = 10
MIN_VIEW_SESSIONS = 5
MIN_RANKED_INDEXABLE = 5
