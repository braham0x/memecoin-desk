#!/usr/bin/env python3
"""Generate the memecoin desk's Solana hot wallet keypair.

Writes the secret key to a SINGLE file with 0600 permissions:
    ~/.config/memecoin-desk/solana-key.json
(in Solana CLI format: a JSON array of 64 byte values).

The secret key is NEVER printed, logged, or copied anywhere by this
script. Only the PUBLIC key (wallet address) is printed — that is safe
to share, it is the address Braham funds with SOL.

Usage:
    python scripts/generate_wallet.py            # create once
    python scripts/generate_wallet.py --force    # replace existing (old key lost!)

The wallet starts EMPTY (0 SOL). Funding it is a separate, human step:
Braham sends SOL to the printed address from his own wallet. Never
fund more than you are willing to lose — memecoins can go to zero and
a hot wallet key on this machine is less safe than a hardware wallet.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys

DEFAULT_PATH = os.path.expanduser("~/.config/memecoin-desk/solana-key.json")


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate the memecoin desk Solana wallet")
    ap.add_argument("--path", default=DEFAULT_PATH,
                    help="where to write the key file (default: %(default)s)")
    ap.add_argument("--force", action="store_true",
                    help="overwrite an existing key file (old key is LOST)")
    args = ap.parse_args()

    path = os.path.expanduser(args.path)
    if os.path.exists(path) and not args.force:
        print(f"Key file already exists: {path}")
        print("Refusing to overwrite. Use --force to replace it (old key is LOST).")
        return 1

    from solders.keypair import Keypair

    keypair = Keypair()
    # to_bytes() returns the 64-byte Solana CLI format: 32-byte seed +
    # 32-byte public key. (secret() alone is only the 32-byte seed.)
    secret = bytes(keypair.to_bytes())
    assert len(secret) == 64, f"unexpected keypair length {len(secret)}"
    pubkey = str(keypair.pubkey())

    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Write with 0600 from the start: os.open applies the mode at creation,
    # so the secret never briefly sits in a world-readable file.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(list(secret), f)
    os.chmod(path, 0o600)

    mode = stat.S_IMODE(os.stat(path).st_mode)
    assert mode == 0o600, f"key file permissions are {oct(mode)}, expected 0o600"

    # ONLY the public key is ever printed.
    print(f"Wallet created: {path} (0600)")
    print(f"Public key (fund this address with SOL): {pubkey}")
    print("Balance is 0 SOL. Nothing has been funded or traded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
