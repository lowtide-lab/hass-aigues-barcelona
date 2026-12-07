"""Constants definition."""

from datetime import time
from datetime import timedelta

DOMAIN = "aigues_barcelona"

CONF_CONTRACT = "contract"
CONF_API_KEY = "api_key"
CONF_MINTER_URL = "minter_url"
CONF_VALUE = "value"

ATTR_LAST_MEASURE = "Last measure"
ATTR_LAST_POLL = "Last poll"

# One poll a day at a fixed local time. The readings arrive one to four days
# late, so asking more often tells you nothing new, and every poll that finds the
# hour-long token expired costs a login.
UPDATE_TIME = time(6, 15)

# A scheduled poll that fails is tried once more this much later.
RETRY_DELAY = timedelta(hours=6)

API_HOST = "api.aiguesdebarcelona.cat"
API_COOKIE_TOKEN = "ofexTokenJwt"

API_ERROR_TOKEN_REVOKED = "JWT Token Revoked"

# Real Chrome, and out through London. The site sits behind a WAF that turns
# some datacenter ranges away; London got through where San Francisco and
# Amsterdam did not. Only the reCAPTCHA token comes from there, so a range that
# stops working costs a token, never the credentials.
BQL_ENDPOINT = "https://production-lon.browserless.io/chrome/bql"

# Hardcoded in the site's own bundle, as recaptchaSiteCode.
RECAPTCHA_SITEKEY = "6LfPoasUAAAAAL5M1txzF5PJ91udHgE5PMm0JWWS"

# Where the login state lives inside hass.data[DOMAIN], and on disk.
AUTH_STATE = "auth_state"
STORAGE_KEY = f"{DOMAIN}.auth"
STORAGE_VERSION = 1

# Renew a little before the hour is up, so a poll does not start with a
# credential that dies halfway through.
TOKEN_REFRESH_MARGIN = timedelta(minutes=5)

# Logins outside the daily schedule (restarts, reloads) are allowed only this
# long after the last one, and the clock survives restarts, so a busy evening of
# restarts costs at most one login. The scheduled poll and its retry ignore it.
LOGIN_COOLDOWN = timedelta(hours=20)

# After a failure that only waiting can fix, stay away rather than spending a
# login discovering the same thing at the next poll. A little under RETRY_DELAY
# so the scheduled retry is not blocked by it.
LOGIN_BACKOFF = timedelta(hours=5, minutes=50)
