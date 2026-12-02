import logging
from struct import pack
import re
import base64
from pyrogram.file_id import FileId
from pymongo.errors import DuplicateKeyError
from umongo import Instance, Document, fields
from motor.motor_asyncio import AsyncIOMotorClient
from marshmallow.exceptions import ValidationError
from info import (
    CAPTION_LANGUAGES,
    DATABASE_URI,
    DATABASE_URI2,
    DATABASE_URI3,
    DATABASE_URI4,
    DATABASE_NAME,
    COLLECTION_NAME,
    USE_CAPTION_FILTER,
    MAX_B_TN,
    FTMBOTZX_MOVIE_UPDATE_CHANNEL,
    OWNERID,
)
from utils import get_settings, save_group_settings, temp, get_movie_update_status
from database.users_chats_db import add_name
from .Imdbposter import get_movie_details, fetch_image
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

# ---------------------------------------------------------
saveMedia = None
tempDict = {'indexDB': DATABASE_URI2 or DATABASE_URI}

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Primary DB (DB 1)
client = AsyncIOMotorClient(DATABASE_URI)
db = client[DATABASE_NAME]
instance = Instance.from_db(db)

@instance.register
class Media(Document):
    file_id = fields.StrField(attribute='_id')
    file_ref = fields.StrField(allow_none=True)
    file_name = fields.StrField(required=True)
    file_size = fields.IntField(required=True)
    file_type = fields.StrField(allow_none=True)
    mime_type = fields.StrField(allow_none=True)
    caption = fields.StrField(allow_none=True)

    class Meta:
        indexes = ('$file_name', )
        collection_name = COLLECTION_NAME


# Secondary DB (DB 2)
client2 = AsyncIOMotorClient(DATABASE_URI2)
db2 = client2[DATABASE_NAME]
instance2 = Instance.from_db(db2)

@instance2.register
class Media2(Document):
    file_id = fields.StrField(attribute='_id')
    file_ref = fields.StrField(allow_none=True)
    file_name = fields.StrField(required=True)
    file_size = fields.IntField(required=True)
    file_type = fields.StrField(allow_none=True)
    mime_type = fields.StrField(allow_none=True)
    caption = fields.StrField(allow_none=True)

    class Meta:
        indexes = ('$file_name', )
        collection_name = COLLECTION_NAME


# Third DB (DB 3)
client3 = AsyncIOMotorClient(DATABASE_URI3)
db3 = client3[DATABASE_NAME]
instance3 = Instance.from_db(db3)

@instance3.register
class Media3(Document):
    file_id = fields.StrField(attribute='_id')
    file_ref = fields.StrField(allow_none=True)
    file_name = fields.StrField(required=True)
    file_size = fields.IntField(required=True)
    file_type = fields.StrField(allow_none=True)
    mime_type = fields.StrField(allow_none=True)
    caption = fields.StrField(allow_none=True)

    class Meta:
        indexes = ('$file_name', )
        collection_name = COLLECTION_NAME


# Fourth DB (DB 4)
client4 = AsyncIOMotorClient(DATABASE_URI4)
db4 = client4[DATABASE_NAME]
instance4 = Instance.from_db(db4)

@instance4.register
class Media4(Document):
    file_id = fields.StrField(attribute='_id')
    file_ref = fields.StrField(allow_none=True)
    file_name = fields.StrField(required=True)
    file_size = fields.IntField(required=True)
    file_type = fields.StrField(allow_none=True)
    mime_type = fields.StrField(allow_none=True)
    caption = fields.StrField(allow_none=True)

    class Meta:
        indexes = ('$file_name', )
        collection_name = COLLECTION_NAME


# All active unique DBs in order (for search, duplicate checks, and auto-failover saving)
ALL_DB_PAIRS = []
_seen_uris = set()
for _uri, _db_obj, _model in (
    (DATABASE_URI, db, Media),
    (DATABASE_URI2, db2, Media2),
    (DATABASE_URI3, db3, Media3),
    (DATABASE_URI4, db4, Media4),
):
    if _uri and _uri not in _seen_uris:
        _seen_uris.add(_uri)
        ALL_DB_PAIRS.append((_uri, _db_obj, _model))

ALL_MEDIA_MODELS = [m for _, _, m in ALL_DB_PAIRS]


async def _pick_available_model():
    """Prefer DB 2 -> DB 3 -> DB 4 first so DB 1 stays free for users/chats, fallback to DB 1."""
    ordered_pairs = ALL_DB_PAIRS[1:] + ALL_DB_PAIRS[:1] if len(ALL_DB_PAIRS) > 1 else ALL_DB_PAIRS
    for _uri, _db_obj, _model in ordered_pairs:
        try:
            stats = await _db_obj.command("dbstats")
            used_mb = (stats.get("dataSize", 0) + stats.get("indexSize", 0)) / (1024 * 1024)
            if used_mb < 460:
                return _model
        except Exception:
            return _model
    return ALL_DB_PAIRS[-1][2]


async def choose_mediaDB():
    """Choose active DB model based on tempDict['indexDB'] or free storage."""
    global saveMedia
    uri = tempDict.get('indexDB')
    if uri == DATABASE_URI2:
        saveMedia = Media2
    elif uri == DATABASE_URI3:
        saveMedia = Media3
    elif uri == DATABASE_URI4:
        saveMedia = Media4
    elif uri == DATABASE_URI:
        saveMedia = Media
    else:
        saveMedia = await _pick_available_model()


async def send_msg(bot, filename, caption):
    try:
        filename = re.sub(r'\(\@\S+\)|\[\@\S+\]|\b@\S+|\bwww\.\S+', '', filename).strip()
        caption = re.sub(r'\(\@\S+\)|\[\@\S+\]|\b@\S+|\bwww\.\S+', '', caption).strip()

        year_match = re.search(r"\b(19|20)\d{2}\b", caption)
        if year_match:
            year = year_match.group(0)
        else:
            year = None
        pattern = r"(?i)(?:s|season)0*(\d{1,2})"
        season = re.search(pattern, caption)
        if not season:
            season = re.search(pattern, filename)
        if year:
            filename = filename[: filename.find(year) + 4]
        if not year:
            if season:
                season = season.group(1) if season else None
                filename = filename[: filename.find(season) + 1]
        qualities = ["ORG", "org", "hdcam", "HDCAM", "HQ", "hq", "HDRip", "hdrip", "camrip", "CAMRip", "hdtc", "predvd", "DVDscr", "dvdscr", "dvdrip", "dvdscr", "HDTC", "dvdscreen", "HDTS", "hdts"]
        quality = await get_qualities(caption.lower(), qualities) or "HDRip"
        language = ""
        possible_languages = CAPTION_LANGUAGES
        for lang in possible_languages:
            if lang.lower() in caption.lower():
                language += f"{lang}, "
        if not language:
            language = "Not idea 😄"
        else:
            language = language[:-2]
        filename = filename.replace('(', '').replace(')', '').replace('[', '').replace(']', '').replace('{', '').replace('}', '').replace(':', '').replace(';', '').replace("'", '').replace('-', '').replace('!', '')
        text = "#𝑵𝒆𝒘_𝑭𝒊𝒍𝒆_𝑨𝒅𝒅𝒆𝒅 ✅\n\n👷𝑵𝒂𝒎𝒆: `{}`\n\n🌳𝑸𝒖𝒂𝒍𝒊𝒕𝒚: {}\n\n🍁𝑨𝒖𝒅𝒊𝒐: {}"
        text = text.format(filename, quality, language)
        if await add_name(OWNERID, filename):
            imdb_task = get_movie_details(filename)
            imdb = await imdb_task
            resized_poster = None
            if imdb:
                poster_url = imdb.get('poster_url')
                if poster_url:
                    resized_poster_task = fetch_image(poster_url)
                    resized_poster = await resized_poster_task
            filenames = filename.replace(" ", '-')
            btn = [[InlineKeyboardButton('🌲 Get Files 🌲', url=f"https://telegram.me/{temp.U_NAME}?start=getfile-{filenames}")]]
            if resized_poster:
                await bot.send_photo(chat_id=FTMBOTZX_MOVIE_UPDATE_CHANNEL, photo=resized_poster, caption=text, reply_markup=InlineKeyboardMarkup(btn))
            else:
                await bot.send_message(chat_id=FTMBOTZX_MOVIE_UPDATE_CHANNEL, text=text, reply_markup=InlineKeyboardMarkup(btn))
    except Exception as e:
        logging.getLogger(__name__).exception(f"send_msg failed: {e}")


async def get_qualities(text, qualities: list):
    """Get all Quality from text"""
    quality = []
    for q in qualities:
        if q in text:
            quality.append(q)
    quality = ", ".join(quality)
    return quality[:-2] if quality.endswith(", ") else quality


def _caption_text(caption):
    """Accept str or pyrogram Str/caption objects safely."""
    if not caption:
        return None
    html_value = getattr(caption, 'html', None)
    return html_value if isinstance(html_value, str) else str(caption)


async def save_file(bot, media, notify=True):
    """Save file in database with automatic multi-DB space failover (DB2 -> DB3 -> DB4 -> DB1)."""
    file_id, file_ref = unpack_new_file_id(media.file_id)
    file_name = re.sub(r"(_|\-|\.|\+)", " ", str(media.file_name))
    try:
        # Check for duplicates across all configured databases
        for idx, model_cls in enumerate(ALL_MEDIA_MODELS, start=1):
            if await model_cls.count_documents({'file_id': file_id}, limit=1):
                logger.warning(f'{getattr(media, "file_name", "NO_FILE")} is already saved in DB {idx} !')
                return False, 0

        try:
            from database.api_db import api_db
            if await api_db.is_duplicate(
                file_id,
                file_name,
                _caption_text(getattr(media, 'caption', None)),
                media.file_size,
                getattr(media, 'file_unique_id', None),
            ):
                logger.info(f'DUPLICATE skipped: {file_name}')
                return False, 0
        except Exception as e:
            logger.warning(f'duplicate pre-check failed: {e}')

        target_model = await _pick_available_model()
        file = target_model(
            file_id=file_id,
            file_ref=file_ref,
            file_name=file_name,
            file_size=media.file_size,
            file_type=media.file_type,
            mime_type=media.mime_type,
            caption=_caption_text(getattr(media, 'caption', None)),
        )
    except ValidationError:
        logger.exception('Error occurred while saving file in database')
        return False, 2
    else:
        try:
            await file.commit()
        except DuplicateKeyError:
            logger.warning(f'{getattr(media, "file_name", "NO_FILE")} is already saved in database')
            return False, 0
        except Exception as commit_err:
            # If current DB hit quota/write error, try remaining DBs automatically
            saved = False
            ordered_models = ALL_MEDIA_MODELS[1:] + ALL_MEDIA_MODELS[:1] if len(ALL_MEDIA_MODELS) > 1 else ALL_MEDIA_MODELS
            for fallback_model in ordered_models:
                if fallback_model is target_model:
                    continue
                try:
                    file = fallback_model(
                        file_id=file_id,
                        file_ref=file_ref,
                        file_name=file_name,
                        file_size=media.file_size,
                        file_type=media.file_type,
                        mime_type=media.mime_type,
                        caption=_caption_text(getattr(media, 'caption', None)),
                    )
                    await file.commit()
                    saved = True
                    break
                except Exception:
                    continue
            if not saved:
                logger.error(f'All DBs failed to save {file_name}: {commit_err}')
                return False, 2

        logger.info(f'{getattr(media, "file_name", "NO_FILE")} is saved to database')
        try:
            from database.api_db import api_db
            await api_db.upsert_from_file(file, unique_id=getattr(media, 'file_unique_id', None))
        except Exception as e:
            logger.warning(f'API movie save failed: {e}')

        if not notify:
            return True, 1
        bot_id = bot.me.id
        try:
            status = await get_movie_update_status(bot_id)
            if status:
                logger.info(f"Movie update notifications are enabled for bot {bot_id}.")
                await send_msg(bot, file.file_name, file.caption)
            else:
                logger.info(f"Movie update notifications are disabled for bot {bot_id}.")
        except Exception as e:
            logger.error(f"Failed to fetch movie update notification status for bot {bot_id}: {e}")
        return True, 1


async def get_search_results(chat_id, query, file_type=None, max_results=10, offset=0, filter=False):
    """For given query return (results, next_offset, total_results) across all 4 DBs."""
    if chat_id is not None:
        settings = await get_settings(int(chat_id))
        try:
            if settings['max_btn']:
                max_results = 10
            else:
                max_results = int(MAX_B_TN)
        except KeyError:
            await save_group_settings(int(chat_id), 'max_btn', False)
            settings = await get_settings(int(chat_id))
            if settings['max_btn']:
                max_results = 10
            else:
                max_results = int(MAX_B_TN)
    query = query.strip()
    if not query:
        raw_pattern = '.'
    elif ' ' not in query:
        raw_pattern = r'(\b|[\.\+\-_])' + query + r'(\b|[\.\+\-_])'
    else:
        raw_pattern = query.replace(' ', r'.*[\s\.\+\-_()]')

    try:
        regex = re.compile(raw_pattern, flags=re.IGNORECASE)
    except Exception:
        return [], '', 0

    if USE_CAPTION_FILTER:
        search_filter = {'$or': [{'file_name': regex}, {'caption': regex}]}
    else:
        search_filter = {'file_name': regex}

    if file_type:
        search_filter['file_type'] = file_type

    all_files = []
    for model_cls in ALL_MEDIA_MODELS:
        cursor = model_cls.find(search_filter)
        cursor.sort('$natural', -1)
        all_files.extend(await cursor.to_list(length=None))

    seen_file_ids = set()
    unique_files = []
    for file in all_files:
        if file.file_id not in seen_file_ids:
            seen_file_ids.add(file.file_id)
            unique_files.append(file)

    total_results = len(unique_files)

    if max_results % 2 != 0:
        logger.info(f"Since max_results is an odd number ({max_results}), bot will use {max_results+1} as max_results to make it even.")
        max_results += 1

    start_idx = offset
    end_idx = offset + max_results
    files = unique_files[start_idx:end_idx]
    next_offset = end_idx if end_idx < total_results else ''

    return files, next_offset, total_results


async def get_bad_files(query, file_type=None, filter=False):
    """For given query return (files, total_results) across all 4 DBs."""
    query = query.strip()
    if not query:
        raw_pattern = '.'
    elif ' ' not in query:
        raw_pattern = r'(\b|[\.\+\-_])' + query + r'(\b|[\.\+\-_])'
    else:
        raw_pattern = query.replace(' ', r'.*[\s\.\+\-_()]')

    try:
        regex = re.compile(raw_pattern, flags=re.IGNORECASE)
    except Exception:
        return [], 0

    if USE_CAPTION_FILTER:
        search_filter = {'$or': [{'file_name': regex}, {'caption': regex}]}
    else:
        search_filter = {'file_name': regex}

    if file_type:
        search_filter['file_type'] = file_type

    files = []
    for model_cls in reversed(ALL_MEDIA_MODELS):
        cursor = model_cls.find(search_filter)
        cursor.sort('$natural', -1)
        files.extend(await cursor.to_list(length=(await model_cls.count_documents(search_filter))))

    return files, len(files)


async def get_file_details(query):
    search_filter = {'file_id': query}
    for model_cls in ALL_MEDIA_MODELS:
        cursor = model_cls.find(search_filter)
        filedetails = await cursor.to_list(length=1)
        if filedetails:
            return filedetails
    return []


def encode_file_id(s: bytes) -> str:
    r = b""
    n = 0

    for i in s + bytes([22]) + bytes([4]):
        if i == 0:
            n += 1
        else:
            if n:
                r += b"\x00" + bytes([n])
                n = 0

            r += bytes([i])

    return base64.urlsafe_b64encode(r).decode().rstrip("=")


def encode_file_ref(file_ref: bytes) -> str:
    return base64.urlsafe_b64encode(file_ref).decode().rstrip("=")


def unpack_new_file_id(new_file_id):
    """Return file_id, file_ref"""
    decoded = FileId.decode(new_file_id)
    file_id = encode_file_id(
        pack(
            "<iiqq",
            int(decoded.file_type),
            decoded.dc_id,
            decoded.media_id,
            decoded.access_hash,
        )
    )
    file_ref = encode_file_ref(decoded.file_reference)
    return file_id, file_ref
