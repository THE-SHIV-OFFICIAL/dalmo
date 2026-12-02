"""TMDB metadata for the Movie API (poster, backdrop, rating, canonical name/year/id).

Results are cached in RAM and in MongoDB (`tmdb_cache`) so the same title is never looked up twice,
and a miss is remembered for a while so TMDB is not hammered for names it cannot match.
"""
import asyncio
import logging
import time

from database.config_db import mdb

logger = logging.getLogger(__name__)

_col = mdb.db['tmdb_cache']
_ram = {}                       # key -> (expires_monotonic, data|None)
_locks = {}
_sem = asyncio.Semaphore(4)     # polite concurrency towards TMDB
MISS_TTL = 6 * 3600             # retry unmatched titles after 6h
RAM_TTL = 3600


def _key(title, year):
    return f"{(title or '').casefold().strip()}|{year or ''}"


def _public(d):
    return {k: d.get(k) for k in ('tmdb_id', 'media_type', 'tmdb_title', 'tmdb_year', 'poster', 'backdrop',
                                  'rating', 'votes', 'overview') if d.get(k) not in (None, '')}


async def get_meta(title, year=None, filename=None, force=False):
    """-> dict(tmdb_id, tmdb_title, tmdb_year, poster, backdrop, rating, votes, overview) or None."""
    from info import TMDB_API_KEY
    if not title or not TMDB_API_KEY:
        return None
    from utils import get_tmdb_poster
    key = _key(title, year)
    if force:   # admin re-match: forget any cached result (including a remembered miss) for this title
        _ram.pop(key, None)
        await _col.delete_one({'_id': key})
    hit = _ram.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _ram.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        doc = await _col.find_one({'_id': key})
        if doc:
            if doc.get('miss'):
                if time.time() - doc.get('ts', 0) < MISS_TTL:
                    _ram[key] = (time.monotonic() + RAM_TTL, None)
                    return None
            else:
                data = _public(doc)
                _ram[key] = (time.monotonic() + RAM_TTL, data)
                return data
        async with _sem:
            movie = await get_tmdb_poster(f"{title} {year}" if year else title, filename or title)
        if not movie or not movie.get('tmdb_id'):
            await _col.update_one({'_id': key}, {'$set': {'miss': True, 'ts': time.time()}}, upsert=True)
            _ram[key] = (time.monotonic() + RAM_TTL, None)
            return None
        data = {
            'tmdb_id': movie['tmdb_id'], 'media_type': movie.get('media_type'),
            'tmdb_title': movie.get('title'),
            'tmdb_year': int(movie['year']) if str(movie.get('year') or '').isdigit() else None,
            'poster': movie.get('poster'), 'backdrop': movie.get('backdrop'),
            'rating': movie.get('rating'), 'votes': movie.get('votes'),
            'overview': (movie.get('overview') or '')[:600],
        }
        await _col.update_one({'_id': key}, {'$set': {**data, 'miss': False, 'ts': time.time()}}, upsert=True)
        data = _public(data)
        _ram[key] = (time.monotonic() + RAM_TTL, data)
        if len(_ram) > 20000:
            _ram.clear()
        return data
