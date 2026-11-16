"""
Global settings and configuration values for the KLT application.

This module contains configuration settings, API credentials, and constants
used throughout the application.
"""
import os
from default.google.accounts import KLTGoogleAccount

try:
    # Check if running in deployed environment (e.g., on a server) 
    # where environment variables are set directly
    LOCAL: bool = os.getenv('LOCAL').lower() == 'true'
except Exception:
    # Load environment variables from .env file
    from dotenv import load_dotenv
    load_dotenv()
    LOCAL: bool = os.getenv('LOCAL').lower() == 'true'


#######################################################
# APPLICATION SETTINGS
#######################################################

# Debug/Test mode flag
TEST: bool = os.getenv('TEST', 'False').lower() == 'true'

# Website information
WEBSITE_LINK: str = 'https://www.algarvebeachapartments.com/'
KLT_WEBHOOK_URL: str = os.getenv('KLT_WEBHOOK_URL')

# Default language
DEFAULT_LANGUAGE = 'EN-GB'


#######################################################
# FILESYSTEM SETTINGS
#######################################################

# Directory paths
DIR: str = os.getcwd()
LOCAL_STORAGE_DIR: str = os.path.abspath('cache')

# Database configuration
DATABASE_NAME: str = os.getenv('DATABASE_NAME')
DATABASE_PATH: str = os.path.join(DIR, DATABASE_NAME)

# Shared Postgres (Railway) - the actual database klt-web's Django app reads/writes. Distinct var
# names from DATABASE_NAME above, which is klt-hooks' own legacy local SQLite file - not the same
# database. Used only by postgres_bookings.py, kept separate from the default/database/ SQLite layer.
POSTGRES_DATABASE_HOST: str = os.getenv('POSTGRES_DATABASE_HOST')
POSTGRES_DATABASE_PORT: str = os.getenv('POSTGRES_DATABASE_PORT', '5432')
POSTGRES_DATABASE_NAME: str = os.getenv('POSTGRES_DATABASE_NAME')
POSTGRES_DATABASE_USER: str = os.getenv('POSTGRES_DATABASE_USER')
POSTGRES_DATABASE_PASSWORD: str = os.getenv('POSTGRES_DATABASE_PASSWORD')


#######################################################
# PROPERTY SETTINGS
#######################################################

# List of managed properties
PROPERTIES: tuple[str, ...] = (
    'Quinta da Barracuda', 
    'Clube do Monaco', 
    'Parque da Corcovada'
)

# Valid booking status values. Trimmed 2026-08-25 to match klt-web's env_settings.py - see
# postgres_bookings.py's _BLOCKING_VALID_STATUSES comment for why. Not actually imported/used
# anywhere in klt-hooks (postgres_bookings.py keeps its own separate copy for the real logic).
VALID_BOOKING_STATUSES: tuple[str, ...] = (
    'Booking confirmed',
)


#######################################################
# BOOKING PLATFORM SETTINGS
#######################################################

# Supported booking platforms
PLATFORMS: tuple[str, ...] = (
    'Airbnb',
    'Booking.com',
    'Vrbo'
)

# Currency conversion rate
GBP_EUR_EXCHANGE_RATE: float = 1.1111


#######################################################
# PLATFORM CREDENTIALS
#######################################################

# Credentials loaded from environment variables
# These are now stored in the .env file (keep it private!)

# PIMS credentials
PIMS_USERNAME: str = os.getenv('PIMS_USERNAME', '')
PIMS_PASSWORD: str = os.getenv('PIMS_PASSWORD', '')

# Booking.com credentials
BOOKINGCOM_USERNAME: str = os.getenv('BOOKINGCOM_USERNAME', '')
BOOKINGCOM_PASSWORD: str = os.getenv('BOOKINGCOM_PASSWORD', '')

# VRBO credentials
VRBO_USERNAME: str = os.getenv('VRBO_USERNAME', '')
VRBO_PASSWORD: str = os.getenv('VRBO_PASSWORD', '')

# API Keys
DEEPL_KEY: str = os.getenv('DEEPL_KEY', '')

# TMT credentials
TMT_USERNAME: str = os.getenv('TMT_USERNAME', '')
TMT_PASSWORD: str = os.getenv('TMT_PASSWORD', '')


#######################################################
# GOOGLE CREDENTIALS & ACCOUNTS
#######################################################

if LOCAL:  
    GOOGLE_API_CREDENTIALS = os.path.abspath(os.getenv('GOOGLE_CREDS_DIR', None))
else:
    GOOGLE_API_CREDENTIALS = (
        {
            "type": os.getenv("type"),
            "project_id": os.getenv("project_id"),
            "private_key_id": os.getenv("private_key_id"),
            "private_key": '\n'.join(os.getenv("private_key").split('\\n')),
            "client_email": os.getenv("client_email"),
            "client_id": os.getenv("client_id"),
            "auth_uri": os.getenv("auth_uri"),
            "token_uri": os.getenv("token_uri"),
            "auth_provider_x509_cert_url": os.getenv("auth_provider_x509_cert_url"),
            "client_x509_cert_url": os.getenv("client_x509_cert_url"),
            "universe_domain": os.getenv("universe_domain"),
        },
        os.getenv('GOOGLE_API_SERVICE_ACCOUNT_USERNAME'),
    )

TeamAtABA = KLTGoogleAccount(details=os.getenv('TEAM_@_ABA').split(';'), credentials=GOOGLE_API_CREDENTIALS, local=LOCAL)
ThomasAtABA = KLTGoogleAccount(details=os.getenv('THOMAS_@_ABA').split(';'), credentials=GOOGLE_API_CREDENTIALS, local=LOCAL)
KevinAtABA = KLTGoogleAccount(details=os.getenv('KEVIN_@_ABA').split(';'), credentials=GOOGLE_API_CREDENTIALS, local=LOCAL)

# Default account for Google API operations
DEFAULT_ACCOUNT = KLTGoogleAccount(details=os.getenv('DEFAULT_ACCOUNT').split(';'), credentials=GOOGLE_API_CREDENTIALS, local=LOCAL)


##################################################
# BANKING CREDENTIALS
##################################################

REVOLUT_MERCHANT_API_SECRET_KEY = os.getenv('REVOLUT_MERCHANT_API_SECRET_KEY')
REVOLUT_MERCHANT_API_SIGNING_KEY = os.getenv('REVOLUT_MERCHANT_API_SIGNING_KEY')
REVOLUT_MERCHANT_API_VERSION = os.getenv('REVOLUT_MERCHANT_API_VERSION')
REVOLUT_BASE_PAYMENT_LINK = 'https://checkout.revolut.com/payment-link/'

# Separate webhook subscription from the tourist-tax one above - registered via klt-web's
# bookings/management/commands/register_revolut_deposit_webhook.py, own signing secret.
REVOLUT_BOOKING_DEPOSIT_WEBHOOK_SIGNING_KEY = os.getenv('REVOLUT_BOOKING_DEPOSIT_WEBHOOK_SIGNING_KEY')

REVOLUT_BUSINESS_API_REFRESH_TOKEN = os.getenv('REVOLUT_BUSINESS_API_REFRESH_TOKEN')
REVOLUT_BUSINESS_API_CLIENT_ASSERTION = os.getenv('REVOLUT_BUSINESS_API_CLIENT_ASSERTION')
REVOLUT_BUSINESS_API_VERSION = os.getenv('REVOLUT_BUSINESS_API_VERSION')
REVOLUT_BUSINESS_API_SIGNING_KEY = os.getenv('REVOLUT_BUSINESS_API_SIGNING_KEY')

# Own signing secret for the Business API's owner-payout transfer-state webhook (separate
# subscription from REVOLUT_BOOKING_DEPOSIT_WEBHOOK_SIGNING_KEY above), registered via klt-web's
# finance/management/commands/register_revolut_business_transfer_webhook.py. NOT the same key as
# REVOLUT_BUSINESS_API_SIGNING_KEY above, which signs the OAuth JWT client assertion, not webhook
# payloads.
REVOLUT_BUSINESS_TRANSFER_WEBHOOK_SIGNING_KEY = os.getenv('REVOLUT_BUSINESS_TRANSFER_WEBHOOK_SIGNING_KEY')

# Wise webhook automation is paused (2026-08-18) - Personal API tokens can't retrieve balance
# statements for Portugal-based accounts, which blocked automated reference matching. Left unset
# deliberately: this is Wise's real *production* public key, which was never confirmed (only a
# labelled-sandbox key was found) - see wise.py::verify_wise_payload_signature(), which treats an
# unset key as "verification not yet active" rather than silently trusting an unconfirmed one.
WISE_WEBHOOK_PUBLIC_KEY = os.getenv('WISE_WEBHOOK_PUBLIC_KEY', '')


##################################################
# SAGE ONE OAUTH CREDENTIALS
##################################################

# klt-web's registered Sage One (Portugal) developer-app credentials (same client_id/client_secret
# set in klt-web's own env_settings.py) - used only for the one-time OAuth2 authorization-code
# exchange (main.py::sage_oauth_callback, sage_oauth.py), since klt-hooks is the only piece of this
# system with a real, publicly-reachable HTTPS URL for Sage to redirect back to. The signing secret
# used for actual Sage API calls (contacts/invoices) is NOT needed here - that only matters for the
# ongoing signed requests klt-web itself makes (libraries/accounting/sage.py), never for this
# token exchange.
SAGE_CLIENT_ID = os.getenv('SAGE_CLIENT_ID')
SAGE_CLIENT_SECRET = os.getenv('SAGE_CLIENT_SECRET')


##################################################
# TOURIST TAX SETTINGS
##################################################

TOURIST_TAX_PER_NIGHT = 2.0  # Flat rate per night for tourist tax calculation
TT_CHECK = int(os.getenv('TT_CHECK'))
# WhatsApp Cloud API webhook (main.py::whatsapp_webhook, 15 November 2026; klt-web's
# WHATSAPP_PLAN.md). META_APP_SECRET is our Meta app's secret, the same value klt-web holds: Meta
# signs every webhook with it (X-Hub-Signature-256). META_WEBHOOK_VERIFY_TOKEN is any string we
# choose, entered in the app's webhook settings too: Meta sends it back once, when the callback
# address is saved, to check the address is ours.
META_APP_SECRET = os.getenv('META_APP_SECRET', '').strip()
META_WEBHOOK_VERIFY_TOKEN = os.getenv('META_WEBHOOK_VERIFY_TOKEN', '').strip()
