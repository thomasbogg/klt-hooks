"""Writes WhatsApp webhook events (whatsapp.py) into klt-web's shared Postgres database, as
postgres_bookings.py does for Revolut's. The schema is klt-web's (Django migrations):
communications.models.WhatsAppMessage (communications_whatsapp_messages),
guests.models.WhatsAppContact (guests_whatsapp_contacts) and communications.models.WhatsAppChat
(communications_whatsapp_chats) - check those first if this starts failing after a klt-web change.
"""
import hashlib
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from postgres_bookings import _connect

# How far along a message is. A status only ever moves a message forward: Meta may deliver
# "delivered" after "read". A failure counts as furthest of all.
_RANK = {'accepted': 0, 'sent': 1, 'delivered': 2, 'read': 3, 'failed': 4}
# The value klt-web's WhatsAppContact.SOURCE_WHATSAPP has.
STOP_SOURCE = 'whatsapp'


def record_statuses(statuses) -> int:
    """Moves each message on to its new status. Returns how many were known to klt-web; one it isn't
    (a message sent from the WhatsApp Business app, or by hand from Meta's dashboard) is skipped."""
    found = 0
    with _connect() as conn:
        with conn.cursor() as cur:
            for status in statuses:
                cur.execute(
                    """
                    UPDATE communications_whatsapp_messages
                    SET status = %s, status_at = %s,
                        error = CASE WHEN %s <> '' THEN %s ELSE error END
                    WHERE wamid = %s AND (CASE status
                        WHEN 'accepted' THEN 0 WHEN 'sent' THEN 1 WHEN 'delivered' THEN 2
                        WHEN 'read' THEN 3 WHEN 'failed' THEN 4 ELSE 0 END) < %s
                    """,
                    (status['status'], status['at'], status['error'], status['error'], status['wamid'], _RANK[status['status']]),
                )
                cur.execute('SELECT 1 FROM communications_whatsapp_messages WHERE wamid = %s', (status['wamid'],))
                found += cur.fetchone() is not None
        conn.commit()
    return found


def record_stops(phones) -> None:
    """Records each number's stop, as klt-web's guests/whatsapp.py::stop does: a number with no row
    gets one; a number already stopped keeps the date and source of its first stop; a number that had
    agreed since it last stopped is stopped again."""
    now = datetime.now(timezone.utc)
    with _connect() as conn:
        with conn.cursor() as cur:
            for phone in phones:
                cur.execute(
                    """
                    INSERT INTO guests_whatsapp_contacts (phone, agreed_source, stopped_at, stopped_source, created_at)
                    VALUES (%s, '', %s, %s, %s)
                    ON CONFLICT (phone) DO UPDATE SET stopped_at = EXCLUDED.stopped_at, stopped_source = EXCLUDED.stopped_source
                    WHERE guests_whatsapp_contacts.stopped_at IS NULL
                       OR (guests_whatsapp_contacts.agreed_at IS NOT NULL
                           AND guests_whatsapp_contacts.agreed_at > guests_whatsapp_contacts.stopped_at)
                    """,
                    (phone, now, STOP_SOURCE, now),
                )
        conn.commit()


# --- Conversations (7 December 2026, klt-web's WHATSAPP_PLAN.md stage 6) ---
# A message is kept when its number is the lead guest's on a guest booking (not an owner stay)
# that is confirmed or holding its dates, and ends today or later or ended up to 30 days ago - klt-web's
# communications/whatsapp_chats.py::keep_number, the same rule: change both together - or, since 21
# December 2026, when it is with a number Thomas has never written to (below). The number is Thomas's
# personal WhatsApp too; any other conversation is dropped here, unwritten and unprinted.
DAYS_AFTER_DEPARTURE = 30
# klt-web's env_settings.VALID_BOOKING_STATUSES + PROVISIONAL_BOOKING_STATUSES.
_KEPT_STATUSES = ['Booking confirmed', 'Awaiting payment', 'Awaiting approval']
_GUEST_SQL = """
    SELECT g.phone FROM bookings b JOIN guests g ON g.id = b.guest_id
    WHERE b.is_owner = false AND b.enquiry_status = ANY(%s) AND b.departure_date >= %s
      AND regexp_replace(COALESCE(g.phone, ''), '[^0-9]', '', 'g') LIKE %s
"""
# klt-web's guests/phones.py::clean_phone and guests/whatsapp.py::normalised_phone, copied.
_TEL_PREFIX = re.compile(r'^\s*tel\s*:\s*(?://)?\s*', re.IGNORECASE)
_SEPARATORS = re.compile(r'[\s\-.()/]')
_INTERNATIONAL = re.compile(r'\+[1-9]\d{7,14}')


def normalised_phone(raw) -> str:
    """A number as a guest typed it, in international form ("+351912345678"), or ''."""
    number = _TEL_PREFIX.sub('', (raw or '').strip()).strip().replace('(0)', '')
    number = _SEPARATORS.sub('', number)
    if number.startswith('00'):
        number = '+' + number[2:]
    return number if _INTERNATIONAL.fullmatch(number) else ''


def _is_current_guest(cur, phone: str) -> bool:
    since = datetime.now(ZoneInfo('Europe/Lisbon')).date() - timedelta(days=DAYS_AFTER_DEPARTURE)
    cur.execute(_GUEST_SQL, (_KEPT_STATUSES, since, '%' + phone[-9:]))
    return any(normalised_phone(row[0]) == phone for row in cur.fetchall())


# --- Numbers Thomas has never written to (21 December 2026, klt-web's communications/whatsapp_replies.py) ---
# Their messages are kept too, for Claude to tell an enquiry from a personal message: klt-web deletes
# the conversation within minutes when it is not about a stay, and remembers the number in
# communications_whatsapp_known_numbers, as does Thomas writing to a number from the app first. A known
# number's messages are dropped here, unwritten. Kept as SHA-256 of the number, never the number:
# klt-web's communications/whatsapp_chats.py::number_hash, the same - change both together.


def number_hash(phone: str) -> str:
    return hashlib.sha256(phone.encode()).hexdigest()


def decide(direction: str, guest: bool, known: bool, talking: bool):
    """(keep, remember) for one message: keep it in klt-web, and remember its number as known.

    A guest's is always kept. Otherwise a message from them is kept unless the number is known; one
    from Thomas (from the app) is kept when the conversation is already kept (`talking`: an enquiry, or
    a message klt-web has yet to look at), and otherwise drops and makes the number known."""
    if guest:
        return True, False
    if direction == 'in':
        return not known, False
    return (True, False) if talking else (False, True)


def record_chats(chats) -> int:
    """Writes each message of a current or recent guest's conversation (whatsapp.py::read_chats), or of
    one with a number Thomas has never written to, into klt-web, once (Meta may deliver one twice).
    Returns how many were written; the rest are dropped."""
    now = datetime.now(timezone.utc)
    kept = 0
    with _connect() as conn:
        with conn.cursor() as cur:
            guests = {}
            for chat in chats:
                phone = chat['phone']
                if phone not in guests:
                    guests[phone] = _is_current_guest(cur, phone)
                known = talking = False
                if not guests[phone]:
                    cur.execute('SELECT 1 FROM communications_whatsapp_known_numbers WHERE number_hash = %s', (number_hash(phone),))
                    known = cur.fetchone() is not None
                    cur.execute('SELECT 1 FROM communications_whatsapp_chats WHERE phone = %s LIMIT 1', (phone,))
                    talking = cur.fetchone() is not None
                keep, remember = decide(chat['direction'], guests[phone], known, talking)
                if remember:
                    cur.execute(
                        """
                        INSERT INTO communications_whatsapp_known_numbers (number_hash, reason, created_at)
                        VALUES (%s, 'replied', %s) ON CONFLICT (number_hash) DO NOTHING
                        """,
                        (number_hash(phone), now),
                    )
                if not keep:
                    continue
                cur.execute(
                    """
                    INSERT INTO communications_whatsapp_chats (phone, direction, kind, text, wamid, sent_at, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (wamid) DO NOTHING
                    """,
                    (chat['phone'], chat['direction'], chat['kind'], chat['text'], chat['wamid'], chat['at'], now),
                )
                kept += cur.rowcount
        conn.commit()
    return kept
