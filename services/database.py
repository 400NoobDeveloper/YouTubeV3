"""
helpers/database.py — MongoDB (users, stats, callback cache), with an
in-memory fallback so the bot stays usable when MONGO_URI isn't set.
"""

import logging
import time

from motor.motor_asyncio import AsyncIOMotorClient

from services import variables as config

log = logging.getLogger("bot")

# TTL for in-memory cache entries (video/playlist lookups), mirrors the Mongo
# TTL index below so behaviour is the same with or without a database.
_CACHE_TTL_SECONDS = 3600


class _TTLCache:
    """Tiny in-memory dict-based cache with per-key expiry, used as a
    fallback for video_cache/playlist_cache when MongoDB isn't configured."""

    def __init__(self, ttl_seconds: int = _CACHE_TTL_SECONDS):
        self._ttl = ttl_seconds
        self._store: dict[str, tuple[float, dict]] = {}

    def _purge_expired(self) -> None:
        now = time.time()
        expired = [k for k, (exp, _) in self._store.items() if exp < now]
        for k in expired:
            self._store.pop(k, None)

    def set(self, key: str, data: dict) -> None:
        self._purge_expired()
        self._store[key] = (time.time() + self._ttl, {**data, "cached_at": time.time()})

    def get(self, key: str) -> dict | None:
        self._purge_expired()
        entry = self._store.get(key)
        return entry[1] if entry else None

    def delete(self, key: str) -> None:
        self._store.pop(key, None)


class Database:
    def __init__(self, uri: str, db_name: str):
        self._client = AsyncIOMotorClient(uri) if uri else None
        self._db = self._client[db_name] if self._client is not None else None
        # In-memory fallbacks — always created so cache_video/cache_playlist
        # work even without a database, per bot.py's "running without
        # persistent storage" warning. Users/stats/thumbnails still require
        # Mongo since they need to persist across restarts/deploys.
        self._video_cache = _TTLCache()
        self._playlist_cache = _TTLCache()

    @property
    def enabled(self) -> bool:
        return self._db is not None

    async def ensure_indexes(self) -> None:
        """Create TTL indexes so stale cache documents auto-expire. Call once
        at startup. No-op when running without MongoDB."""
        if not self.enabled:
            return
        try:
            await self._db.video_cache.create_index("cached_at", expireAfterSeconds=_CACHE_TTL_SECONDS)
            await self._db.playlist_cache.create_index("cached_at", expireAfterSeconds=_CACHE_TTL_SECONDS)
            log.info("MongoDB TTL indexes ensured on video_cache/playlist_cache (%ds).", _CACHE_TTL_SECONDS)
        except Exception as exc:
            log.warning("Failed to ensure TTL indexes: %s", exc)

    # ── users ────────────────────────────────────────────────────────
    async def add_user(self, user_id: int, name: str, username: str | None):
        if not self.enabled:
            return
        await self._db.users.update_one(
            {"_id": user_id},
            {
                "$set": {"name": name, "username": username},
                "$setOnInsert": {"joined_at": time.time()},
            },
            upsert=True,
        )

    async def all_user_ids(self) -> list[int]:
        if not self.enabled:
            return []
        return [doc["_id"] async for doc in self._db.users.find({}, {"_id": 1})]

    async def user_count(self) -> int:
        if not self.enabled:
            return 0
        return await self._db.users.count_documents({})

    # ── download stats ──────────────────────────────────────────────
    async def log_download(self, user_id: int, url: str, format_id: str):
        if not self.enabled:
            return
        await self._db.downloads.insert_one(
            {
                "user_id": user_id,
                "url": url,
                "format_id": format_id,
                "at": time.time(),
            }
        )

    async def download_count(self) -> int:
        if not self.enabled:
            return 0
        return await self._db.downloads.count_documents({})

    # ── callback cache (video info per short id) ────────────────────
    async def cache_video(self, key: str, data: dict):
        if not self.enabled:
            self._video_cache.set(key, data)
            return
        await self._db.video_cache.update_one(
            {"_id": key},
            {"$set": {**data, "cached_at": time.time()}},
            upsert=True,
        )

    async def get_cached_video(self, key: str) -> dict | None:
        if not self.enabled:
            return self._video_cache.get(key)
        return await self._db.video_cache.find_one({"_id": key})

    async def delete_cached_video(self, key: str):
        if not self.enabled:
            self._video_cache.delete(key)
            return
        await self._db.video_cache.delete_one({"_id": key})

    # ── thumbnails ───────────────────────────────────────────────────
    async def set_thumbnail(self, user_id: int, file_id: str):
        if not self.enabled:
            return
        await self._db.users.update_one(
            {"_id": user_id},
            {"$set": {"thumb_file_id": file_id}},
            upsert=True,
        )

    async def get_thumbnail(self, user_id: int) -> str | None:
        if not self.enabled:
            return None
        doc = await self._db.users.find_one({"_id": user_id}, {"thumb_file_id": 1})
        return doc.get("thumb_file_id") if doc else None

    # ── playlist cache (per short id) ───────────────────────────────
    async def cache_playlist(self, key: str, data: dict):
        if not self.enabled:
            self._playlist_cache.set(key, data)
            return
        await self._db.playlist_cache.update_one(
            {"_id": key},
            {"$set": {**data, "cached_at": time.time()}},
            upsert=True,
        )

    async def get_cached_playlist(self, key: str) -> dict | None:
        if not self.enabled:
            return self._playlist_cache.get(key)
        return await self._db.playlist_cache.find_one({"_id": key})

    async def delete_cached_playlist(self, key: str):
        if not self.enabled:
            self._playlist_cache.delete(key)
            return
        await self._db.playlist_cache.delete_one({"_id": key})

    # ── bot settings (used by helpers/settings_store.py) ──────────────
    async def load_settings(self) -> dict | None:
        """Settings saved from /botsettings, or None when nothing is saved / no MongoDB."""
        if not self.enabled:
            return None
        doc = await self._db.settings.find_one({"_id": "bot_settings"})
        if not doc:
            return None
        doc.pop("_id", None)
        return doc

    async def save_settings(self, data: dict) -> None:
        if not self.enabled:
            return
        await self._db.settings.replace_one(
            {"_id": "bot_settings"}, {"_id": "bot_settings", **data}, upsert=True
        )

    # ── uploaded cookies.txt (used by helpers/cookies_store.py) ────────
    async def load_cookies(self) -> str | None:
        """The cookies.txt content saved from the bot, or None when nothing is saved / no MongoDB."""
        if not self.enabled:
            return None
        doc = await self._db.settings.find_one({"_id": "cookies"})
        return (doc or {}).get("content") or None

    async def save_cookies(self, content: str) -> None:
        if not self.enabled:
            return
        await self._db.settings.replace_one(
            {"_id": "cookies"},
            {"_id": "cookies", "content": content, "updated": time.time()},
            upsert=True,
        )


db = Database(config.MONGO_URI, config.DB_NAME)
