# Beta Bots update

## 1. Branding
Player/watch pages (`template/req.html`, `template/dl.html`): every "Ftm Developerz" -> **Beta Bots**
(heading, copyright, footer, tab title) and all t.me/ftmdeveloperz links -> https://t.me/betabot_hub.

## 2. TMDB poster for every API user
* New `util/tmdb_meta.py` (RAM + Mongo cache `tmdb_cache`, misses remembered 6h). Needs `TMDB_API_KEY`.
* Every movie saved in `api_movies` now carries: `tmdb_id, poster, backdrop, rating, overview` and the clean TMDB `name` + `year`.
* `/api/v1/movies`, `/api/v1/movies/{id}`, `/api/v1/stream/{id}` return `poster`, `backdrop`, `rating`, `tmdb_id`.
* `/site` demo: after the key is entered, every result card shows the poster; the player uses the backdrop as video poster.
* Watch page (`/watch/...`) shows the TMDB poster on the video + a small info card.
* Old movies are filled automatically by a slow background worker (`/apienrich` does it on demand).

## 3. Duplicates (Mongo)
* Same Telegram file = same `file_unique_id` (identical across bots/userbots) -> stored once (unique partial index).
* Same title + year + quality + exact byte size = same file -> stored once (`dkey`).
* `save_file()` skips duplicates BEFORE writing to the search DB, so they are not indexed at all.
* If a stored copy has no TMDB data and the duplicate has, the stored one is replaced with the clean **name + year + TMDB id** (+poster).
* `/apidedupe` cleans duplicates that already exist.

## 4. Index a whole channel (owner/admin only)
`/indexall <source> [destination]` - userbot walks the source oldest -> newest, skips non-videos and duplicates,
copies the videos to `destination` (default = first `CHANNELS` entry, the bot must be admin there) and the bot saves
each with its own file_id + TMDB data into Mongo + API.
Telegram-limit safe: 100 msgs/page, ~1 copy/sec, 8s pause after every 40, FloodWait sleeps, "restrict saving" channels
fall back to download+re-upload. Progress is stored in Mongo -> `/indexstop` then `/indexall` again resumes.
`/indexstatus` shows progress. Live auto-index routes (`/addindex`) now also skip duplicates.

> Why copy and not just read file_ids with the userbot? A Telegram file_id only works for the account that
> received it, so a userbot file_id would be useless for the bot's send/stream. Copying into a channel where the bot
> is admin gives the bot its own valid file_id.

## 5. Buttons under delivered files
Row 1: **🎬 Watch Now** | **🚀 Fast Download** - tap -> the same buttons turn into real links.
Row 2: **📌 Join Updates Channel**.

## 6. Auto duplicate detection
Duplicates are now removed automatically at every startup (before indexes are built) and every 30 minutes,
on top of the per-file check while indexing. `/apidedupe` still works for a manual run.

## 7. Unlimited API
Beta and Business plans have no daily request limit (`BETA_DAILY_LIMIT` / `BUSINESS_DAILY_LIMIT` = 0). Old keys are unlimited too (the limit is read from the plan). Only the anti-flood burst limit (`API_BURST_PER_SEC`, default 10/sec) stays.

## 8. Expired keys
Expired key = API stops (error says to renew) but the key is kept. Renew/buy brings the SAME key back (time counted from today if already expired) and the bot shows the FULL key + API URL. A key dies only on /revokeapi, or when the user asks for a New Key. Keys are stored hashed (for login) and also encrypted (`key_enc`, secret `API_KEY_SECRET`, default BOT_TOKEN) so the full key can be shown again. Keys made before this update cannot be shown in full (user can press New Key).
