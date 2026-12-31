"""Token checks for HTTP mode. This server checks tokens and never issues them.

The SDK turns the result into a response: None becomes a 401, and a token
without REQUIRED_SCOPE a 403. Never log a token, its claims or an exception's
message here: messages can quote parts of the token.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import jwt
from mcp.server.auth.provider import AccessToken, TokenVerifier

from .config import AuthConfig

logger = logging.getLogger(__name__)

REQUIRED_SCOPE = "provenance.read"
# Public-key algorithms only. With a shared-secret one (HS256) on the list,
# anyone could sign a token using the issuer's public key as the secret.
_ALGORITHMS = ["RS256", "PS256", "ES256"]


class JwtVerifier(TokenVerifier):
    def __init__(self, config: AuthConfig):
        self._config = config
        # Caches the keys for 5 minutes, so most requests don't fetch them.
        self._keys = jwt.PyJWKClient(config.jwks_url, timeout=5)

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            # In a thread, because fetching the keys blocks.
            return await asyncio.to_thread(self._verify, token)
        except jwt.PyJWKClientConnectionError:
            logger.error("token refused: could not fetch the issuer's keys from MCP_AUTH_JWKS_URL")
        except Exception as exc:  # whatever went wrong, the answer is no
            logger.info("token refused: %s", type(exc).__name__)
        return None

    def _verify(self, token: str) -> AccessToken:
        claims = jwt.decode(
            token,
            self._keys.get_signing_key_from_jwt(token),
            algorithms=_ALGORITHMS,
            issuer=self._config.issuer,
            audience=self._config.audience,
            options={"require": ["exp", "iss", "aud"]},
        )
        return AccessToken(
            token=token,
            client_id=_client_id(claims),
            scopes=_scopes(claims),
            expires_at=int(claims["exp"]),
            subject=claims.get("sub"),
            claims=claims,
        )


def _client_id(claims: dict[str, Any]) -> str:
    """The calling program. Issuers disagree on the claim's name."""
    for name in ("client_id", "azp", "appid"):
        value = claims.get(name)
        if isinstance(value, str) and value:
            return value
    raise jwt.MissingRequiredClaimError("client_id")


def _scopes(claims: dict[str, Any]) -> list[str]:
    """`scope` is the standard name; some issuers use `scp`, as text or a list."""
    value = claims.get("scope", claims.get("scp", ""))
    return value.split() if isinstance(value, str) else [str(scope) for scope in value]
