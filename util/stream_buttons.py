"""'Watch Now' / 'Download Now' buttons for delivered files - powered by the Movie API.

Each button is a plain URL button to  <API_PUBLIC_URL>w/<movie_id>  or  .../d/<movie_id>.
Those gateway endpoints (plugins/api_routes.py) look the movie up in the API database, create the
stream link once (cached) and redirect to the web player / direct download. So nothing heavy happens
when a file is sent - the link is only built when somebody really taps the button.
"""
import logging
from urllib.parse import urlparse

from pyrogram.types import InlineKeyboardButton

from info import API_PUBLIC_URL, API_STREAM_BUTTONS, STREAM_MODE, FTMBOTZX_MOVIE_UPDATE_CHANNEL_LNK

logger = logging.getLogger(__name__)

WATCH_TXT = '🎬 Wᴀᴛᴄʜ Nᴏᴡ'
DOWNLOAD_TXT = '📥 Dᴏᴡɴʟᴏᴀᴅ Nᴏᴡ'


def _url_ok() -> bool:
    """Telegram rejects URL buttons that are not public https links (e.g. localhost)."""
    try:
        u = urlparse(API_PUBLIC_URL or '')
        return u.scheme == 'https' and bool(u.hostname) and u.hostname not in ('localhost', '127.0.0.1', '0.0.0.0')
    except Exception:
        return False


def join_row():
    return [InlineKeyboardButton('📌 ᴊᴏɪɴ ᴜᴘᴅᴀᴛᴇꜱ ᴄʜᴀɴɴᴇʟ 📌', url=FTMBOTZX_MOVIE_UPDATE_CHANNEL_LNK)]


async def api_movie_id(file_id):
    """API movie id for a Telegram file_id (the file is added to the API database if it is not there yet)."""
    try:
        from database.api_db import api_db
        d = await api_db.movies.find_one({'file_id': file_id}, {'_id': 1})
        if d:
            return d['_id']
        from database.ia_filterdb import get_file_details
        det = await get_file_details(file_id)
        if det:
            f = det[0]
            mid, _ = await api_db.upsert_movie(file_id, f.file_name, f.caption, f.file_size, f.file_type,
                                               f.mime_type, enrich=False)
            return mid
    except Exception:
        logger.exception('api_movie_id failed for %s', file_id)
    return None


async def stream_rows(file_id):
    """[[Watch Now, Download Now]] (API gateway). Falls back to the old callback buttons, or to nothing."""
    if API_STREAM_BUTTONS and _url_ok():
        mid = await api_movie_id(file_id)
        if mid:
            base = API_PUBLIC_URL if API_PUBLIC_URL.endswith('/') else API_PUBLIC_URL + '/'
            return [[InlineKeyboardButton(WATCH_TXT, url=f'{base}w/{mid}'),
                     InlineKeyboardButton(DOWNLOAD_TXT, url=f'{base}d/{mid}')]]
    if STREAM_MODE:   # legacy: link is generated on tap
        return [[InlineKeyboardButton('🎬 ᴡᴀᴛᴄʜ ɴᴏᴡ', callback_data=f'stream_w:{file_id}'),
                 InlineKeyboardButton('🚀 ꜰᴀsᴛ ᴅᴏᴡɴʟᴏᴀᴅ', callback_data=f'stream_d:{file_id}')]]
    return []


async def build_file_buttons(file_id):
    """Full keyboard for a delivered file: Watch Now / Download Now + join-updates row."""
    return (await stream_rows(file_id)) + [join_row()]
