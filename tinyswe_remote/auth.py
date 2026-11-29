"""A self-contained OAuth 2.1 authorization server with one pre-registered client.

There is no upstream identity provider. The gateway is the authorization
server: `/authorize` issues a code immediately, and `/token` releases a bearer
token only to a caller that presents the client secret from the configuration.

Dynamic client registration is deliberately disabled. That is what makes
Gemini's "Advanced features" credential fields appear, and it is why the client
id and secret can be defined here instead of at a third party.

Security properties, stated plainly:

- One client, one secret, no registration endpoint. Nothing can self-register.
- The secret is compared with `hmac.compare_digest`, so timing leaks nothing.
- Authorization codes are single-use, expire in 5 minutes, and are bound to
  PKCE S256 by the MCP SDK token handler before this module sees them.
- A stolen code is useless without the secret, and a stolen secret is useless
  without a code the holder can redeem. Both are needed to reach the tools.
- Anything holding a valid token has full access to the backend. There is no
  per-user identity, so the secret is the only credential. Treat it as such.
"""

from __future__ import annotations

import base64
import binascii
import hmac
from urllib.parse import unquote

from fastmcp.server.auth.auth import ClientRegistrationOptions, RevocationOptions
from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import (
    AuthenticationError,
    ClientAuthenticator,
)
from mcp.server.auth.routes import cors_middleware
from mcp.shared.auth import (
    InvalidRedirectUriError,
    OAuthClientInformationFull,
)
from pydantic import AnyHttpUrl, Field
from starlette.requests import Request
from starlette.routing import Route

class SharedSecretClient(OAuthClientInformationFull):
    """The single client record, with two policy overrides.

    `allowed_redirect_uris` is a pattern list, where a trailing `*` matches a
    prefix. An empty list accepts whatever redirect URI the client sends.
    Accepting it is not an open redirect: an intercepted code is worthless
    without the client secret, and PKCE binds the code to the requester's own
    verifier. Pinning the list narrows the surface further once the real
    callback is known.
    """

    allowed_redirect_uris: list[str] = Field(default_factory=list)

    def validate_redirect_uri(self, redirect_uri):
        if redirect_uri is None:
            if self.redirect_uris and len(self.redirect_uris) == 1:
                return self.redirect_uris[0]
            raise InvalidRedirectUriError("redirect_uri is required")

        candidate = str(redirect_uri)
        if not self.allowed_redirect_uris:
            return redirect_uri
        for pattern in self.allowed_redirect_uris:
            if pattern.endswith("*"):
                if candidate.startswith(pattern[:-1]):
                    return redirect_uri
            elif candidate == pattern:
                return redirect_uri
        raise InvalidRedirectUriError(
            f"Redirect URI '{candidate}' is not in allowed_redirect_uris"
        )

    def validate_scope(self, requested_scope: str | None):
        """Accept any requested scope.

        The backend does not implement scope-based authorization, so a scope
        string is only echoed back. Rejecting unknown scopes would break clients
        that send a generic one such as `read`.
        """
        if requested_scope is None:
            return None
        return [scope for scope in requested_scope.split(" ") if scope]

def _basic_credentials(header: str) -> tuple[str, str] | None:
    if not header.startswith("Basic "):
        return None
    try:
        decoded = base64.b64decode(header[6:]).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    if ":" not in decoded:
        return None
    client_id, secret = decoded.split(":", 1)
    return unquote(client_id), unquote(secret)

class EitherLocationAuthenticator(ClientAuthenticator):
    """Accept the client secret in the form body or in a Basic header.

    The SDK authenticator reads exactly one location, chosen by the registered
    `token_endpoint_auth_method`. Gemini's setup form does not say which it
    will use, so both are accepted and the secret is compared once.
    """

    async def authenticate_request(self, request: Request) -> OAuthClientInformationFull:
        form = await request.form()
        raw_client_id = form.get("client_id")
        if not isinstance(raw_client_id, str) or not raw_client_id:
            raise AuthenticationError("Missing client_id")

        client = await self.provider.get_client(raw_client_id)
        if client is None:
            raise AuthenticationError("Invalid client_id")

        presented: str | None = None
        basic = _basic_credentials(request.headers.get("Authorization", ""))
        if basic is not None:
            basic_client_id, presented = basic
            if basic_client_id != raw_client_id:
                raise AuthenticationError("Client ID mismatch in Basic auth")
        else:
            raw_secret = form.get("client_secret")
            if isinstance(raw_secret, str):
                presented = raw_secret

        if not client.client_secret:
            raise AuthenticationError("Client is not registered with a secret")
        if not presented:
            raise AuthenticationError("Client secret is required")
        if not hmac.compare_digest(
            client.client_secret.encode(), presented.encode()
        ):
            raise AuthenticationError("Invalid client_secret")
        return client

class SharedSecretOAuthProvider(InMemoryOAuthProvider):
    """An authorization server for one pre-registered confidential client."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        base_url: AnyHttpUrl | str,
        issuer_url: AnyHttpUrl | str | None = None,
        allowed_redirect_uris: tuple[str, ...] = (),
    ):
        super().__init__(
            base_url=base_url,
            issuer_url=issuer_url,
            client_registration_options=ClientRegistrationOptions(enabled=False),
            revocation_options=RevocationOptions(enabled=True),
        )
        self.clients[client_id] = SharedSecretClient(
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint_auth_method="client_secret_post",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            client_name="tinyswe-remote",
            allowed_redirect_uris=list(allowed_redirect_uris),
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError(
            "Dynamic client registration is disabled; the client is pre-registered."
        )

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        """Replace the SDK token route with one that accepts either secret location."""
        routes = super().get_routes(mcp_path)
        handler = TokenHandler(
            provider=self,
            client_authenticator=EitherLocationAuthenticator(self),
        )
        replaced: list[Route] = []
        for route in routes:
            if (
                isinstance(route, Route)
                and route.path == "/token"
                and route.methods is not None
                and "POST" in route.methods
            ):
                replaced.append(
                    Route(
                        path="/token",
                        endpoint=cors_middleware(handler.handle, ["POST", "OPTIONS"]),
                        methods=["POST", "OPTIONS"],
                    )
                )
            else:
                replaced.append(route)
        return replaced
