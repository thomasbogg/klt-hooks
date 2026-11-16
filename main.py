from datetime import datetime, timedelta, timezone
import hmac

from flask import Flask, request
from markupsafe import escape
import json
import os
from revolut import revolut_order_state, verify_revolut_payload_signature
from default.settings import (
    REVOLUT_BOOKING_DEPOSIT_WEBHOOK_SIGNING_KEY,
    REVOLUT_BUSINESS_TRANSFER_WEBHOOK_SIGNING_KEY, WISE_WEBHOOK_PUBLIC_KEY,
    SAGE_CLIENT_ID, SAGE_CLIENT_SECRET, KLT_WEBHOOK_URL, META_APP_SECRET, META_WEBHOOK_VERIFY_TOKEN,
)
from correspondence.self.functions import contact_self
from postgres_bookings import (
    IN_PROGRESS_EVENTS, FAILURE_STATUS_BY_EVENT, mark_payment_in_progress, mark_payment_authenticated,
    mark_payment_paid, mark_payment_failed, mark_balance_payment_in_progress, mark_balance_payment_paid,
    mark_balance_payment_failed, mark_tourist_tax_in_progress, mark_tourist_tax_paid, mark_tourist_tax_failed,
    mark_supplementary_payment_in_progress, mark_supplementary_payment_authenticated,
    mark_supplementary_payment_paid, mark_supplementary_payment_failed, mark_sage_connected,
    mark_owner_invoice_in_progress, mark_owner_invoice_paid, mark_owner_invoice_failed,
)
from postgres_business_payouts import mark_transfer_paid, mark_transfer_failed
from sage_oauth import exchange_code_for_tokens
from wise import verify_wise_payload_signature, log_invalid_wise_callback
from whatsapp import read_events, signature_is_valid
from postgres_whatsapp import record_statuses, record_stops


app = Flask(__name__)

# The start of the reference on every Revolut order klt-web creates (KLT_WEB_ORDER_TAG in
# klt-web's libraries/banking/revolut.py - change both together). Revolut passes it back as
# merchant_order_ext_ref. The legacy tourist-tax system took payments on the same Revolut account
# and its orders carry no tag; the tag is how the route below tells an order of klt-web's that it
# cannot find (worth an alert) from one of the legacy system's (not).
KLT_WEB_ORDER_TAG = 'klt-web:'


def _is_tagged_klt_web_order(data: dict) -> bool:
    reference = data.get('merchant_order_ext_ref')
    return isinstance(reference, str) and reference.startswith(KLT_WEB_ORDER_TAG)


# The legacy tourist-tax route, /revolut/callback, was retired on 2026-10-05, and its webhook
# removed from the Revolut account the same day. It recorded payments made through the legacy
# suite's own payment links in this service's SQLite database. By then the legacy suite had
# stopped making those links (they went out with its PIMS registration email), the three still
# unpaid for current guests had been cancelled, and every older unpaid one is held by klt-web as
# well - the legacy sync copies its order id onto the booking's tourist-tax row - so the route
# below records a payment through one of those against the booking directly.


@app.route("/revolut/booking-deposit-callback", methods=["POST"])
def revolut_booking_deposit_callback():
    """Deposit, balance, tourist-tax, AND supplementary-payment events for klt-web bookings (own
    signing key, own event list, separate from the tourist-tax route above) - writes into klt-web's
    shared Postgres tables via postgres_bookings.py, not the legacy SQLite layer default/database/
    uses. See bookings/models.py::Payment/BalancePayment/TouristTax/SupplementaryPayment in
    klt-web.

    The only Revolut Merchant webhook now (the legacy tourist-tax route was retired 2026-10-05,
    see above). Revolut delivers every order's events here, the legacy system's old payment
    links included. One of those that klt-web holds on a tourist-tax row is matched like any
    other order; an order it cannot find is only alerted on when it carries klt-web's tag
    (KLT_WEB_ORDER_TAG) - an untagged, unknown order is the legacy system's and is ignored.

    The dispatch tries deposit first, then balance, tourist tax, and supplementary payment last.
    Note supplementary_payment's 'paid' branch only flips status - applying the staged
    date-change/guest-add is real Django ORM logic this module can't run, see postgres_bookings.py's
    own section header comment for that trio."""
    try:
        if verify_revolut_payload_signature(request.headers, request.data, REVOLUT_BOOKING_DEPOSIT_WEBHOOK_SIGNING_KEY):
            data = json.loads(request.data)
            event = data['event']
            order_id = data['order_id']
            tagged = _is_tagged_klt_web_order(data)

            if event in IN_PROGRESS_EVENTS or event == 'ORDER_PAYMENT_AUTHENTICATED':
                if event in IN_PROGRESS_EVENTS:
                    found = mark_payment_in_progress(order_id, event)
                else:
                    found = mark_payment_authenticated(order_id)
                if not found:
                    found = mark_balance_payment_in_progress(order_id, event)
                if not found:
                    found = mark_tourist_tax_in_progress(order_id, event)
                if not found:
                    # Unlike the balance/tourist-tax fallbacks above, this one keeps the deposit's
                    # own in-progress/authenticated split (see mark_supplementary_payment_
                    # authenticated()'s own docstring) - a kind='date_change' row holds real
                    # calendar dates the same way the deposit's own booking does, so it deserves
                    # the same fidelity; balance/tourist-tax don't hold any dates at all by this
                    # stage, so a flat extension has always been enough for them.
                    if event in IN_PROGRESS_EVENTS:
                        found = mark_supplementary_payment_in_progress(order_id, event)
                    else:
                        found = mark_supplementary_payment_authenticated(order_id)
                if not found:
                    found = mark_owner_invoice_in_progress(order_id, event)
            elif event == 'ORDER_COMPLETED':
                # Paid only once Revolut itself says so (revolut_order_state's docstring). Unreadable:
                # answer 503 so Revolut sends the event again. Readable but not completed: a forged or
                # garbled event - nothing is marked paid, and staff are told.
                state = revolut_order_state(order_id)
                if state is None:
                    print(f"booking route: {event} order={order_id} not confirmed - Revolut order unreadable, asking for a retry", flush=True)
                    return ('', 503)
                if state != 'completed':
                    _contact_self_for_error(
                        f"ORDER_COMPLETED received for order {order_id}, but Revolut reports the order as '{state}'. "
                        f"Nothing was marked paid. If the guest really paid, check the order in Revolut Business.",
                        request.data.decode('utf-8'), dict(request.headers),
                    )
                    return ('', 204)
                result = mark_payment_paid(order_id)
                found = result != 'not_found'
                if result == 'conflict':
                    _contact_self_for_error(
                        f"Payment received for order {order_id} but its dates now conflict with another "
                        f"booking - flagged as 'Payment received - needs review', calendar NOT double-booked. "
                        f"Manually resolve which guest keeps the dates (refund one, or contact them to rebook).",
                        request.data.decode('utf-8'), dict(request.headers),
                    )
                elif not found:
                    found = mark_balance_payment_paid(order_id)
                    if not found:
                        found = mark_tourist_tax_paid(order_id)
                    if not found:
                        found = mark_supplementary_payment_paid(order_id)
                    if not found:
                        found = mark_owner_invoice_paid(order_id)
            elif event in FAILURE_STATUS_BY_EVENT:
                found = mark_payment_failed(order_id, event)
                if not found:
                    found = mark_balance_payment_failed(order_id, event)
                if not found:
                    found = mark_tourist_tax_failed(order_id, event)
                if not found:
                    found = mark_supplementary_payment_failed(order_id, event)
                if not found:
                    found = mark_owner_invoice_failed(order_id, event)
            else:
                _contact_self_for_error(f"Received unexpected event type: {event}", request.data.decode('utf-8'), dict(request.headers))
                found = True

            # One line per event in the service log: which order, whether Revolut passed the tag
            # back, and whether a klt-web payment matched.
            print(f"booking route: {event} order={order_id} tagged={tagged} matched={found}", flush=True)

            # A cancellation of an order klt-web does not hold is only logged: no money moved, and
            # clearing the 560 pending orders klt-web's own test runs had left on the account
            # (2026-10-20) would otherwise have sent one email each.
            if not found and tagged and event != 'ORDER_CANCELLED':
                _contact_self_for_error(f"No booking payment found for order_id: {order_id}", request.data.decode('utf-8'), dict(request.headers))

    except Exception as e:
        _contact_self_for_error(str(e), request.data.decode('utf-8'), dict(request.headers))

    return ('', 204)


@app.route("/revolut/business-transfer-callback", methods=["POST"])
def revolut_business_transfer_callback():
    """Revolut Business API transfer-state webhook (owner payouts) - a separate
    product/subscription/signing key from both routes above, writing into klt-web's
    finance_payout_records via postgres_business_payouts.py rather than the booking_payments
    table. Deliberately not decorated with @pull_database, same reasoning as
    revolut_booking_deposit_callback above.

    Payload shape confirmed 2026-09-12 against Revolut's own docs (the transfer this project sends
    via POST /1.0/pay surfaces here as a "transaction", not under any "transfer" key the original
    guess used): {"data": {"id", "new_state", "old_state", "request_id"}, "event":
    "TransactionStateChanged", "timestamp"} - the transaction id and state are nested under `data`,
    not top-level."""
    try:
        if verify_revolut_payload_signature(request.headers, request.data, REVOLUT_BUSINESS_TRANSFER_WEBHOOK_SIGNING_KEY):
            payload = json.loads(request.data)
            transfer_id = payload.get('data', {}).get('id')
            state = payload.get('data', {}).get('new_state')
            request_id = payload.get('data', {}).get('request_id') or ''

            # Revolut sends this event for every transaction on the business account, not only
            # klt-web's. klt-web's own transfers carry a request_id of payout-<reference> or
            # month-end-<invoice>-<currency> (finance/payouts_revolut.py); anything else - a
            # transfer made in the Revolut app, say - is only logged. The first production
            # webhook (2026-10-29) was one of those and emailed a false alarm.
            if not request_id.startswith(('payout-', 'month-end-')):
                print(f"business transfer route: {state} transaction={transfer_id} "
                      f"request_id={request_id} - not sent by klt-web, ignored", flush=True)
                return ('', 204)

            if state == 'completed':
                found = mark_transfer_paid(transfer_id)
            elif state in ('failed', 'declined', 'cancelled'):
                found = mark_transfer_failed(transfer_id)
            else:
                found = True  # pending/created etc - nothing terminal to record yet

            if not found:
                _contact_self_for_error(
                    f"No payout record found for transfer_id: {transfer_id}",
                    request.data.decode('utf-8'), dict(request.headers),
                )

    except Exception as e:
        _contact_self_for_error(str(e), request.data.decode('utf-8'), dict(request.headers))

    return ('', 204)


@app.route("/revolut/business-oauth-callback", methods=["GET"])
def revolut_business_oauth_callback():
    """Where Revolut's Business API OAuth2 consent redirect lands after Thomas approves
    application access in the Revolut Business app - a one-time bootstrap step (getting the first
    refresh_token), not a recurring webhook. klt-hooks is the only publicly-reachable HTTPS URL in
    this system, same reasoning as sage_oauth_callback below.

    Deliberately does NOT do the code->token exchange itself, unlike sage_oauth_callback - that
    exchange needs the same RS256 client-assertion JWT signing klt-web already has for its ongoing
    refresh-token flow (libraries/banking/revolut_business.py::generate_client_assertion), and
    duplicating a private-key-holding crypto implementation across two separately-deployed services
    isn't worth it for a step that only ever runs once per environment. Instead this just shows the
    code on screen - Thomas is watching this happen - for him to paste into klt-web's
    exchange_revolut_business_auth_code management command within its short validity window."""
    code = request.args.get('code')
    error = request.args.get('error')

    if error or not code:
        return f"<html><body><p>Revolut Business connection failed: {escape(error or 'no code returned')}.</p></body></html>"

    return (
        f"<html><body><p>Authorization code received:</p><pre>{escape(code)}</pre>"
        "<p>Paste this into klt-web's <code>exchange_revolut_business_auth_code</code> management "
        "command now - it expires quickly.</p></body></html>"
    )


@app.route("/wise/balance-update-callback", methods=["POST"])
def wise_balance_update_callback():
    """Receives Wise's account-deposit webhook. Wise automation is paused as of 2026-08-18 -
    Personal API tokens can't retrieve balance statements for Portugal-based accounts, which
    blocks the reference-matching this would need to actually confirm a payment - so this stays
    logging-only. Do not wire this to postgres_bookings.py-style payment confirmation until that's
    resolved. Signature verification is real (RSA-SHA256 against WISE_WEBHOOK_PUBLIC_KEY, see
    wise.py) but the key itself is currently unset - see default/settings.py for why - so every
    request fails verification for now. That's expected given this is a public URL with no other
    auth, so it's only escalated (via email) when a key IS configured and still fails; while unset,
    failures are just logged, not emailed, to avoid spamming on ordinary/test traffic.
    """
    is_test = request.headers.get('X-Test-Notification', '').lower() == 'true'
    verified = verify_wise_payload_signature(request.headers, request.data, WISE_WEBHOOK_PUBLIC_KEY)

    if not verified and WISE_WEBHOOK_PUBLIC_KEY:
        log_invalid_wise_callback(dict(request.headers), request.data.decode('utf-8', errors='replace'))

    try:
        data = json.loads(request.data)
        print(f"[wise webhook] verified={verified} test={is_test} event_type={data.get('event_type')} data={data.get('data')}", flush=True)
    except Exception as e:
        print(f"[wise webhook] verified={verified} failed to parse body: {e} - raw: {request.data.decode('utf-8', errors='replace')}", flush=True)

    return {"status": "ok"}, 200


@app.route("/sage/oauth-callback", methods=["GET"])
def sage_oauth_callback():
    """Where klt-web's staff/views.py::StaffSageConnectView sends Sage's OAuth2 authorization
    redirect (2026-09-09, per Thomas). klt-web only ever runs as 127.0.0.1 on someone's own
    machine (see CLAUDE.md), never a real deployed URL - klt-hooks is the only piece of this
    system with a real, publicly-reachable HTTPS URL, so it's the redirect target instead, exactly
    the same "publicly reachable, writes into klt-web's Postgres" role it already plays for
    Revolut/Wise. Unlike those, this is a GET a human's own browser lands on directly (not a
    server-to-server webhook), so it renders a small confirmation page rather than returning a
    bare status code - Thomas is sitting there watching this happen.

    `state` is klt-web's own Settings page URL, round-tripped unchanged through Sage's redirect
    (StaffSageConnectView put it there) - used only as the "return to Settings" link on the
    confirmation page below, never trusted for anything else. Restricted to http(s) as basic
    open-redirect hygiene, though the practical risk is low - reaching this point at all already
    requires a genuine Sage authorization_code, which only exists after Thomas himself logs in and
    consents on Sage's own site."""
    state = request.args.get('state', '')
    return_url = state if state.startswith(('http://', 'https://')) else ''
    code = request.args.get('code')
    error = request.args.get('error')

    if error or not code:
        _contact_self_for_error(
            f"Sage OAuth callback error: {error or 'no code returned'}",
            request.query_string.decode(), dict(request.headers),
        )
        return _sage_result_page(f"Sage One connection failed: {error or 'no authorization code returned'}.", return_url)

    # Must exactly match the redirect_uri StaffSageConnectView used to build the authorize
    # request - Sage validates the two match, same as any standard OAuth2 implementation. Built
    # from KLT_WEBHOOK_URL (env var), NOT request.base_url/request.url - Railway terminates TLS at
    # its edge and forwards plain HTTP internally, so Flask's own idea of "this request's scheme"
    # can report http:// even though the public URL (and what StaffSageConnectView sent Sage) was
    # https://, silently breaking the exact-match check this endpoint has no Werkzeug ProxyFix
    # middleware to correct.
    redirect_uri = f'{KLT_WEBHOOK_URL}sage/oauth-callback'
    tokens = exchange_code_for_tokens(SAGE_CLIENT_ID, SAGE_CLIENT_SECRET, code, redirect_uri)
    if tokens is None:
        _contact_self_for_error(
            "Sage OAuth token exchange failed", request.query_string.decode(), dict(request.headers),
        )
        return _sage_result_page("Sage One connection failed: token exchange was rejected.", return_url)

    expires_at = datetime.now(timezone.utc) + timedelta(seconds=tokens['expires_in'])
    mark_sage_connected(tokens['access_token'], tokens['refresh_token'], expires_at)
    return _sage_result_page("Sage One connected successfully.", return_url)


@app.route("/whatsapp/webhook", methods=["GET", "POST"])
def whatsapp_webhook():
    """Meta's WhatsApp Cloud API webhook (15 November 2026; klt-web's WHATSAPP_PLAN.md), the callback
    address in our Meta app's webhook settings. GET is Meta checking the address is ours when it is
    saved: it sends back META_WEBHOOK_VERIFY_TOKEN and expects hub.challenge in reply. POST is a
    delivery, signed with our app's secret (whatsapp.py): delivery statuses of the messages klt-web
    sent, and guests stopping our reminders, written into klt-web's tables (postgres_whatsapp.py).

    An unsigned or wrongly signed POST is refused with 403 and nothing else: the address is public. A
    failure while recording answers 500, so Meta delivers the same events again later (it retries
    for up to 7 days), and staff are emailed once per failure."""
    if request.method == 'GET':
        token = request.args.get('hub.verify_token', '')
        if request.args.get('hub.mode') == 'subscribe' and META_WEBHOOK_VERIFY_TOKEN \
                and hmac.compare_digest(token, META_WEBHOOK_VERIFY_TOKEN):
            return request.args.get('hub.challenge', ''), 200
        return '', 403

    if not signature_is_valid(request.data, request.headers.get('X-Hub-Signature-256', ''), META_APP_SECRET):
        print('whatsapp route: refused a delivery without a valid signature', flush=True)
        return '', 403
    try:
        statuses, stops = read_events(json.loads(request.data or b'{}'))
        found = record_statuses(statuses) if statuses else 0
        if stops:
            record_stops(stops)
        for status in statuses:
            print(f"whatsapp route: {status['status']} {status['wamid']}{' - ' + status['error'] if status['error'] else ''}", flush=True)
        print(f"whatsapp route: {len(statuses)} statuses ({found} ours), {len(stops)} stops", flush=True)
    except Exception as e:
        _contact_self_for_error(f"WhatsApp webhook: {e}", request.data.decode('utf-8', errors='replace'), {})
        return '', 500
    return '', 200


def _sage_result_page(message: str, return_url: str) -> str:
    link = f'<p><a href="{escape(return_url)}">Return to Settings</a></p>' if return_url else ''
    return f"<html><body><p>{escape(message)}</p>{link}</body></html>"


def _contact_self_for_error(e: str, data: str, headers: dict) -> None:
    contact_self(
        subject=f"Error occurred: {e}",
        body=f"Error: {e}\nData: {data}\nHeaders: {headers}",
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)