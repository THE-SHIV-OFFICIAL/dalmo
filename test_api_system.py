"""Offline tests for the API-key system (no MongoDB / network needed).

Run:  python3 test_api_system.py
Uses a tiny in-memory fake of Motor when the real packages are not installed.
"""
import asyncio, os, re, sys, types, unittest
from datetime import datetime, timedelta

os.environ.update({'API_ID': '1', 'API_HASH': 'x', 'BOT_TOKEN': 'x', 'DATABASE_URI': 'mongodb://x', 'PAYMENT_API_KEY': 'k'})
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- fake mongo
def _get(doc, path):
    return doc.get(path)


def _match(doc, flt):
    for k, cond in flt.items():
        if k == '$or':
            if not any(_match(doc, c) for c in cond):
                return False
            continue
        if k == '$and':
            if not all(_match(doc, c) for c in cond):
                return False
            continue
        val = _get(doc, k)
        if isinstance(cond, dict) and any(x.startswith('$') for x in cond):
            for op, arg in cond.items():
                if op == '$ne' and not (val != arg): return False
                if op == '$lt' and not (val is not None and val < arg): return False
                if op == '$lte' and not (val is not None and val <= arg): return False
                if op == '$gt' and not (val is not None and val > arg): return False
                if op == '$gte' and not (val is not None and val >= arg): return False
                if op == '$in' and val not in arg: return False
                if op == '$exists' and (val is not None) != bool(arg): return False
                if op == '$regex':
                    flags = re.I if 'i' in cond.get('$options', '') else 0
                    items = val if isinstance(val, list) else [val]
                    if not any(isinstance(i, str) and re.search(arg, i, flags) for i in items): return False
        else:
            if isinstance(val, list) and not isinstance(cond, list):
                if cond not in val: return False
            elif val != cond:
                return False
    return True


class Cursor:
    def __init__(self, docs): self.docs = docs
    def sort(self, spec, d=None):
        if isinstance(spec, str): spec = [(spec, d or 1)]
        for k, direction in reversed(spec):
            self.docs.sort(key=lambda x: (x.get(k) is None, x.get(k)), reverse=direction == -1)
        return self
    def skip(self, n): self.docs = self.docs[n:]; return self
    def limit(self, n): self.docs = self.docs[:n]; return self
    async def to_list(self, length=None): return [dict(d) for d in self.docs[:length]]
    def __aiter__(self):
        self._it = iter([dict(d) for d in self.docs]); return self
    async def __anext__(self):
        try: return next(self._it)
        except StopIteration: raise StopAsyncIteration


class Res:
    def __init__(self, **kw): self.__dict__.update(kw)


class Col:
    def __init__(self): self.docs = []
    async def create_index(self, *a, **k): pass
    async def insert_one(self, d):
        d.setdefault('_id', len(self.docs) + 1); self.docs.append(dict(d)); return Res(inserted_id=d['_id'])
    async def find_one(self, flt, proj=None):
        for d in self.docs:
            if _match(d, flt): return dict(d)
    def find(self, flt=None, proj=None): return Cursor([d for d in self.docs if _match(d, flt or {})])
    async def count_documents(self, flt): return len([d for d in self.docs if _match(d, flt)])
    async def estimated_document_count(self): return len(self.docs)
    def _apply(self, d, upd):
        d.update(upd.get('$set', {}))
        for k, v in upd.get('$inc', {}).items(): d[k] = d.get(k, 0) + v
    async def update_one(self, flt, upd, upsert=False):
        for d in self.docs:
            if _match(d, flt):
                before = dict(d); self._apply(d, upd)
                return Res(matched_count=1, modified_count=int(before != d))
        if upsert:
            nd = {k: v for k, v in flt.items() if not isinstance(v, dict)}
            nd.update(upd.get('$setOnInsert', {})); self._apply(nd, upd); self.docs.append(nd)
            return Res(matched_count=0, modified_count=0)
        return Res(matched_count=0, modified_count=0)
    async def update_many(self, flt, upd):
        n = 0
        for d in self.docs:
            if _match(d, flt): self._apply(d, upd); n += 1
        return Res(modified_count=n)
    async def find_one_and_update(self, flt, upd, return_document=False):
        for d in self.docs:
            if _match(d, flt):
                old = dict(d); self._apply(d, upd); return dict(d) if return_document else old
    async def delete_one(self, flt):
        for i, d in enumerate(self.docs):
            if _match(d, flt): del self.docs[i]; return Res(deleted_count=1)
        return Res(deleted_count=0)
    async def delete_many(self, flt):
        keep = [d for d in self.docs if not _match(d, flt)]; n = len(self.docs) - len(keep); self.docs = keep
        return Res(deleted_count=n)
    async def bulk_write(self, ops, ordered=False):
        for op in ops: await self.update_one(op.f, op.u, upsert=True)
    def collection(self): return self


class FakeDB(dict):
    def __getitem__(self, k): return self.setdefault(k, Col())


class FakeClient:
    def __init__(self, *a, **k): self.dbs = {}
    def __getitem__(self, k): return self.dbs.setdefault(k, FakeDB())


class UpdateOne:
    def __init__(self, f, u, upsert=False): self.f, self.u = f, u


motor = types.ModuleType('motor'); motor_asyncio = types.ModuleType('motor.motor_asyncio')
motor_asyncio.AsyncIOMotorClient = FakeClient; motor.motor_asyncio = motor_asyncio
pymongo = types.ModuleType('pymongo'); pymongo.UpdateOne = UpdateOne
sys.modules.update({'motor': motor, 'motor.motor_asyncio': motor_asyncio, 'pymongo': pymongo})

from database.api_db import ApiDB  # noqa: E402
from util.api_utils import parse_movie, movie_id_for  # noqa: E402


def run(coro): return asyncio.get_event_loop().run_until_complete(coro)


class MediaStub:
    def __init__(self, rows): self.collection = Col(); self.collection.docs = rows


class ApiSystemTests(unittest.TestCase):
    def setUp(self): self.db = ApiDB('mongodb://x', 'test')

    def test_parse_name_year(self):
        self.assertEqual(parse_movie('Pushpa 2 The Rule 2024 Hindi 1080p WEB-DL x264 mkv')[:2], ('Pushpa 2 The Rule', 2024))
        self.assertEqual(parse_movie('Liger 2022 UNCUT 720p HDRip Hindi.mp4')[:3], ('Liger', 2022, '720p'))

    def test_movie_saved_with_name_year_id(self):
        mid, st = run(self.db.upsert_movie('FILEID1', 'Kalki 2898 AD 2024 Telugu 4K mkv', None, 100, 'video', 'video/x-matroska'))
        self.assertEqual(st, 'new')
        m = run(self.db.get_movie(mid))
        self.assertEqual((m['name'], m['year'], m['_id']), ('Kalki 2898 AD', 2024, movie_id_for('FILEID1')))
        run(self.db.upsert_movie('FILEID1', 'Kalki 2898 AD 2024 Telugu 4K mkv', None, 100, 'video', 'x'))
        self.assertEqual(run(self.db.movies.estimated_document_count()), 1)  # no duplicates

    def test_duplicates_are_not_saved_twice(self):
        up = self.db.upsert_movie
        _, st = run(up('A1', 'Kalki 2898 AD 2024 1080p Hindi mkv', None, 500, 'video', 'v', unique_id='U1'))
        self.assertEqual(st, 'new')
        # same Telegram file via another bot/userbot: different file_id, same unique_id
        _, st = run(up('A2', 'whatever.mkv', None, 1, 'video', 'v', unique_id='U1'))
        self.assertEqual(st, 'duplicate')
        # same title+year+quality+size re-uploaded elsewhere
        _, st = run(up('A3', 'Kalki.2898.AD.2024.1080p.Hindi.mkv', None, 500, 'video', 'v', unique_id='U9'))
        self.assertEqual(st, 'duplicate')
        # different quality/size is a different file -> kept
        _, st = run(up('A4', 'Kalki 2898 AD 2024 720p Hindi mkv', None, 300, 'video', 'v', unique_id='U2'))
        self.assertEqual(st, 'new')
        self.assertEqual(run(self.db.movies.estimated_document_count()), 2)
        self.assertTrue(run(self.db.is_duplicate('NEWID', 'Kalki 2898 AD 2024 1080p Hindi', None, 500, 'U7')))
        self.assertFalse(run(self.db.is_duplicate('NEWID', 'Other Movie 2020 1080p', None, 500, 'U8')))

    def test_duplicate_gets_tmdb_name_year_id_replaced(self):
        import database.api_db as mod
        calls = {'n': 0}

        async def fake_enrich(doc, fn):
            calls['n'] += 1
            if calls['n'] == 1:      # first copy saved while TMDB was down
                doc['tmdb_checked'] = False
                return doc
            doc.update({'name': 'Kalki 2898 AD', 'name_lc': 'kalki 2898 ad', 'year': 2024, 'tmdb_id': 801688,
                        'poster': 'https://image.tmdb.org/t/p/w780/x.jpg', 'tmdb_checked': True})
            return doc
        old = self.db._enrich
        self.db._enrich = fake_enrich
        try:
            mid, _ = run(self.db.upsert_movie('B1', 'kalki movie 1080p', None, 10, 'video', 'v', unique_id='UB'))
            self.assertIsNone(run(self.db.get_movie(mid)).get('tmdb_id'))
            mid2, st = run(self.db.upsert_movie('B2', 'kalki movie 1080p', None, 10, 'video', 'v', unique_id='UB'))
            self.assertEqual((mid2, st), (mid, 'duplicate'))
            m = run(self.db.get_movie(mid))
            self.assertEqual((m['name'], m['year'], m['tmdb_id']), ('Kalki 2898 AD', 2024, 801688))
            self.assertEqual(run(self.db.movies.estimated_document_count()), 1)
        finally:
            self.db._enrich = old

    def test_search_filters(self):
        for i, n in enumerate(['Pushpa 2024 1080p', 'Pushpa The Rise 2021 720p', 'Liger 2022 720p']):
            run(self.db.upsert_movie(f'F{i}', n, None, 1, 'video', 'video/mp4'))
        self.assertEqual(run(self.db.search_movies(q='pushpa'))[1], 2)
        self.assertEqual(run(self.db.search_movies(q='pushpa', year=2021))[1], 1)
        self.assertEqual(run(self.db.search_movies(quality='720p'))[1], 2)

    def test_grant_verify_and_limit(self):
        raw, doc, renewal = run(self.db.grant(1, 'beta', username='u'))
        self.assertFalse(renewal); self.assertTrue(raw.startswith('SHIV') and raw.endswith('MOVIE') and len(raw) == 24)
        self.assertNotIn(raw, str(self.db.keys.docs))                     # key stored hashed only
        d, err = run(self.db.verify_key(raw)); self.assertIsNone(err)
        self.assertEqual(run(self.db.verify_key('bb_wrong'))[1], 'invalid')
        import database.api_db as mod
        old = mod.API_PLANS['beta']['daily_limit']
        mod.API_PLANS['beta']['daily_limit'] = 2                           # limit is read from the plan
        try:
            self.assertTrue(run(self.db.hit(d))[0]); self.assertTrue(run(self.db.hit(d))[0])
            self.assertFalse(run(self.db.hit(d))[0])                      # 3rd call blocked
        finally:
            mod.API_PLANS['beta']['daily_limit'] = old

    def test_beta_and_business_are_unlimited(self):
        import database.api_db as mod
        for plan in ('beta', 'business'):
            self.assertEqual(mod.API_PLANS[plan]['daily_limit'], 0)
            raw, doc, _ = run(self.db.grant(50 if plan == 'beta' else 51, plan))
            d, _ = run(self.db.verify_key(raw)); d['daily_limit'] = 5      # even an old stored limit is ignored
            for i in range(1, 30):
                self.assertEqual(run(self.db.hit(d)), (True, i))

    def test_renewal_stacks_time_same_key(self):
        raw, doc, _ = run(self.db.grant(2, 'beta'))
        first = doc['expires_at']
        raw2, doc2, renewal = run(self.db.grant(2, 'business'))
        self.assertTrue(renewal); self.assertEqual(raw2, raw)             # renewal shows the full key again
        self.assertEqual(doc2['expires_at'] - first, timedelta(days=270)); self.assertEqual(doc2['plan'], 'business')
        self.assertEqual(run(self.db.verify_key(raw))[1], None)           # old key still valid

    def test_every_user_gets_different_key(self):
        keys = {run(self.db.grant(100 + i, 'beta'))[0] for i in range(50)}
        self.assertEqual(len(keys), 50)
        self.assertEqual(run(self.db.verify_key('SHIV' + '1' * 15 + 'MOVIE'))[1], 'invalid')  # right shape, not issued
        self.assertEqual(run(self.db.verify_key('bb_old_format_key'))[1], 'invalid')
        self.assertEqual(run(self.db.verify_key(''))[1], 'invalid'); self.assertEqual(run(self.db.verify_key(None))[1], 'invalid')

    def test_key_format_and_legacy(self):
        from util.api_utils import generate_key, key_format_ok, key_hint
        k = generate_key()
        self.assertTrue(k.startswith('SHIV') and k.endswith('MOVIE') and len(k) == 24)
        self.assertTrue(re.fullmatch(r'SHIV[0-9_-]{15}MOVIE', k))        # middle = 15 chars of digits / - / _
        self.assertEqual(key_hint(k), k[-9:-5])
        self.assertTrue(key_format_ok(k)); self.assertFalse(key_format_ok(k.replace('MOVIE', 'movie')))
        self.assertFalse(key_format_ok('SHIV' + '1' * 14 + 'MOVIE')); self.assertFalse(key_format_ok('SHIV' + '1' * 16 + 'MOVIE'))
        self.assertFalse(key_format_ok('SHIV' + 'a' * 15 + 'MOVIE'))      # letters not allowed in new keys
        self.assertFalse(key_format_ok('x' * 500)); self.assertFalse(key_format_ok("SHIV" + "1" * 15 + "MOVIE'; drop"))
        old = 'SHIV' + 'a' * 32 + 'MOVIE'                                 # older long key
        self.assertTrue(key_format_ok(old)); self.assertFalse(key_format_ok(old, accept_legacy=False))
        self.assertTrue(key_format_ok('SHIV' + 'a' * 32 + 'beta'))
        self.assertEqual(len({generate_key() for _ in range(5000)}), 5000)

    def test_key_cache_invalidated_on_revoke(self):
        raw, _, _ = run(self.db.grant(7, 'beta'))
        self.assertIsNone(run(self.db.verify_key(raw))[1])      # now cached
        run(self.db.revoke(7, 'abuse'))
        self.assertEqual(run(self.db.verify_key(raw))[1], 'revoked')   # cache must not hide the revoke

    def test_daily_counter_resets_next_day(self):
        raw, doc, _ = run(self.db.grant(8, 'beta'))
        import database.api_db as mod
        d, _ = run(self.db.verify_key(raw))
        old = mod.API_PLANS['beta']['daily_limit']; mod.API_PLANS['beta']['daily_limit'] = 1
        try:
            self.assertEqual(run(self.db.hit(d)), (True, 1)); self.assertFalse(run(self.db.hit(d))[0])
            self.db.keys.docs[-1]['usage_date'] = '2000-01-01'      # pretend it is a new day
            self.assertEqual(run(self.db.hit(d)), (True, 1))
        finally:
            mod.API_PLANS['beta']['daily_limit'] = old

    def test_search_prefix_and_cache(self):
        run(self.db.upsert_movie('S1', 'Pushpa The Rise 2021 720p', None, 1, 'video', 'video/mp4'))
        self.assertEqual(run(self.db.search_movies(q='push ris'))[1], 1)   # word-prefix match
        self.assertEqual(run(self.db.search_movies(q='ushpa'))[1], 0)      # mid-word no longer matches (index-friendly)
        run(self.db.upsert_movie('S2', 'Pushpa 2 The Rule 2024 1080p', None, 1, 'video', 'video/mp4'))
        self.assertEqual(run(self.db.search_movies(q='pushpa'))[1], 2)     # cache cleared on new movie

    def test_plan_lengths_and_prices(self):
        from info import API_PLANS
        self.assertEqual((API_PLANS['beta']['price'], API_PLANS['beta']['months']), (50, 3))
        self.assertEqual((API_PLANS['business']['price'], API_PLANS['business']['months']), (110, 9))

    def test_revoke_expire_regenerate(self):
        raw, _, _ = run(self.db.grant(3, 'beta'))
        new = run(self.db.regenerate(3))
        self.assertEqual(run(self.db.verify_key(raw))[1], 'invalid'); self.assertIsNone(run(self.db.verify_key(new))[1])
        self.assertEqual(run(self.db.revoke(3, 'abuse')), 1)
        self.assertEqual(run(self.db.verify_key(new))[1], 'revoked')
        raw4, _, _ = run(self.db.grant(4, 'beta', days=1))
        self.db.keys.docs[-1]['expires_at'] = datetime.utcnow() - timedelta(seconds=5)
        self.assertEqual(run(self.db.verify_key(raw4))[1], 'expired')
        self.assertEqual(len(run(self.db.pop_expired())), 1); self.assertEqual(len(run(self.db.pop_expired())), 0)

    def test_expired_key_revives_on_renew_with_same_key(self):
        raw, doc, _ = run(self.db.grant(60, 'beta', days=1))
        self.db.keys.docs[-1]['expires_at'] = datetime.utcnow() - timedelta(days=5)   # expired 5 days ago
        self.assertEqual(run(self.db.verify_key(raw))[1], 'expired')                  # API stops
        raw2, doc2, renewal = run(self.db.grant(60, 'beta'))
        self.assertTrue(renewal); self.assertEqual(raw2, raw)                         # SAME key, full key shown
        self.assertGreater(doc2['expires_at'], datetime.utcnow() + timedelta(days=85))  # counted from today, not from the old date
        self.assertIsNone(run(self.db.verify_key(raw))[1])                            # works again

    def test_expired_key_stays_until_user_asks_new_key_or_revoke(self):
        raw, _, _ = run(self.db.grant(61, 'beta', days=1))
        self.db.keys.docs[-1]['expires_at'] = datetime.utcnow() - timedelta(days=400)
        self.assertEqual(run(self.db.get_by_user(61))['status'], 'active')            # still stored, not deleted
        new = run(self.db.regenerate(61))                                              # new key allowed even when expired
        self.assertIsNotNone(new); self.assertEqual(run(self.db.verify_key(raw))[1], 'invalid')
        self.assertEqual(run(self.db.verify_key(new))[1], 'expired')                  # still needs renewal
        run(self.db.revoke(61)); raw3, _, renewal = run(self.db.grant(61, 'beta'))
        self.assertFalse(renewal); self.assertNotEqual(raw3, new)                     # revoked -> brand new key

    def test_key_encryption_roundtrip(self):
        from util.api_utils import encrypt_key, decrypt_key
        t = encrypt_key('SHIV123-45_678901234MOVIE', 'sec')
        self.assertNotIn('SHIV', t); self.assertEqual(decrypt_key(t, 'sec'), 'SHIV123-45_678901234MOVIE')
        self.assertIsNone(decrypt_key(t, 'other')); self.assertIsNone(decrypt_key(t[:-4] + 'AAAA', 'sec'))

    def test_order_claimed_only_once(self):
        run(self.db.create_order(order_id='O1', user_id=9, plan='beta', pay_amount=50.12))
        self.assertIsNotNone(run(self.db.claim_paid('O1')))
        self.assertIsNone(run(self.db.claim_paid('O1')))                  # watcher + button can't double-issue

    def test_sync_adds_and_removes_orphans(self):
        rows = [{'_id': 'A', 'file_name': 'Liger 2022 720p', 'file_size': 5, 'file_type': 'video', 'mime_type': 'video/mp4'}]
        run(self.db.upsert_movie('GONE', 'Old Movie 2001', None, 1, 'video', 'x'))
        up, removed = run(self.db.sync_movies(MediaStub(rows), MediaStub(list(rows))))
        self.assertEqual((up, removed), (1, 1))
        self.assertIsNotNone(run(self.db.get_movie(movie_id_for('A'))))


class PaymentParsingTests(unittest.TestCase):
    def test_gateway_responses(self):
        aio = types.ModuleType('aiohttp')
        aio.ClientTimeout = lambda **k: None; aio.ClientError = Exception
        sys.modules.setdefault('aiohttp', aio)
        from util import payment_gateway as pg
        flat = {'orderId': 'X', 'payAmount': 50.37, 'payUrl': '/pay/X'}
        self.assertEqual(pg._unwrap(flat)['orderId'], 'X')
        nested = {'verified': True, 'order': {'status': 'PAID', 'orderId': 'X'}}
        self.assertEqual(pg._unwrap(nested)['status'], 'PAID')


if __name__ == '__main__':
    unittest.main(verbosity=2)
