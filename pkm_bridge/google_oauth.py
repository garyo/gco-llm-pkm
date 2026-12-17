"""Google OAuth2 authentication handler for Google APIs (Calendar, Gmail, etc.)."""

import os
import secrets
from datetime import datetime, timedelta
from typing import Dict, Optional
from urllib.parse import urlencode

from .http_session import HttpSession

TOKEN_URL = "https://oauth2.googleapis.com/token"

CALENDAR_SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/calendar.events",
]

# One consent covers reading mail, drafting it, and managing Google Group
# members (e.g. adding beta testers), all stored as the account's Gmail token.
# gmail.compose also permits sending; the tools only ever create drafts.
GMAIL_SCOPE_READ = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SCOPE_COMPOSE = "https://www.googleapis.com/auth/gmail.compose"
GROUP_MEMBER_SCOPE = "https://www.googleapis.com/auth/admin.directory.group.member"
GMAIL_SCOPES = [GMAIL_SCOPE_READ, GMAIL_SCOPE_COMPOSE, GROUP_MEMBER_SCOPE]


def missing_scopes(granted: Optional[str], required: list[str]) -> list[str]:
    """Which of `required` aren't in a token's space-delimited `granted` scopes."""
    have = set((granted or "").split())
    return [s for s in required if s not in have]


class GoogleOAuth:
    """Handle Google OAuth2 authentication flow for Google APIs.

    Supports multiple Google APIs (Calendar, Gmail, etc.) by parameterizing
    scopes and redirect URI, and multiple Google accounts by taking each
    account's OAuth client. Defaults to Calendar scopes and the
    GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET client.
    """

    AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"

    def __init__(
        self,
        scopes: list[str] | None = None,
        redirect_uri_env: str = "GOOGLE_REDIRECT_URI",
        client_id: str | None = None,
        client_secret: str | None = None,
        login_hint: str | None = None,
    ):
        """Initialize OAuth handler.

        Args:
            scopes: OAuth scopes to request. Defaults to Calendar scopes.
            redirect_uri_env: Environment variable name for redirect URI.
            client_id, client_secret: The OAuth client; defaults from the environment.
            login_hint: Address Google's consent screen should preselect.
        """
        self.client_id = client_id or os.getenv("GOOGLE_CLIENT_ID")
        self.client_secret = client_secret or os.getenv("GOOGLE_CLIENT_SECRET")
        self.redirect_uri = os.getenv(redirect_uri_env)
        self.scopes = scopes or CALENDAR_SCOPES
        self.login_hint = login_hint
        self.http = HttpSession()

        if not all([self.client_id, self.client_secret, self.redirect_uri]):
            raise ValueError(
                "Google OAuth credentials not configured. "
                "Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, and GOOGLE_REDIRECT_URI"
            )

    def get_authorization_url(self, state: Optional[str] = None) -> Dict[str, str]:
        """Generate OAuth authorization URL for user to visit.

        Args:
            state: Optional state parameter for CSRF protection.
                   If not provided, a random one will be generated.

        Returns:
            Dict with 'url' and 'state' keys
        """
        if state is None:
            state = secrets.token_urlsafe(32)

        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),  # Space-delimited scopes
            "access_type": "offline",  # Request refresh token
            "state": state,
            "prompt": "consent",  # Force consent to ensure refresh token
        }
        if self.login_hint:
            params["login_hint"] = self.login_hint

        url = f"{self.AUTHORIZE_URL}?{urlencode(params)}"

        return {"url": url, "state": state}

    def credentials(self, access_token: str, refresh_token: Optional[str] = None):
        """Credentials for googleapiclient, built from a token this client issued."""
        from google.oauth2.credentials import Credentials

        return Credentials(
            token=access_token,
            refresh_token=refresh_token,
            token_uri=TOKEN_URL,
            client_id=self.client_id,
            client_secret=self.client_secret,
        )

    def exchange_code(self, code: str) -> Dict[str, any]:
        """Exchange authorization code for access token.

        Args:
            code: Authorization code from callback

        Returns:
            Dict with token information:
            - access_token: Access token
            - refresh_token: Refresh token
            - expires_at: Expiration datetime
            - token_type: Token type (usually "Bearer")
            - scope: Granted scopes

        Raises:
            requests.HTTPError: If token exchange fails
        """
        data = {
            "code": code,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": self.redirect_uri,
            "grant_type": "authorization_code",
        }

        response = self.http.post(TOKEN_URL, data=data)
        response.raise_for_status()

        token_data = response.json()

        # Calculate expiration time
        expires_in = token_data.get("expires_in", 3600)
        expires_at = datetime.utcnow() + timedelta(seconds=expires_in)

        return {
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get("refresh_token"),
            "expires_at": expires_at,
            "token_type": token_data.get("token_type", "Bearer"),
            "scope": token_data.get("scope", " ".join(self.scopes)),
        }

    def refresh_token(self, refresh_token: str) -> Dict[str, any]:
        """Refresh an expired access token.

        Args:
            refresh_token: Refresh token from previous authorization

        Returns:
            Dict with new token information (same format as exchange_code)

        Raises:
            requests.HTTPError: If token refresh fails
        """
        data = {
            "refresh_token": refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "refresh_token",
        }

        response = self.http.post(TOKEN_URL, data=data)
        response.raise_for_status()

        token_data = response.json()

        # Calculate expiration time
        expires_in = token_data.get("expires_in", 3600)
        expires_at = datetime.utcnow() + timedelta(seconds=expires_in)

        return {
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get(
                "refresh_token", refresh_token
            ),  # Use old if not provided
            "expires_at": expires_at,
            "token_type": token_data.get("token_type", "Bearer"),
            "scope": token_data.get("scope", " ".join(self.scopes)),
        }

    def is_token_expired(self, expires_at: datetime, buffer_seconds: int = 300) -> bool:
        """Check if a token is expired or about to expire.

        Args:
            expires_at: Token expiration datetime
            buffer_seconds: Seconds before expiration to consider token expired
                           (default 5 minutes)

        Returns:
            True if token is expired or will expire soon
        """
        if not expires_at:
            return False

        buffer = timedelta(seconds=buffer_seconds)
        return datetime.utcnow() >= (expires_at - buffer)
