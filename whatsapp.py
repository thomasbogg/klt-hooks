"""WhatsApp Cloud API webhooks (15 November 2026; klt-web's WHATSAPP_PLAN.md): the pure half - checking
Meta's signature and reading the events out of a delivery. postgres_whatsapp.py writes them into
klt-web's database; main.py::whatsapp_webhook joins the two.

Meta signs each POST with our app's secret: X-Hub-Signature-256 is "sha256=" and the HMAC-SHA256 of
the raw body. A delivery is {"object": "whatsapp_business_account", "entry": [{"changes": [{"field":
"messages", "value": {...}}]}]}, the value carrying "statuses" (how a message we sent is getting on)
and "messages" (what a guest sent us). Only two things are acted on: a status, and a guest stopping
our reminders - the "Stop reminders" button on every template (its payload STOP, klt-web's
communications/whatsapp_cloud.py::STOP_PAYLOAD) or a reply of just "stop", or the same in Portuguese or French (STOP_WORDS).

Since 7 December 2026 (klt-web's WHATSAPP_PLAN.md stage 6) the conversations themselves are read too
(read_chats): what someone writes to the number ("messages"), and what Thomas writes from the WhatsApp
Business app (the "smb_message_echoes" field, as the number is on the app and the platform at once).
postgres_whatsapp.py::record_chats keeps only a current or recent guest's, and (since 21 December 2026)
one with a number Thomas has never written to, which klt-web deletes within minutes when Claude finds
it is not about a stay: the number is Thomas's personal WhatsApp too, so nothing else is written
anywhere, nor printed.

https://developers.facebook.com/docs/graph-api/webhooks/getting-started#event-notifications
https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/overview
"""
import hashlib
import hmac
import unicodedata
from datetime import datetime, timezone

STOP_PAYLOAD = 'STOP'
# The whole of a reply that is a stop, as _plain() leaves it: no accents, capitals or closing full stop. The
# longer ones are the words on klt-web's buttons (whatsapp_cloud.py: STOP_BUTTONS, OWNER_INVITE_TEXTS).
STOP_WORDS = {
    'stop', 'stop reminders', 'stop messages',
    'parar', 'pare', 'parar lembretes', 'parar mensagens',
    'arreter', 'arretez', 'arreter les rappels', 'arreter les messages',
}
STATUSES = ('sent', 'delivered', 'read', 'failed')


def signature_is_valid(raw_body: bytes, header: str, app_secret: str) -> bool:
    if not app_secret or not header or not header.startswith('sha256='):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len('sha256='):])


def _when(timestamp) -> datetime:
    try:
        return datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def _error_text(errors) -> str:
    parts = []
    for error in errors or []:
        details = (error.get('error_data') or {}).get('details') or error.get('message') or ''
        parts.append(f"{error.get('code', '')} {error.get('title', '')}: {details}".strip(' :'))
    return '; '.join(parts)


def _plain(text) -> str:
    """"Arrêter !" as "arreter": what is compared with STOP_WORDS."""
    letters = unicodedata.normalize('NFKD', str(text or ''))
    return ' '.join(''.join(c for c in letters if not unicodedata.combining(c)).lower().strip(' \t\r\n.!"\'').split())


def _is_stop(message: dict) -> bool:
    kind = message.get('type')
    if kind == 'button':
        button = message.get('button') or {}
        return button.get('payload') == STOP_PAYLOAD or _plain(button.get('text')) in STOP_WORDS
    if kind == 'text':
        return _plain((message.get('text') or {}).get('body')) in STOP_WORDS
    return False


def read_events(payload: dict):
    """(statuses, stops): statuses as dicts of wamid, status, at and error; stops as phone numbers in
    international form ("+351912345678"). Anything malformed is skipped."""
    statuses, stops = [], []
    for entry in payload.get('entry') or []:
        for change in entry.get('changes') or []:
            if change.get('field') != 'messages':
                continue
            value = change.get('value') or {}
            for status in value.get('statuses') or []:
                if status.get('id') and status.get('status') in STATUSES:
                    statuses.append({
                        'wamid': status['id'], 'status': status['status'], 'at': _when(status.get('timestamp')),
                        'error': _error_text(status.get('errors')),
                    })
            for message in value.get('messages') or []:
                sender = str(message.get('from') or '')
                if sender.isdigit() and _is_stop(message):
                    stops.append('+' + sender)
    return statuses, stops


# Where a message keeps its words, by type: the text itself, or a photo's, video's or document's caption.
_CAPTIONED = ('image', 'video', 'document')


def _chat_text(message: dict) -> str:
    kind = message.get('type')
    if kind == 'text':
        return (message.get('text') or {}).get('body') or ''
    if kind in _CAPTIONED:
        return (message.get(kind) or {}).get('caption') or ''
    if kind == 'button':
        return (message.get('button') or {}).get('text') or ''
    if kind == 'interactive':
        reply = message.get('interactive') or {}
        return ((reply.get('button_reply') or reply.get('list_reply') or {}).get('title')) or ''
    if kind == 'reaction':
        return (message.get('reaction') or {}).get('emoji') or ''
    return ''


def read_chats(payload: dict):
    """Every message of a conversation in a delivery, as dicts of phone (international form, the other
    party's), direction ('in' from them, 'out' from us), kind (Meta's type), text, wamid and at.
    Anything malformed is skipped."""
    chats = []
    for entry in payload.get('entry') or []:
        for change in entry.get('changes') or []:
            field = change.get('field')
            value = change.get('value') or {}
            if field == 'messages':
                found, party, direction = value.get('messages') or [], 'from', 'in'
            elif field == 'smb_message_echoes':
                found, party, direction = value.get('message_echoes') or [], 'to', 'out'
            else:
                continue
            for message in found:
                number = str(message.get(party) or '')
                if not number.isdigit() or not message.get('id') or not message.get('type'):
                    continue
                chats.append({
                    'phone': '+' + number, 'direction': direction, 'kind': str(message['type'])[:20],
                    'text': _chat_text(message), 'wamid': message['id'], 'at': _when(message.get('timestamp')),
                })
    return chats
