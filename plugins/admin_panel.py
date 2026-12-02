"""
Website admin panel  ->  https://YOUR_DOMAIN/admin

The owner / admin logs in (ADMIN_PANEL_USER + ADMIN_PANEL_PASSWORD from the environment), uploads a video together
with its name, and the video is saved into the Movie API:

    browser --(multipart stream)--> temp file --(Pyrogram)--> LOG_CHANNEL --> api_movies (Mongo)

The typed name/year is then matched with TMDB, so users of the API always get the corrected title, year, id and
the official TMDB cover (poster + backdrop). If TMDB has no match the name typed by the admin is kept.

Security: HMAC-signed HttpOnly session cookie (SameSite=Strict), custom header required on every write (blocks
cross-site requests), login attempts are rate-limited per IP, the panel is OFF until a password is set.
"""
import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import tempfile
import time
from collections import defaultdict, deque

from aiohttp import web

from database.api_db import api_db, utcnow
from info import (ADMIN_PANEL_PASSWORD, ADMIN_PANEL_USER, ADMIN_SESSION_HOURS, ADMIN_UPLOAD_MAX_GB, API_KEY_SECRET,
                  API_PUBLIC_URL, LOG_CHANNEL, TMDB_API_KEY)
from util.api_utils import human_size

logger = logging.getLogger(__name__)
admin_routes = web.RouteTableDef()

_TEMPLATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'template', 'admin.html')
COOKIE = 'adm'
ALLOWED_EXT = ('.mp4', '.mkv', '.m4v', '.mov', '.webm', '.avi')
VIDEO_EXT = ('.mp4', '.m4v', '.mov')           # sent as a streamable Telegram video, the rest as a document
_MID_RE = re.compile(r'^[0-9a-f]{16}$')
_jobs = {}                                      # job id -> state (polled by the page)
_fails = defaultdict(deque)                     # ip -> failed login timestamps


# ------------------------------------------------------------------ helpers
def _enabled():
    return bool(ADMIN_PANEL_PASSWORD)


def _secret():
    return hashlib.sha256(f'{API_KEY_SECRET}|admin-panel|{ADMIN_PANEL_PASSWORD}'.encode()).digest()


def _sign(exp):
    return hmac.new(_secret(), str(exp).encode(), hashlib.sha256).hexdigest()


def _make_token():
    exp = int(time.time()) + ADMIN_SESSION_HOURS * 3600
    return f'{exp}.{_sign(exp)}'


def _token_ok(token):
    try:
        exp, sig = (token or '').split('.', 1)
        return int(exp) > time.time() and hmac.compare_digest(sig, _sign(int(exp)))
    except Exception:
        return False


def _ip(request):
    fwd = request.headers.get('X-Forwarded-For', '')
    return (fwd.split(',')[0].strip() if fwd else request.remote) or 'unknown'


def _json(data, status=200):
    resp = web.json_response(data, status=status)
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['X-Frame-Options'] = 'DENY'
    return resp


def _err(status, message):
    return _json({'ok': False, 'error': message}, status)


def admin_only(handler):
    async def wrapper(request):
        if not _enabled():
            return _err(503, 'Admin panel is disabled. Set ADMIN_PANEL_PASSWORD in the environment.')
        if not _token_ok(request.cookies.get(COOKIE)):
            return _err(401, 'Please log in.')
        if request.method != 'GET' and request.headers.get('X-Requested-With') != 'admin':
            return _err(403, 'Bad request origin.')
        return await handler(request)
    return wrapper


def _movie_json(m):
    return {
        'id': m['_id'], 'name': m.get('name'), 'year': m.get('year'), 'quality': m.get('quality'),
        'languages': m.get('languages') or [], 'size_text': human_size(m.get('file_size', 0)),
        'poster': m.get('poster'), 'backdrop': m.get('backdrop'), 'rating': m.get('rating'),
        'tmdb_id': m.get('tmdb_id'), 'matched': bool(m.get('tmdb_id')), 'source': m.get('source') or 'bot',
        'added_at': m['added_at'].replace(microsecond=0).isoformat() + 'Z' if m.get('added_at') else None,
    }


def _clean_name(value):
    return ' '.join(re.sub(r'[\\/:*?"<>|]+', ' ', value or '').split())[:120]


# ------------------------------------------------------------------- pages
@admin_routes.get('/admin')
@admin_routes.get('/admin/')
async def admin_page(request):
    try:
        with open(_TEMPLATE, encoding='utf-8') as f:
            html = f.read()
    except OSError:
        return web.Response(status=404, text='admin template missing')
    resp = web.Response(text=html, content_type='text/html')
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['X-Frame-Options'] = 'DENY'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    return resp


# -------------------------------------------------------------- auth routes
@admin_routes.post('/admin/api/login')
async def admin_login(request):
    if not _enabled():
        return _err(503, 'Admin panel is disabled. Set ADMIN_PANEL_PASSWORD in the environment.')
    if request.headers.get('X-Requested-With') != 'admin':
        return _err(403, 'Bad request origin.')
    ip, now = _ip(request), time.monotonic()
    q = _fails[ip]
    while q and now - q[0] > 600:
        q.popleft()
    if len(q) >= 5:
        return _err(429, 'Too many failed attempts. Try again in 10 minutes.')
    try:
        body = await request.json()
    except Exception:
        return _err(400, 'Invalid request.')
    user, pwd = str(body.get('user') or ''), str(body.get('password') or '')
    ok = (hmac.compare_digest(user.encode(), ADMIN_PANEL_USER.encode()) &
          hmac.compare_digest(pwd.encode(), ADMIN_PANEL_PASSWORD.encode()))
    if not ok:
        q.append(now)
        await asyncio.sleep(1)   # slow down guessing
        return _err(401, 'Wrong username or password.')
    q.clear()
    resp = _json({'ok': True})
    resp.set_cookie(COOKIE, _make_token(), max_age=ADMIN_SESSION_HOURS * 3600, httponly=True, samesite='Strict',
                    secure=API_PUBLIC_URL.startswith('https'), path='/admin')
    return resp


@admin_routes.post('/admin/api/logout')
async def admin_logout(request):
    resp = _json({'ok': True})
    resp.del_cookie(COOKIE, path='/admin')
    return resp


@admin_routes.get('/admin/api/session')
async def admin_session(request):
    return _json({'ok': True, 'enabled': _enabled(), 'logged_in': _enabled() and _token_ok(request.cookies.get(COOKIE)),
                  'tmdb': bool(TMDB_API_KEY), 'max_gb': ADMIN_UPLOAD_MAX_GB,
                  'extensions': list(ALLOWED_EXT)})


# ------------------------------------------------------------- data routes
@admin_routes.get('/admin/api/stats')
@admin_only
async def admin_stats(request):
    counts = await api_db.counts()
    unmatched = await api_db.movies.count_documents({'tmdb_id': {'$exists': False}})
    return _json({'ok': True, **counts, 'unmatched': unmatched, 'tmdb': bool(TMDB_API_KEY)})


@admin_routes.get('/admin/api/movies')
@admin_only
async def admin_movies(request):
    q = request.query
    page = max(1, int(q.get('page') or 1)) if (q.get('page') or '1').isdigit() else 1
    items, total = await api_db.search_movies(q=(q.get('q') or '')[:80], page=page, limit=18)
    return _json({'ok': True, 'page': page, 'total': total, 'total_pages': (total + 17) // 18,
                  'results': [_movie_json(m) for m in items]})


@admin_routes.get('/admin/api/tmdb')
@admin_only
async def admin_tmdb_preview(request):
    """Live preview while typing: what TMDB says the name / year / cover are."""
    if not TMDB_API_KEY:
        return _json({'ok': True, 'matched': False, 'reason': 'TMDB_API_KEY is not set on the server.'})
    name = _clean_name(request.query.get('name'))
    year = request.query.get('year') if (request.query.get('year') or '').isdigit() else None
    if len(name) < 2:
        return _json({'ok': True, 'matched': False})
    from util.tmdb_meta import get_meta
    meta = await get_meta(name, int(year) if year else None, name)
    if not meta:
        return _json({'ok': True, 'matched': False, 'reason': 'No TMDB match. Your typed name will be used.'})
    return _json({'ok': True, 'matched': True, 'name': meta.get('tmdb_title') or name, 'year': meta.get('tmdb_year'),
                  'poster': meta.get('poster'), 'backdrop': meta.get('backdrop'), 'rating': meta.get('rating'),
                  'overview': meta.get('overview'), 'tmdb_id': meta.get('tmdb_id'), 'media_type': meta.get('media_type')})


@admin_routes.post('/admin/api/movies/{id}/fix')
@admin_only
async def admin_fix(request):
    """Correct the name / year of an existing movie and pull the TMDB title + cover again."""
    mid = request.match_info['id']
    if not _MID_RE.match(mid):
        return _err(404, 'Movie not found.')
    try:
        body = await request.json()
    except Exception:
        return _err(400, 'Invalid request.')
    name = _clean_name(body.get('name'))
    if len(name) < 2:
        return _err(400, 'Enter a movie name.')
    m = await api_db.admin_update_movie(mid, name=name, year=body.get('year'))
    if not m:
        return _err(404, 'Movie not found.')
    return _json({'ok': True, 'movie': _movie_json(m)})


@admin_routes.delete('/admin/api/movies/{id}')
@admin_only
async def admin_delete(request):
    mid = request.match_info['id']
    m = await api_db.get_movie(mid) if _MID_RE.match(mid) else None
    if not m:
        return _err(404, 'Movie not found.')
    await api_db.delete_movie_by_id(mid)
    return _json({'ok': True})


# ------------------------------------------------------------------ upload
@admin_routes.post('/admin/api/upload')
@admin_only
async def admin_upload(request):
    """Step 1: receive the video (streamed to a temp file, progress is shown by the browser)."""
    max_bytes = int(ADMIN_UPLOAD_MAX_GB * 1024 ** 3)
    fields, path, size, ext = {}, None, 0, ''
    loop = asyncio.get_running_loop()
    try:
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == 'file':
                ext = os.path.splitext(part.filename or '')[1].lower()
                if ext not in ALLOWED_EXT:
                    return _err(400, f'Unsupported file type. Allowed: {", ".join(ALLOWED_EXT)}')
                path = os.path.join(tempfile.gettempdir(), f'adm_{secrets.token_hex(8)}{ext}')
                with open(path, 'wb') as f:
                    while True:
                        chunk = await part.read_chunk(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > max_bytes:
                            raise ValueError(f'File is larger than {ADMIN_UPLOAD_MAX_GB:g} GB (Telegram bot limit).')
                        await loop.run_in_executor(None, f.write, chunk)
            else:
                fields[part.name] = (await part.text())[:200]
        name = _clean_name(fields.get('name'))
        if not path or not size:
            raise ValueError('Choose a video file.')
        if len(name) < 2:
            raise ValueError('Enter the movie name.')
    except ValueError as e:
        if path and os.path.exists(path):
            os.remove(path)
        return _err(400 if 'larger' not in str(e) else 413, str(e))
    except Exception as e:
        logger.exception('admin upload failed while receiving')
        if path and os.path.exists(path):
            os.remove(path)
        return _err(500, f'Upload failed: {e}')

    job_id = secrets.token_hex(6)
    _jobs[job_id] = {'status': 'sending', 'percent': 0, 'message': 'Sending to Telegram…', 'created': time.time()}
    for k in [k for k, v in _jobs.items() if time.time() - v['created'] > 6 * 3600]:   # tidy old jobs
        _jobs.pop(k, None)
    asyncio.get_running_loop().create_task(_process(job_id, path, ext, name, fields))
    return _json({'ok': True, 'job': job_id, 'size_text': human_size(size)})


async def _process(job_id, path, ext, name, fields):
    """Step 2 (background): Telegram upload -> duplicate check -> TMDB match -> save in the API database."""
    job = _jobs[job_id]
    msg = None
    try:
        from ftmbotzx_botz import FtmbotzxBot
        from util.file_properties import get_hash, get_name
        year = fields.get('year') if (fields.get('year') or '').isdigit() and len(fields['year']) == 4 else None
        quality = (fields.get('quality') or '').strip().lower() or None
        language = (fields.get('language') or '').strip()
        tg_name = f"{name}{f' ({year})' if year else ''}{f' {quality}' if quality else ''}{ext}"

        async def progress(current, total):
            job['percent'] = int(current * 100 / total) if total else 0

        kw = dict(chat_id=LOG_CHANNEL, caption=f'🎬 {name}{f" ({year})" if year else ""}', file_name=tg_name,
                  progress=progress)
        if ext in VIDEO_EXT:
            msg = await FtmbotzxBot.send_video(video=path, supports_streaming=True, **kw)
        else:
            msg = await FtmbotzxBot.send_document(document=path, force_document=True, **kw)
        media = msg.video or msg.document
        if not media:
            raise RuntimeError('Telegram did not return a media file.')

        job.update(status='saving', percent=100, message='Matching with TMDB and saving…')
        if await api_db.has_unique(media.file_unique_id):
            await msg.delete()
            raise RuntimeError('This exact video is already in the API.')
        manual = {'name': name, 'year': year, 'quality': quality, 'languages': [language] if language else None,
                  'source': 'admin', 'uploaded_by': 'admin-panel'}
        mid, status = await api_db.upsert_movie(
            media.file_id, tg_name, None, media.file_size, 'video' if msg.video else 'document', media.mime_type,
            unique_id=media.file_unique_id, manual=manual)
        if status == 'duplicate':
            await msg.delete()
            raise RuntimeError('A movie with the same name, year, quality and size already exists.')
        await api_db.set_stream(mid, msg.id, get_hash(msg), get_name(msg) or tg_name)   # ready to play instantly
        movie = await api_db.get_movie(mid)
        try:   # caption in the channel shows the TMDB-corrected title
            fixed_year = f" ({movie['year']})" if movie.get('year') else ''
            await msg.edit_caption(f"🎬 {movie.get('name')}{fixed_year}")
        except Exception:
            pass
        job.update(status='done', percent=100, message='Saved in the API.', movie=_movie_json(movie))
    except Exception as e:
        logger.exception('admin upload processing failed')
        job.update(status='error', message=str(e) or 'Upload failed.')
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


@admin_routes.get('/admin/api/job/{id}')
@admin_only
async def admin_job(request):
    job = _jobs.get(request.match_info['id'])
    if not job:
        return _err(404, 'Unknown job.')
    return _json({'ok': True, **{k: v for k, v in job.items() if k != 'created'}})
