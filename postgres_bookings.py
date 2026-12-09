"""Writes booking-deposit and booking-balance payment state directly into klt-web's shared
Postgres database.

Deliberately separate from default/database/ - that's the legacy SQLite framework (synced to/from
Google Drive via wrapper.py's @pull_database), which is a different, disconnected database from
this one. Do NOT decorate anything here with that machinery.

Schema is owned by klt-web's Django migrations (bookings/models.py) - this module has no
migration-time safety net against a future column rename there. If a webhook starts failing after
a klt-web schema change, check bookings/models.py::Booking/Payment/BalancePayment first.
"""
from datetime import timedelta

import psycopg

from default.settings import (
    POSTGRES_DATABASE_HOST,
    POSTGRES_DATABASE_PORT,
    POSTGRES_DATABASE_NAME,
    POSTGRES_DATABASE_USER,
    POSTGRES_DATABASE_PASSWORD,
)

# ORDER_PAYMENT_AUTHENTICATED is deliberately NOT here - it gets its own handling (see
# mark_payment_authenticated below), since it's the point a Revolut bank-transfer payment can go
# quiet for up to 2 business days before ORDER_COMPLETED, unlike these two which just mean "guest
# still clicking through checkout".
IN_PROGRESS_EVENTS = (
    'ORDER_PAYMENT_AUTHORISATION_STARTED',
    'ORDER_PAYMENT_AUTHENTICATION_CHALLENGED',
)
FAILURE_STATUS_BY_EVENT = {
    'ORDER_PAYMENT_DECLINED': 'declined',
    'ORDER_PAYMENT_FAILED': 'failed',
    'ORDER_CANCELLED': 'cancelled',
}

# Booking status literals duplicated from klt-web's env_settings.py (VALID_BOOKING_STATUSES,
# PROVISIONAL_BOOKING_STATUSES) - this module can't import klt-web's Django code (separate
# deployables, see module docstring above). Keep in sync if either tuple changes there. Lists, not
# tuples: psycopg3 (unlike psycopg2) doesn't expand a tuple parameter into an IN-list - these are
# passed to = ANY(%s) instead, which needs a list/array.
#
# Trimmed 2026-08-25 to match klt-web: 'Guests have departed'/'Guests on-site'/'Holiday completed'
# and 'Provisional booking'/'Dates agreed and held' were PIMS-inherited status labels nothing ever
# actually set on either side - klt-web's booking_stage() always derived "started"/"ended" purely
# from arrival_date/departure_date, never from which one of these a booking had.
_BLOCKING_VALID_STATUSES = ['Booking confirmed']
# 'Awaiting approval' (2026-10-12): a request to book an apartment whose bookings klt-web vets,
# waiting for staff to answer - it holds its dates with no time limit (hold_expires_at empty).
_BLOCKING_PROVISIONAL_STATUSES = ['Awaiting payment', 'Awaiting approval']


def _add_business_days(start, business_days):
    """Mirrors bookings/utils.py::add_business_days() in klt-web - keep them in sync if that
    changes. Duplicated rather than imported: this module can't import klt-web's Django code."""
    current = start
    added = 0
    while added < business_days:
        current += timedelta(days=1)
        if current.weekday() < 5:  # Monday-Friday
            added += 1
    return current


def _connect():
    return psycopg.connect(
        host=POSTGRES_DATABASE_HOST,
        port=POSTGRES_DATABASE_PORT,
        dbname=POSTGRES_DATABASE_NAME,
        user=POSTGRES_DATABASE_USER,
        password=POSTGRES_DATABASE_PASSWORD,
    )


def mark_payment_in_progress(order_id: str, event_type: str) -> bool:
    """Payment attempt detected but not yet resolved - extend the calendar hold rather than let it
    lapse mid-payment. Returns False if no Payment row matches order_id (nothing to update).

    Extend, never shorten (GREATEST): an offer made by staff in klt-web is held for days
    (BookingSettings.staff_offer_hold_days), and its guest has been told the day and time by
    email. Setting the hold to "now + the extension" cut that to twenty minutes the moment they
    began to pay."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_payments
                SET status = 'in_progress', last_event_type = %s, in_progress_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (event_type, order_id),
            )
            row = cur.fetchone()
            if row is None:
                return False
            booking_id = row[0]

            cur.execute(
                """
                UPDATE bookings
                SET hold_expires_at = GREATEST(hold_expires_at, now() + (
                    SELECT (revolut_hold_extension_minutes || ' minutes')::interval
                    FROM booking_settings WHERE id = 1
                ))
                WHERE id = %s
                """,
                (booking_id,),
            )
        conn.commit()
    return True


def mark_payment_authenticated(order_id: str) -> bool:
    """ORDER_PAYMENT_AUTHENTICATED: the guest approved payment at their own bank. Card payments
    settle in seconds from here (ORDER_COMPLETED will already have fired or fires imminently);
    Open Banking bank transfers can take up to 2 business days to clear. Since Revolut doesn't
    expose which payment method was used, swap the hold to the full payment-clearing window rather
    than the short flat extension used for the pre-authentication events - see bookings/utils.py's
    payment_clearing_expiry() in klt-web for the equivalent Wise-path logic. Returns False if no
    Payment row matches order_id."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_payments
                SET status = 'in_progress', last_event_type = 'ORDER_PAYMENT_AUTHENTICATED', in_progress_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id, in_progress_at
                """,
                (order_id,),
            )
            row = cur.fetchone()
            if row is None:
                return False
            booking_id, in_progress_at = row

            cur.execute("SELECT payment_clearing_business_days FROM booking_settings WHERE id = 1")
            (business_days,) = cur.fetchone()
            new_hold_expiry = _add_business_days(in_progress_at, business_days)

            # GREATEST for the same reason as in mark_payment_in_progress: never cut a longer hold short.
            cur.execute(
                "UPDATE bookings SET hold_expires_at = GREATEST(hold_expires_at, %s) WHERE id = %s",
                (new_hold_expiry, booking_id),
            )
        conn.commit()
    return True


def mark_payment_paid(order_id: str) -> str:
    """Deposit paid in full. Confirms the booking unless its dates now conflict with another
    booking that currently holds the calendar (e.g. this hold expired and someone else's booking
    legitimately took the dates before this late ORDER_COMPLETED arrived) - in that case the
    payment is still recorded as paid (the money is real), but the booking is flipped to a
    non-blocking 'needs review' status instead of 'Booking confirmed', and the caller is expected
    to alert a human (see main.py). Returns 'not_found', 'confirmed', or 'conflict'."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_payments
                SET status = 'paid', last_event_type = 'ORDER_COMPLETED', paid_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (order_id,),
            )
            row = cur.fetchone()
            if row is None:
                return 'not_found'
            booking_id = row[0]

            cur.execute(
                "SELECT property_id, arrival_date, departure_date FROM bookings WHERE id = %s",
                (booking_id,),
            )
            property_id, arrival_date, departure_date = cur.fetchone()

            # Mirrors BookingQuerySet.holding()/overlapping() in klt-web's bookings/models.py.
            cur.execute(
                """
                SELECT 1 FROM bookings
                WHERE property_id = %s
                  AND id != %s
                  AND arrival_date < %s
                  AND departure_date > %s
                  AND (
                    enquiry_status = ANY(%s)
                    OR (enquiry_status = ANY(%s) AND hold_expires_at IS NULL)
                    OR (enquiry_status = ANY(%s) AND hold_expires_at > now())
                  )
                LIMIT 1
                """,
                (
                    property_id, booking_id, departure_date, arrival_date,
                    _BLOCKING_VALID_STATUSES, _BLOCKING_PROVISIONAL_STATUSES, _BLOCKING_PROVISIONAL_STATUSES,
                ),
            )
            conflict = cur.fetchone() is not None

            status = 'Payment received - needs review' if conflict else 'Booking confirmed'
            cur.execute(
                "UPDATE bookings SET enquiry_status = %s, last_updated = now() WHERE id = %s",
                (status, booking_id),
            )
        conn.commit()
    return 'conflict' if conflict else 'confirmed'


def mark_payment_failed(order_id: str, event_type: str) -> bool:
    """A deposit payment attempt was declined or failed, or its order was cancelled. Recorded on
    the Payment row and nothing else (2026-10-04, per Thomas): the booking keeps its status and
    its hold, so the guest can simply try again. People's first attempt fails often enough -
    a mistyped number, a bank's fraud check - that closing the booking and releasing the dates on
    one decline, as this used to, turned an ordinary retry into a lost reservation. Time is the
    only thing that releases the dates: hold_expires_at running out, which klt-web's
    expire_stale_holds() turns into 'Hold expired'.

    The Payment goes back to 'pending' - still awaited, exactly as before the attempt, which is a
    state every klt-web page already handles. last_event_type and failed_at keep the record of
    the attempt for staff. A row already 'paid' is left alone: a late event for an earlier
    attempt must not undo the payment that followed it.

    ORDER_CANCELLED means the order itself can no longer be paid, so its id and checkout link are
    cleared; klt-web's pay page creates a fresh order the next time the guest opens it.

    Returns False if no Payment row matches order_id."""
    order_is_dead = event_type == 'ORDER_CANCELLED'
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_payments
                SET status = 'pending', last_event_type = %s, failed_at = now(),
                    revolut_order_id = CASE WHEN %s THEN NULL ELSE revolut_order_id END,
                    revolut_checkout_url = CASE WHEN %s THEN NULL ELSE revolut_checkout_url END
                WHERE revolut_order_id = %s AND status <> 'paid'
                RETURNING booking_id
                """,
                (event_type, order_is_dead, order_is_dead, order_id),
            )
            found = cur.fetchone() is not None
            if not found:
                # Already paid: the order is ours, there is just nothing to record.
                cur.execute("SELECT 1 FROM booking_payments WHERE revolut_order_id = %s", (order_id,))
                found = cur.fetchone() is not None
        conn.commit()
    return found


# --- Balance-payment mutators (booking_balance_payments, klt-web's BalancePayment model) -------
#
# Deliberately NOT a "try booking_payments, then fall back to booking_balance_payments" branch
# bolted onto the four functions above: the deposit stage's hold-extension/date-conflict logic
# exists because the deposit is what holds the calendar slot open. By the time a balance payment
# exists at all, the booking is already confirmed and the slot is already locked in - there's no
# hold to extend and no conflict to check, so these are deliberately simpler, standalone functions
# rather than reused/branched versions of the deposit ones. As of 2026-08-20 these are wired but
# unreachable in production - see main.py's revolut_booking_deposit_callback(), whose route-level
# guard returns before any dispatch code (deposit or balance) ever runs.

def mark_balance_payment_in_progress(order_id: str, event_type: str) -> bool:
    """Covers IN_PROGRESS_EVENTS and ORDER_PAYMENT_AUTHENTICATED alike - unlike the deposit
    version, there's no hold to extend either way, so both collapse to the same simple status
    update. Returns False if no BalancePayment row matches order_id."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_balance_payments
                SET status = 'in_progress', last_event_type = %s, in_progress_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (event_type, order_id),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


def mark_balance_payment_paid(order_id: str) -> bool:
    """Balance paid in full. No conflict check and no enquiry_status change - the booking is
    already 'Booking confirmed' from the deposit stage, and there's no separate status literal for
    "balance also paid" in klt-web's env_settings.VALID_BOOKING_STATUSES to set it to. Returns
    False if no BalancePayment row matches order_id."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_balance_payments
                SET status = 'paid', last_event_type = 'ORDER_COMPLETED', paid_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (order_id,),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


def mark_balance_payment_failed(order_id: str, event_type: str) -> bool:
    """Balance payment explicitly declined/failed/cancelled - just record it, since there's no
    hold to release and the booking's own enquiry_status stays 'Booking confirmed' either way (the
    guest can simply retry). Returns False if no BalancePayment row matches order_id."""
    status = FAILURE_STATUS_BY_EVENT.get(event_type, 'failed')
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_balance_payments
                SET status = %s, last_event_type = %s, failed_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (status, event_type, order_id),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


# --- Tourist-tax mutators (booking_tourist_tax, klt-web's TouristTax model) ---------------------
#
# Same standalone reasoning as the balance-payment trio above: no hold to extend, no conflict to
# check, the booking is already confirmed by the time a tourist-tax payment happens. As of
# 2026-08-30 these are wired but unreachable in production, same as the balance trio - see
# main.py's revolut_booking_deposit_callback(), whose route-level guard returns before any
# dispatch code (deposit, balance, or tourist tax) ever runs. Retiring the legacy
# /revolut/callback route (still live, still processing real guests' tourist-tax payments via the
# old system) is a separate, later decision - not done as part of adding these.

def mark_tourist_tax_in_progress(order_id: str, event_type: str) -> bool:
    """Returns False if no TouristTax row matches order_id."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_tourist_tax
                SET status = 'in_progress', last_event_type = %s, in_progress_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (event_type, order_id),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


def mark_tourist_tax_paid(order_id: str) -> bool:
    """Tourist tax paid in full. No conflict check and no enquiry_status change, same reasoning as
    mark_balance_payment_paid. Returns False if no TouristTax row matches order_id."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_tourist_tax
                SET status = 'paid', last_event_type = 'ORDER_COMPLETED', paid_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (order_id,),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


def mark_tourist_tax_failed(order_id: str, event_type: str) -> bool:
    """Tourist tax payment explicitly declined/failed/cancelled - just record it, the guest can
    retry. Returns False if no TouristTax row matches order_id."""
    status = FAILURE_STATUS_BY_EVENT.get(event_type, 'failed')
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_tourist_tax
                SET status = %s, last_event_type = %s, failed_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (status, event_type, order_id),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


# --- Owner-invoice mutators (finance_owner_invoices, klt-web's OwnerInvoice model) ---------------
#
# 2026-10-09: a CLEANS_MONTHLY invoice (cleans, meet & greet and any ad-hoc costs billed with them)
# carries a Revolut order tagged klt-web:owner-invoice-<id>. These flip its status on the order's
# events, as the last fallback after every guest payment table. A paid invoice is never moved back
# by a late in-progress or failure event. Returns False if no OwnerInvoice matches order_id.

def mark_owner_invoice_in_progress(order_id: str, event_type: str) -> bool:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE finance_owner_invoices
                SET status = CASE WHEN status = 'paid' THEN status ELSE 'in_progress' END,
                    last_event_type = %s, in_progress_at = now()
                WHERE revolut_order_id = %s
                RETURNING id
                """,
                (event_type, order_id),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


def mark_owner_invoice_paid(order_id: str) -> bool:
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE finance_owner_invoices
                SET status = 'paid', last_event_type = 'ORDER_COMPLETED',
                    paid_at = COALESCE(paid_at, now())
                WHERE revolut_order_id = %s
                RETURNING id
                """,
                (order_id,),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


def mark_owner_invoice_failed(order_id: str, event_type: str) -> bool:
    status = FAILURE_STATUS_BY_EVENT.get(event_type, 'failed')
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE finance_owner_invoices
                SET status = CASE WHEN status = 'paid' THEN status ELSE %s END,
                    last_event_type = %s, failed_at = now()
                WHERE revolut_order_id = %s
                RETURNING id
                """,
                (status, event_type, order_id),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


# --- Supplementary-payment mutators (booking_supplementary_payments, klt-web's
# --- SupplementaryPayment model) -----------------------------------------------------------------
#
# 2026-09: on-demand top-up payments for a self-serve date change or guest addition on an already
# fully-paid booking (see that model's own docstring in klt-web). Same standalone
# in-progress/paid/failed trio shape as tourist tax above, and the same current unreachable status
# (main.py's route-level guard). Deliberately thin, unlike mark_payment_paid's own conflict-check/
# enquiry_status side effect: a SupplementaryPayment's actual effect (applying a staged date
# change or guest addition to Booking/Charge/BookingGuest, including its own date-conflict re-
# check) is real Django ORM logic (SupplementaryPayment.apply(), bookings/utils.py::
# apply_supplementary_payment() in klt-web) that this module - no Django import possible here, see
# the module docstring - can't run. These three functions only ever flip status/timestamps; klt-web
# applies the staged change lazily the next time any Manage Booking hub page is loaded for that
# booking (_manage_nav_context()'s sweep), the same "confirmed on next visit" norm the rest of
# this dormant pipeline already has while it's off.

def mark_supplementary_payment_in_progress(order_id: str, event_type: str) -> bool:
    """Payment attempt detected but not yet resolved - extends hold_expires_at the same way
    mark_payment_in_progress() does for a brand-new reservation's own hold, so a kind='date_change'
    row's requested dates don't lose their hold mid-payment (harmless no-op update for
    kind='guest_add', which never sets hold_expires_at in the first place). Returns False if no
    SupplementaryPayment row matches order_id."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_supplementary_payments
                SET status = 'in_progress', last_event_type = %s, in_progress_at = now(),
                    hold_expires_at = now() + (
                        SELECT (revolut_hold_extension_minutes || ' minutes')::interval
                        FROM booking_settings WHERE id = 1
                    )
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (event_type, order_id),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


def mark_supplementary_payment_authenticated(order_id: str) -> bool:
    """ORDER_PAYMENT_AUTHENTICATED - swaps the hold to the full payment-clearing window, mirroring
    mark_payment_authenticated() exactly (see its own docstring for why). Returns False if no
    SupplementaryPayment row matches order_id."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_supplementary_payments
                SET status = 'in_progress', last_event_type = 'ORDER_PAYMENT_AUTHENTICATED', in_progress_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id, in_progress_at
                """,
                (order_id,),
            )
            row = cur.fetchone()
            if row is None:
                return False
            booking_id, in_progress_at = row

            cur.execute("SELECT payment_clearing_business_days FROM booking_settings WHERE id = 1")
            (business_days,) = cur.fetchone()
            new_hold_expiry = _add_business_days(in_progress_at, business_days)

            cur.execute(
                "UPDATE booking_supplementary_payments SET hold_expires_at = %s WHERE revolut_order_id = %s",
                (new_hold_expiry, order_id),
            )
        conn.commit()
    return True


def mark_supplementary_payment_paid(order_id: str) -> bool:
    """Marks the payment paid - does NOT apply the staged date-change/guest-add itself, see this
    section's own header comment. Returns False if no SupplementaryPayment row matches order_id."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_supplementary_payments
                SET status = 'paid', last_event_type = 'ORDER_COMPLETED', paid_at = now()
                WHERE revolut_order_id = %s
                RETURNING booking_id
                """,
                (order_id,),
            )
            found = cur.fetchone() is not None
        conn.commit()
    return found


def mark_supplementary_payment_failed(order_id: str, event_type: str) -> bool:
    """A payment attempt for a date change or an added guest was declined or failed - the guest
    can retry from the same checkout page, so the row goes back to 'pending' (2026-10-04, same
    rule as mark_payment_failed): klt-web only counts a 'pending' or 'in_progress' date change as
    holding its new dates (SupplementaryPaymentQuerySet.holding_dates), so recording 'declined'
    here released them on the first failed card. last_event_type and failed_at keep the record.
    A cancelled order cannot be retried and is still recorded as 'cancelled'. A row already
    'paid' is left alone. Returns False if no SupplementaryPayment row matches order_id."""
    status = 'cancelled' if event_type == 'ORDER_CANCELLED' else 'pending'
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE booking_supplementary_payments
                SET status = %s, last_event_type = %s, failed_at = now()
                WHERE revolut_order_id = %s AND status <> 'paid'
                RETURNING booking_id
                """,
                (status, event_type, order_id),
            )
            found = cur.fetchone() is not None
            if not found:
                cur.execute("SELECT 1 FROM booking_supplementary_payments WHERE revolut_order_id = %s", (order_id,))
                found = cur.fetchone() is not None
        conn.commit()
    return found


def mark_sage_connected(access_token: str, refresh_token: str, expires_at) -> None:
    """Persists the result of the one-time Sage One OAuth2 grant (main.py::sage_oauth_callback) -
    the only write this module makes outside the booking-payment tables above, and the only writer
    of finance_sage_settings from outside klt-web itself.

    UPSERT, not UPDATE: finance_sage_settings is a Django singleton (pk always 1, see
    finance.models.SageSettings.load()'s own get_or_create(pk=1) pattern) that's created lazily -
    there may be no row at all yet if nobody's called .load() against the real database before
    now. default_tax_rate_id is deliberately left out of both the INSERT and the UPDATE - that
    field is set by hand later, via klt-web's own Settings > Payments page, once Thomas has looked
    up the real Sage-side id; this function only ever touches the OAuth token half."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO finance_sage_settings (id, access_token, refresh_token, token_expires_at)
                VALUES (1, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    access_token = EXCLUDED.access_token,
                    refresh_token = EXCLUDED.refresh_token,
                    token_expires_at = EXCLUDED.token_expires_at
                """,
                (access_token, refresh_token, expires_at),
            )
        conn.commit()


def nudge_bank_transfer_matching() -> None:
    """Money came into one of our Revolut Business accounts (the business-transfer webhook): stamps
    klt-web's booking_transfer_accounts.nudged_at, and klt-web's scheduler runs match_bank_transfers
    at its next tick rather than within 5 minutes (klt-web's BANK_TRANSFER_PLAN.md, 9 December 2026).
    Nothing more: klt-web reads the money from Revolut's own API, never from this webhook's word."""
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE booking_transfer_accounts SET nudged_at = now()")
        conn.commit()
