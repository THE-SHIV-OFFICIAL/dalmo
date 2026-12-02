from pyrogram import Client, filters
from info import CHANNELS
from database.ia_filterdb import save_file
from util.fast_index import extract_media
from util.autoindex import autoindex

media_filter = filters.document | filters.video | filters.audio


async def _allowed_dest(_, __, message):
    if not message.chat:
        return False
    cid = message.chat.id
    if cid in CHANNELS or str(cid) in [str(c) for c in CHANNELS]:
        return True
    if message.chat.username and message.chat.username in CHANNELS:
        return True
    return cid in autoindex.all_destinations()


@Client.on_message(filters.create(_allowed_dest) & media_filter)
async def media(bot, message):
    """Media Handler - instant, no download/upload."""
    extracted = extract_media(message)
    if extracted is None:
        return
    await save_file(bot, extracted)
