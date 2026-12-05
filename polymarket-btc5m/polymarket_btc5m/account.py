"""Authenticated, read-only account endpoints (orders, balances)."""
from __future__ import annotations

import json
import time

import requests

from .config import ADDRESS, HOST


def account_read(credentials, path: str, params: dict | None = None):
    """GET an authenticated CLOB endpoint using L2 headers.

    ``credentials`` is ``(signer_address, api_key, api_secret, api_passphrase)``,
    typically loaded from environment variables by the caller.
    """
    from py_clob_client_v2.clob_types import ApiCreds, RequestArgs
    from py_clob_client_v2.headers.headers import create_level_2_headers

    from .transport import PublicSigner

    address, api_key, secret, passphrase = credentials
    if not ADDRESS.fullmatch(address):
        raise ValueError("Invalid signer address")
    args = RequestArgs(method="GET", request_path=path, body=None, serialized_body=None)
    headers = create_level_2_headers(
        PublicSigner(address), ApiCreds(api_key, secret, passphrase), args, timestamp=int(time.time())
    )
    headers["Accept"] = "application/json"
    response = requests.get(HOST + path, headers=headers, params=params, timeout=7, allow_redirects=False)
    response.raise_for_status()
    return json.loads(response.content)


def credentials_from_env():
    """Read CLOB API credentials from the environment (never from disk)."""
    import os

    from .config import active_signer

    signer = active_signer()
    values = [os.environ.get(k) for k in ("POLY_API_KEY", "POLY_API_SECRET", "POLY_API_PASSPHRASE")]
    if signer is None or not all(values):
        raise RuntimeError("Set POLY_SIGNER_ADDRESS, POLY_API_KEY, POLY_API_SECRET and POLY_API_PASSPHRASE")
    return (signer, *values)
