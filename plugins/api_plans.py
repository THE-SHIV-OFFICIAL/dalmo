"""
Movie API key shop (replaces the old "Earn Money" feature).

User flow   : /buyapi (or the "Buy API Key" button) -> choose plan -> pay via UPI gateway ->
              key is delivered in PM automatically -> sale is posted in the sales logger channel.
Renewal     : the SAME key works again as soon as a renewal is paid (Beta / Business buttons are shown).
Owner power : /giveapi, /revokeapi, /apiinfo, /apiusers, /apisales, /syncapi
"""
import asyncio
import html
import logging
from datetime import timedelta

import pytz
from pyrogram import Client, filters, enums
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from database.api_db import api_db, utcnow
from database.ia_filterdb import Media, Media2
from info import (API_OWNERS, API_PLANS, API_PUBLIC_URL, OWNERID, PAYMENT_API_KEY, PAYMENT_BASE_URL,
                  PAYMENT_CUSTOMER_EMAIL, PAYMENT_ORDER_TTL, SALES_BOT_USERNAME, SALES_BUTTON_TEXT,
                  SALES_FOOTER, SALES_LOG_CHANNEL)
from util.payment_gateway import PaymentError, create_payment, get_payment_status
from utils import temp

logger = logging.getLogger(__name__)
IST = pytz.timezone('Asia/Kolkata')
HTML = enums.ParseMode.HTML
OWNER_FILTER = filters.user(API_OWNERS)


# ----------------------------------------------------------------- helpers
def ist(dt):
    return pytz.utc.localize(dt).astimezone(IST).strftime('%d %b %Y, %I:%M %p IST') if dt else '—'


def esc(v):
    return html.escape(str(v if v is not None else ''))


def money(v):
    v = float(v)
    return f'{v:.2f}'.rstrip('0').rstrip('.')


def site_url():
    return f'{API_PUBLIC_URL}site'


def _lim(n):
    return 'Unlimited ♾️' if not n else f'{n:,}'


def plan_line(key):
    p = API_PLANS[key]
    return (f"{p['emoji']} <b>{p['name']}</b> — ₹{p['price']} / {p['months']} months\n"
            f"     ├ {_lim(p['daily_limit'])} requests per day\n"
            f"     └ search + movie list (name, year, id) + play/stream link")


def plans_text():
    return ("<b>🔑 MOVIE API KEY</b>\n\n"
            "Use our movie database on your own <b>website, bot or app</b>. Every movie comes with its "
            "<b>name, year, id and TMDB poster</b>, and it can be <b>played</b> right on your website.\n\n"
            f"{plan_line('beta')}\n\n{plan_line('business')}\n\n"
            "💳 Pay by UPI (GPay / PhonePe / Paytm / FamPay). As soon as the payment is confirmed, "
            "<b>your key is sent to you here automatically</b>.\n"
            f"🌐 Docs, live player and key status: {site_url()}")


def plans_markup():
    rows = [[InlineKeyboardButton(f"{API_PLANS[k]['emoji']} {API_PLANS[k]['name']} — ₹{API_PLANS[k]['price']} / "
                                  f"{API_PLANS[k]['months']} months", callback_data=f'apiplan#{k}')]
            for k in API_PLANS]
    rows.append([InlineKeyboardButton('🔑 My API Key', callback_data='apimykey'),
                 InlineKeyboardButton('🌐 Docs & Player', url=site_url())])
    rows.append([InlineKeyboardButton('⇋ ʙᴀᴄᴋ ᴛᴏ ʜᴏᴍᴇ ⇋', callback_data='start')])
    return InlineKeyboardMarkup(rows)


def plan_buttons():
    """One button per plan (Beta Plan / Business Plan) - used under every renewal message."""
    return [[InlineKeyboardButton(f"{API_PLANS[k]['emoji']} {API_PLANS[k]['name']} — ₹{API_PLANS[k]['price']} / "
                                  f"{API_PLANS[k]['months']} months", callback_data=f'apiplan#{k}')]
            for k in API_PLANS]


def renew_markup(with_new_key=False):
    rows = plan_buttons()
    if with_new_key:
        rows.append([InlineKeyboardButton('♻️ Generate New Key', callback_data='apinewkey')])
    rows.append([InlineKeyboardButton('🌐 Check Key Status', url=site_url() + '#status')])
    return InlineKeyboardMarkup(rows)


async def send_plans(client, message):
    return await message.reply_text(plans_text(), reply_markup=plans_markup(), parse_mode=HTML,
                                    disable_web_page_preview=True)


def abs_url(u):
    if not u:
        return None
    return u if u.startswith('http') else f"{PAYMENT_BASE_URL}/{u.lstrip('/')}"


async def safe_send(client, chat_id, text, **kw):
    try:
        return await client.send_message(chat_id, text, parse_mode=HTML, disable_web_page_preview=True, **kw)
    except Exception as e:
        logger.warning('send_message to %s failed: %s', chat_id, e)
        return None


def key_card(raw, doc, renewal):
    p = API_PLANS[doc['plan']]
    head = '✅ <b>Payment received — plan renewed!</b>' if renewal else '✅ <b>Payment received — API key ready!</b>'
    if raw:
        key_part = (f'\n🔑 <b>Your API Key</b> <i>({"same key as before, your validity has been extended" if renewal else "copy it and keep it safe"})</i>\n'
                    f'<code>{esc(raw)}</code>\n')
    else:  # old key created before encrypted storage
        key_part = (f'\n🔑 Your existing key keeps working (SHIV••••••••{esc(doc.get("hint"))}MOVIE).\n'
                    'To see the full key, use /myapi → Generate New Key.\n')
    return (f"{head}\n{key_part}\n"
            f"📦 Plan: {p['emoji']} <b>{p['name']}</b>\n"
            f"📅 Valid till: <b>{ist(doc['expires_at'])}</b>\n"
            f"⚡ Limit: <b>{_lim(p['daily_limit'])}</b> requests / day\n\n"
            f"🌐 <b>API URL:</b> <code>{API_PUBLIC_URL}api/v1</code>\n\n"
            "<b>Quick start</b>\n"
            f"<code>curl -H \"X-API-Key: YOUR_KEY\" \"{API_PUBLIC_URL}api/v1/movies?q=pushpa\"</code>\n\n"
            f"🌐 Docs, player and key status: {site_url()}\n"
            "Lost your key? Use /myapi → Generate New Key.")


async def sales_log(client, text):
    """Detailed alert (failures etc.) -> sales channel + owner PM."""
    await safe_send(client, SALES_LOG_CHANNEL, text)
    if OWNERID and OWNERID != SALES_LOG_CHANNEL:
        await safe_send(client, OWNERID, text)  # owner ko direct notification bhi


def sale_post_text(plan_key):
    """Public sales post in the 'New API Purchase!' style (user id hidden)."""
    p = API_PLANS[plan_key]
    when = pytz.utc.localize(utcnow()).astimezone(IST).strftime('%d %b %Y %I:%M %p IST')
    return ('<blockquote>🛍 <b>New API Purchase!</b>\n\n'
            '🆔 ID: <code>**********</code>\n'
            f'💰 Product: {esc("MOVIE API - " + p["name"].upper())}\n'
            '🔢 Quantity: 1\n'
            f'📅 Time: {when}</blockquote>\n\n'
            f'• {esc(SALES_FOOTER)}')


def sale_post_markup():
    return InlineKeyboardMarkup([[InlineKeyboardButton(SALES_BUTTON_TEXT, url=f'https://t.me/{SALES_BOT_USERNAME}')]])


def owner_mention():
    return f'<a href="tg://user?id={OWNERID}">Owner</a>'


# ------------------------------------------------------------- fulfilment
async def fulfill_order(client, order):
    """Called once an order is verified PAID by the gateway. Safe to call many times (atomic claim)."""
    claimed = await api_db.claim_paid(order['order_id'])
    if not claimed:
        return False
    uid, plan_key = order['user_id'], order['plan']
    p = API_PLANS[plan_key]
    try:
        raw, doc, renewal = await api_db.grant(uid, plan_key, username=order.get('username'),
                                               granted_by='purchase', order_id=order['order_id'])
    except Exception as e:
        logger.exception('grant failed after payment %s', order['order_id'])
        await api_db.set_order(order['order_id'], status='PAID_UNFULFILLED', error=str(e))
        await sales_log(client, f"🚨 <b>#API_SALE_FAILED</b>\nUser <code>{uid}</code> paid for the {p['name']} "
                                f"(order <code>{esc(order['order_id'])}</code>) but the key could not be created.\n"
                                f"Fix manually: <code>/giveapi {uid} {plan_key}</code>")
        return False

    # delete the QR/payment message, send the key
    try:
        if order.get('message_id'):
            await client.delete_messages(order['chat_id'], order['message_id'])
    except Exception:
        pass
    await safe_send(client, uid, key_card(raw, doc, renewal),
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('🌐 Docs & Player', url=site_url()),
                                                        InlineKeyboardButton('📊 Key Status', url=site_url() + '#status')]]))

    # 1) public sales channel: screenshot style, no user details
    await safe_send(client, SALES_LOG_CHANNEL, sale_post_text(plan_key), reply_markup=sale_post_markup())

    # 2) owner PM: full details (user, order id, revoke command)
    mention = f'<a href="tg://user?id={uid}">{esc(order.get("name") or uid)}</a>'
    uname = f"@{esc(order['username'])}" if order.get('username') else '—'
    if OWNERID:
        await safe_send(client, OWNERID, (
            "💰 <b>#New_API_Sale</b>\n\n"
            f"👤 User: {mention}\n🆔 User ID: <code>{uid}</code>\n🔗 Username: {uname}\n"
            f"📦 Plan: {p['emoji']} <b>{p['name']}</b> ({p['months']} months)\n"
            f"💵 Paid: <b>₹{money(order.get('pay_amount') or p['price'])}</b> (plan price ₹{p['price']})\n"
            f"🧾 Order ID: <code>{esc(order['order_id'])}</code>\n"
            f"🔁 Type: {'Renewal' if renewal else 'New key'}\n"
            f"📅 Valid till: {ist(doc['expires_at'])}\n"
            f"⏰ Time: {ist(utcnow())}\n\n"
            f"To remove: <code>/revokeapi {uid}</code>"))
    return True


async def expire_order(client, order, reason_text='⌛ Your payment order has expired. Choose a plan below to create a new order.'):
    closed = await api_db.close_if_pending(order['order_id'], 'EXPIRED')
    if closed:
        try:
            if order.get('message_id'):
                await client.delete_messages(order['chat_id'], order['message_id'])
        except Exception:
            pass
        await safe_send(client, order['user_id'], reason_text, reply_markup=InlineKeyboardMarkup(plan_buttons()))


# ------------------------------------------------------------ user commands
@Client.on_message(filters.command(['buyapi', 'plan', 'plans', 'api']) & filters.incoming)
async def buyapi_cmd(client, message):
    if message.chat.type != enums.ChatType.PRIVATE:
        return await message.reply_text(
            '🔑 Open the bot in private chat to buy an API key 👇',
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                '🔑 Buy API Key', url=f'https://t.me/{temp.U_NAME}?start=buyapi')]]))
    await send_plans(client, message)


async def myapi_text(user_id):
    doc = await api_db.get_by_user(user_id)
    if not doc:
        return None, None
    now = utcnow()
    active = doc['status'] == 'active' and doc['expires_at'] > now
    state = '🟢 Active' if active else ('🔴 Revoked' if doc['status'] == 'revoked' else '🟠 Expired')
    p = API_PLANS.get(doc['plan'], {'name': doc['plan'], 'emoji': '🔑'})
    used = doc.get('usage_count', 0) if doc.get('usage_date') == now.strftime('%Y-%m-%d') else 0
    left_days = max((doc['expires_at'] - now).days, 0) if active else 0
    text = ("<b>🔑 MY API KEY</b>\n\n"
            f"Status: {state}\nKey: <code>SHIV••••••••{esc(doc.get('hint'))}MOVIE</code>\n"
            f"Plan: {p['emoji']} <b>{p['name']}</b>\n"
            f"Valid till: <b>{ist(doc['expires_at'])}</b>" + (f" ({left_days} days left)" if active else '') + "\n"
            f"Used today: <b>{used:,} / {_lim(p.get('daily_limit'))}</b>\n"
            f"Total requests: <b>{doc.get('total_requests', 0):,}</b>\n"
            f"🌐 API URL: <code>{API_PUBLIC_URL}api/v1</code>")
    if doc['status'] == 'revoked':
        text += '\n\n🚫 This key was removed. Pick a plan below to get a new key.'
    elif not active:
        text += ('\n\n⌛ <b>Your key has expired.</b> Renew with a plan below — '
                 '<b>the same key starts working again</b> as soon as the payment is confirmed.')
    else:
        text += '\n\n💳 Want more time? Renew any time — the validity is added on top of what you have left.'
    return text, renew_markup(with_new_key=(doc['status'] == 'active'))


@Client.on_message(filters.command('myapi') & filters.private & filters.incoming)
async def myapi_cmd(client, message):
    text, markup = await myapi_text(message.from_user.id)
    if not text:
        return await message.reply_text('You do not have an API key yet. Choose a plan below 👇',
                                        reply_markup=plans_markup())
    await message.reply_text(text, reply_markup=markup, parse_mode=HTML)


# ---------------------------------------------------------------- callbacks
@Client.on_callback_query(filters.regex(r'^(buy_api$|apiplan#|apichk#|apicancel#|apinewkey|apimykey$)'), group=-5)
async def api_callbacks(client, query):
    try:
        await _api_callbacks(client, query)
    except Exception:
        logger.exception('api callback failed: %s', query.data)
        try:
            await query.answer('Something went wrong. Please try again in a moment.', show_alert=True)
        except Exception:
            pass
    query.stop_propagation()  # pmfilter ka catch-all callback ab nahi chalega


async def _api_callbacks(client, query):
    data, user = query.data, query.from_user

    if data == 'buy_api':
        await query.answer()
        try:
            await query.message.edit_text(plans_text(), reply_markup=plans_markup(), parse_mode=HTML,
                                          disable_web_page_preview=True)
        except Exception:  # message is a photo (start menu) -> edit caption
            await query.message.edit_caption(plans_text(), reply_markup=plans_markup(), parse_mode=HTML)
        return

    if data == 'apimykey':
        text, markup = await myapi_text(user.id)
        if not text:
            return await query.answer('You do not have an API key yet. Choose a plan 👆', show_alert=True)
        await query.answer()
        try:
            await query.message.edit_text(text, reply_markup=markup, parse_mode=HTML)
        except Exception:
            await query.message.edit_caption(text, reply_markup=markup, parse_mode=HTML)
        return

    if data.startswith('apiplan#'):
        plan_key = data.split('#', 1)[1]
        if plan_key not in API_PLANS:
            return await query.answer('Invalid plan', show_alert=True)
        if not PAYMENT_API_KEY:
            return await query.answer('The payment gateway is not set up yet. Please contact the owner.', show_alert=True)
        p = API_PLANS[plan_key]
        await query.answer('⏳ Creating your payment…')

        # same user + same plan ka pending order ho to naya mat banao
        existing = await api_db.orders.find_one({'user_id': user.id, 'plan': plan_key, 'status': 'PENDING',
                                                 'created_at': {'$gte': utcnow() - timedelta(seconds=PAYMENT_ORDER_TTL)}})
        if existing:
            order = existing
            try:
                if order.get('message_id'):
                    await client.delete_messages(order['chat_id'], order['message_id'])
            except Exception:
                pass
        else:
            email = PAYMENT_CUSTOMER_EMAIL or f'tg{user.id}@example.com'
            try:
                pay = await create_payment(p['price'], email, f"Movie API {p['name']} - TG {user.id}")
            except PaymentError as e:
                logger.error('create_payment failed: %s', e)
                return await client.send_message(user.id, f'❌ Could not create the payment: <code>{esc(e)}</code>\n'
                                                          'Please try again later or tell the owner.', parse_mode=HTML)
            order = await api_db.create_order(
                order_id=str(pay['orderId']), user_id=user.id, username=user.username,
                name=user.first_name, plan=plan_key, price=p['price'],
                pay_amount=float(pay.get('payAmount') or p['price']), pay_url=abs_url(pay.get('payUrl')),
                qr_url=abs_url(pay.get('qrImageUrl')), upi_uri=pay.get('upiUri'), chat_id=user.id)

        caption = (f"<b>💳 PAY NOW — {p['emoji']} {p['name']}</b>\n\n"
                   f"💰 Exact amount: <b>₹{money(order['pay_amount'])}</b>\n"
                   "<i>(Pay exactly this amount — payments are matched automatically by the paise)</i>\n\n"
                   f"1️⃣ Scan the QR or tap <b>Pay Now</b>\n"
                   f"2️⃣ Your key arrives <b>automatically</b> once the payment is confirmed\n"
                   f"⏳ Please pay within {PAYMENT_ORDER_TTL // 60} minutes\n\n"
                   f"🧾 Order: <code>{esc(order['order_id'])}</code>")
        rows = []
        if order.get('pay_url'):
            rows.append([InlineKeyboardButton('💳 Pay Now', url=order['pay_url'])])
        rows.append([InlineKeyboardButton('✅ I have paid (Check)', callback_data=f"apichk#{order['order_id']}")])
        rows.append([InlineKeyboardButton('❌ Cancel', callback_data=f"apicancel#{order['order_id']}")])
        markup = InlineKeyboardMarkup(rows)

        sent = None
        if order.get('qr_url'):
            try:
                sent = await client.send_photo(user.id, order['qr_url'], caption=caption, reply_markup=markup,
                                               parse_mode=HTML)
            except Exception as e:
                logger.warning('QR photo send failed: %s', e)
        if sent is None:
            sent = await client.send_message(user.id, caption, reply_markup=markup, parse_mode=HTML,
                                             disable_web_page_preview=True)
        await api_db.set_order(order['order_id'], message_id=sent.id, chat_id=user.id)
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    if data.startswith('apichk#') or data.startswith('apicancel#'):
        action, order_id = data.split('#', 1)
        order = await api_db.get_order(order_id)
        if not order or order['user_id'] != user.id:
            return await query.answer('This order is not yours or was not found.', show_alert=True)
        if action == 'apicancel':
            if await api_db.close_if_pending(order_id, 'CANCELLED'):
                await query.answer('Order cancelled.')
                try:
                    await query.message.delete()
                except Exception:
                    pass
            else:
                await query.answer('This order can no longer be cancelled.', show_alert=True)
            return
        if order['status'] in ('PAID', 'PAID_UNFULFILLED'):
            return await query.answer('✅ Payment already received — your key has been sent.', show_alert=True)
        if order['status'] != 'PENDING':
            return await query.answer('This order is closed. Create a new one with /buyapi', show_alert=True)
        status = await get_payment_status(order_id)
        if status == 'PAID':
            await query.answer('✅ Payment received! Sending your key…', show_alert=True)
            await fulfill_order(client, order)
        elif status == 'EXPIRED':
            await query.answer('This order has expired.', show_alert=True)
            await expire_order(client, order)
        else:
            await query.answer('⏳ Payment not received yet. Check again 1-2 minutes after paying.',
                               show_alert=True)
        return

    if data == 'apinewkey':
        await query.answer()
        await query.message.reply_text(
            '⚠️ Creating a new key will <b>disable your old key immediately</b>. Continue?', parse_mode=HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('✅ Yes, new key', callback_data='apinewkey_yes'),
                                                InlineKeyboardButton('❌ No', callback_data='apinewkey_no')]]))
        return

    if data == 'apinewkey_yes':
        raw = await api_db.regenerate(user.id)
        if not raw:
            return await query.answer('No active key found.', show_alert=True)
        await query.answer()
        await query.message.edit_text(f'♻️ <b>Your new API key</b>\n<code>{esc(raw)}</code>\n\n🌐 API URL: <code>{API_PUBLIC_URL}api/v1</code>\n\nThe old key has been disabled.',
                                      parse_mode=HTML)
        return

    if data == 'apinewkey_no':
        await query.answer('Cancelled')
        await query.message.delete()


# ---------------------------------------------------------------- owner tools
def _owner_help():
    return ("<b>👑 API OWNER COMMANDS</b>\n\n"
            "<code>/giveapi USER_ID beta|business [days]</code> — give a plan (time is added if already active)\n"
            "<code>/revokeapi USER_ID [reason]</code> — remove a key / plan\n"
            "<code>/apiinfo USER_ID</code> — details of a user's key\n"
            "<code>/apiusers [page]</code> — list all keys\n"
            "<code>/apisales</code> — sales + revenue\n"
            "<code>/syncapi</code> — sync every movie into the API database\n\n"
            f"🖥 Admin panel (upload videos): <code>{API_PUBLIC_URL}admin</code>")


@Client.on_message(filters.command('apihelp') & OWNER_FILTER)
async def apihelp_cmd(client, message):
    await message.reply_text(_owner_help(), parse_mode=HTML)


@Client.on_message(filters.command('giveapi') & OWNER_FILTER)
async def giveapi_cmd(client, message):
    args = message.command[1:]
    if len(args) < 2 or not args[0].lstrip('-').isdigit() or args[1].lower() not in API_PLANS:
        return await message.reply_text('Usage: <code>/giveapi USER_ID beta|business [days]</code>', parse_mode=HTML)
    uid, plan_key = int(args[0]), args[1].lower()
    days = int(args[2]) if len(args) > 2 and args[2].isdigit() else None
    name = username = None
    try:
        u = await client.get_users(uid)
        name, username = u.first_name, u.username
    except Exception:
        pass
    raw, doc, renewal = await api_db.grant(uid, plan_key, days=days, username=username,
                                           granted_by=f'owner:{message.from_user.id}')
    p = API_PLANS[plan_key]
    sent = await safe_send(client, uid, key_card(raw, doc, renewal).replace('Payment received', 'Plan activated'))
    await message.reply_text(
        f"✅ {p['emoji']} <b>{p['name']}</b> de diya → <code>{uid}</code>\n"
        f"Valid till: {ist(doc['expires_at'])}\n"
        + ('(The user already had a key — time was added)\n' if renewal else '')
        + (f'Key: <code>{esc(raw)}</code>\n' if raw else '')
        + ('' if sent else '\n⚠️ Could not message the user (they have not started the bot). Send the key above manually.'),
        parse_mode=HTML)
    await safe_send(client, SALES_LOG_CHANNEL,
                    f"🎁 <b>#API_Granted_By_Owner</b>\nUser: <a href=\"tg://user?id={uid}\">{esc(name or uid)}</a> "
                    f"(<code>{uid}</code>)\nPlan: {p['emoji']} {p['name']}\nValid till: {ist(doc['expires_at'])}\n"
                    f"By: <code>{message.from_user.id}</code>")


@Client.on_message(filters.command('revokeapi') & OWNER_FILTER)
async def revokeapi_cmd(client, message):
    args = message.command[1:]
    if not args or not args[0].lstrip('-').isdigit():
        return await message.reply_text('Usage: <code>/revokeapi USER_ID [reason]</code>', parse_mode=HTML)
    uid = int(args[0])
    reason = ' '.join(args[1:]) or 'owner action'
    n = await api_db.revoke(uid, reason)
    if not n:
        return await message.reply_text('No key found for this user.')
    await message.reply_text(f'🗑️ API key of <code>{uid}</code> has been removed.', parse_mode=HTML)
    await safe_send(client, uid, f'🚫 Your API key has been disabled.\nReason: {esc(reason)}',
                    reply_markup=InlineKeyboardMarkup(plan_buttons()))
    await safe_send(client, SALES_LOG_CHANNEL,
                    f"🚫 <b>#API_Revoked</b>\nUser: <code>{uid}</code>\nReason: {esc(reason)}\nBy: <code>{message.from_user.id}</code>")


@Client.on_message(filters.command('apiinfo') & OWNER_FILTER)
async def apiinfo_cmd(client, message):
    args = message.command[1:]
    if not args or not args[0].lstrip('-').isdigit():
        return await message.reply_text('Usage: <code>/apiinfo USER_ID</code>', parse_mode=HTML)
    text, _ = await myapi_text(int(args[0]))
    await message.reply_text(text or 'This user has no key.', parse_mode=HTML)


@Client.on_message(filters.command('apiusers') & OWNER_FILTER)
async def apiusers_cmd(client, message):
    page = int(message.command[1]) if len(message.command) > 1 and message.command[1].isdigit() else 1
    docs, total = await api_db.list_keys(page)
    if not docs:
        return await message.reply_text('No keys found.')
    now, lines = utcnow(), []
    for d in docs:
        live = d['status'] == 'active' and d['expires_at'] > now
        lines.append(f"{'🟢' if live else '🔴'} <code>{d['user_id']}</code> {API_PLANS.get(d['plan'], {}).get('emoji', '')}"
                     f"{esc(d['plan'])} • till {d['expires_at'].strftime('%d %b %y')} • {d.get('total_requests', 0):,} req")
    await message.reply_text(f'<b>🔑 API USERS</b> ({total}) — page {page}\n\n' + '\n'.join(lines), parse_mode=HTML)


@Client.on_message(filters.command('apisales') & OWNER_FILTER)
async def apisales_cmd(client, message):
    summary = await api_db.sales_summary()
    counts = await api_db.counts()
    recent = await api_db.recent_sales(10)
    total_amt = sum(s.get('amount', 0) for s in summary)
    lines = [f"{API_PLANS.get(s['_id'], {}).get('emoji', '')} {esc(s['_id'])}: {s['count']} sales • ₹{money(s['amount'])}"
             for s in summary] or ['No sales yet.']
    rec = [f"• <code>{o['user_id']}</code> {esc(o['plan'])} ₹{money(o.get('pay_amount', 0))} — {ist(o.get('paid_at'))}"
           for o in recent]
    await message.reply_text(
        "<b>💰 API SALES</b>\n\n" + '\n'.join(lines) + f"\n\n<b>Total: ₹{money(total_amt)}</b> (before gateway fees)\n"
        f"Active keys: {counts['keys_active']} / {counts['keys_total']}\nMovies in API DB: {counts['movies']:,}\n\n"
        + ('<b>Recent</b>\n' + '\n'.join(rec) if rec else ''), parse_mode=HTML)


def sync_report(up, removed):
    st = getattr(api_db, 'last_sync', None) or {}
    lines = [
        '✅ Sync complete',
        f"Files scanned: <b>{st.get('scanned', up):,}</b>",
        f'New movies saved: <b>{up:,}</b>',
        f"Already in API DB: <b>{st.get('existing', 0):,}</b>",
        f"Duplicates skipped: <b>{st.get('duplicates', 0):,}</b>",
        f'Removed (deleted files): <b>{removed:,}</b>',
    ]
    if st.get('kept_manual'):
        lines.append(f"Admin-uploaded kept: <b>{st['kept_manual']:,}</b>")
    if st.get('errors'):
        lines.append(f"⚠️ Write errors: <b>{st['errors']:,}</b> (see logs)")
    return '\n'.join(lines)


@Client.on_message(filters.command('syncapi') & OWNER_FILTER)
async def syncapi_cmd(client, message):
    if api_db.sync_lock.locked():
        return await message.reply_text('⏳ A sync is already running. Please wait for it to finish.')
    status = await message.reply_text('⏳ Syncing movies into the API database…')

    async def progress(n):
        if n % 5000 == 0:
            try:
                await status.edit_text(f'⏳ Sync in progress… {n:,} files scanned')
            except Exception:
                pass
    try:
        res = await api_db.sync_all(progress=progress)
    except Exception as e:
        logger.exception('syncapi failed')
        return await status.edit_text(f'❌ Sync failed: <code>{esc(e)}</code>', parse_mode=HTML)
    if res is None:
        return await status.edit_text('⏳ A sync is already running. Please wait for it to finish.')
    await status.edit_text(sync_report(*res), parse_mode=HTML)


# ------------------------------------------------------- background workers
async def _payment_watcher(client):
    """Every 15 s: check pending orders with the gateway (also works after a bot restart)."""
    await asyncio.sleep(10)
    grace = PAYMENT_ORDER_TTL + 300
    while True:
        try:
            if PAYMENT_API_KEY:
                for order in await api_db.pending_orders(7 * 86400):
                    age = (utcnow() - order['created_at']).total_seconds()
                    status = await get_payment_status(order['order_id'])
                    if status == 'PAID':
                        await fulfill_order(client, order)
                    elif status == 'EXPIRED' or age > grace:
                        await expire_order(client, order)
                    await asyncio.sleep(0.4)
        except Exception:
            logger.exception('payment watcher error')
        await asyncio.sleep(15)


async def _expiry_watcher(client):
    await asyncio.sleep(30)
    while True:
        try:
            for d in await api_db.pop_expired():
                await safe_send(client, d['user_id'],
                                '⌛ <b>Your API key has expired.</b>\nThe API is switched off for now. '
                                'Renew with a plan below and <b>this same key</b> will start working again right away.',
                                reply_markup=renew_markup())
                await asyncio.sleep(0.5)
        except Exception:
            logger.exception('expiry watcher error')
        await asyncio.sleep(600)


async def _first_sync():
    await asyncio.sleep(20)
    try:
        if await api_db.movies.estimated_document_count() == 0:
            up, _ = await api_db.sync_movies(Media, Media2)
            logger.info('API movie database filled: %s movies', up)
    except Exception:
        logger.exception('initial API sync failed')


async def _auto_sync_loop():
    """Every API_AUTO_SYNC_HOURS: all Mongo DBs -> API DB (new files in, deleted files out)."""
    from info import API_AUTO_SYNC_HOURS
    if API_AUTO_SYNC_HOURS <= 0:
        return
    await asyncio.sleep(600)
    while True:
        try:
            res = await api_db.sync_all()
            if res:
                logger.info('auto sync: %s new, %s removed', *res)
        except Exception:
            logger.exception('auto sync failed')
        await asyncio.sleep(max(600, int(API_AUTO_SYNC_HOURS * 3600)))


async def _startup_indexes():
    """Remove old duplicates FIRST so the unique indexes can always be built, then create indexes."""
    try:
        n = await api_db.dedupe_existing()
        if n:
            logger.info('API auto-dedupe at startup: %s duplicates removed', n)
    except Exception:
        logger.exception('startup dedupe failed')
    await api_db.ensure_indexes()


async def _dedupe_watcher():
    """Auto-detect duplicates every 30 minutes (same file / same title+year+quality+size)."""
    await asyncio.sleep(300)
    while True:
        try:
            n = await api_db.dedupe_existing()
            if n:
                logger.info('API auto-dedupe: %s duplicates removed', n)
        except Exception:
            logger.exception('dedupe watcher error')
        await asyncio.sleep(1800)


async def _enrich_worker():
    """Slowly gives TMDB poster/name/year/id to movies saved before TMDB matching existed (only if TMDB key is set)."""
    from info import TMDB_API_KEY
    if not TMDB_API_KEY:
        return
    await asyncio.sleep(60)
    while True:
        try:
            n = await api_db.enrich_pending(20)
        except Exception:
            logger.exception('TMDB enrich worker error')
            n = 0
        await asyncio.sleep(2 if n else 900)


def start_api_tasks(client):
    loop = client.loop
    loop.create_task(_startup_indexes())
    loop.create_task(_dedupe_watcher())
    loop.create_task(_payment_watcher(client))
    loop.create_task(_expiry_watcher(client))
    loop.create_task(_first_sync())
    loop.create_task(_enrich_worker())
    loop.create_task(_auto_sync_loop())
