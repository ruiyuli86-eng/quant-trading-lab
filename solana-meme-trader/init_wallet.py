#!/usr/bin/env python3
"""One-time Solana keypair init. Prints ONLY the public key."""
import json
import os
import sys
from pathlib import Path

from solders.keypair import Keypair

WALLET = Path(__file__).resolve().parent / "wallet.json"


def main() -> None:
    if WALLET.exists():
        raw = WALLET.read_text()
        data = json.loads(raw)
        if not (isinstance(data, list) and len(data) == 64 and all(isinstance(x, int) and 0 <= x <= 255 for x in data)):
            raise SystemExit("wallet.json exists but is not a valid 64-byte key array")
        kp = Keypair.from_bytes(bytes(data))
        mode = oct(WALLET.stat().st_mode & 0o777)
        if (WALLET.stat().st_mode & 0o077) != 0:
            os.chmod(WALLET, 0o600)
            mode = "0o600 (tightened)"
        print(f"EXISTS pubkey={kp.pubkey()} path={WALLET} mode={mode}")
        return

    kp = Keypair()
    secret = list(bytes(kp))
    if len(secret) != 64:
        raise SystemExit("unexpected key length")
    fd = os.open(str(WALLET), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(secret, f)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        try:
            os.unlink(WALLET)
        except OSError:
            pass
        raise
    os.chmod(WALLET, 0o600)
    mode = oct(WALLET.stat().st_mode & 0o777)
    print(f"CREATED pubkey={kp.pubkey()} path={WALLET} mode={mode}")


if __name__ == "__main__":
    main()
