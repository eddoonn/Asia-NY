"""Keep each broker's session JSON local. Only the encrypted bundle goes to Git."""
import argparse
import base64
import json
import os
from pathlib import Path

RECLAIM = Path("results/reclaim_session.json")
RESTING = Path("results/etoro_session.json")
FILES = (RECLAIM, RESTING)
BUNDLE = Path("state/orders.enc")


def read_orders(path):
    if not path.exists():
        return {"orders": []}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state["orders"], list):
        raise ValueError(f"Invalid orders in {path}")
    return state


def save_orders(path, state):
    if not state["orders"]:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)


def cipher():
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    key = os.environ.get("ETORO_USER_KEY")
    if not key:
        raise RuntimeError("Missing eToro key for order state")
    mode = os.environ.get("ETORO_MODE", "demo").lower()
    kdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=f"Asia-NY/orders/v1/{mode}".encode())
    return Fernet(base64.urlsafe_b64encode(kdf.derive(key.encode())))


def sync(action):
    box = cipher()
    previous = json.loads(box.decrypt(BUNDLE.read_bytes())) if BUNDLE.exists() else {}
    if action == "restore":
        for path in FILES:
            if path.name in previous:
                save_orders(path, previous[path.name])
        return
    current = {p.name: read_orders(p) for p in FILES if p.exists()}
    if current == previous:
        return
    if current:
        BUNDLE.parent.mkdir(exist_ok=True)
        BUNDLE.write_bytes(box.encrypt(json.dumps(current).encode()))
    else:
        BUNDLE.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("restore", "save"))
    sync(parser.parse_args().action)
