"""Sign-in for Claude: OAuth with a one-time code that only the Home Assistant page shows.

The MCP SDK checks PKCE, redirect addresses, client secrets and expiry. This file decides who gets in,
and stores what was granted.

- Registration keeps nothing. A client id is a signed note of what was registered, so strangers cannot
  fill the disk, and only Claude's own redirect addresses are accepted.
- Approval needs a one-time code from the app's page in Home Assistant. No code is active until someone
  asks for one there, so there is no password on the internet to guess.
- Refresh tokens rotate. If one that was already replaced turns up again, that connection is cut off.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .store import Store, digest

SCOPE = "icloud"
REDIRECTS = ("https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback")
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")

CODE_SECONDS = 600
CODE_TRIES = 5
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L

REQUEST_SECONDS = 1800
AUTH_CODE_SECONDS = 120
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 90 * 86400
REUSE_GRACE = 120
KEEP_RETIRED = 14 * 86400


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Pairing:
    """The one-time code. Kept in memory only."""

    def __init__(self) -> None:
        self.code: str | None = None
        self.expires = 0.0
        self.tries = 0

    def open(self) -> str:
        self.code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        self.expires = time.time() + CODE_SECONDS
        self.tries = CODE_TRIES
        return self.code

    def close(self) -> None:
        self.code = None

    @property
    def active(self) -> bool:
        if self.code and time.time() >= self.expires:
            self.code = None
        return self.code is not None

    def redeem(self, typed: str) -> bool:
        """True once for the right code. Wrong guesses use up the code."""
        if not self.active:
            return False
        cleaned = "".join(c for c in typed.upper() if c.isalnum())
        assert self.code is not None
        if hmac.compare_digest(cleaned.encode(), self.code.encode()):
            self.close()
            return True
        self.tries -= 1
        if self.tries <= 0:
            self.close()
        return False


class Provider:
    """Implements the SDK's OAuthAuthorizationServerProvider."""

    def __init__(self, store: Store, pairing: Pairing, public_url: str):
        self.store = store
        self.pairing = pairing
        self.public_url = public_url.rstrip("/")
        self.resource = f"{self.public_url}/mcp"
        self.codes: dict[str, AuthorizationCode] = {}
        self._last_save = 0.0

    # Signing

    def _mac(self, purpose: str, text: str) -> bytes:
        return hmac.new(self.store.key, f"{purpose}:{text}".encode(), hashlib.sha256).digest()

    def _sign(self, purpose: str, value: Any) -> str:
        body = _b64(json.dumps(value, separators=(",", ":")).encode())
        return f"{body}.{_b64(self._mac(purpose, body))}"

    def _open(self, purpose: str, signed: str) -> Any | None:
        body, _, mac = signed.partition(".")
        try:
            if hmac.compare_digest(self._mac(purpose, body), _unb64(mac)):
                return json.loads(_unb64(body))
        except ValueError:
            pass
        return None

    # Clients

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        note = self._open("client", client_id)
        if note is None:
            return None
        method = AUTH_METHODS[note["m"]]
        return OAuthClientInformationFull.model_validate(
            {
                "client_id": client_id,
                "client_id_issued_at": note["t"],
                "client_secret": None if method == "none" else self._mac("secret", client_id).hex(),
                "client_secret_expires_at": None if method == "none" else 0,
                "redirect_uris": [REDIRECTS[i] for i in note["r"]],
                "token_endpoint_auth_method": method,
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_name": "Claude",
                "scope": SCOPE,
            }
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        asked = {str(uri) for uri in client_info.redirect_uris or []}
        allowed = [i for i, uri in enumerate(REDIRECTS) if uri in asked]
        if not allowed:
            raise RegistrationError("invalid_redirect_uri", "Only Claude can connect to this server.")
        if client_info.token_endpoint_auth_method not in AUTH_METHODS:
            raise RegistrationError("invalid_client_metadata", "Unsupported client authentication method.")
        note = {
            "r": allowed,
            "m": AUTH_METHODS.index(client_info.token_endpoint_auth_method),
            "t": int(time.time()),
            "n": secrets.token_hex(4),
        }
        registered = await self.get_client(self._sign("client", note))
        assert registered is not None
        # The SDK sends back the object it handed us, so make that match what was registered.
        for name in type(registered).model_fields:
            setattr(client_info, name, getattr(registered, name))

    # Approval

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") not in (self.resource, self.public_url):
            raise AuthorizeError("invalid_target", "That is not this server's address.")
        request = {
            "c": client.client_id,
            "p": params.model_dump(mode="json"),
            "x": int(time.time()) + REQUEST_SECONDS,
        }
        return f"{self.public_url}/pair?{'r=' + self._sign('request', request)}"

    def pending(self, signed: str) -> dict[str, Any] | None:
        """The sign-in a pairing page belongs to, if it is genuine and recent."""
        request = self._open("request", signed)
        return request if request and request["x"] > time.time() else None

    def approve(self, request: dict[str, Any], typed: str) -> str | None:
        """Trade the right one-time code for the address that sends the browser back to Claude."""
        if not self.pairing.redeem(typed):
            return None
        params = AuthorizationParams.model_validate(request["p"])
        now = time.time()
        self.codes = {k: v for k, v in self.codes.items() if v.expires_at > now}
        code = secrets.token_urlsafe(32)
        self.codes[digest(code)] = AuthorizationCode(
            code=digest(code),
            scopes=[SCOPE],
            expires_at=now + AUTH_CODE_SECONDS,
            client_id=request["c"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=self.resource,
            subject="owner",
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        # Taken out on the first look, right or wrong, so a code works once at most.
        found = self.codes.pop(digest(authorization_code), None)
        return found if found and found.client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        grant_id = secrets.token_hex(8)
        now = int(time.time())
        self.store.grants[grant_id] = {
            "client": client.client_id,
            "created": now,
            "seen": now,
            "refresh": {},
            "access": {},
        }
        return self._issue(grant_id, parent=None)

    # Tokens

    def _issue(self, grant_id: str, parent: str | None) -> OAuthToken:
        grant = self.store.grants[grant_id]
        now = int(time.time())
        access, refresh = (f"{grant_id}.{secrets.token_urlsafe(32)}" for _ in range(2))
        grant["access"] = {h: a for h, a in grant["access"].items() if a["exp"] > now}
        grant["refresh"] = {
            h: r
            for h, r in grant["refresh"].items()
            if r["exp"] > now and not (r["replaced"] and r["retired"] < now - KEEP_RETIRED)
        }
        grant["access"][digest(access)] = {"exp": now + ACCESS_SECONDS, "with": digest(refresh)}
        grant["refresh"][digest(refresh)] = {
            "exp": now + REFRESH_SECONDS,
            "parent": parent,
            "retired": None,  # when it was first traded in
            "replaced": False,  # True once Claude has shown that it holds a newer one
        }
        self.store.save()
        return OAuthToken(access_token=access, expires_in=ACCESS_SECONDS, refresh_token=refresh, scope=SCOPE)

    def _grant(self, token: str) -> tuple[str, dict[str, Any]] | None:
        grant_id = token.partition(".")[0]
        grant = self.store.grants.get(grant_id)
        return (grant_id, grant) if grant else None

    @staticmethod
    def _received(grant: dict[str, Any], refresh_hash: str) -> bool:
        """Claude used this token or its twin, so the one before it is finished. True if that is news."""
        parent = grant["refresh"].get(grant["refresh"].get(refresh_hash, {}).get("parent"))
        if parent and not parent["replaced"]:
            parent["replaced"] = True
            return True
        return False

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        found = self._grant(refresh_token)
        if not found:
            return None
        grant_id, grant = found
        entry = grant["refresh"].get(digest(refresh_token))
        if not entry or grant["client"] != client.client_id:
            return None
        if entry["replaced"] and time.time() > entry["retired"] + REUSE_GRACE:
            # Someone kept an old copy. Nobody can tell which side is the thief, so cut both off.
            self.revoke_grant(grant_id)
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=grant["client"],
            scopes=[SCOPE],
            expires_at=entry["exp"],
            resource=self.resource,
            subject="owner",
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        found = self._grant(refresh_token.token)
        assert found is not None
        grant_id, grant = found
        this = digest(refresh_token.token)
        self._received(grant, this)
        # The old token keeps working until the new one is used, so a reply that is lost on the way
        # (a power cut, a dropped line) does not disconnect Claude.
        grant["refresh"][this]["retired"] = grant["refresh"][this]["retired"] or int(time.time())
        grant["seen"] = int(time.time())
        return self._issue(grant_id, parent=this)

    async def load_access_token(self, token: str) -> AccessToken | None:
        found = self._grant(token)
        if not found:
            return None
        _, grant = found
        entry = grant["access"].get(digest(token))
        if not entry or entry["exp"] <= time.time():
            return None
        now = int(time.time())
        grant["seen"] = now
        if self._received(grant, entry["with"]) or now > self._last_save + 600:
            self._last_save = now
            self.store.save()
        return AccessToken(
            token=token,
            client_id=grant["client"],
            scopes=[SCOPE],
            expires_at=entry["exp"],
            resource=self.resource,
            subject="owner",
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if found := self._grant(token.token):
            self.revoke_grant(found[0])

    def revoke_grant(self, grant_id: str) -> None:
        if self.store.grants.pop(grant_id, None) is not None:
            self.store.save()
