# Fixes applied
1. info.py: hard-coded bot token, API hash, MongoDB URIs and shortener key removed — set them as environment variables. Bot now stops with a clear message if required ones are missing. **Rotate the old token / DB password / API key — they were public.**
2. info.py: all `bool(environ.get(...))` flags replaced with `is_enabled(...)` so "False"/"0" really mean off. PUBLIC_FILE_STORE default fixed to False.
3. plugins/index.py: Accept/Reject buttons now check the person pressing (must be in ADMINS); malformed callbacks rejected.
4. plugins/index.py: Cancel no longer gets overwritten by "Successfully saved".
5. plugins/index.py: forwarded message without channel no longer crashes; /setskip handles extra spaces.
6. database/Imdbposter.py: Pillow LANCZOS fix + RGB conversion (transparent posters no longer crash JPEG save).
7. database/ia_filterdb.py: send_msg errors are now logged instead of silently ignored.

Not changed (need your decision): branded-archive pipeline wiring, double plugin loading in bot.py, dependency pinning.

## Round 2
8. Movie delivery (util/cover_send.py): user ko movie bhejte waqt branded TMDB cover lagta hai, aur user ko progress bar dikhta hai: Preparing → Creating branded cover → Sending; bhejne ke baad bar khud delete ho jata hai.
9. bot.py: plugins ab sirf ek baar load hote hain (Pyrogram ka loader); manual double loading hata di.
10. requirements.txt: saare packages fixed versions par pin (cinemagoer ek fixed commit par).

## Round 3
11. Must-join: set FORCE_SUB_CHANNELS="-100111:normal -100222:request". "request" chats: user just sends a join request, bot records it (never approves) and gives the movie. Normal chats still need real membership. Works on /start, Try Again and inline.
12. Force-sub check no longer depends on per-user settings (it was silently skipped before).
13. Search result: single TMDB poster + spoiler + buttons, caption kept under 1024 chars, auto-delete after 7 min (DELETE_TIME=420) in background; user msg deleted only in groups.
14. /start message (PM + group) auto-deletes after 10 min (START_DELETE_TIME=600).
15. TMDB title match more forgiving ("Pushpa 2" -> "Pushpa 2: The Rule").

## Round 4 – API key shop
16. "Earn Money" button/pages/commands removed; "🔑 Buy API Key" added (start menu + /buyapi + deep link `?start=buyapi`).
17. New: database/api_db.py (api_movies / api_keys / api_orders), plugins/api_plans.py (shop, owner commands, watchers),
    plugins/api_routes.py (/api/v1/*, /site), util/payment_gateway.py, template/api_site.html. See SETUP_API.md.

## Round 5 – API key upgrade (security + speed)
18. Key format ab `SHIV` + 32 random + `MOVIE` (41 chars). Purani `...beta` keys optional chalti hain (`API_ACCEPT_LEGACY_KEYS`).
19. Security: brute-force IP block, per-key burst limit, `?api_key=` default OFF, CORS allow-list, security headers, strict input validation, one-key-per-user unique index.
20. Speed: valid-key RAM cache, daily counter 1 atomic call, indexed prefix search (`tokens`), search RAM cache, gzip.
21. Naye tests: key format, cache invalidation, daily reset, prefix search, HTTP tests (`test_api_http.py`).

## Round 6
22. Key format badla: `SHIV` + 15 random (digits, `-`, `_`) + `MOVIE` (24 chars). Purani lambi keys optional chalti hain.
23. IP brute-force block hata diya (`API_BAD_KEY_LIMIT/WINDOW/API_TRUST_PROXY` hataye). Burst limit aur daily limit rahe.
24. Sales post screenshot style: 'New API Purchase!' (ID hidden) + footer links + `• Buy Now •` button -> t.me/Movie_box_xbot. Owner ko detailed PM alag.

## Round 7 – bug fixes
25. database/api_db.py `sync_movies`: re-sync no longer overwrites TMDB-corrected name/year/poster; same-movie duplicates (same dkey) are skipped instead of inserted twice; a duplicate-key error no longer aborts the whole sync; counters now show real numbers (new / existing / duplicates) instead of "attempted writes"; orphan removal never runs on an empty scan and never deletes admin-uploaded movies.
26. plugins/api_plans.py `/syncapi`: only one sync can run at a time; result message shows scanned / new / existing / duplicates / removed.
27. info.py: `HAS_SSL` used `bool(getenv(...))` so "False" meant True -> now `is_enabled`; duplicate ON_HEROKU block removed (it set APP_NAME to the string "None").
28. plugins/pmfilter.py: `get_shortlink_sync` used undefined `STREAM_SITE` / `STREAM_API` (always fell into except) -> now uses SHORTLINK_URL / SHORTLINK_API.

## Round 8 – auto index + auto sync
29. /indexall: source -> destination route is now saved automatically and auto-index is switched ON, so new videos in the source keep flowing to the destination (no separate /addindex needed).
30. After an index job finishes (done/stopped) all Mongo DBs are synced into the API DB automatically (60 s delay) and the report is sent to the admin.
31. New env API_AUTO_SYNC_HOURS (default 6, 0 = off): periodic sync of all Mongo DBs -> API DB. /syncapi, the post-index sync and the periodic sync share one lock (api_db.sync_all), so two syncs never overlap.

## Round 9 – Watch Now / Download Now via the API
32. New util/stream_buttons.py: every delivered file (deep-link, batch, /start file_ and files_ paths in plugins/commands.py) now gets "🎬 Watch Now" + "📥 Download Now" URL buttons (before: only with STREAM_MODE, as callback buttons that spammed LOG_CHANNEL on every tap; batch send also had a duplicated button row).
33. New public API gateway (plugins/api_routes.py): `/w/<movie_id>` -> web player, `/d/<movie_id>` -> direct download. The stream link is created lazily on first tap, cached in api_movies, and then re-used; rate-limited per IP (40/min); removed files return a clean 410 page.
34. The API JSON (`/api/v1/movies`, `/movies/{id}`) now also returns `watch_now` and `download_now` links.
35. New env API_STREAM_BUTTONS (default True). Buttons need a public https FQDN; otherwise the bot falls back to the old STREAM_MODE callback buttons (or only the join button) instead of failing to send.

## Round 10 – watch page sound problem (DDP5.1 / EAC3 / AC3 / DTS)
36. Cause: browsers cannot decode E-AC-3 (DDP), AC-3, DTS, TrueHD. Files like `...NF.WEB-DL.DDP5.1...mkv` therefore play with video but NO sound in the web player.
37. New `/aac/<id>/<name>?hash=..&a=<audio track>&t=<start sec>` (plugins/route.py): ffmpeg keeps the video untouched (copy) and converts only the audio to stereo AAC, streamed as fragmented MP4. Hash is checked like the normal stream; max `AAC_MAX_JOBS` parallel conversions (503 when busy); ffmpeg is killed when the viewer leaves; clear errors for missing ffmpeg / missing audio track.
38. template/req.html: "🔊 Fix sound (AAC)" panel. Shown at once for DDP/AC3/DTS/Atmos file names, and shown automatically when the browser reports no decoded audio 2.5 s after play starts. Has an audio-track selector (1-4, for Hindi/English dual audio), own seek slider (a converted stream cannot use the native bar) and "↩ Original" button. VLC / MX Player buttons stay as fallback.
39. plugins/route.py: Content-Type bug - `mimetypes.guess_type()` returns a tuple, so files without a stored mime type were served with a header like "('video/x-matroska', None)". Fixed.
40. New env: AAC_MODE (True), AAC_MAX_JOBS (3), AAC_BITRATE (192k). Needs ffmpeg (already in the Dockerfile).
