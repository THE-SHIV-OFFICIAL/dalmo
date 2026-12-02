from aiohttp import web
import re
import math
import logging
import secrets
import time
import mimetypes
import asyncio
import shutil
from aiohttp.http_exceptions import BadStatusLine
from ftmbotzx_botz import multi_clients, work_loads, FtmbotzxBot
from server.exceptions import FIleNotFound, InvalidHash
from zzint import StartTime, __version__
from util.custom_dl import ByteStreamer
from util.time_format import get_readable_time
from util.render_template import render_page
from info import *
from urllib.parse import quote

routes = web.RouteTableDef()


@routes.get("/", allow_head=True)
async def root_route_handler(request):
    return web.json_response(
        {
            "status": "ok",
            "brand": "BETA BOT HUB",
            "channel": "@betabot_hub",
            "support": "@betabot_support",
            "version": __version__,
            "uptime": get_readable_time(time.time() - StartTime),
            "owner": {
                "name": "SHIV",
                "username": "@sukoon_s",
                "developer_brand": "THE SHIV",
            },
            "about": {
                "name": "BETA BOTS — Movie Streaming, Auto-Filter & REST API Ecosystem",
                "biography": (
                    "An enterprise-grade automated Telegram media indexing, high-speed cloud "
                    "streaming, and TMDB-enriched movie database REST API platform engineered "
                    "and maintained by SHIV under BETA BOT HUB."
                ),
                "capabilities": [
                    "Ultra-Fast Telegram Auto-Filter & Smart Multi-Language/Quality Search",
                    "Zero-Downtime Direct Cloud Streaming & Resumable High-Speed Downloads",
                    "Automated TMDB Metadata, Poster, Rating & Duplicate-Safe Indexing",
                    "Developer REST API with Real-Time Usage Analytics & Live Web Player",
                ],
            },
            "endpoints": {
                "website_and_docs": "/site",
                "api_base": "/api/v1",
                "admin_panel": "/admin",
            },
        }
    )


@routes.get(r"/watch/{path:\S+}", allow_head=True)
async def watch_handler(request: web.Request):
    try:
        path = request.match_info["path"]
        match = re.search(r"^([a-zA-Z0-9_-]{6})(\d+)$", path)
        if match:
            secure_hash = match.group(1)
            id = int(match.group(2))
        else:
            id = int(re.search(r"(\d+)(?:\/\S+)?", path).group(1))
            secure_hash = request.rel_url.query.get("hash")
        return web.Response(text=await render_page(id, secure_hash), content_type='text/html')
    except InvalidHash as e:
        raise web.HTTPForbidden(text=e.message)
    except FIleNotFound as e:
        raise web.HTTPNotFound(text=e.message)
    except (AttributeError, BadStatusLine, ConnectionResetError):
        return web.Response(status=500, text="Connection error")
    except Exception as e:
        logging.critical(e.with_traceback(None))
        raise web.HTTPInternalServerError(text=str(e))


# ---------------------------------------------------------------- sound fix (AAC)
# Browsers cannot decode E-AC-3 (DDP), AC-3, DTS, TrueHD ... so such files play WITHOUT sound.
# /aac/<id>/<name>?hash=..&a=<audio track>&t=<start seconds> copies the video untouched and converts only
# the audio to stereo AAC (fragmented MP4, streamed live through ffmpeg).
_AAC_SEM = None


def _aac_sem():
    global _AAC_SEM
    if _AAC_SEM is None:
        _AAC_SEM = asyncio.Semaphore(max(1, AAC_MAX_JOBS))
    return _AAC_SEM


def build_aac_cmd(src, audio=0, start=0, bitrate="192k"):
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    if start > 0:
        cmd += ["-ss", str(int(start))]
    cmd += ["-i", src,
            "-map", "0:v:0", "-map", f"0:a:{int(audio)}",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", bitrate, "-ac", "2", "-af", "aresample=async=1:first_pts=0",
            "-sn", "-dn",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4", "pipe:1"]
    return cmd


@routes.get(r"/aac/{path:\S+}")
async def aac_handler(request: web.Request):
    if not AAC_MODE:
        raise web.HTTPNotFound(text="Sound fix is disabled.")
    if not shutil.which("ffmpeg"):
        raise web.HTTPNotImplemented(text="ffmpeg is not installed on the server. Use VLC / MX Player.")
    try:
        path = request.match_info["path"]
        id = int(re.search(r"(\d+)", path).group(1))
        secure_hash = request.rel_url.query.get("hash") or ""
        audio = max(0, min(int(request.rel_url.query.get("a", 0) or 0), 15))
        start = max(0, min(int(float(request.rel_url.query.get("t", 0) or 0)), 86400))
    except Exception:
        raise web.HTTPBadRequest(text="Bad request")

    from util.file_properties import get_file_ids
    try:
        fid = await get_file_ids(FtmbotzxBot, int(LOG_CHANNEL), id)
    except FIleNotFound:
        raise web.HTTPNotFound(text="File not found")
    if fid.unique_id[:6] != secure_hash:
        raise web.HTTPForbidden(text="Invalid hash")

    sem = _aac_sem()
    if sem.locked():
        raise web.HTTPServiceUnavailable(text="Server is busy fixing other videos. Try again in a minute.",
                                         headers={"Retry-After": "60"})
    async with sem:
        src = f"http://127.0.0.1:{PORT}/{id}/{quote(fid.file_name or 'video.mkv')}?hash={secure_hash}"
        proc = await asyncio.create_subprocess_exec(
            *build_aac_cmd(src, audio, start, AAC_BITRATE),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            first = await asyncio.wait_for(proc.stdout.read(65536), timeout=60)
            if not first:
                err = (await proc.stderr.read(2000)).decode("utf-8", "ignore").strip()
                logging.error("aac ffmpeg failed for %s: %s", id, err)
                if "matches no streams" in err or "Stream map" in err:
                    raise web.HTTPNotFound(text="This audio track does not exist in the file.")
                raise web.HTTPBadGateway(text="Could not convert the audio of this file. Use VLC / MX Player.")
            resp = web.StreamResponse(status=200, headers={
                "Content-Type": "video/mp4", "Cache-Control": "no-store", "Accept-Ranges": "none"})
            await resp.prepare(request)
            await resp.write(first)
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                await resp.write(chunk)
            await resp.write_eof()
            return resp
        except asyncio.TimeoutError:
            raise web.HTTPGatewayTimeout(text="Conversion took too long.")
        except (ConnectionResetError, asyncio.CancelledError):
            raise
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()


@routes.get(r"/{path:\S+}", allow_head=True)
async def stream_handler(request: web.Request):
    try:
        path = request.match_info["path"]
        match = re.search(r"^([a-zA-Z0-9_-]{6})(\d+)$", path)
        if match:
            secure_hash = match.group(1)
            id = int(match.group(2))
        else:
            id = int(re.search(r"(\d+)(?:\/\S+)?", path).group(1))
            secure_hash = request.rel_url.query.get("hash")
        return await media_streamer(request, id, secure_hash)
    except InvalidHash as e:
        raise web.HTTPForbidden(text=e.message)
    except FIleNotFound as e:
        raise web.HTTPNotFound(text=e.message)
    except (AttributeError, BadStatusLine, ConnectionResetError):
        return web.Response(status=500, text="Connection error")
    except Exception as e:
        logging.critical(e.with_traceback(None))
        raise web.HTTPInternalServerError(text=str(e))


class_cache = {}


async def media_streamer(request: web.Request, id: int, secure_hash: str):
    range_header = request.headers.get("Range", 0)

    index = min(work_loads, key=work_loads.get)
    faster_client = multi_clients[index]

    if MULTI_CLIENT:
        logging.info(f"Client {index} is now serving {request.remote}")

    if faster_client in class_cache:
        tg_connect = class_cache[faster_client]
        logging.debug(f"Using cached ByteStreamer object for client {index}")
    else:
        logging.debug(f"Creating new ByteStreamer object for client {index}")
        tg_connect = ByteStreamer(faster_client)
        class_cache[faster_client] = tg_connect
    logging.debug("before calling get_file_properties")
    file_id = await tg_connect.get_file_properties(id)
    logging.debug("after calling get_file_properties")

    if file_id.unique_id[:6] != secure_hash:
        logging.debug(f"Invalid hash for message with ID {id}")
        raise InvalidHash

    file_size = file_id.file_size

    if range_header:
        from_bytes, until_bytes = range_header.replace("bytes=", "").split("-")
        from_bytes = int(from_bytes)
        until_bytes = int(until_bytes) if until_bytes else file_size - 1
    else:
        from_bytes = request.http_range.start or 0
        until_bytes = (request.http_range.stop or file_size) - 1

    if (until_bytes > file_size) or (from_bytes < 0) or (until_bytes < from_bytes):
        return web.Response(
            status=416,
            body="416: Range not satisfiable",
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    chunk_size = 1024 * 1024
    until_bytes = min(until_bytes, file_size - 1)

    offset = from_bytes - (from_bytes % chunk_size)
    first_part_cut = from_bytes - offset
    last_part_cut = until_bytes % chunk_size + 1

    req_length = until_bytes - from_bytes + 1
    part_count = math.ceil(until_bytes / chunk_size) - math.floor(offset / chunk_size)
    body = tg_connect.yield_file(
        file_id, index, offset, first_part_cut, last_part_cut, part_count, chunk_size
    )

    mime_type = file_id.mime_type
    file_name = file_id.file_name
    disposition = "attachment"

    if mime_type:
        if not file_name:
            try:
                file_name = f"{secrets.token_hex(2)}.{mime_type.split('/')[1]}"
            except (IndexError, AttributeError):
                file_name = f"{secrets.token_hex(2)}.unknown"
    else:
        if file_name:
            mime_type = mimetypes.guess_type(file_id.file_name)[0] or "application/octet-stream"   # guess_type returns a tuple
        else:
            mime_type = "application/octet-stream"
            file_name = f"{secrets.token_hex(2)}.unknown"

    return web.Response(
        status=206 if range_header else 200,
        body=body,
        headers={
            "Content-Type": f"{mime_type}",
            "Content-Range": f"bytes {from_bytes}-{until_bytes}/{file_size}",
            "Content-Length": str(req_length),
            "Content-Disposition": f'{disposition}; filename="{file_name}"',
            "Accept-Ranges": "bytes",
        },
    )


async def web_server():
    app = web.Application(client_max_size=30000000)
    app.add_routes(routes)
    return app
