"""A stand-in token issuer: throwaway signing keys, and a key page on localhost.

The keys are made when the tests start and never written down, so these tests
need no outside service and no stored secret.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa

ISSUER = "https://issuer.example"
RESOURCE_URL = "https://data.example/mcp"
SCOPE = "provenance.read"


def _rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEYS = {"RS256": _rsa_key(), "PS256": _rsa_key(), "ES256": ec.generate_private_key(ec.SECP256R1())}
UNKNOWN_KEY = _rsa_key()  # never published


def key_page() -> dict:
    """The issuer's public keys, each with its algorithm as the key ID."""
    return {
        "keys": [
            jwt.get_algorithm_by_name(alg).to_jwk(key.public_key(), as_dict=True)
            | {"kid": alg, "alg": alg, "use": "sig"}
            for alg, key in KEYS.items()
        ]
    }


def make_claims(**changes) -> dict:
    """Claims of a good token. Pass a changed value, or None to leave one out."""
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": RESOURCE_URL,
        "sub": "agent-1",
        "client_id": "agent-1",
        "scope": SCOPE,
        "iat": now - 10,
        "exp": now + 300,
    }
    return {name: value for name, value in (claims | changes).items() if value is not None}


def make_token(alg: str = "RS256", key=None, **changes) -> str:
    return jwt.encode(make_claims(**changes), key or KEYS[alg], algorithm=alg, headers={"kid": alg})


@contextmanager
def serve_keys() -> Iterator[str]:
    """Serves the key page; yields its URL."""
    body = json.dumps(key_page()).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/keys"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
