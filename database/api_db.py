"""MongoDB layer for the Movie API: movies (name/year/id), API keys and payment orders."""
import asyncio
import logging
import os
import re
import time
from collections import OrderedDict
from datetime import datetime, timedelta

import motor.motor_asyncio
from pymongo import UpdateOne

from info import (DATABASE_URI, DATABASE_URI2, DATABASE_NAME, API_PLANS, API_ACCEPT_LEGACY_KEYS,
                  API_KEY_CACHE_TTL, API_SEARCH_CACHE_TTL, API_KEY_SECRET)
from util.api_utils import (movie_doc, hash_key, movie_id_for, generate_key, key_hint, key_format_ok,
                            name_tokens, dedupe_key, parse_movie, encrypt_key, decrypt_key)

logger = logging.getLogger(__name__)


def utcnow():
    return datetime.utcnow()


class TTLCache:
    """Tiny in-RAM cache (bounded + expiring). Keeps hot API calls off MongoDB."""
    def __init__(self, ttl, maxsize=1024):
        self.ttl, self.maxsize, self._d = ttl, maxsize, OrderedDict()

    def get(self, key):
        item = self._d.get(key)
        if not item:
            return None
        if item[0] < time.monotonic():
            self._d.pop(key, None)
            return None
        return item[1]

    def set(self, key, value):
        if self.ttl <= 0:
            return
        self._d[key] = (time.monotonic() + self.ttl, value)
        self._d.move_to_end(key)
        while len(self._d) > self.maxsize:
            self._d.popitem(last=False)

    def pop(self, key):
        self._d.pop(key, None)

    def clear(self):
        self._d.clear()


class ApiDB:
    def __init__(self, uri, database_name):
        self.last_sync = {}
        self.sync_lock = asyncio.Lock()
        self._client = motor.motor_asyncio.AsyncIOMotorClient(uri)
        self.db = self._client[database_name]
        self.movies = self.db['api_movies']
        self.keys = self.db['api_keys']
        self.orders = self.db['api_orders']
        self.usage = self.db['api_usage']        # one doc per key per day: counters per endpoint / hour / movie / search word
        self._key_cache = TTLCache(API_KEY_CACHE_TTL, 4096)      # key hash -> key doc (valid keys only)
        self._search_cache = TTLCache(API_SEARCH_CACHE_TTL, 512)  # query -> (items, total)

    async def ensure_indexes(self):
        await self.movies.create_index('file_id', unique=True)
        try:  # same Telegram file (file_unique_id is identical across bots/userbots) can exist only once
            await self.movies.create_index('unique_id', unique=True,
                                           partialFilterExpression={'unique_id': {'$type': 'string'}})
        except Exception as e:
            logger.warning('unique_id index failed (%s) - run /apidedupe then restart', e)
        await self.movies.create_index('dkey')
        await self.movies.create_index('tmdb_id')
        await self.movies.create_index('stream_msg_id', sparse=True)
        await self.movies.create_index('tmdb_checked')
        await self.movies.create_index('name_lc')
        await self.movies.create_index('tokens')            # fast prefix search
        await self.movies.create_index([('year', -1), ('added_at', -1), ('_id', -1)])
        await self.movies.create_index([('tokens', 1), ('year', -1)])
        await self.movies.create_index([('added_at', -1)])
        try:
            await self.keys.create_index('user_id', unique=True)  # one key per user, enforced by DB
        except Exception as e:  # old duplicate data -> fall back to normal index
            logger.warning('unique user_id index failed (%s); using normal index', e)
            await self.keys.create_index('user_id')
        await self.backfill_tokens()
        await self.keys.create_index('status')
        await self.usage.create_index([('key', 1), ('day', 1)])
        await self.orders.create_index('order_id', unique=True)
        await self.orders.create_index([('status', 1), ('created_at', 1)])

    async def backfill_tokens(self):
        """Old movie docs (before the search upgrade) get their `tokens` once, in batches."""
        from util.api_utils import name_tokens
        ops, n = [], 0
        async for d in self.movies.find({'tokens': {'$exists': False}}, {'name': 1}):
            ops.append(UpdateOne({'_id': d['_id']}, {'$set': {'tokens': name_tokens(d.get('name'))}}))
            if len(ops) >= 500:
                await self.movies.bulk_write(ops, ordered=False); n += len(ops); ops = []
        if ops:
            await self.movies.bulk_write(ops, ordered=False); n += len(ops)
        if n:
            logger.info('API: tokens backfilled for %s movies', n)

    # ------------------------------------------------------------------ movies
    async def _enrich(self, doc, file_name):
        """Match with TMDB and swap in the verified title / year / id. Never raises."""
        max_valid_year = utcnow().year + 2
        if doc.get('year'):
            try:
                if int(doc['year']) > max_valid_year or int(doc['year']) < 1900:
                    doc['year'] = None
            except (TypeError, ValueError):
                doc['year'] = None

        try:
            from util.tmdb_meta import get_meta
            meta = await get_meta(doc['name'], doc.get('year'), file_name)
        except Exception as e:
            logger.warning('TMDB enrich failed for %r: %s', doc.get('name'), e)
            return doc
        doc['tmdb_checked'] = True
        if meta:
            doc.update({k: v for k, v in meta.items() if k not in ('tmdb_title', 'tmdb_year')})
            if meta.get('tmdb_title'):
                doc['name'] = meta['tmdb_title']
                doc['name_lc'] = doc['name'].casefold()
                doc['tokens'] = name_tokens(doc['name'])
            if meta.get('tmdb_year'):
                try:
                    doc['year'] = int(meta['tmdb_year'])
                except (TypeError, ValueError):
                    pass
        return doc

    async def upsert_movie(self, file_id, file_name, caption=None, file_size=0, file_type=None, mime_type=None,
                           unique_id=None, enrich=True, manual=None):
        """Save one file for the API. Returns (movie_id, status) with status in
        'new' | 'updated' | 'duplicate'. A duplicate is never stored twice; if the stored copy lacks the
        clean TMDB name/year/id it is replaced with them."""
        doc = movie_doc(file_id, file_name, caption, file_size, file_type, mime_type, unique_id)
        mid = doc.pop('_id')
        if manual:   # admin-panel upload: the admin typed the name / year, TMDB then corrects it below
            self._apply_manual(doc, manual, file_size)
        if enrich:
            doc = await self._enrich(doc, file_name)
        doc['updated_at'] = utcnow()

        same = await self.movies.find_one({'_id': mid}, {'_id': 1})
        dupe = None
        if not same:
            q = [{'dkey': doc['dkey']}]
            if doc.get('unique_id'):
                q.insert(0, {'unique_id': doc['unique_id']})
            dupe = await self.movies.find_one({'$or': q})
        if dupe:
            fix = {k: doc[k] for k in ('name', 'name_lc', 'tokens', 'year', 'tmdb_id', 'media_type', 'poster', 'backdrop',
                                       'rating', 'votes', 'overview', 'tmdb_checked') if doc.get(k) is not None}
            # only upgrade a copy that is not TMDB-matched yet; never downgrade a matched one
            if fix.get('tmdb_id') and not dupe.get('tmdb_id'):
                if doc.get('unique_id') and not dupe.get('unique_id'):
                    fix['unique_id'] = doc['unique_id']
                await self.movies.update_one({'_id': dupe['_id']}, {'$set': fix})
                self._search_cache.clear()
            return dupe['_id'], 'duplicate'
        try:
            await self.movies.update_one(
                {'_id': mid}, {'$set': doc, '$setOnInsert': {'added_at': utcnow()}}, upsert=True)
        except Exception as e:  # unique race (two workers saved the same unique_id at once)
            if 'E11000' in str(e):
                return mid, 'duplicate'
            raise
        self._search_cache.clear()
        return mid, ('updated' if same else 'new')

    @staticmethod
    def _apply_manual(doc, manual, file_size=0):
        name = ' '.join(str(manual.get('name') or '').split())
        if name:
            doc['name'], doc['name_lc'], doc['tokens'] = name, name.casefold(), name_tokens(name)
        if str(manual.get('year') or '').isdigit() and len(str(manual['year'])) == 4:
            doc['year'] = int(manual['year'])
        if manual.get('quality'):
            doc['quality'] = str(manual['quality']).lower()
        if manual.get('languages'):
            doc['languages'] = list(manual['languages'])
        for k in ('source', 'uploaded_by'):
            if manual.get(k):
                doc[k] = manual[k]
        doc['dkey'] = dedupe_key(doc['name'], doc.get('year'), doc.get('quality'), file_size)

    async def admin_update_movie(self, mid, name=None, year=None):
        """Admin 'fix name' tool: store the typed name/year, then let TMDB correct the title + cover again.
        Returns the updated doc (or None if the movie does not exist)."""
        cur = await self.get_movie(mid)
        if not cur:
            return None
        doc = {'name': cur.get('name') or '', 'year': cur.get('year')}
        self._apply_manual(doc, {'name': name, 'year': year}, cur.get('file_size'))
        doc.pop('dkey', None)
        try:
            from util.tmdb_meta import get_meta
            meta = await get_meta(doc['name'], doc.get('year'), doc['name'], force=True)
        except Exception as e:
            logger.warning('TMDB re-match failed for %r: %s', doc.get('name'), e)
            meta = None
        doc['tmdb_checked'] = True
        unset = {}
        if meta:
            doc.update({k: v for k, v in meta.items() if k not in ('tmdb_title', 'tmdb_year')})
            if meta.get('tmdb_title'):
                doc['name'] = meta['tmdb_title']
                doc['name_lc'] = doc['name'].casefold()
                doc['tokens'] = name_tokens(doc['name'])
            if meta.get('tmdb_year'):
                try:
                    doc['year'] = int(meta['tmdb_year'])
                except (TypeError, ValueError):
                    pass
        else:   # no TMDB match for the new name -> drop the old (wrong) cover instead of keeping it
            unset = {k: '' for k in ('tmdb_id', 'media_type', 'poster', 'backdrop', 'rating', 'votes', 'overview')}
        doc['updated_at'] = utcnow()
        upd = {'$set': doc}
        if unset:
            upd['$unset'] = unset
        await self.movies.update_one({'_id': cur['_id']}, upd)
        self._search_cache.clear()
        return await self.movies.find_one({'_id': cur['_id']})

    async def delete_movie_by_id(self, mid):
        self._search_cache.clear()
        return (await self.movies.delete_one({'_id': mid})).deleted_count

    async def upsert_from_file(self, file, unique_id=None):
        """`file` = umongo Media document right after commit()."""
        return await self.upsert_movie(file.file_id, file.file_name, file.caption,
                                       file.file_size, file.file_type, file.mime_type, unique_id=unique_id)

    async def is_duplicate(self, file_id, file_name, caption, file_size, unique_id=None):
        """Cheap pre-check (no TMDB call): is this exact file already stored under another file_id?"""
        if await self.movies.find_one({'_id': movie_id_for(file_id)}, {'_id': 1}):
            return False                      # same file_id -> normal re-index, not a duplicate copy
        if unique_id and await self.movies.find_one({'unique_id': unique_id}, {'_id': 1}):
            return True
        name, year, quality, _ = parse_movie(file_name, caption)
        key = dedupe_key(name, year, quality, file_size)
        return bool(await self.movies.find_one({'dkey': key}, {'_id': 1}))

    async def has_unique(self, unique_id):
        """True if this exact Telegram file is already in the API (used to skip duplicates BEFORE copying)."""
        return bool(unique_id) and bool(await self.movies.find_one({'unique_id': unique_id}, {'_id': 1}))

    async def enrich_pending(self, batch=40):
        """Add TMDB poster/name/year/id to old movies or fix invalid years. Returns count."""
        max_valid_year = utcnow().year + 2
        await self.movies.update_many(
            {'year': {'$gt': max_valid_year}},
            {'$set': {'year': None, 'tmdb_checked': False}},
        )
        n = 0
        cur = self.movies.find({'tmdb_checked': {'$ne': True}}, {'name': 1, 'year': 1, 'file_name': 1, 'quality': 1,
                                                                  'file_size': 1}).limit(batch)
        for d in await cur.to_list(length=batch):
            upd = await self._enrich({'name': d.get('name') or '', 'year': d.get('year'), 'quality': d.get('quality'),
                                      'file_size': d.get('file_size')}, d.get('file_name'))
            upd['tmdb_checked'] = True
            await self.movies.update_one({'_id': d['_id']}, {'$set': upd})
            n += 1
        if n:
            self._search_cache.clear()
        return n

    async def dedupe_existing(self):
        """Remove already-stored duplicates (same unique_id, else same dkey). Keeps the TMDB-matched / oldest one.
        Returns number of removed docs."""
        removed = 0
        for field in ('unique_id', 'dkey'):
            pipe = [{'$match': {field: {'$type': 'string'}}},
                    {'$group': {'_id': f'${field}', 'ids': {'$push': '$_id'}, 'n': {'$sum': 1}}},
                    {'$match': {'n': {'$gt': 1}}}]
            async for g in self.movies.aggregate(pipe, allowDiskUse=True):
                docs = await self.movies.find({'_id': {'$in': g['ids']}}).to_list(length=None)
                docs.sort(key=lambda d: (not d.get('tmdb_id'), d.get('added_at') or utcnow()))
                drop = [d['_id'] for d in docs[1:]]
                removed += (await self.movies.delete_many({'_id': {'$in': drop}})).deleted_count
        self._search_cache.clear()
        return removed

    async def delete_movie(self, file_id):
        self._search_cache.clear()
        return (await self.movies.delete_one({'file_id': file_id})).deleted_count

    async def get_movie(self, mid):
        mid = str(mid or '').strip()
        if not mid:
            return None
        doc = await self.movies.find_one({'_id': mid})
        if not doc and mid.lower() != mid:
            doc = await self.movies.find_one({'_id': mid.lower()})
        if not doc and mid.upper() != mid:
            doc = await self.movies.find_one({'_id': mid.upper()})
        return doc

    async def search_movies(self, q=None, year=None, quality=None, language=None, page=1, limit=20):
        ck = (q or '').casefold().strip(), year, (quality or '').lower(), (language or '').lower(), page, limit
        hit = self._search_cache.get(ck)
        if hit:
            return hit
        flt = {}
        if q:
            tokens = [t for t in re.findall(r'[^\W_]+', q.casefold()) if t]
            if tokens:
                # anchored prefix regex on the indexed `tokens` array -> uses the index (fast)
                flt['$and'] = [{'tokens': {'$regex': '^' + re.escape(t)}} for t in tokens[:6]]
        if year:
            flt['year'] = int(year)
        if quality:
            flt['quality'] = quality.lower()
        if language:
            flt['languages'] = {'$regex': '^' + re.escape(language) + '$', '$options': 'i'}

        if not flt:
            total = await self.movies.estimated_document_count()
        else:
            total = await self.movies.count_documents(flt)

        # Latest se Oldest (2026 -> 2025 -> ... -> old), phir newly added pehle
        cur = (
            self.movies.find(flt, {'file_id': 0})
            .sort([('year', -1), ('added_at', -1), ('_id', -1)])
            .skip((page - 1) * limit)
            .limit(limit)
        )
        result = (await cur.to_list(length=limit), total)
        self._search_cache.set(ck, result)
        return result

    async def set_stream(self, mid, msg_id, secure_hash, name):
        await self.movies.update_one({'_id': mid}, {'$set': {
            'stream_msg_id': msg_id, 'stream_hash': secure_hash, 'stream_name': name}})

    async def sync_movies(self, *media_models, progress=None):
        """Backfill every Media/Media2/Media3/Media4 file into api_movies and drop orphans.
        Returns (new_saved, removed). Details of the last run are in self.last_sync.

        - Files that are already in api_movies are NOT overwritten (a re-sync used to throw away the
          TMDB-corrected name / year / poster and replace them with the raw file-name guess).
        - Files that are the same movie (same dkey) as one already stored are skipped, not inserted twice.
        - A duplicate-key error on one batch no longer aborts the whole sync.
        - Orphans are only removed after a complete scan that found files, and never for admin-uploaded
          movies (those are not stored in the Media collections)."""
        from pymongo.errors import BulkWriteError
        from database.ia_filterdb import ALL_MEDIA_MODELS
        models_to_scan = list(ALL_MEDIA_MODELS)
        for m in media_models:
            if m not in models_to_scan:
                models_to_scan.append(m)

        stats = {'scanned': 0, 'new': 0, 'existing': 0, 'duplicates': 0, 'errors': 0, 'removed': 0, 'kept_manual': 0}
        seen, seen_dkeys, batch = set(), set(), []

        async def flush():
            nonlocal batch
            if not batch:
                return
            cur, batch = batch, []
            existing = {d['_id'] async for d in self.movies.find({'_id': {'$in': [m for m, _ in cur]}}, {'_id': 1})}
            fresh = [(m, d) for m, d in cur if m not in existing]
            stats['existing'] += len(cur) - len(fresh)
            dkeys = [d['dkey'] for _, d in fresh if d.get('dkey')]
            taken = set()
            if dkeys:
                taken = {d['dkey'] async for d in self.movies.find({'dkey': {'$in': dkeys}}, {'dkey': 1})}
            ops = []
            for mid, doc in fresh:
                dk = doc.get('dkey')
                if dk and (dk in taken or dk in seen_dkeys):
                    stats['duplicates'] += 1
                    continue
                if dk:
                    seen_dkeys.add(dk)
                doc['updated_at'] = utcnow()
                ops.append(UpdateOne({'_id': mid}, {'$setOnInsert': {**doc, 'added_at': utcnow()}}, upsert=True))
            if not ops:
                return
            try:
                res = await self.movies.bulk_write(ops, ordered=False)
                stats['new'] += res.upserted_count
            except BulkWriteError as e:
                det = e.details or {}
                stats['new'] += det.get('nUpserted', 0)
                errs = det.get('writeErrors', [])
                stats['duplicates'] += sum(1 for w in errs if w.get('code') == 11000)
                stats['errors'] += sum(1 for w in errs if w.get('code') != 11000)
                if any(w.get('code') != 11000 for w in errs):
                    logger.warning('sync_movies: write errors: %s', [w for w in errs if w.get('code') != 11000][:3])

        for model in models_to_scan:
            async for d in model.collection.find({}):
                fid = d['_id']
                if fid in seen:
                    continue
                seen.add(fid)
                stats['scanned'] += 1
                doc = movie_doc(fid, d.get('file_name'), d.get('caption'), d.get('file_size'),
                                d.get('file_type'), d.get('mime_type'))
                mid = doc.pop('_id')
                if not doc.get('unique_id'):
                    doc.pop('unique_id', None)
                batch.append((mid, doc))
                if len(batch) >= 500:
                    await flush()
                    if progress:
                        await progress(stats['scanned'])
        await flush()
        self._search_cache.clear()

        removed = 0
        if seen:   # an empty scan (e.g. DB unreachable / wrong URI) must never wipe the API database
            orphan_ids = []
            async for d in self.movies.find({}, {'file_id': 1, 'source': 1, 'uploaded_by': 1, 'stream_msg_id': 1}):
                if d.get('file_id') in seen:
                    continue
                if d.get('source') or d.get('uploaded_by') or d.get('stream_msg_id'):
                    stats['kept_manual'] += 1
                    continue
                orphan_ids.append(d['_id'])
            for i in range(0, len(orphan_ids), 1000):
                removed += (await self.movies.delete_many({'_id': {'$in': orphan_ids[i:i + 1000]}})).deleted_count
        stats['removed'] = removed
        self.last_sync = stats
        return stats['new'], removed

    async def sync_all(self, progress=None):
        """Sync every Mongo media DB into the API DB. Only one sync runs at a time:
        returns None if one is already running, else (new_saved, removed)."""
        if self.sync_lock.locked():
            return None
        async with self.sync_lock:
            return await self.sync_movies(progress=progress)

    # -------------------------------------------------------------------- keys
    async def grant(self, user_id, plan_key, days=None, username=None, granted_by='purchase', order_id=None):
        """Create a key (or extend the active one). Returns (raw_key|None, key_doc, is_renewal)."""
        plan = API_PLANS[plan_key]
        days = int(days or plan['days'])
        now = utcnow()
        old = await self.keys.find_one({'user_id': user_id})
        if old and old.get('status') == 'active':
            new_exp = max(old['expires_at'], now) + timedelta(days=days)
            upd = {'plan': plan_key, 'expires_at': new_exp, 'daily_limit': plan['daily_limit'],
                   'username': username or old.get('username'), 'expiry_notified': False}
            await self.keys.update_one({'_id': old['_id']}, {'$set': upd})
            old.update(upd)
            self._key_cache.clear()
            return self.reveal(old), old, True
        raw = await self._unique_key()
        doc = {
            '_id': hash_key(raw), 'user_id': user_id, 'username': username, 'plan': plan_key,
            'daily_limit': plan['daily_limit'], 'status': 'active', 'created_at': now,
            'expires_at': now + timedelta(days=days), 'hint': key_hint(raw), 'usage_date': None,
            'usage_count': 0, 'total_requests': 0, 'granted_by': granted_by, 'order_id': order_id,
            'expiry_notified': False,
            'key_enc': encrypt_key(raw, API_KEY_SECRET),
        }
        await self.keys.delete_many({'user_id': user_id})
        await self.keys.insert_one(doc)
        self._key_cache.clear()
        return raw, doc, False

    async def _unique_key(self):
        """Every user gets a different key: regenerate if (astronomically unlikely) already used."""
        while True:
            raw = generate_key()
            if not await self.keys.find_one({'_id': hash_key(raw)}):
                return raw

    async def regenerate(self, user_id):
        old = await self.keys.find_one({'user_id': user_id, 'status': 'active'})
        if not old:
            return None
        raw = await self._unique_key()
        new = dict(old)
        new['_id'] = hash_key(raw)
        new['hint'] = key_hint(raw)
        new['key_enc'] = encrypt_key(raw, API_KEY_SECRET)
        await self.keys.delete_one({'_id': old['_id']})
        await self.keys.insert_one(new)
        self._key_cache.clear()
        return raw

    @staticmethod
    def reveal(doc):
        """Full key of a stored key doc, or None for old keys created before encrypted storage."""
        return decrypt_key(doc.get('key_enc'), API_KEY_SECRET) if doc and doc.get('key_enc') else None

    async def get_by_user(self, user_id):
        return await self.keys.find_one({'user_id': user_id})

    async def verify_key(self, raw):
        """-> (doc, error_code). error_code in (None, 'invalid', 'revoked', 'expired')."""
        if not key_format_ok(raw, API_ACCEPT_LEGACY_KEYS):
            return None, 'invalid'
        h = hash_key(raw)
        doc = self._key_cache.get(h)
        if doc is None:
            doc = await self.keys.find_one({'_id': h})
            if not doc:
                return None, 'invalid'
            if doc['status'] == 'active' and doc['expires_at'] > utcnow():
                self._key_cache.set(h, doc)
        if doc['status'] == 'revoked':
            self._key_cache.pop(h)
            return doc, 'revoked'
        if doc['expires_at'] <= utcnow():
            self._key_cache.pop(h)
            return doc, 'expired'
        return doc, None

    async def hit(self, doc):
        """Count one request against the daily limit with ONE atomic DB call in the normal case."""
        today = utcnow().strftime('%Y-%m-%d')
        limit = API_PLANS.get(doc.get('plan'), {}).get('daily_limit', doc['daily_limit'])
        after = {'return_document': True}
        try:
            from pymongo import ReturnDocument
            after = {'return_document': ReturnDocument.AFTER}
        except Exception:
            pass
        cond = {'$lt': limit} if limit > 0 else {'$gte': 0}
        r = await self.keys.find_one_and_update(
            {'_id': doc['_id'], 'usage_date': today, 'usage_count': cond},
            {'$inc': {'usage_count': 1, 'total_requests': 1}}, **after)
        if r:
            return True, r.get('usage_count', 1)
        r = await self.keys.find_one_and_update(
            {'_id': doc['_id'], 'usage_date': {'$ne': today}},
            {'$set': {'usage_date': today, 'usage_count': 1}, '$inc': {'total_requests': 1}}, **after)
        if r:
            return True, 1
        return False, limit

    # ------------------------------------------------------------------ usage stats
    async def log_usage(self, key_id, endpoint, movie_id=None, query=None):
        """Count one request in today's per-key document (never raises)."""
        try:
            now = utcnow()
            day = now.strftime('%Y-%m-%d')
            inc = {'n': 1, f'ep.{endpoint}': 1, f'h.{now.hour:02d}': 1}
            if movie_id and re.fullmatch(r'[0-9a-fA-F]{8,32}', str(movie_id)):
                inc[f'mv.{movie_id}'] = 1
            if query:
                word = re.sub(r'[^a-z0-9]+', '_', query.casefold()).strip('_')[:24]
                if word:
                    inc[f'qs.{word}'] = 1
            await self.usage.update_one({'_id': f'{key_id}:{day}'}, {'$inc': inc, '$setOnInsert': {'key': key_id, 'day': day}},
                                        upsert=True)
        except Exception as e:
            logger.warning('usage log failed: %s', e)

    async def usage_report(self, key_id, rng, total_requests=0):
        """Chart series + breakdown for rng in 'today' | 'month' | 'total'."""
        from collections import Counter
        from datetime import date
        now = utcnow()
        today, month_start = now.strftime('%Y-%m-%d'), now.strftime('%Y-%m-01')
        flt = {'key': key_id}
        if rng == 'today':
            flt['day'] = today
        elif rng == 'month':
            flt['day'] = {'$gte': month_start}
        docs = await self.usage.find(flt).sort('day', 1).to_list(length=4000)

        eps, mvs, qs, per_day, hours = Counter(), Counter(), Counter(), {}, Counter()
        for d in docs:
            per_day[d['day']] = d.get('n', 0)
            eps.update(d.get('ep') or {})
            mvs.update(d.get('mv') or {})
            qs.update(d.get('qs') or {})
            hours.update(d.get('h') or {})
        tracked = sum(per_day.values())

        if rng == 'today':
            labels = [f'{h:02d}:00' for h in range(24)]
            values = [hours.get(f'{h:02d}', 0) for h in range(24)]
        elif rng == 'month':
            y, m = now.year, now.month
            labels = [f'{y}-{m:02d}-{d:02d}' for d in range(1, now.day + 1)]
            values = [per_day.get(l, 0) for l in labels]
        else:
            days = sorted(per_day)
            if len(days) > 120:
                by_month = Counter()
                for dy, n in per_day.items():
                    by_month[dy[:7]] += n
                labels = sorted(by_month)
                values = [by_month[l] for l in labels]
            elif days:
                start, end = date.fromisoformat(days[0]), date.fromisoformat(today)
                labels = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
                values = [per_day.get(l, 0) for l in labels]
            else:
                labels, values = [], []

        top_ids = [k for k, _ in mvs.most_common(8)]
        names = {}
        if top_ids:
            async for m in self.movies.find({'_id': {'$in': top_ids}}, {'name': 1, 'year': 1, 'poster': 1, 'quality': 1}):
                names[m['_id']] = m
        movies = [{'id': k, 'count': mvs[k], 'name': (names.get(k) or {}).get('name') or 'Removed movie',
                   'year': (names.get(k) or {}).get('year'), 'poster': (names.get(k) or {}).get('poster'),
                   'quality': (names.get(k) or {}).get('quality')} for k in top_ids]
        peak_i = max(range(len(values)), key=values.__getitem__) if values and max(values) else None
        active_days = sum(1 for n in per_day.values() if n)
        return {
            'range': rng, 'labels': labels, 'values': values, 'total': tracked,
            'untracked': max(total_requests - tracked, 0) if rng == 'total' else 0,
            'peak': {'label': labels[peak_i], 'value': values[peak_i]} if peak_i is not None else None,
            'average': round(tracked / active_days, 1) if active_days else 0, 'active_days': active_days,
            'endpoints': {k: eps.get(k, 0) for k in ('search', 'movie', 'stream', 'me')},
            'movies': movies, 'searches': [{'term': k.replace('_', ' '), 'count': c} for k, c in qs.most_common(10)],
            'days': [{'day': d, 'count': per_day[d]} for d in sorted(per_day, reverse=True)[:31]],
        }

    async def revoke(self, user_id, reason='owner'):
        res = await self.keys.update_many({'user_id': user_id},
                                          {'$set': {'status': 'revoked', 'revoked_at': utcnow(), 'revoke_reason': reason}})
        self._key_cache.clear()
        return res.modified_count

    async def pop_expired(self):
        """Active keys whose time ran out and whose user is not yet notified."""
        cur = self.keys.find({'status': 'active', 'expires_at': {'$lte': utcnow()}, 'expiry_notified': {'$ne': True}})
        docs = await cur.to_list(length=200)
        for d in docs:
            await self.keys.update_one({'_id': d['_id']}, {'$set': {'expiry_notified': True}})
        return docs

    async def list_keys(self, page=1, per_page=10):
        total = await self.keys.count_documents({})
        cur = self.keys.find({}).sort('created_at', -1).skip((page - 1) * per_page).limit(per_page)
        return await cur.to_list(length=per_page), total

    # ------------------------------------------------------------------ orders
    async def create_order(self, **fields):
        fields.update({'status': 'PENDING', 'created_at': utcnow()})
        await self.orders.insert_one(fields)
        return fields

    async def get_order(self, order_id):
        return await self.orders.find_one({'order_id': order_id})

    async def claim_paid(self, order_id):
        """Atomically flip PENDING -> PAID. Only ONE caller ever gets the order back (no double key)."""
        return await self.orders.find_one_and_update(
            {'order_id': order_id, 'status': 'PENDING'},
            {'$set': {'status': 'PAID', 'paid_at': utcnow()}})

    async def set_order(self, order_id, **fields):
        await self.orders.update_one({'order_id': order_id}, {'$set': fields})

    async def close_if_pending(self, order_id, status):
        return await self.orders.find_one_and_update(
            {'order_id': order_id, 'status': 'PENDING'}, {'$set': {'status': status, 'closed_at': utcnow()}})

    async def pending_orders(self, max_age_seconds):
        since = utcnow() - timedelta(seconds=max_age_seconds)
        return await self.orders.find({'status': 'PENDING', 'created_at': {'$gte': since}}).to_list(length=200)

    async def stale_orders(self, max_age_seconds):
        since = utcnow() - timedelta(seconds=max_age_seconds)
        return await self.orders.find({'status': 'PENDING', 'created_at': {'$lt': since}}).to_list(length=200)

    async def sales_summary(self):
        pipe = [{'$match': {'status': {'$in': ['PAID', 'PAID_UNFULFILLED']}}},
                {'$group': {'_id': '$plan', 'count': {'$sum': 1}, 'amount': {'$sum': '$pay_amount'}}}]
        return await self.orders.aggregate(pipe).to_list(length=10)

    async def recent_sales(self, n=10):
        cur = self.orders.find({'status': {'$in': ['PAID', 'PAID_UNFULFILLED']}}).sort('paid_at', -1).limit(n)
        return await cur.to_list(length=n)

    async def counts(self):
        now = utcnow()
        return {
            'movies': await self.movies.estimated_document_count(),
            'keys_active': await self.keys.count_documents({'status': 'active', 'expires_at': {'$gt': now}}),
            'keys_total': await self.keys.count_documents({}),
        }


# Uses API_DATABASE_URI if set, else DATABASE_URI so existing API keys & movies stay intact
_API_URI = os.environ.get('API_DATABASE_URI', '').strip() or DATABASE_URI
api_db = ApiDB(_API_URI, DATABASE_NAME)


async def api_drop(file_id):
    """Call after a file is deleted from Media/Media2/Media3/Media4 so the API stops listing it."""
    try:
        await api_db.delete_movie(file_id)
    except Exception as e:
        logger.warning('api_drop failed for %s: %s', file_id, e)
