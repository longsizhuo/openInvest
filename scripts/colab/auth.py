"""Shared Google user OAuth, credential loading, and secret redaction."""

import json
import logging
import math
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
_REFRESH_MARGIN_S = 300


class AuthError(RuntimeError):
    """An actionable Google API error safe to show to the user."""


def https_url(value: str, label: str) -> str:
    """Validate an HTTPS target without putting its contents in diagnostics."""
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, TypeError, ValueError):
        raise AuthError(f"Invalid {label} URL.") from None
    if url.scheme != "https" or not url.host or url.userinfo or url.fragment:
        raise AuthError(f"The {label} URL must use HTTPS without embedded credentials or a fragment.")
    return str(url)


def json_object(raw: str | bytes, label: str) -> dict:
    """Decode a JSON object without exposing its content on failure."""
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise AuthError(f"Invalid JSON in {label}.") from None
    if not isinstance(value, dict):
        raise AuthError(f"Expected a JSON object in {label}.")
    return value


def read_credentials(path: Path) -> dict:
    """Read a credential file without revealing its path or contents in errors."""
    try:
        raw = path.expanduser().read_bytes()
    except (OSError, RuntimeError, ValueError):
        raise AuthError("Cannot read the Colab credential file. Check the configured path and permissions.") from None
    return json_object(raw, "OAuth credential file")


def adc_path() -> Path:
    """Locate user ADC from Google or gcloud configuration."""
    explicit = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if explicit:
        return Path(explicit)
    config = os.environ.get("CLOUDSDK_CONFIG")
    if config:
        root = Path(config)
    elif os.name == "nt" and os.environ.get("APPDATA"):
        root = Path(os.environ["APPDATA"]) / "gcloud"
    else:
        root = Path.home() / ".config" / "gcloud"
    return root / "application_default_credentials.json"


def validate_quota_project(value: str | None) -> str | None:
    """Validate a configured value for the x-goog-user-project header."""
    if value not in (None, "") and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", value)):
        raise AuthError("Invalid Google quota project.")
    return value


def quiet_http_logs() -> None:
    """Suppress HTTP request traces that can expose sensitive URL parameters."""
    for logger in ("httpx", "httpcore"):
        logging.getLogger(logger).setLevel(logging.WARNING)


def redact(value, secrets: tuple[str, ...]):
    """Redact known credential strings from nested JSON values and keys."""
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[redacted]")
    elif isinstance(value, list):
        value = [redact(item, secrets) for item in value]
    elif isinstance(value, dict):
        value = {redact(key, secrets): redact(item, secrets) for key, item in value.items()}
    return value


def _expiry(value) -> float | None:
    """Normalize a cached token expiry from a Unix timestamp or ISO string."""
    if value is None:
        return None
    try:
        if isinstance(value, str):
            when = datetime.fromisoformat(value)
            epoch = (when.replace(tzinfo=UTC) if when.tzinfo is None else when).timestamp()
        elif type(value) in (int, float):
            epoch = float(value)
        else:
            raise ValueError
    except (ValueError, OverflowError, OSError):
        raise AuthError("Invalid expiry in the OAuth credentials.") from None
    if not math.isfinite(epoch):
        raise AuthError("Invalid expiry in the OAuth credentials.")
    return epoch


def _access_token(value) -> str:
    """Check that a bearer token is suitable for an HTTP header."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._~+/\-]+=*", value):
        raise AuthError("The OAuth access token has an invalid format.")
    return value


class AccessTokenProvider:
    """Cache access tokens in memory and refresh authorized-user credentials."""

    def __init__(self, client: httpx.Client, credentials: dict, timeout: float = 300.0) -> None:
        """Initialize the cache from a Google credential object or a static token."""
        if credentials.get("type", "authorized_user") != "authorized_user":
            raise AuthError("Colab credentials must be a Google authorized_user JSON object.")
        self._client = client
        self._timeout = timeout
        token = credentials.get("access_token") or credentials.get("token")
        self._token = _access_token(token) if token is not None else None
        self._expires_at = _expiry(credentials.get("expires_at", credentials.get("expiry")))
        self._expiry_is_estimated = False
        self._refresh_token = credentials.get("refresh_token")
        self._client_id = credentials.get("client_id")
        self._client_secret = credentials.get("client_secret")
        self.quota_project_id = credentials.get("quota_project_id")
        if self.can_refresh:
            if not all(isinstance(value, str) and value for value in (
                self._refresh_token, self._client_id, self._client_secret,
            )):
                raise AuthError("OAuth refresh requires refresh_token, client_id, and client_secret strings.")
            self._token_uri = https_url(credentials.get("token_uri") or DEFAULT_TOKEN_URI, "OAuth token")
        elif not self._token:
            raise AuthError("OAuth credentials must contain an access token or a refresh token.")
        self._known_secrets = {
            value for value in (self._token, self._refresh_token, self._client_secret) if isinstance(value, str) and value
        }

    @property
    def can_refresh(self) -> bool:
        """Indicate whether these credentials carry a refresh token."""
        return bool(self._refresh_token)

    @property
    def expires_at(self) -> float | None:
        """Return the token's declared expiry as a Unix timestamp."""
        return None if self._expiry_is_estimated else self._expires_at

    def get_token(self, *, force_refresh: bool = False) -> str:
        """Return a usable token, refreshing when it is missing, expiring, or rejected."""
        now = time.time()
        if self.can_refresh and (
            force_refresh or self._token is None or self._expires_at is None or self._expires_at - now < _REFRESH_MARGIN_S
        ):
            return self._refresh()
        if self._expires_at is not None and self._expires_at <= now:
            raise AuthError("The static Colab access token has expired. Supply a fresh token.")
        return self._token

    def get_short_lived_token(self, max_ttl_s: float = 7200.0) -> str:
        """Return a token whose declared remaining lifetime fits the handoff limit."""
        expires_at = self.expires_at
        if self.can_refresh:
            self.get_token(force_refresh=expires_at is None or expires_at - time.time() > max_ttl_s)
            expires_at = self.expires_at
        if expires_at is None or not 0 < expires_at - time.time() <= max_ttl_s:
            raise AuthError("Remote handoff requires a short-lived access token with bounded expiry.")
        return self._token

    def _refresh(self) -> str:
        """Exchange the refresh token over HTTPS and atomically update the cache."""
        try:
            response = self._client.post(
                self._token_uri,
                data={
                    "grant_type": "refresh_token", "refresh_token": self._refresh_token,
                    "client_id": self._client_id, "client_secret": self._client_secret,
                },
                timeout=self._timeout, follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise AuthError(f"OAuth token refresh failed ({type(exc).__name__}).") from None
        if not response.is_success:
            raise AuthError(f"OAuth token refresh failed (HTTP {response.status_code}).")
        payload = json_object(response.content, "OAuth token response")
        token = _access_token(payload.get("access_token"))
        try:
            lifetime = float(payload.get("expires_in", 3600))
        except (TypeError, ValueError, OverflowError):
            raise AuthError("Invalid expires_in in the OAuth token response.") from None
        if not math.isfinite(lifetime) or lifetime <= 0:
            raise AuthError("Invalid expires_in in the OAuth token response.")
        refresh_token = payload.get("refresh_token", self._refresh_token)
        if not isinstance(refresh_token, str) or not refresh_token:
            raise AuthError("Invalid refresh_token in the OAuth token response.")
        self._token, self._expires_at, self._refresh_token = token, time.time() + lifetime, refresh_token
        self._expiry_is_estimated = "expires_in" not in payload
        self._known_secrets.update((token, refresh_token))
        return token

    def secret_values(self) -> tuple[str, ...]:
        """Return known secrets with longer strings first so overlapping values are masked."""
        return tuple(sorted(self._known_secrets, key=len, reverse=True))
