"""GitHub OAuth, restricted to an explicit allowlist of GitHub logins.

Why GitHub and not a local secret
---------------------------------
The gateway used to be its own authorization server with one pre-registered
client, and it deliberately disabled dynamic client registration so that a
client would ask the user for a client ID and secret. Google's Connected Apps
platform requires the opposite: its MCP OAuth guide lists `registration_endpoint`
as a mandatory metadata field and states that it relies on Dynamic Client
Registration (RFC 7591). Without it, Gemini cannot complete the connection at
all, no matter which credentials the user types.

Enabling registration on a server whose `/authorize` issues a code immediately
would let anything that reaches the URL connect, so the authentication step has
to come from somewhere real. GitHub provides it: the client registers itself,
the user signs in to GitHub, and the gateway keeps the resulting token.

Access control
--------------
Signing in to GitHub proves who someone is, not that they are allowed in. Every
GitHub account in the world can complete that flow, so `allowed_logins` is the
actual boundary. It is enforced in `load_access_token`, which runs on every MCP
request, rather than only at login: a token issued before a login was removed
from the list stops working immediately instead of living out its lifetime.

The list cannot be empty. An empty list would mean "any GitHub account", which
is a public shell on this machine, so `read_configuration` refuses it.
"""

from __future__ import annotations

from typing import Any

from fastmcp.server.auth.providers.github import GitHubProvider
from fastmcp.utilities.logging import get_logger

logger = get_logger(__name__)


class OwnerOnlyGitHubProvider(GitHubProvider):
    """A GitHub OAuth proxy that only admits the configured logins.

    `GitHubProvider` already verifies a token by calling GitHub's `/user`
    endpoint and returns the account's `login` in the token claims. This adds the
    one thing it does not do: refuse everyone who is not on the list.
    """

    def __init__(
        self,
        *,
        github_client_id: str,
        github_client_secret: str,
        allowed_logins: tuple[str, ...],
        **kwargs: Any,
    ) -> None:
        if not allowed_logins:
            raise ValueError("allowed_logins must not be empty; that would admit any GitHub account.")
        # The parent calls these `client_id` and `client_secret`; naming them for
        # GitHub here keeps the call site unambiguous next to the allowlist.
        super().__init__(
            client_id=github_client_id,
            client_secret=github_client_secret,
            **kwargs,
        )
        # Lowercased once, so the comparison per request is a set lookup. GitHub
        # logins are case-insensitive.
        self._allowed_logins = frozenset(login.lower() for login in allowed_logins)

    async def load_access_token(self, token: str):
        """Validate the token, then require its GitHub login to be allowed.

        Returning None is the contract for "this token is not valid", which the
        auth middleware turns into a 401. That is the right answer for a login
        that is not on the list: the token itself is genuine, but it must not
        reach the tools.
        """
        access = await super().load_access_token(token)
        if access is None:
            return None

        claims = access.claims or {}
        login = claims.get("login")
        if not isinstance(login, str) or login.lower() not in self._allowed_logins:
            # Deliberately not fatal and not verbose: this fires for every request
            # a removed or unlisted account makes, and the log is not the place to
            # list who tried.
            logger.warning(
                "Rejected a GitHub token for a login that is not in allowed_logins"
            )
            return None
        return access
