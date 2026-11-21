import hashlib
import hmac
import time

import requests
from werkzeug.datastructures import Headers

from correspondence.self.functions import contact_self
from default.settings import REVOLUT_MERCHANT_API_SECRET_KEY

MERCHANT_ORDER_URL = 'https://merchant.revolut.com/api/1.0/orders/{}'


# A signed call more than this far from now is refused, as Revolut's own guide advises: a webhook
# captured once cannot be sent again later (a replay). 21 November 2026, klt-web's SECURITY_AUDIT_NOV2026.md.
TIMESTAMP_TOLERANCE_SECONDS = 5 * 60
# At most one "invalid callback" email in this long: anyone who finds the address can send
# headers that fail the check, and each used to send an email.
INVALID_ALERT_EVERY_SECONDS = 60 * 60
_last_invalid_alert = {'at': 0.0, 'held_back': 0}


def verify_revolut_payload_signature(headers: Headers, raw_data: bytes, signing_secret: str, now: float | None = None) -> bool:
    timestamp = headers.get('Revolut-Request-Timestamp')
    received_signature = headers.get('Revolut-Signature')
    if not timestamp or not received_signature:
        # Not a Revolut call at all (a probe, a scanner, a wrong URL): Revolut always sends both
        # headers. Refused quietly - it must not email an error to anyone who finds the address.
        return False
    payload_to_sign = 'v1.' + timestamp + '.' + raw_data.decode('utf-8')
    signature = 'v1=' + hmac.new(bytes(signing_secret, 'utf-8'), msg = bytes(payload_to_sign, 'utf-8'), digestmod = hashlib.sha256).hexdigest()
    # Revolut-Signature can carry more than one signature (comma-separated) while a key is rotated.
    isRevolut = any(hmac.compare_digest(signature.encode(), part.strip().encode()) for part in received_signature.split(','))
    if not isRevolut:
        log_invalid_revolut_callback(timestamp, signature, received_signature, now=now)
        return False
    try:
        sent_at = int(timestamp) / 1000
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - sent_at) > TIMESTAMP_TOLERANCE_SECONDS:
        print(f"revolut: refused a correctly signed call {int((now or time.time()) - sent_at)}s from now (a replay, or a clock far out)", flush=True)
        return False
    return True


def log_invalid_revolut_callback(timestamp, signature, received_signature, now: float | None = None):
    """Emails that a call failed the signature check - at most once an hour, saying how many more
    came in between. The payload itself is not put in the email."""
    now = now if now is not None else time.time()
    if now - _last_invalid_alert['at'] < INVALID_ALERT_EVERY_SECONDS:
        _last_invalid_alert['held_back'] += 1
        print("revolut: invalid callback (alert already sent this hour)", flush=True)
        return
    held_back, _last_invalid_alert['held_back'], _last_invalid_alert['at'] = _last_invalid_alert['held_back'], 0, now
    contact_self(
        subject="Invalid Revolut callback received",
        body=(
            "Received a Revolut callback whose signature did not check out, so it was refused.\n"
            f"Timestamp: {timestamp}\n"
            f"Calculated signature: {signature}\n"
            f"Received signature: {received_signature}"
            + (f"\n{held_back} more came in since the last alert." if held_back else '')
        ),
    )


def revolut_order_state(order_id: str) -> str | None:
    """The order's state as Revolut itself holds it ('completed', 'pending', 'cancelled', ...), or
    None when it cannot be read. A signed webhook is not taken at its word where money is concerned
    (2026-10-22, after Railway's environment-variable breach exposed the signing secret): the
    booking route only records ORDER_COMPLETED once Revolut confirms the order really is
    completed, so a leaked secret alone can never mark an unpaid booking paid."""
    try:
        response = requests.get(
            MERCHANT_ORDER_URL.format(order_id),
            headers={'Authorization': f'Bearer {REVOLUT_MERCHANT_API_SECRET_KEY}'}, timeout=15,
        )
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    state = response.json().get('state')
    return state.lower() if isinstance(state, str) else None
