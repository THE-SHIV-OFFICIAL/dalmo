"""Userbot AutoIndex engine with admin-controlled dynamic destinations & fast video indexing.

Config MongoDB me `admin_database.autoindex` collection (doc _id="cfg") me save hota hai:
    {
        "session":  "<pyrogram string session>",
        "enabled":  True,
        "routes":   {"-100111": -100222, ...}      # source -> destination
    }
"""
import asyncio
import logging
import os
import time
from typing import Dict, Optional, Set

from pyrogram import Client, enums, filters
from pyrogram.errors import (
    ChatForwardsRestricted,
    FloodWait,
    PeerIdInvalid,
)
from pyrogram.handlers import MessageHandler
from pyrogram.types import Message

from database.config_db import mdb
from info import API_ID, API_HASH, SLEEP_THRESHOLD

logger = logging.getLogger("autoindex")

_col = mdb.db["autoindex"]
_CFG_ID = "cfg"

ENV_SESSION = os.environ.get("USERBOT_SESSION", "").strip()
VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".webm", ".mov", ".m4v", ".ts", ".flv", ".3gp", ".mpg", ".mpeg")


class AutoIndex:
    def __init__(self) -> None:
        self.app: Optional[Client] = None
        self.enabled: bool = True
        self.routes: Dict[int, int] = {}          # source_id -> destination_id
        self.me = None                            # userbot account info
        self._queue: "asyncio.Queue[tuple]" = asyncio.Queue()
        self._worker: Optional[asyncio.Task] = None
        self._seen_groups: Dict[tuple, float] = {}  # (chat_id, media_group_id) -> ts
        self.stats = {"copied": 0, "failed": 0, "dup": 0}
        self.job: Optional[dict] = None             # running full-channel index job
        self._job_task: Optional[asyncio.Task] = None
        self._job_stop = False

    def all_destinations(self) -> Set[int]:
        """Sirf wahi destinations allow karo jo admin ne /addindex (jab ON ho) ya /indexall se set kiye hain."""
        dests: Set[int] = set()
        if self.enabled:
            dests.update(self.routes.values())
        if self.job_running and self.job and self.job.get("dest"):
            dests.add(int(self.job["dest"]))
        return dests

    # ------------------------------------------------------------------ config
    async def _load(self) -> dict:
        doc = await _col.find_one({"_id": _CFG_ID}) or {}
        self.enabled = doc.get("enabled", True)
        self.routes = {int(k): int(v) for k, v in (doc.get("routes") or {}).items()}
        return doc

    async def _save(self, **fields) -> None:
        await _col.update_one({"_id": _CFG_ID}, {"$set": fields}, upsert=True)

    async def get_session(self) -> str:
        doc = await _col.find_one({"_id": _CFG_ID}) or {}
        return doc.get("session") or ENV_SESSION

    # ------------------------------------------------------------- lifecycle
    @property
    def running(self) -> bool:
        return bool(self.app and self.app.is_connected)

    async def start_saved(self) -> None:
        """Bot start hone par saved session se userbot chalu karo (agar hai)."""
        await self._load()
        session = await self.get_session()
        if not session:
            logger.info("AutoIndex: koi userbot session saved nahi hai (skip).")
            return
        try:
            await self.start(session, persist=False)
        except Exception as e:
            logger.error(f"AutoIndex: userbot start failed: {e}")

    async def start(self, session: str, persist: bool = True) -> str:
        """Userbot start karo. Account ka naam return karta hai."""
        await self.stop()
        await self._load()

        app = Client(
            name="autoindex_userbot",
            api_id=API_ID,
            api_hash=API_HASH,
            session_string=session,
            sleep_threshold=SLEEP_THRESHOLD,
            in_memory=True,
        )
        app.add_handler(MessageHandler(self._on_message, filters.create(self._media_filter)))
        await app.start()
        self.app = app
        self.me = await app.get_me()

        if persist:
            await self._save(session=session)

        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run_worker())
        asyncio.create_task(self.warm_peers())
        logger.info(f"AutoIndex: userbot started as {self.me.first_name} ({self.me.id})")
        return self.me.first_name or str(self.me.id)

    async def stop(self) -> None:
        if self.app:
            try:
                await self.app.stop()
            except Exception as e:
                logger.debug(f"AutoIndex stop ignored: {e}")
        self.app = None
        self.me = None

    async def logout(self) -> None:
        await self.stop()
        await _col.update_one({"_id": _CFG_ID}, {"$unset": {"session": ""}}, upsert=True)

    async def warm_peers(self) -> None:
        """In-memory session me peers cache nahi hote; dialogs fetch karke cache bharo."""
        if not self.app:
            return
        try:
            async for _ in self.app.get_dialogs():
                pass
        except Exception as e:
            logger.debug(f"AutoIndex warm_peers: {e}")

    # ---------------------------------------------------------------- routes
    async def set_enabled(self, value: bool) -> None:
        self.enabled = value
        await self._save(enabled=value)

    async def add_route(self, source: int, dest: int) -> None:
        self.routes[source] = dest
        await self._save(routes={str(k): v for k, v in self.routes.items()})

    async def del_route(self, source: int) -> bool:
        if source not in self.routes:
            return False
        self.routes.pop(source)
        await self._save(routes={str(k): v for k, v in self.routes.items()})
        return True

    async def resolve_chat(self, ref):
        """Userbot ke through chat resolve karo (id ya @username)."""
        if not self.app:
            raise RuntimeError("Userbot login nahi hai")
        try:
            return await self.app.get_chat(ref)
        except (PeerIdInvalid, KeyError, ValueError):
            await self.warm_peers()
            return await self.app.get_chat(ref)

    # ---------------------------------------------------------------- filter
    @staticmethod
    def _is_video(m: Message) -> bool:
        if not m or getattr(m, "empty", False):
            return False
        if m.video:
            return True
        doc = m.document
        if doc:
            mime = (doc.mime_type or "").lower()
            fname = (doc.file_name or "").lower()
            if mime.startswith("video/") or fname.endswith(VIDEO_EXTS):
                return True
        return False

    @classmethod
    def _is_wanted_media(cls, m: Message) -> bool:
        return cls._is_video(m)

    async def _media_filter(self, _, m: Message) -> bool:
        if not self.enabled or not m.chat or m.chat.id not in self.routes:
            return False
        return self._is_wanted_media(m)

    # --------------------------------------------------------------- handler
    async def _on_message(self, _, m: Message) -> None:
        dest = self.routes.get(m.chat.id)
        if dest is None:
            return

        if m.media_group_id:
            key = (m.chat.id, m.media_group_id)
            now = time.time()
            for k in [k for k, t in self._seen_groups.items() if now - t > 300]:
                self._seen_groups.pop(k, None)
            if key in self._seen_groups:
                return
            self._seen_groups[key] = now
            await self._queue.put((m.chat.id, m.id, dest, True))
        else:
            await self._queue.put((m.chat.id, m.id, dest, False))

    # ---------------------------------------------------------------- worker
    async def _run_worker(self) -> None:
        while True:
            src, msg_id, dest, is_group = await self._queue.get()
            try:
                if is_group:
                    await asyncio.sleep(2)
                await self._transfer(src, msg_id, dest, is_group)
                self.stats["copied"] += 1
            except Exception as e:
                self.stats["failed"] += 1
                logger.error(f"AutoIndex transfer failed ({src}/{msg_id} -> {dest}): {e}")
            await asyncio.sleep(1.2)

    @staticmethod
    async def _is_dup(m: Message) -> bool:
        """Video already in the API/DB (same Telegram file or same title+year+quality+size)? Then do not copy it again."""
        media = m.video or m.document
        if not media or not getattr(media, "file_unique_id", None):
            return False
        try:
            from database.api_db import api_db
            return await api_db.is_duplicate(
                media.file_id,
                getattr(media, "file_name", None) or "",
                m.caption.html if m.caption else None,
                media.file_size,
                media.file_unique_id,
            )
        except Exception as e:
            logger.debug(f"AutoIndex dup check failed: {e}")
            return False

    async def _transfer(self, src: int, msg_id: int, dest: int, is_group: bool) -> None:
        app = self.app
        if not app:
            raise RuntimeError("userbot stopped")
        if not is_group:
            try:
                m = await app.get_messages(src, msg_id)
                if m and not m.empty and await self._is_dup(m):
                    self.stats["dup"] += 1
                    return
            except Exception:
                pass

        for _attempt in range(3):
            try:
                if is_group:
                    await app.copy_media_group(dest, src, msg_id)
                else:
                    await app.copy_message(dest, src, msg_id)
                return
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
            except ChatForwardsRestricted:
                await self._reupload(src, msg_id, dest, is_group)
                return
        raise RuntimeError("FloodWait retries exhausted")

    async def _reupload(self, src: int, msg_id: int, dest: int, is_group: bool) -> None:
        app = self.app
        if is_group:
            msgs = await app.get_media_group(src, msg_id)
        else:
            msgs = [await app.get_messages(src, msg_id)]
        for msg in msgs:
            if not self._is_wanted_media(msg):
                continue
            path = await app.download_media(msg)
            if not path:
                continue
            try:
                caption = msg.caption.html if msg.caption else None
                if msg.video:
                    await app.send_video(
                        dest, path, caption=caption,
                        duration=msg.video.duration, width=msg.video.width,
                        height=msg.video.height, supports_streaming=True,
                    )
                else:
                    await app.send_document(dest, path, caption=caption)
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass

    # ------------------------------------------------------- full channel index
    async def job_status(self, src: int) -> Optional[dict]:
        return await _col.find_one({"_id": f"job:{src}"})

    @property
    def job_running(self) -> bool:
        return bool(self._job_task and not self._job_task.done())

    async def start_job(self, src: int, dest: int, notify, resume: bool = True, start_id: int = 1) -> dict:
        if not self.app:
            raise RuntimeError("Userbot login nahi hai")
        if self.job_running:
            raise RuntimeError("Ek index job pehle se chal raha hai (/indexstop se roko)")

        top = 0
        async for m in self.app.get_chat_history(src, limit=1):
            top = m.id

        try:
            v_cnt = await self.app.search_messages_count(src, filter=enums.MessagesFilter.VIDEO)
            d_cnt = await self.app.search_messages_count(src, filter=enums.MessagesFilter.DOCUMENT)
            total_media = int(v_cnt or 0) + int(d_cnt or 0)
        except Exception:
            total_media = 0

        doc = await self.job_status(src) if resume else None
        if doc and doc.get("status") in ("stopped", "running", "error", "done") and doc.get("dest") == dest and resume:
            job = doc
            job["last_id"] = max(top, job.get("last_id", 0))
            if total_media > 0:
                job["total_media"] = total_media
            if start_id > 1:
                job["next_id"] = start_id
                job["video_offset_id"] = 0
                job["doc_offset_id"] = 0
                job["video_done"] = False
                job["doc_done"] = False
        else:
            job = {
                "_id": f"job:{src}",
                "src": src,
                "dest": dest,
                "next_id": max(1, start_id),
                "last_id": top,
                "total_media": total_media,
                "copied": 0,
                "dup": 0,
                "skipped": 0,
                "failed": 0,
                "scanned": 0,
                "video_offset_id": 0,
                "doc_offset_id": 0,
                "video_done": False,
                "doc_done": False,
            }
        job["status"] = "running"
        job.pop("error", None)
        self.job = job
        self._job_stop = False
        await _col.update_one({"_id": job["_id"]}, {"$set": job}, upsert=True)
        self._job_task = asyncio.create_task(self._run_job(job, notify))
        return job

    async def stop_job(self) -> bool:
        if not self.job_running:
            return False
        self._job_stop = True
        return True

    async def _save_job(self, job):
        await _col.update_one({"_id": job["_id"]}, {"$set": {k: v for k, v in job.items() if k != "_id"}}, upsert=True)

    async def _run_job(self, job: dict, notify) -> None:
        app, src, dest = self.app, job["src"], job["dest"]
        since_pause = 0
        phases = [
            ("video", enums.MessagesFilter.VIDEO, "video_offset_id", "video_done"),
            ("doc", enums.MessagesFilter.DOCUMENT, "doc_offset_id", "doc_done"),
        ]
        try:
            for _, media_filter, offset_key, done_key in phases:
                if self._job_stop:
                    break
                if job.get(done_key):
                    continue

                resume_before_id = int(job.get(offset_key, 0) or 0)

                async for m in app.search_messages(src, filter=media_filter):
                    if self._job_stop:
                        break
                    if m.id < job.get("next_id", 1):
                        break

                    # Fast-skip already scanned messages on resume without passing unsupported offset_id
                    if resume_before_id > 0 and m.id >= resume_before_id:
                        continue

                    job[offset_key] = m.id
                    job["scanned"] += 1

                    if not self._is_video(m):
                        job["skipped"] += 1
                        if job["scanned"] % 50 == 0:
                            await self._save_job(job)
                            await notify(job, False)
                        continue

                    if await self._is_dup(m):
                        job["dup"] += 1
                        if job["scanned"] % 25 == 0:
                            await self._save_job(job)
                            await notify(job, False)
                        continue

                    ok = await self._copy_one(m, dest)
                    job["copied" if ok else "failed"] += 1
                    since_pause += 1
                    await asyncio.sleep(1.2)

                    if since_pause >= 40:
                        since_pause = 0
                        await asyncio.sleep(8)

                    if (job["copied"] + job["failed"] + job["dup"]) % 20 == 0:
                        await self._save_job(job)
                        await notify(job, False)

                if not self._job_stop:
                    job[done_key] = True
                    await self._save_job(job)

            if not self._job_stop:
                job["next_id"] = job["last_id"] + 1
            job["status"] = "stopped" if self._job_stop else "done"
        except Exception as e:
            logger.exception("AutoIndex job crashed")
            job["status"], job["error"] = "error", str(e)
        await self._save_job(job)
        try:
            await notify(job, True)
        except Exception:
            pass

    async def _copy_one(self, m: Message, dest: int) -> bool:
        for _ in range(4):
            try:
                await self.app.copy_message(dest, m.chat.id, m.id)
                return True
            except FloodWait as e:
                logger.warning(f"AutoIndex job FloodWait {e.value}s")
                await asyncio.sleep(e.value + 1)
            except ChatForwardsRestricted:
                try:
                    await self._reupload(m.chat.id, m.id, dest, False)
                    return True
                except Exception as e:
                    logger.error(f"AutoIndex reupload failed {m.id}: {e}")
                    return False
            except Exception as e:
                logger.error(f"AutoIndex copy failed {m.id}: {e}")
                return False
        return False


autoindex = AutoIndex()
