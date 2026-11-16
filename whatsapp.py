"""WhatsApp Cloud API webhooks (15 November 2026; klt-web's WHATSAPP_PLAN.md): the pure half - checking
Meta's signature and reading the events out of a delivery. postgres_whatsapp.py writes them into
klt-web's database; main.py::whatsapp_webhook joins the two.

Meta signs each POST with our app's secret: X-Hub-Signature-256 is "sha256=" and the HMAC-SHA256 of
the raw body. A delivery is {"object": "whatsapp_business_account", "entry": [{"changes": [{"field":
"messages", "value": {...}}]}]}, the value carrying "statuses" (how a message we sent is getting on)
and "messages" (what a guest sent us). Only two things are acted on: a status, and a guest stopping
our reminders - the "Stop reminders" button on every template (its payload STOP, klt-web's
communications/whatsapp_cloud.py::STOP_PAYLOAD) or a reply of just "stop". Everything else a guest
writes is read in the WhatsApp Business app, as now.

https://developers.facebook.com/docs/graph-api/webhooks/getting-started#event-notifications
https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/overview
"""
import hashlib
import hmac
from datetime import datetime, timezone

STOP_PAYLOAD = 'STOP'
STOP_WORDS = {'stop', 'stop reminders'}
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


def _is_stop(message: dict) -> bool:
    kind = message.get('type')
    if kind == 'button':
        button = message.get('button') or {}
        return button.get('payload') == STOP_PAYLOAD or (button.get('text') or '').strip().lower() in STOP_WORDS
    if kind == 'text':
        return ((message.get('text') or {}).get('body') or '').strip().lower() in STOP_WORDS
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
