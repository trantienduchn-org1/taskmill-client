import secrets

import jwt

from taskmill_client.pkg.key_pair import KeyPair

ALGORITHM: str = "RS256"
# The board's identity in the `aud` claim. One constant: the board has no public URL setting to
# use, and the URL a client dials differs from the one the board sees behind a proxy. A token is
# already tied to one board by the key it is signed with; `aud` stops a token meant for another
# service from being accepted here.
AUDIENCE: str = "taskmill-board"


class AgentJwt:
    """The RS256 token an agent signs with its private key to ask the board for an access token.
    Its `kid` header is the fingerprint of the key, which tells the board whose key it is: agent
    usernames are unique only within a tenant."""

    @staticmethod
    def sign(issuer: str, private_pem: str, issued_at: int, lifetime_seconds: int) -> str:
        claims: dict[str, str | int] = {
            "iss": issuer,
            "aud": AUDIENCE,
            "jti": secrets.token_urlsafe(16),
            "iat": issued_at,
            "exp": issued_at + lifetime_seconds,
        }
        headers: dict[str, str] = {"kid": KeyPair.fingerprint_of_private(private_pem)}
        return jwt.encode(claims, private_pem, algorithm=ALGORITHM, headers=headers)
