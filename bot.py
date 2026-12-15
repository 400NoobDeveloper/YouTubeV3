import asyncio
import functools
import inspect
import logging
import os
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor

# Python 3.14 no longer creates an event loop automatically, and Pyrogram
# grabs one at import time. Create it BEFORE importing pyrogram.
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

from pyrogram import Client, idle
from pyrogram.errors import FloodWait
from pyrogram.handlers.handler import Handler
from pyrogram.types import BotCommand

from services import variables as config
from services.database import db
from core import cookies_store, settings_store
from core.health_server import start_health_server
from core.ytdlp_client import log_runtime_diagnostics
from helpers import downloader as _downloader, playlist as _playlist

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("bot")

# Keep third-party libraries quiet
logging.getLogger("pyrogram").setLevel(logging.WARNING)
logging.getLogger("motor").setLevel(logging.WARNING)


def _log_tgcrypto() -> None:
    """pyrofork only logs "Using TgCrypto" at INFO level, which is silenced above, so say it here.
    Without TgCrypto every MTProto packet is encrypted in pure Python (many times slower uploads)."""
    try:
        import tgcrypto
    except ImportError:
        log.warning("TgCrypto is MISSING: Telegram uploads will be many times slower. "
                    "It is in requirements.txt - check that the image build installed it.")
        return
    try:
        data, key, iv = os.urandom(8 * 1024 * 1024), os.urandom(32), os.urandom(32)
        started = time.perf_counter()
        tgcrypto.ige256_encrypt(data, key, iv)
        log.info("TgCrypto active: AES-IGE %.0f MB/s", 8 / max(time.perf_counter() - started, 1e-6))
    except Exception as exc:
        log.info("TgCrypto is installed (speed test skipped: %s)", exc)


def _build_pooled_save_file(sessions: int, stock_save_file):
    """Replacement for pyrofork 2.3.69's Client.save_file, for files over 10 MB.

    What the stock uploader does, and what is different here:

    * Stock: ONE connection with 4 workers and a queue of 1 = about 5 parts of 512 KB in flight, so
      one upload is capped by the round-trip time to the Telegram data centre. 512 KB is the biggest
      part Telegram accepts (upload.saveBigFilePart), so the only way to fill the link is more parts
      in flight: here `sessions` connections x 4 workers each.
    * Stock: reads the file with a blocking fp.read() on the event loop, so while the disk is busy
      (another job merging / cutting a file, a cold page cache) every other coroutine - the MTProto
      receive loops, acks, Cancel taps - waits too. Here the file is read ahead in a worker thread.
    * Stock: a worker that hits ANY error just logs it and drops that part, and the upload goes on
      as if nothing happened, to fail at the very end (FILE_PART_X_MISSING) or to be repaired one
      part at a time. Telegram throttles non-Premium uploads with 420 FLOOD_PREMIUM_WAIT_X /
      FLOOD_WAIT_X that Session.invoke only sleeps through up to 10 s; longer ones used to be
      dropped parts. Here every part is retried: Timeout / Connection / OS errors with back-off
      (and a fresh connection when one looks dead), every 420 by waiting exactly as long as Telegram
      says. A part that cannot be sent raises, it is never skipped.
    * Resume: the file id and the set of acknowledged parts are remembered for a while, so when
      send_video / send_document runs again for the same file (the bot retries a failed upload),
      only the parts Telegram does not have yet are sent again.

    Everything else (progress callback, cancel via stop_transmission, size limit, the returned
    InputFileBig, small files, Pyrogram's own "missing part" re-upload) behaves as before."""
    import io
    import math
    import random
    from pathlib import PurePath

    from pyrogram import StopTransmission, raw
    from pyrogram.errors import RPCError
    from pyrogram.session import Session

    PART = 512 * 1024                    # Telegram's maximum part size
    BIG = 10 * 1024 * 1024               # above this a file is uploaded with SaveBigFilePart
    WORKERS_PER_SESSION = 4
    PART_ATTEMPTS = 8                    # tries for one part (each one is itself retried by Session.invoke)
    FLOOD_CAP = 300                      # longest single 420 wait we sit out (s)
    FLOOD_BUDGET = 1200                  # total 420 waiting for one part before giving up (s)
    STALL_LIMIT = 900                    # no part acknowledged for this long = give up (s)
    LOG_EVERY = 15                       # progress line in the log every N seconds
    RESUME_TTL = 1800                    # remember a file's uploaded parts for this long (s)
    RESUME_MAX = 16

    reader_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tg-read")
    resume = {}                          # (path, size, mtime_ns) -> {"id", "done": set, "at"}

    class UploadError(Exception):
        """A part could not be sent even after retrying."""

    _TRANSIENT_NAMES = {"InternalServerError", "ServiceUnavailable", "BadMsgNotification", "Timeout"}

    def flood_seconds(exc):
        """Seconds Telegram wants us to wait for any 420 error (FLOOD_WAIT_X, FLOOD_PREMIUM_WAIT_X ...),
        None when `exc` is not one. Looked up by error code, not by class: FloodPremiumWait is not a
        FloodWait, so `except FloodWait` would miss it."""
        if isinstance(exc, RPCError) and getattr(exc, "CODE", None) == 420:
            value = getattr(exc, "value", None)
            if value is None:
                text = str(exc)
                m = re.search(r"wait of (\d+)", text) or re.search(r"_WAIT_(\d+)", text)
                value = int(m.group(1)) if m else 10
            try:
                return max(1.0, float(value))
            except (TypeError, ValueError):
                return 10.0
        return None

    def is_transient(exc):
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError, EOFError)):
            return True
        if isinstance(exc, RPCError):
            return getattr(exc, "CODE", 0) in (500, 502, 503, 504) or type(exc).__name__ in _TRANSIENT_NAMES
        return False

    class Lane:
        """One connection (Session) shared by WORKERS_PER_SESSION workers; can be rebuilt."""

        def __init__(self, client, dc_id, auth_key, test_mode):
            self.client, self.dc_id, self.auth_key, self.test_mode = client, dc_id, auth_key, test_mode
            self.session = None
            self.gen = 0
            self.lock = asyncio.Lock()

        async def open(self):
            session = Session(self.client, self.dc_id, self.auth_key, self.test_mode, is_media=True)
            try:
                await session.start()
            except BaseException:
                await self._stop(session)
                raise
            self.session = session
            self.gen += 1

        @staticmethod
        async def _stop(session):
            try:
                await asyncio.wait_for(session.stop(), 10)
            except Exception as exc:            # a dead connection may not close cleanly; it is gone anyway
                log.debug("closing an upload connection: %r", exc)

        async def close(self):
            session, self.session = self.session, None
            if session is not None:
                await self._stop(session)

        async def invoke(self, rpc):
            session = self.session
            if session is None:
                raise ConnectionError("the upload connection is closed")
            return await session.invoke(rpc)

        async def heal(self, seen_gen):
            """Replace the connection - unless another worker already did."""
            async with self.lock:
                if self.gen != seen_gen:
                    return
                await self.close()
                try:
                    await asyncio.wait_for(self.open(), 30)
                    log.info("upload connection re-opened")
                except Exception as exc:
                    log.warning("could not re-open an upload connection: %r", exc)

    async def send_part(lane, stats, file_id, total_parts, part_no, chunk):
        """Send one part until Telegram has it, or raise."""
        attempt = 0
        flood_total = 0.0
        while True:
            gen = lane.gen
            rpc = raw.functions.upload.SaveBigFilePart(
                file_id=file_id, file_part=part_no, file_total_parts=total_parts, bytes=chunk
            )
            try:
                await lane.invoke(rpc)
                return
            except (StopTransmission, asyncio.CancelledError):
                raise
            except Exception as exc:
                wait = flood_seconds(exc)
                if wait is not None:
                    if wait > FLOOD_CAP or flood_total + wait > FLOOD_BUDGET:
                        raise UploadError(f"Telegram asks to wait {int(wait)} s (flood limit)") from exc
                    flood_total += wait
                    stats["floods"] += 1
                    stats["flood_s"] += wait
                    log.warning("upload: Telegram flood limit on part %d (%s), waiting %d s as it asks",
                                part_no, type(exc).__name__, int(wait))
                    await asyncio.sleep(wait + 1)
                    continue
                if not is_transient(exc):
                    raise
                attempt += 1
                if attempt >= PART_ATTEMPTS:
                    raise UploadError(f"part {part_no} failed {attempt} times: {exc!r}") from exc
                stats["retries"] += 1
                delay = min(20.0, 0.5 * 2 ** attempt) * random.uniform(0.75, 1.25)
                log.warning("upload: part %d failed (%r) - try %d/%d in %.1f s",
                            part_no, exc, attempt + 1, PART_ATTEMPTS, delay)
                if attempt >= 2 or isinstance(exc, (ConnectionError, BrokenPipeError, EOFError)):
                    await lane.heal(gen)
                await asyncio.sleep(delay)

    def prune_resume(now):
        for key in [k for k, v in resume.items() if now - v["at"] > RESUME_TTL]:
            resume.pop(key, None)
        while len(resume) > RESUME_MAX:
            resume.pop(min(resume, key=lambda k: resume[k]["at"]), None)

    async def save_file(self, path, file_id=None, file_part=0, progress=None, progress_args=()):
        if path is None:
            return None

        # ---- what is being uploaded --------------------------------------------------------
        opened_here = False
        if isinstance(path, (str, PurePath)):
            fp = open(path, "rb")
            opened_here = True
        elif isinstance(path, io.IOBase):
            fp = path
        else:
            raise ValueError("Invalid file. Expected a file path as string or a binary (not text) file pointer")

        try:
            file_name = getattr(fp, "name", "file.jpg")
            fp.seek(0, io.SEEK_END)
            file_size = fp.tell()
            fp.seek(0)

            if file_size == 0:
                raise ValueError("File size equals to 0 B")

            file_size_limit_mib = 4000 if self.me.is_premium else 2000
            if file_size > file_size_limit_mib * 1024 * 1024:
                raise ValueError(f"Can't upload files bigger than {file_size_limit_mib} MiB")

            if file_size <= BIG:
                # thumbnails and other small files: the stock uploader is fine (it also does the md5)
                if opened_here:
                    fp.close()
                    opened_here = False
                return await stock_save_file(self, path, file_id, file_part, progress, progress_args)

            total_parts = int(math.ceil(file_size / PART))
            stats = {"retries": 0, "floods": 0, "flood_s": 0.0, "heals": 0}

            def read_part(part_no):
                fp.seek(part_no * PART)
                chunk = fp.read(PART)
                expected = min(PART, file_size - part_no * PART)
                if len(chunk) != expected:
                    raise OSError(f"the file changed while uploading (part {part_no}: got {len(chunk)} of {expected} bytes)")
                return chunk

            async def call_progress(current):
                func = functools.partial(progress, min(current, file_size), file_size, *progress_args)
                if inspect.iscoroutinefunction(progress):
                    await func()
                else:
                    await self.loop.run_in_executor(self.executor, func)

            dc_id, auth_key, test_mode = (
                await self.storage.dc_id(), await self.storage.auth_key(), await self.storage.test_mode()
            )
            loop_ = asyncio.get_running_loop()

            # ---- Pyrogram asks for ONE missing part again (FILE_PART_X_MISSING) ---------------
            if file_id is not None:
                lane = Lane(self, dc_id, auth_key, test_mode)
                async with self.save_file_semaphore:
                    try:
                        await asyncio.wait_for(lane.open(), 60)
                        chunk = await loop_.run_in_executor(reader_pool, read_part, file_part)
                        await send_part(lane, stats, file_id, total_parts, file_part, chunk)
                    finally:
                        await lane.close()
                for entry in resume.values():
                    if entry["id"] == file_id:
                        entry["done"].add(file_part)
                return None

            # ---- resume: same file as a failed earlier attempt? -------------------------------
            key = None
            if isinstance(path, (str, PurePath)):
                st = os.fstat(fp.fileno())
                key = (os.path.abspath(str(path)), file_size, st.st_mtime_ns)
            now = time.monotonic()
            prune_resume(now)
            entry = resume.get(key) if key else None
            if entry is None:
                entry = {"id": self.rnd_id(), "done": set(), "at": now}
                if key:
                    resume[key] = entry
            entry["at"] = now
            file_id = entry["id"]
            done = entry["done"]
            pending = [i for i in range(total_parts) if i not in done]
            resumed = total_parts - len(pending)

            def acked_bytes():
                return sum(min(PART, file_size - i * PART) for i in done)

            if resumed:
                log.info("upload resumed: %d of %d parts are already at Telegram, %d to send",
                         resumed, total_parts, len(pending))

            started = time.monotonic()
            last_ack = [started]
            bytes_at_start = acked_bytes()

            async with self.save_file_semaphore:
                lanes = []              # connections that opened and are used
                candidates = []         # every connection ever created here: all of them are closed at the end
                tasks = []
                try:
                    if pending:
                        # ---- open the connections --------------------------------------------
                        candidates.extend(Lane(self, dc_id, auth_key, test_mode) for _ in range(sessions))
                        opened = await asyncio.wait_for(
                            asyncio.gather(*(lane.open() for lane in candidates), return_exceptions=True), 90
                        )
                        for lane, result in zip(candidates, opened):
                            if isinstance(result, BaseException):
                                if isinstance(result, (StopTransmission, asyncio.CancelledError)):
                                    raise result
                                log.warning("upload: could not open a connection: %r", result)
                            else:
                                lanes.append(lane)
                        if not lanes:
                            raise ConnectionError("could not open any connection to Telegram for the upload")

                        # ---- read-ahead + workers --------------------------------------------
                        n_workers = len(lanes) * WORKERS_PER_SESSION
                        queue = asyncio.Queue(maxsize=n_workers * 2)

                        async def reader():
                            for part_no in pending:
                                chunk = await loop_.run_in_executor(reader_pool, read_part, part_no)
                                await queue.put((part_no, chunk))
                            for _ in range(n_workers):
                                await queue.put(None)

                        async def worker(lane):
                            while True:
                                item = await queue.get()
                                if item is None:
                                    return
                                part_no, chunk = item
                                await send_part(lane, stats, file_id, total_parts, part_no, chunk)
                                done.add(part_no)
                                last_ack[0] = time.monotonic()

                        tasks = [loop_.create_task(reader())]
                        tasks += [loop_.create_task(worker(lane)) for lane in lanes for _ in range(WORKERS_PER_SESSION)]

                    # ---- wait for the parts, report progress, watch for trouble ---------------
                    last_cb = last_log = 0.0
                    last_cb_bytes = -1
                    while True:
                        if tasks:
                            await asyncio.wait(tasks, timeout=0.5, return_when=asyncio.FIRST_EXCEPTION)
                            for t in tasks:
                                if t.done() and not t.cancelled() and t.exception() is not None:
                                    raise t.exception()
                        finished = all(t.done() for t in tasks)
                        now = time.monotonic()

                        if progress:
                            current = acked_bytes()
                            if finished or now - last_cb >= 0.5:
                                last_cb = now
                                last_cb_bytes = current
                                try:
                                    await call_progress(current)
                                except StopTransmission:
                                    raise
                                except Exception as exc:       # a broken progress callback must not kill the upload
                                    log.warning("upload progress callback failed: %r", exc)

                        if now - last_log >= LOG_EVERY and not finished:
                            last_log = now
                            sent = (acked_bytes() - bytes_at_start) / 1048576
                            log.info("upload %s: %.0f%% | %.2f MB/s so far | %d connection(s) | retries %d | flood waits %d (%d s)",
                                     os.path.basename(str(file_name)), 100.0 * acked_bytes() / file_size,
                                     sent / max(now - started, 1e-6), len(lanes), stats["retries"],
                                     stats["floods"], int(stats["flood_s"]))
                        if finished:
                            break
                        if now - last_ack[0] > STALL_LIMIT:
                            raise UploadError(f"no part was acknowledged for {STALL_LIMIT} s")
                finally:
                    for t in tasks:
                        t.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
                    if candidates:
                        await asyncio.gather(*(lane.close() for lane in candidates), return_exceptions=True)

            if len(done) != total_parts:
                raise UploadError(f"only {len(done)} of {total_parts} parts reached Telegram")
            elapsed = max(time.monotonic() - started, 1e-6)
            sent_mb = (acked_bytes() - bytes_at_start) / 1048576
            if sent_mb:
                log.info("SPEED upload: %.1f MB in %.1fs = %.2f MB/s | %d connection(s) x %d | retries %d | "
                         "flood waits %d (%d s total)%s",
                         sent_mb, elapsed, sent_mb / elapsed, len(lanes), WORKERS_PER_SESSION, stats["retries"],
                         stats["floods"], int(stats["flood_s"]), f" | {resumed} parts resumed" if resumed else "")
            return raw.types.InputFileBig(id=file_id, parts=total_parts, name=file_name)
        finally:
            if opened_here:
                fp.close()

    return save_file


_TEMP_NAME = re.compile(r"^[0-9a-f]{32}(\.|_parts$)")


def _cleanup_download_dir() -> None:
    """Jobs killed by a restart leave their half-downloaded files behind (names start with a 32-digit
    hex id: <id>.f137.mp4.part, <id>.mp4, the <id>_parts folder of a split). Nothing can be using
    them at start-up, and on a host with a persistent disk they would pile up for ever."""
    removed = freed = 0
    try:
        names = os.listdir(config.DOWNLOAD_DIR)
    except OSError:
        return
    for name in names:
        if not _TEMP_NAME.match(name):
            continue
        full = os.path.join(config.DOWNLOAD_DIR, name)
        try:
            if os.path.isdir(full):
                size = sum(os.path.getsize(os.path.join(d, f)) for d, _s, fs in os.walk(full) for f in fs)
                shutil.rmtree(full)
            else:
                size = os.path.getsize(full)
                os.remove(full)
        except OSError:
            continue
        removed += 1
        freed += size
    if removed:
        log.info("start-up cleanup: removed %d leftover download file(s) (%.0f MB) from %s",
                 removed, freed / 1048576, config.DOWNLOAD_DIR)


def _check_config() -> None:
    missing = [
        name
        for name, value in (
            ("API_ID", config.API_ID),
            ("API_HASH", config.API_HASH),
            ("BOT_TOKEN", config.BOT_TOKEN),
        )
        if not value
    ]
    if missing:
        log.error("Missing required env vars: %s", ", ".join(missing))
        sys.exit(1)

    if not config.MONGO_URI:
        log.warning("MONGO_URI not set - running without persistent storage.")
    if not config.ADMIN_IDS:
        log.warning("ADMIN_IDS not set - admin commands will be unavailable.")


async def _start_bot(bot: Client) -> None:
    """Start the bot; if Telegram answers FLOOD_WAIT, wait it out and retry."""
    while True:
        try:
            await bot.start()
            return
        except FloodWait as e:
            wait = int(e.value) + 1
            log.warning("FLOOD_WAIT from Telegram - sleeping %ss before retrying.", wait)
            await asyncio.sleep(wait)


def _register_helper_handlers(bot: Client) -> None:
    """helpers/downloader.py and helpers/playlist.py hold handlers but sit outside
    plugins/, so Pyrogram's plugin loader never sees them. Register them here."""
    count = 0
    for module in (_downloader, _playlist):
        for name, obj in vars(module).items():
            for handler, group in getattr(obj, "handlers", []):
                if isinstance(handler, Handler) and isinstance(group, int):
                    bot.add_handler(handler, group)
                    count += 1
                    log.info("Registered %s(\"%s\") in group %s from %s",
                             type(handler).__name__, name, group, module.__name__)
    log.info("Registered %d handler(s) from helpers/", count)


async def main() -> None:
    _check_config()
    log_runtime_diagnostics()      # yt-dlp version + JS runtime check + download tuning (shows up in the logs)

    # asyncio's default thread pool is only (CPU count + 4) threads, and every download (yt-dlp), every
    # ffprobe / ffmpeg run and every info fetch takes one: a small container would run out of them
    # and new requests would wait for a free thread.
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=max(32, config.MAX_CONCURRENT_DOWNLOADS * 4 + 16), thread_name_prefix="bot")
    )

    _cleanup_download_dir()

    # Health server first, so Render sees an open port right away
    runner = await start_health_server()

    await db.ensure_indexes()
    await settings_store.init()      # settings saved from /botsettings
    await cookies_store.restore()    # cookies uploaded earlier come back after a restart

    _log_tgcrypto()
    if config.TG_UPLOAD_SESSIONS >= 1:
        Client.save_file = _build_pooled_save_file(config.TG_UPLOAD_SESSIONS, Client.save_file)
    log.info(
        "telegram tuning: %d update workers | %d upload(s) at once | %s",
        config.TG_WORKERS, config.TG_MAX_CONCURRENT_TRANSMISSIONS,
        (f"{config.TG_UPLOAD_SESSIONS} connection(s) x 4 parts in flight per big file "
         "(pooled uploader: part retries, flood-wait handling, resume)"
         if config.TG_UPLOAD_SESSIONS >= 1 else "1 connection per file (stock pyrofork uploader)"),
    )

    bot = Client(
        name="yt_downloader_bot",
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        bot_token=config.BOT_TOKEN,
        workdir=config.SESSION_DIR,
        plugins=dict(root="controls"),
        workers=config.TG_WORKERS,
        max_concurrent_transmissions=config.TG_MAX_CONCURRENT_TRANSMISSIONS,
    )

    await _start_bot(bot)
    _register_helper_handlers(bot)

    me = await bot.get_me()
    log.info("Bot running as @%s", me.username)

    # Telegram accepts 2000 MiB per file, 4000 MiB for a Premium account; the split size in
    # helpers/utils.py is capped by it.
    config.ACCOUNT_IS_PREMIUM = bool(getattr(me, "is_premium", False))
    from helpers.utils import split_limit_bytes
    log.info("big files are split into parts of at most %d MiB (account: %s, SPLIT_SIZE_MB=%d)",
             split_limit_bytes() // (1024 * 1024),
             "Premium" if config.ACCOUNT_IS_PREMIUM else "standard, 2000 MiB per file", config.SPLIT_SIZE_MB)

    try:
        await bot.set_bot_commands([
            BotCommand("start", "Start the bot"),
            BotCommand("help", "How to use this bot"),
            BotCommand("usersettings", "Your personal settings (thumbnail)"),
            BotCommand("privacy", "Privacy information"),
        ])
    except Exception as e:
        log.warning("Could not set bot commands: %s", e)

    if config.LOG_CHANNEL:
        try:
            await bot.send_message(config.LOG_CHANNEL, f"🟢 Bot started: @{me.username}")
        except Exception as e:
            log.warning("Could not send startup message to LOG_CHANNEL: %s", e)

    try:
        await idle()
    finally:
        await bot.stop()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        loop.run_until_complete(main())
    except KeyboardInterrupt:
        log.info("Bot stopped.")
