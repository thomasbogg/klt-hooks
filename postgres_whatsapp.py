"""Writes WhatsApp webhook events (whatsapp.py) into klt-web's shared Postgres database, as
postgres_bookings.py does for Revolut's. The schema is klt-web's (Django migrations):
communications.models.WhatsAppMessage (communications_whatsapp_messages) and
guests.models.WhatsAppContact (guests_whatsapp_contacts) - check those first if this starts failing
after a klt-web change.
"""
from datetime import datetime, timezone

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
