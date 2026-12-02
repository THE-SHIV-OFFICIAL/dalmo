"""
Public Movie API  (/api/v1/*)  +  docs/demo website (/site).

Auth     : header  X-API-Key: <key>   |   Authorization: Bearer <key>   |   ?api_key=<key>
Public   : /api/v1  /api/v1/plans  /site
Protected: /api/v1/me  /api/v1/movies  /api/v1/movies/{id}  /api/v1/stream/{id}
Gateway  : /w/{id} (Watch Now)  /d/{id} (Download Now)  - public links used by the bot buttons
"""
import asyncio
import logging
import os
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from urllib.parse import quote_plus

from aiohttp import web

from database.api_db import api_db, utcnow
from info import (API_PLANS, API_PUBLIC_URL, LOG_CHANNEL, API_ALLOW_QUERY_KEY, API_ALLOWED_ORIGINS,
                  API_BURST_PER_SEC)
from util.api_utils import human_size

logger = logging.getLogger(__name__)
api_routes = web.RouteTableDef()

_SITE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'template', 'api_site.html')
_stream_locks = {}
_MID_RE = re.compile(r'^[0-9a-fA-F]{8,32}$')


# ------------------------------------------------------------------ helpers
class ApiError(Exception):
    def __init__(self, response):
        self.response = response


def _json(data, status=200, headers=None):
    return web.json_response(data, status=status, headers=headers)


def _error(status, code, message, headers=None):
    return _json({'success': False, 'error': {'code': code, 'message': message}}, status, headers)


def _iso(dt):
    return dt.replace(microsecond=0).isoformat() + 'Z' if dt else None


def _extract_key(request):
    auth = request.headers.get('Authorization', '')
    if auth.lower().startswith('bearer '):
        return auth[7:].strip()
    key = request.headers.get('X-API-Key') or (request.query.get('api_key') if API_ALLOW_QUERY_KEY else '')
    return (key or '').strip()


# ---- in-RAM limiter (no DB hit) ----
_bursts = defaultdict(deque)         # key -> timestamps of last second


def _burst_exceeded(key_id):
    q, now = _bursts[key_id], time.monotonic()
    while q and now - q[0] > 1.0:
        q.popleft()
    if len(q) >= API_BURST_PER_SEC:
        return True
    q.append(now)
    if len(_bursts) > 20000:
        _bursts.clear()
    return False


def _seconds_to_midnight_utc():
    now = utcnow()
    return int((datetime(now.year, now.month, now.day) + timedelta(days=1) - now).total_seconds())


async def _authenticate(request):
    """Returns (key_doc, rate_headers, used_today) or raises ApiError carrying a ready JSON response."""
    raw = _extract_key(request)
    if not raw:
        raise ApiError(_error(401, 'missing_api_key', 'Send your API key in the "X-API-Key" header or as "Authorization: Bearer <key>".'))
    doc, err = await api_db.verify_key(raw)
    if err == 'invalid':
        raise ApiError(_error(401, 'invalid_api_key', 'This API key is not valid.'))
    if err == 'revoked':
        raise ApiError(_error(403, 'key_revoked', 'This API key has been disabled. Please contact the owner on Telegram.'))
    if err == 'expired':
        raise ApiError(_error(403, 'key_expired', 'This API key has expired. Renew it in the Telegram bot (/myapi) - the same key works again right after renewal.'))
    if _burst_exceeded(doc['_id']):
        raise ApiError(_error(429, 'slow_down', f'Maximum {API_BURST_PER_SEC} requests per second. Please slow down.',
                              {'Retry-After': '1'}))
    allowed, used = await api_db.hit(doc)
    limit = API_PLANS.get(doc['plan'], {}).get('daily_limit', doc['daily_limit'])
    headers = ({'X-RateLimit-Limit': 'unlimited', 'X-RateLimit-Remaining': 'unlimited'} if limit == 0 else
               {'X-RateLimit-Limit': str(limit), 'X-RateLimit-Remaining': str(max(limit - used, 0))})
    if not allowed:
        headers['Retry-After'] = str(_seconds_to_midnight_utc())
        raise ApiError(_error(429, 'rate_limited', f"Daily limit reached ({limit:,} requests). "
                                                   'It resets at 00:00 UTC, or upgrade your plan.', headers))
    return doc, headers, used


def _log_usage(request, doc):
    """Record what was used (endpoint / movie / search word) without slowing the request down."""
    path, mid = request.path, request.match_info.get('id')
    if path.endswith('/me'):
        ep, q = 'me', None
    elif '/stream/' in path:
        ep, q = 'stream', None
    elif '/movies/' in path:
        ep, q = 'movie', None
    else:
        ep, mid, q = 'search', None, (request.query.get('q') or request.query.get('search') or '')[:80]
    asyncio.get_running_loop().create_task(api_db.log_usage(doc['_id'], ep, mid, q))


def protected(handler):
    """Key check + daily limit, phir handler(request, key_doc, rate_headers, used_today)."""
    async def wrapper(request):
        try:
            doc, headers, used = await _authenticate(request)
            _log_usage(request, doc)
            return await handler(request, doc, headers, used)
        except ApiError as e:
            return e.response
    return wrapper


def _movie_json(m, full=False):
    out = {
        'id': str(m['_id']),
        'name': m.get('name'),
        'year': m.get('year'),
        'quality': m.get('quality'),
        'languages': m.get('languages') or [],
        'size': m.get('file_size', 0),
        'size_text': human_size(m.get('file_size', 0)),
        'type': m.get('file_type'),
        'tmdb_id': m.get('tmdb_id'),
        'poster': m.get('poster'),
        'backdrop': m.get('backdrop'),
        'rating': m.get('rating'),
        'watch_now': f"{API_PUBLIC_URL}w/{m['_id']}",
        'download_now': f"{API_PUBLIC_URL}d/{m['_id']}",
    }
    if full:
        out['overview'] = m.get('overview')
        out['votes'] = m.get('votes')
        out['file_name'] = m.get('file_name')
        out['mime_type'] = m.get('mime_type')
        out['added_at'] = _iso(m.get('added_at'))
    return out


def _year_num(m) -> int:
    try:
        return int(m.get('year') or 0)
    except (TypeError, ValueError):
        return 0


def _int(value, default, lo, hi):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


async def _find_movie(mid: str):
    mid = (mid or '').strip()
    if not _MID_RE.match(mid):
        return None
    m = await api_db.get_movie(mid)
    if not m and mid.lower() != mid:
        m = await api_db.get_movie(mid.lower())
    return m


# --------------------------------------------------------------------- CORS
@web.middleware
async def cors_middleware(request, handler):
    """CORS allow-list + security headers + gzip for /api/*  (name kept: plugins/__init__.py imports it)."""
    is_api = request.path.startswith('/api/')
    if is_api and request.method == 'OPTIONS':
        resp = web.Response(status=204)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as e:
            if not is_api:
                raise
            resp = _error(e.status, 'http_error', e.reason)
    if is_api:
        origin = request.headers.get('Origin', '').rstrip('/')
        if '*' in API_ALLOWED_ORIGINS:
            resp.headers['Access-Control-Allow-Origin'] = '*'
        elif origin and origin in API_ALLOWED_ORIGINS:
            resp.headers['Access-Control-Allow-Origin'] = origin
            resp.headers['Vary'] = 'Origin'
        resp.headers['Access-Control-Allow-Headers'] = 'Authorization, X-API-Key, Content-Type'
        resp.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        resp.headers['Access-Control-Max-Age'] = '86400'
        resp.headers['Access-Control-Expose-Headers'] = 'X-RateLimit-Limit, X-RateLimit-Remaining, Retry-After'
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        resp.headers['Referrer-Policy'] = 'no-referrer'
        resp.headers['X-Frame-Options'] = 'DENY'
        try:
            if 'gzip' in request.headers.get('Accept-Encoding', '') and resp.body and len(resp.body) > 512:
                resp.enable_compression()
        except Exception:
            pass
    elif request.path.startswith('/site'):
        resp.headers['X-Content-Type-Options'] = 'nosniff'
        resp.headers['Referrer-Policy'] = 'no-referrer'
    return resp


# ------------------------------------------------------------ public routes
@api_routes.get('/api/v1')
@api_routes.get('/api/v1/')
async def api_index(request):
    return _json({
        'success': True, 'name': 'Movie API', 'version': 'v1', 'docs': f'{API_PUBLIC_URL}site',
        'auth': 'X-API-Key header',
        'endpoints': {
            'GET /api/v1/me': 'key info + today\'s usage',
            'GET /api/v1/key-status': 'status, validity and usage of a key (works even when expired, not counted)',
            'GET /api/v1/movies?q=&year=&quality=&language=&page=&limit=': 'search / list movies (name, year, id, TMDB poster)',
            'GET /api/v1/movies/{id}': 'single movie',
            'GET /api/v1/stream/{id}': 'play / download links',
            'GET /api/v1/plans': 'plans & prices (no key needed)',
        }})


@api_routes.get('/api/v1/plans')
async def api_plans(request):
    from utils import temp
    bot = getattr(temp, 'U_NAME', None)
    return _json({'success': True, 'currency': 'INR',
                  'buy_url': f'https://t.me/{bot}?start=buyapi' if bot else None,
                  'plans': [{'id': k, 'name': v['name'], 'price': v['price'], 'months': v['months'],
                             'days': v['days'], 'daily_limit': v['daily_limit'] or None,
                             'unlimited': v['daily_limit'] == 0} for k, v in API_PLANS.items()]})


@api_routes.get('/site')
@api_routes.get('/site/')
@api_routes.get('/api/docs')
async def site_page(request):
    try:
        with open(_SITE_FILE, encoding='utf-8') as f:
            html = f.read()
    except OSError:
        return web.Response(status=404, text='site template missing')
    return web.Response(text=html, content_type='text/html')


# ---- key status (website "check my key" box) - public, never counted against the key's limit ----
_status_hits = defaultdict(deque)      # ip -> timestamps (brute-force guard, in RAM)


def _client_ip(request):
    fwd = request.headers.get('X-Forwarded-For', '')
    return (fwd.split(',')[0].strip() if fwd else request.remote) or 'unknown'


def _status_limited(ip, per_minute=20):
    q, now = _status_hits[ip], time.monotonic()
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= per_minute:
        return True
    q.append(now)
    if len(_status_hits) > 5000:
        _status_hits.clear()
    return False


@api_routes.get('/api/v1/key-status')
async def api_key_status(request):
    """Plan, validity and usage of ANY key (active / expired / revoked). Does not use up a request."""
    from utils import temp
    if _status_limited(_client_ip(request)):
        return _error(429, 'slow_down', 'Too many checks. Please wait a minute and try again.', {'Retry-After': '60'})
    raw = _extract_key(request)
    if not raw:
        return _error(401, 'missing_api_key', 'Paste your API key to see its status.')
    doc, err = await api_db.verify_key(raw)
    if err == 'invalid' or not doc:
        return _error(404, 'invalid_api_key', 'This API key was not found. Check it for typing mistakes.')
    now = utcnow()
    plan = API_PLANS.get(doc['plan'], {})
    status = 'revoked' if doc['status'] == 'revoked' else ('expired' if doc['expires_at'] <= now else 'active')
    limit = plan.get('daily_limit', doc.get('daily_limit', 0)) or 0
    used = doc.get('usage_count', 0) if doc.get('usage_date') == now.strftime('%Y-%m-%d') else 0
    total_days = plan.get('days') or max((doc['expires_at'] - doc['created_at']).days, 1)
    left_seconds = max(int((doc['expires_at'] - now).total_seconds()), 0)
    bot = getattr(temp, 'U_NAME', None)
    return _json({
        'success': True, 'status': status, 'plan': doc['plan'], 'plan_name': plan.get('name', doc['plan']),
        'key_hint': f"SHIV••••••••{doc.get('hint', '')}MOVIE" if str(raw).startswith('SHIV') else None,
        'created_at': _iso(doc.get('created_at')), 'expires_at': _iso(doc['expires_at']),
        'days_left': left_seconds // 86400, 'total_days': total_days,
        'percent_time_left': round(min(left_seconds / (total_days * 86400), 1) * 100, 1) if status == 'active' else 0,
        'daily_limit': limit or None, 'unlimited': limit == 0, 'used_today': used,
        'percent_used_today': (round(min(used / limit, 1) * 100, 1) if limit else None),
        'total_requests': doc.get('total_requests', 0),
        'renew': None if status == 'active' else {
            'message': ('Your key has expired. Renew it and the same key starts working again.' if status == 'expired'
                        else 'This key was disabled. Buy a plan to get a new key.'),
            'plans': [{'id': k, 'name': v['name'], 'price': v['price'], 'months': v['months'],
                       'url': f'https://t.me/{bot}?start=renew_{k}' if bot else None} for k, v in API_PLANS.items()]},
    }, headers={'Cache-Control': 'no-store'})


@api_routes.get('/api/v1/usage')
async def api_usage(request):
    """Usage graph data for the website: ?range=today|month|total. Works for expired keys, not counted."""
    if _status_limited(_client_ip(request), per_minute=40):
        return _error(429, 'slow_down', 'Too many checks. Please wait a minute and try again.', {'Retry-After': '60'})
    raw = _extract_key(request)
    doc, err = await api_db.verify_key(raw) if raw else (None, 'invalid')
    if err == 'invalid' or not doc:
        return _error(404, 'invalid_api_key', 'This API key was not found.')
    rng = request.query.get('range') if request.query.get('range') in ('today', 'month', 'total') else 'today'
    rep = await api_db.usage_report(doc['_id'], rng, doc.get('total_requests', 0))
    return _json({'success': True, **rep}, headers={'Cache-Control': 'no-store'})


# --------------------------------------------------------- protected routes
@api_routes.get('/api/v1/me')
@protected
async def api_me(request, doc, headers, used):
    p = API_PLANS.get(doc['plan'], {})
    return _json({'success': True, 'plan': doc['plan'], 'plan_name': p.get('name'), 'status': doc['status'],
                  'expires_at': _iso(doc['expires_at']),
                  'daily_limit': API_PLANS.get(doc['plan'], {}).get('daily_limit', doc['daily_limit']) or None,
                  'unlimited': API_PLANS.get(doc['plan'], {}).get('daily_limit', doc['daily_limit']) == 0,
                  'used_today': used, 'total_requests': doc.get('total_requests', 0) + 1},
                 headers=headers)


@api_routes.get('/api/v1/movies')
@protected
async def api_movies(request, doc, headers, used):
    q = request.query
    page = _int(q.get('page'), 1, 1, 100000)
    limit = _int(q.get('limit'), 20, 1, 50)
    year = q.get('year') if (q.get('year') or '').isdigit() and len(q.get('year')) == 4 else None
    items, total = await api_db.search_movies(q=(q.get('q') or q.get('search') or '')[:80], year=year,
                                              quality=(q.get('quality') or '')[:10] or None, language=(q.get('language') or '')[:20] or None,
                                              page=page, limit=limit)
    items = sorted(items, key=_year_num, reverse=True)
    return _json({'success': True, 'page': page, 'limit': limit, 'total': total,
                  'total_pages': (total + limit - 1) // limit, 'results': [_movie_json(m) for m in items]},
                 headers=headers)


@api_routes.get('/api/v1/movies/{id}')
@protected
async def api_movie(request, doc, headers, used):
    m = await _find_movie(request.match_info['id'])
    if not m:
        return _error(404, 'movie_not_found', 'No movie found with this id.', headers)
    return _json({'success': True, 'movie': _movie_json(m, full=True)}, headers=headers)


async def _ensure_stream_message(movie, refresh=False):
    """Cache the movie in LOG_CHANNEL once and return its stream hash / message id (reused afterwards)."""
    from ftmbotzx_botz import FtmbotzxBot
    from util.file_properties import get_hash, get_name
    mid = movie['_id']
    if movie.get('stream_msg_id') and not refresh:
        return movie['stream_msg_id'], movie['stream_hash'], movie['stream_name']
    lock = _stream_locks.setdefault(mid, asyncio.Lock())
    async with lock:
        fresh = await api_db.get_movie(mid)
        if fresh and fresh.get('stream_msg_id') and not refresh:
            return fresh['stream_msg_id'], fresh['stream_hash'], fresh['stream_name']
        msg = await FtmbotzxBot.send_cached_media(chat_id=LOG_CHANNEL, file_id=movie['file_id'])
        name, secure_hash = get_name(msg) or movie.get('file_name') or 'movie', get_hash(msg)
        await api_db.set_stream(mid, msg.id, secure_hash, name)
        return msg.id, secure_hash, name


@api_routes.get('/api/v1/stream/{id}')
@protected
async def api_stream(request, doc, headers, used):
    m = await _find_movie(request.match_info['id'])
    if not m:
        return _error(404, 'movie_not_found', 'No movie found with this id.', headers)
    try:
        msg_id, secure_hash, name = await _ensure_stream_message(m, refresh=request.query.get('refresh') == '1')
    except Exception as e:
        logger.exception('stream link failed for %s', m['_id'])
        if 'FILE_REFERENCE' in str(e) or 'MEDIA_EMPTY' in str(e):
            await api_db.delete_movie(m['file_id'])
            return _error(410, 'file_gone', 'This file is no longer available.', headers)
        return _error(502, 'stream_unavailable', 'The stream link could not be created right now. Please try again shortly.', headers)
    safe = quote_plus(name)
    stream = f'{API_PUBLIC_URL}{msg_id}/{safe}?hash={secure_hash}'
    return _json({'success': True, 'id': str(m['_id']), 'name': m.get('name'), 'year': m.get('year'),
                  'mime_type': m.get('mime_type'),
                  'poster': m.get('poster'), 'backdrop': m.get('backdrop'), 'rating': m.get('rating'),
                  'tmdb_id': m.get('tmdb_id'),
                  'watch_url': f'{API_PUBLIC_URL}watch/{msg_id}/{safe}?hash={secure_hash}',
                  'stream_url': stream, 'download_url': stream}, headers=headers)


# ------------------------------------------------ Watch Now / Download Now gateway (used by the bot buttons)
_gate_hits = defaultdict(deque)      # ip -> timestamps of the last minute
_GATE_PER_MIN = 40


def _client_ip(request):
    fwd = request.headers.get('X-Forwarded-For', '')
    return (fwd.split(',')[0].strip() if fwd else '') or request.remote or '?'


def _gate_limited(request):
    ip, now = _client_ip(request), time.time()
    q = _gate_hits[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(_gate_hits) > 5000:           # keep RAM bounded
        for k in [k for k, v in _gate_hits.items() if not v or now - v[-1] > 60]:
            _gate_hits.pop(k, None)
    if len(q) >= _GATE_PER_MIN:
        return True
    q.append(now)
    return False


def _page(status, title, text):
    body = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title}</title><body style="font-family:system-ui;background:#0f1115;color:#eee;display:grid;'
            f'place-items:center;height:100vh;margin:0;text-align:center"><div><h2>{title}</h2><p>{text}</p></div></body>')
    return web.Response(text=body, status=status, content_type='text/html')


async def _gateway(request, kind):
    """/w/{id} -> web player, /d/{id} -> direct download. The stream link is created once and cached."""
    if _gate_limited(request):
        return _page(429, 'Too many requests', 'Please wait a minute and try again.')
    m = await _find_movie(request.match_info['id'])
    if not m:
        return _page(404, 'Not found', 'This movie is not available (yet). Please try again later.')
    try:
        msg_id, secure_hash, name = await _ensure_stream_message(m)
    except Exception as e:
        logger.exception('gateway link failed for %s', m['_id'])
        if 'FILE_REFERENCE' in str(e) or 'MEDIA_EMPTY' in str(e):
            await api_db.delete_movie(m['file_id'])
            return _page(410, 'File removed', 'This file is no longer available.')
        return _page(502, 'Please try again', 'The link could not be created right now.')
    safe = quote_plus(name)
    base = API_PUBLIC_URL if API_PUBLIC_URL.endswith('/') else API_PUBLIC_URL + '/'
    url = f'{base}watch/{msg_id}/{safe}?hash={secure_hash}' if kind == 'watch' else f'{base}{msg_id}/{safe}?hash={secure_hash}'
    raise web.HTTPFound(url)


@api_routes.get('/w/{id}')
async def gateway_watch(request):
    return await _gateway(request, 'watch')


@api_routes.get('/d/{id}')
async def gateway_download(request):
    return await _gateway(request, 'download')


@api_routes.get('/api/{tail:.*}')
async def api_not_found(request):
    return _error(404, 'not_found', 'Unknown endpoint. Docs: ' + API_PUBLIC_URL + 'site')
