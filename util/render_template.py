#Thanks @DeletedFromEarth for helping in this journey 

import jinja2
from info import *
from ftmbotzx_botz import ftmbotzxBot
from util.human_readable import humanbytes
from util.file_properties import get_file_ids
from server.exceptions import InvalidHash
import urllib.parse
import logging
import aiohttp


async def render_page(id, secure_hash, src=None):
    file = await ftmbotzxBot.get_messages(int(LOG_CHANNEL), int(id))
    file_data = await get_file_ids(ftmbotzxBot, int(LOG_CHANNEL), int(id))
    if file_data.unique_id[:6] != secure_hash:
        logging.debug(f"link hash: {secure_hash} - {file_data.unique_id[:6]}")
        logging.debug(f"Invalid hash for message with - ID {id}")
        raise InvalidHash

    src = urllib.parse.urljoin(
        URL,
        f"{id}/{urllib.parse.quote_plus(file_data.file_name)}?hash={secure_hash}",
    )

    tag = file_data.mime_type.split("/")[0].strip()
    file_size = humanbytes(file_data.file_size)
    if tag in ["video", "audio"]:
        template_file = "template/req.html"
    else:
        template_file = "template/dl.html"
        async with aiohttp.ClientSession() as s:
            async with s.get(src) as u:
                file_size = humanbytes(int(u.headers.get("Content-Length")))

    with open(template_file, encoding="utf-8") as f:
        template = jinja2.Template(f.read(), autoescape=True)

    file_name = file_data.file_name.replace("_", " ")
    meta = await _poster_meta(id, file_data.file_name) if tag == "video" else {}

    import re as _re
    aac_url = urllib.parse.urljoin(URL, f"aac/{id}/{urllib.parse.quote_plus(file_data.file_name)}?hash={secure_hash}")
    # file names that normally carry audio a browser cannot decode (E-AC-3/DDP, AC-3, DTS, TrueHD, Atmos)
    audio_hint = bool(_re.search(r"(?i)(ddp|dd\+|eac3|e-ac-3|\bdd[\s._-]?[257]|\bac3\b|dts|truehd|atmos)", file_data.file_name or ""))

    return template.render(
        aac_enabled=bool(AAC_MODE) and tag == "video",
        aac_url=aac_url,
        audio_hint=audio_hint,
        file_name=file_name,
        file_url=src,
        file_size=file_size,
        file_unique_id=file_data.unique_id,
        poster=meta.get("poster"),
        backdrop=meta.get("backdrop"),
        movie_title=meta.get("title") or file_name,
        movie_year=meta.get("year"),
        movie_rating=meta.get("rating"),
        movie_overview=meta.get("overview"),
    )


async def _poster_meta(msg_id, raw_name):
    """TMDB artwork for the watch page: from the API collection (stream_msg_id), else a live TMDB match."""
    try:
        from database.api_db import api_db
        m = await api_db.movies.find_one({"stream_msg_id": int(msg_id)})
        if m and m.get("poster"):
            return {"poster": m["poster"], "backdrop": m.get("backdrop"), "title": m.get("name"),
                    "year": m.get("year"), "rating": m.get("rating"), "overview": m.get("overview")}
        from util.movie_display import clean_title
        from util.tmdb_meta import get_meta
        title, year = clean_title(raw_name or "")
        meta = await get_meta(title, year, raw_name)
        if meta:
            return {"poster": meta.get("poster"), "backdrop": meta.get("backdrop"), "title": meta.get("tmdb_title"),
                    "year": meta.get("tmdb_year"), "rating": meta.get("rating"), "overview": meta.get("overview")}
    except Exception as e:
        logging.warning("poster lookup failed: %s", e)
    return {}
