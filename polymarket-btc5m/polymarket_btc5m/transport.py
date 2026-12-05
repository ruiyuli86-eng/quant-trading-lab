"""Isolated Polymarket CLOB order transport (Type 3 / POLY_1271 deposit-wallet signing).

Design goals
* Live posts stay gated behind ``safety.launch_readiness`` and explicit ``confirm_*`` flags.
* No key material is stored; signing keys / callbacks are passed in by the caller.
* Every order is bounded by a per-order cash cap (``config.MARKET_CAP``).
"""
from __future__ import annotations

from decimal import Decimal
from io import BytesIO
from pathlib import Path
import hashlib
import json
import time
from urllib.error import HTTPError, URLError

from .config import ADDRESS, CHAIN_ID, HOST, MARKET_CAP, ORDER_ID, STOP_PATH, active_funder, active_signer
from .safety import LivePostBlocked, launch_readiness

WRITE_ROUTES = {("POST", "/order"), ("DELETE", "/order")}


class PublicSigner:
    """Address-only signer. It cannot sign and never holds a private key."""

    def __init__(self, address, chain_id=CHAIN_ID):
        if not ADDRESS.fullmatch(address):
            raise ValueError("Invalid signer address")
        self._address = address
        self.chain_id = chain_id
        self.private_key = None

    def address(self):
        return self._address

    def get_chain_id(self):
        return self.chain_id


def add_sdk_path():
    """Kept for API compatibility: the SDK is a regular pip dependency."""


def readiness_blockers(stop_path=STOP_PATH):
    return list(launch_readiness(stop_path)["blockers"])


def assert_live_post_allowed(*, confirm_live=False, stop_path=STOP_PATH):
    if not confirm_live:
        raise LivePostBlocked("Live post requires an explicit confirm_live flag.")
    blockers = readiness_blockers(stop_path)
    if blockers:
        raise LivePostBlocked("Live post is blocked: " + ", ".join(blockers))


def _sdk():
    add_sdk_path()
    from py_clob_client_v2.config import get_contract_config
    from py_clob_client_v2.headers.headers import create_level_2_headers
    from py_clob_client_v2.clob_types import ApiCreds, RequestArgs
    from py_clob_client_v2.order_builder.builder import OrderBuilder, ROUNDING_CONFIG
    from py_clob_client_v2.order_utils.exchange_order_builder_v2 import ExchangeOrderBuilderV2
    from py_clob_client_v2.order_utils.model.order_data_v2 import OrderDataV2, SignedOrderV2, order_to_json_v2
    from py_clob_client_v2.order_utils.model.signature_type_v2 import SignatureTypeV2
    from py_clob_client_v2.order_utils.model.side import Side
    return {
        "get_contract_config": get_contract_config,
        "create_level_2_headers": create_level_2_headers,
        "ApiCreds": ApiCreds,
        "RequestArgs": RequestArgs,
        "OrderBuilder": OrderBuilder,
        "ROUNDING_CONFIG": ROUNDING_CONFIG,
        "ExchangeOrderBuilderV2": ExchangeOrderBuilderV2,
        "OrderDataV2": OrderDataV2,
        "SignedOrderV2": SignedOrderV2,
        "order_to_json_v2": order_to_json_v2,
        "SignatureTypeV2": SignatureTypeV2,
        "Side": Side,
    }


def resolve_exchange_route(*, book=None, market_version=None, neg_risk=None):
    """Map official market or book fields to the signing exchange.

    Market protocol version is not the EIP-712 domain version. Official
    place-order rules: a book with version v2 signs domain 3 against
    ExchangeV3; a CTF book omits version or reports v1 and signs domain 2
    against the CTF or neg-risk exchange, depending on neg_risk.
    """
    if book is not None:
        if not isinstance(book, dict):
            raise ValueError("Order book must be an object")
        if market_version is None:
            market_version = book.get("version")
        if neg_risk is None:
            neg_risk = book.get("neg_risk")
    version = "" if market_version is None else str(market_version).strip().lower()
    config = _sdk()["get_contract_config"](CHAIN_ID)
    if version == "v2":
        return {
            "market_protocol": "v2",
            "exchange_version": 3,
            "neg_risk": False,
            "exchange": config.exchange_v3,
        }
    if version in {"", "v1"}:
        if neg_risk is True:
            exchange = config.neg_risk_exchange_v2
        elif neg_risk is False:
            exchange = config.exchange_v2
        else:
            raise ValueError("CTF market is missing neg_risk")
        return {
            "market_protocol": "v1",
            "exchange_version": 2,
            "neg_risk": bool(neg_risk),
            "exchange": exchange,
        }
    raise ValueError(f"Unsupported market version {market_version!r}")


def exchange_address(version, *, neg_risk=False):
    try:
        version = int(version)
    except (TypeError, ValueError) as error:
        raise ValueError("exchange_version must be 2 or 3") from error
    if version == 3:
        if neg_risk:
            raise ValueError("Protocol V2 / ExchangeV3 does not use the CTF neg-risk exchange")
        return resolve_exchange_route(market_version="v2")["exchange"]
    if version == 2:
        return resolve_exchange_route(market_version="v1", neg_risk=bool(neg_risk))["exchange"]
    raise ValueError("exchange_version must be 2 or 3")


def route_for_prepare(*, exchange_version=None, book=None, market_version=None, neg_risk=None):
    if book is not None or market_version is not None or (neg_risk is not None and exchange_version is None):
        route = resolve_exchange_route(book=book, market_version=market_version, neg_risk=neg_risk)
        if exchange_version is not None and int(exchange_version) != route["exchange_version"]:
            raise ValueError("exchange_version does not match the official market route")
        return route
    if exchange_version is None:
        raise ValueError("Provide a market book or exchange_version")
    try:
        version = int(exchange_version)
    except (TypeError, ValueError) as error:
        raise ValueError("exchange_version must be 2 or 3") from error
    if version == 3:
        return resolve_exchange_route(market_version="v2")
    if version == 2:
        return resolve_exchange_route(market_version="v1", neg_risk=False if neg_risk is None else neg_risk)
    raise ValueError("exchange_version must be 2 or 3")


def cash_commitment(side, maker_amount, taker_amount, fee_rate=0):
    fee = Decimal(str(fee_rate))
    if fee < 0 or fee >= 1:
        raise ValueError("Invalid fee rate")
    if side == "BUY":
        cash = Decimal(maker_amount) / Decimal(1_000_000)
    elif side == "SELL":
        cash = Decimal(taker_amount) / Decimal(1_000_000)
    else:
        raise ValueError("side must be BUY or SELL")
    if not cash.is_finite() or cash <= 0:
        raise ValueError("Invalid cash commitment")
    return (cash * (1 + fee)).quantize(Decimal("0.000001"))


def _poly_1271_parts(builder, typed_data):
    from eth_abi import encode as abi_encode
    from eth_utils import keccak as _keccak
    from py_clob_client_v2.order_utils.exchange_order_builder_v2 import (
        DEPOSIT_WALLET_DOMAIN_SALT,
        DEPOSIT_WALLET_NAME_HASH,
        DEPOSIT_WALLET_VERSION_HASH,
        ORDER_TYPE_HASH,
        ORDER_TYPE_STRING,
        SOLADY_TYPE_HASH,
        _bytes32,
    )

    message = typed_data["message"]
    if int(message["signatureType"]) != 3:
        raise ValueError("Only Type 3 POLY_1271 signatures are supported")
    contents_hash = _keccak(
        primitive=abi_encode(
            [
                "bytes32", "uint256", "address", "address", "uint256", "uint256",
                "uint256", "uint8", "uint8", "uint256", "bytes32", "bytes32",
            ],
            [
                ORDER_TYPE_HASH,
                int(message["salt"]),
                message["maker"],
                message["signer"],
                int(message["tokenId"]),
                int(message["makerAmount"]),
                int(message["takerAmount"]),
                int(message["side"]),
                int(message["signatureType"]),
                int(message["timestamp"]),
                _bytes32(message["metadata"]),
                _bytes32(message["builder"]),
            ],
        )
    )
    typed_data_sign_struct_hash = _keccak(
        primitive=abi_encode(
            ["bytes32", "bytes32", "bytes32", "bytes32", "uint256", "address", "bytes32"],
            [
                SOLADY_TYPE_HASH,
                contents_hash,
                DEPOSIT_WALLET_NAME_HASH,
                DEPOSIT_WALLET_VERSION_HASH,
                builder.chain_id,
                message["signer"],
                DEPOSIT_WALLET_DOMAIN_SALT,
            ],
        )
    )
    digest = _keccak(primitive=(b"\x19\x01" + builder.app_domain_separator + typed_data_sign_struct_hash))
    return digest, contents_hash, ORDER_TYPE_STRING


def poly_1271_digest(builder, typed_data) -> bytes:
    digest, _, _ = _poly_1271_parts(builder, typed_data)
    return digest


def wrap_poly_1271_signature(builder, typed_data, inner_signature) -> str:
    _, contents_hash, order_type_string = _poly_1271_parts(builder, typed_data)
    raw = inner_signature[2:] if inner_signature.startswith("0x") else inner_signature
    if len(raw) != 130 or any(c not in "0123456789abcdefABCDEF" for c in raw):
        raise ValueError("Invalid Type 3 inner signature")
    contents_type = order_type_string.encode("utf-8").hex()
    contents_type_len = len(order_type_string).to_bytes(2, "big").hex()
    return "0x" + raw + builder.app_domain_separator.hex() + contents_hash.hex() + contents_type + contents_type_len


def prepare_limit_order(
    *,
    token_id,
    side,
    price,
    size,
    tick_size,
    exchange_version=None,
    signer=None,
    funder=None,
    fee_rate=0,
    expiration="0",
    official_profile=True,
    sign_digest=None,
    signing_key=None,
    book=None,
    market_version=None,
    neg_risk=None,
):
    signer = signer or active_signer() or ""
    funder = funder or active_funder() or ""
    if official_profile and (signer.lower() != (active_signer() or "") or funder.lower() != (active_funder() or "")):
        raise ValueError("Official transport is restricted to the active Type 3 signer and funder")
    if not ADDRESS.fullmatch(signer) or not ADDRESS.fullmatch(funder) or signer.lower() == funder.lower():
        raise ValueError("Type 3 requires distinct signer and funder addresses")
    if not str(token_id).isdigit():
        raise ValueError("Invalid token id")
    side = side.upper()
    if side not in {"BUY", "SELL"}:
        raise ValueError("side must be BUY or SELL")
    sdk = _sdk()
    if str(tick_size) not in sdk["ROUNDING_CONFIG"]:
        raise ValueError("Unsupported tick size")
    if signing_key is not None and sign_digest is not None:
        raise ValueError("Provide at most one signing method")
    if signing_key is not None:
        from py_clob_client_v2.signer import Signer
        eoa = Signer(signing_key, CHAIN_ID)
        if eoa.address().lower() != signer.lower():
            raise ValueError("Signing key does not match signer address")
    else:
        eoa = PublicSigner(signer)
    builder = sdk["OrderBuilder"](eoa, signature_type=sdk["SignatureTypeV2"].POLY_1271, funder=funder)
    order_side, maker_amount, taker_amount = builder.get_order_amounts(
        sdk["Side"].BUY if side == "BUY" else sdk["Side"].SELL,
        float(size),
        float(price),
        sdk["ROUNDING_CONFIG"][str(tick_size)],
    )
    commitment = cash_commitment(side, maker_amount, taker_amount, fee_rate)
    if commitment > MARKET_CAP:
        raise ValueError(f"Cash commitment {commitment} exceeds the {MARKET_CAP} USDC market cap")
    route = route_for_prepare(
        exchange_version=exchange_version,
        book=book,
        market_version=market_version,
        neg_risk=neg_risk,
    )
    exchange = route["exchange"]
    exchange_version = route["exchange_version"]
    exchange_builder = sdk["ExchangeOrderBuilderV2"](exchange, CHAIN_ID, eoa, domain_version=str(int(exchange_version)))
    unsigned = exchange_builder.build_order(
        sdk["OrderDataV2"](
            maker=funder,
            signer=funder,
            tokenId=str(token_id),
            makerAmount=str(maker_amount),
            takerAmount=str(taker_amount),
            side=order_side,
            signatureType=sdk["SignatureTypeV2"].POLY_1271,
            expiration=str(expiration),
        )
    )
    typed_data = exchange_builder.build_order_typed_data(unsigned)
    digest = poly_1271_digest(exchange_builder, typed_data)
    signature = None
    if signing_key is not None:
        signature = exchange_builder.build_order_signature(typed_data)
    elif sign_digest is not None:
        signature = wrap_poly_1271_signature(exchange_builder, typed_data, sign_digest(digest))
    prepared = {
        "decision": "NO TRADE",
        "signed": signature is not None,
        "side": side,
        "token_id": str(token_id),
        "tick_size": str(tick_size),
        "market_protocol": route["market_protocol"],
        "neg_risk": route["neg_risk"],
        "exchange_version": int(exchange_version),
        "exchange": exchange,
        "maker": unsigned.maker,
        "order_signer": unsigned.signer,
        "eoa_signer": signer,
        "maker_amount": str(unsigned.makerAmount),
        "taker_amount": str(unsigned.takerAmount),
        "cash_with_fees": str(commitment),
        "market_cap": str(MARKET_CAP),
        "expiration": str(unsigned.expiration),
        "salt": int(unsigned.salt),
        "timestamp": str(unsigned.timestamp),
        "digest": "0x" + digest.hex(),
        "live_post_blockers": readiness_blockers(),
    }
    if signature is not None:
        from dataclasses import asdict
        signed = sdk["SignedOrderV2"](**{**asdict(unsigned), "signature": signature})
        prepared["signature_fingerprint"] = hashlib.sha256(bytes.fromhex(signature[2:])).hexdigest()[:16]
        prepared["_signed_order"] = signed
        prepared["_typed_data"] = typed_data
        prepared["_exchange_builder"] = exchange_builder
    else:
        prepared["_unsigned_order"] = unsigned
        prepared["_typed_data"] = typed_data
        prepared["_exchange_builder"] = exchange_builder
    if signing_key is not None or (sign_digest is None):
        pass
    return prepared


def signed_order_payload(prepared, api_key, order_type="GTC", post_only=False):
    signed = prepared.get("_signed_order")
    if signed is None or not prepared.get("signed"):
        raise ValueError("Order is not signed")
    if not api_key or not str(api_key).isascii() or any(c.isspace() for c in api_key):
        raise ValueError("Invalid API key format")
    return _sdk()["order_to_json_v2"](signed, api_key, order_type, post_only, False)


def write_headers(address, api_key, secret, passphrase, method, path, serialized_body, timestamp=None):
    if (method, path) not in WRITE_ROUTES:
        raise ValueError("Unsupported order write route")
    if not ADDRESS.fullmatch(address):
        raise ValueError("Invalid signer address")
    sdk = _sdk()
    creds = sdk["ApiCreds"](api_key, secret, passphrase)
    args = sdk["RequestArgs"](
        method=method,
        request_path=path,
        body=None,
        serialized_body=serialized_body,
    )
    headers = sdk["create_level_2_headers"](
        PublicSigner(address), creds, args, timestamp=int(time.time()) if timestamp is None else int(timestamp)
    )
    headers["Accept"] = "application/json"
    headers["Content-Type"] = "application/json"
    return headers


def _requests():
    add_sdk_path()
    try:
        import requests
    except ImportError as error:
        raise URLError("Requests client unavailable") from error
    return requests


def _json_request(method, url, headers, data=None):
    requests = _requests()
    try:
        with requests.request(
            method, url, headers=headers, data=data, timeout=7, allow_redirects=False, stream=True
        ) as response:
            if response.status_code != 200:
                body = next(response.iter_content(512), b"")
                raise HTTPError(url, response.status_code, "", response.headers, BytesIO(body))
            raw = bytearray()
            for chunk in response.iter_content(8192):
                raw.extend(chunk)
                if len(raw) > 1048576:
                    raise ValueError("Oversize order response")
    except HTTPError:
        raise
    except requests.exceptions.Timeout as error:
        raise URLError(error) from None
    except requests.exceptions.RequestException as error:
        raise URLError(error) from None
    return json.loads(raw)


def post_signed_order(credentials, prepared, *, confirm_live=False, order_type="GTC", stop_path=STOP_PATH):
    assert_live_post_allowed(confirm_live=confirm_live, stop_path=stop_path)
    address, api_key, secret, passphrase = credentials
    payload = signed_order_payload(prepared, api_key, order_type)
    serialized = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    headers = write_headers(address, api_key, secret, passphrase, "POST", "/order", serialized)
    return _json_request("POST", HOST + "/order", headers, serialized)


def cancel_order(credentials, order_id, *, confirm_cancel=False):
    if not confirm_cancel:
        raise LivePostBlocked("Cancel requires an explicit confirm_cancel flag.")
    if not ORDER_ID.fullmatch(order_id):
        raise ValueError("Invalid order ID")
    address, api_key, secret, passphrase = credentials
    serialized = json.dumps({"orderID": order_id}, separators=(",", ":"), ensure_ascii=False)
    headers = write_headers(address, api_key, secret, passphrase, "DELETE", "/order", serialized)
    return _json_request("DELETE", HOST + "/order", headers, serialized)


def get_order(credentials, order_id):
    if not ORDER_ID.fullmatch(order_id):
        raise ValueError("Invalid order ID")
    from .account import account_read

    order = account_read(credentials, "/data/order/" + order_id)
    if not isinstance(order, dict) or order.get("id") != order_id:
        raise ValueError("Returned order ID mismatch")
    return order


def sanitize(prepared):
    return {key: value for key, value in prepared.items() if not key.startswith("_")}


def main():
    print("NO TRADE")
    print("transport=present")
    print("live_post=disabled")
    for blocker in readiness_blockers():
        print(blocker)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
