"""Settle DECISIONS D-011: which bytes does SnapTrade sign, with which key?

Capture one real webhook delivery (body + Signature header), e.g. from a request bin, an
ngrok/cloudflared inspector, or by temporarily logging it locally. Then run:

    uv run python -m scripts.check_webhook_signature body.json "<Signature header value>"

It reads SNAPTRADE_CONSUMER_KEY and SNAPTRADE_CLIENT_SECRET from your environment/.env and tries
every plausible combination in one go, so one captured delivery is enough:
  message: the canonical JSON (SnapTrade's Python example) or the raw body bytes
  key:     the consumer key (what the app uses) or the OAuth client secret
  digest:  base64 (what the app expects) or hex
Nothing is sent anywhere; the keys and the body never leave your machine.
"""

import base64
import hashlib
import hmac
import json
import sys
from pathlib import Path

from app.config import get_settings
from app.services.webhooks import canonical_json


def sign(key: str, message: bytes) -> str:
    return base64.b64encode(hmac.new(key.encode(), message, hashlib.sha256).digest()).decode()


def _digests(key: str, message: bytes) -> dict[str, str]:
    mac = hmac.new(key.encode(), message, hashlib.sha256).digest()
    return {"base64": base64.b64encode(mac).decode(), "hex": mac.hex()}


def _same(a: str, b: str) -> bool:
    # Compare bytes: hmac.compare_digest raises on non-ASCII str (e.g. a pasted curly quote).
    return hmac.compare_digest(a.encode(), b.encode())


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    raw = Path(argv[1]).read_bytes()
    signature = argv[2].strip()
    settings = get_settings()
    keys = {"consumer key": settings.snaptrade_consumer_key, "client secret": settings.snaptrade_client_secret}
    keys = {name: k for name, k in keys.items() if k}
    if "consumer key" not in keys:
        print("SNAPTRADE_CONSUMER_KEY is not set (put it in .env).")
        return 2

    messages = {"raw body bytes": raw}
    try:
        messages = {"canonical JSON (sort_keys, compact)": canonical_json(json.loads(raw)), **messages}
    except ValueError:
        print("The body isn't valid JSON, so only the raw bytes can be checked. Was it captured whole?")

    matches = []
    for msg_name, message in messages.items():
        for key_name, key in keys.items():
            for digest_name, value in _digests(key, message).items():
                hit = _same(value, signature)
                print(f"{msg_name:37} {key_name:14} {digest_name:7} {'MATCH' if hit else 'no match'}")
                if hit:
                    matches.append((msg_name, key_name, digest_name))

    expected = ("consumer key", "base64")
    if not matches:
        print("-> Nothing matches. Check the body is byte-for-byte what was delivered and the keys are right.")
        return 1
    if all((k, d) == expected for _, k, d in matches):
        names = {m for m, _, _ in matches}
        if len(names) == 2 or "canonical JSON (sort_keys, compact)" in names:
            print("-> The app's canonical check works. Remove the raw-body fallback in app/services/webhooks.py.")
        else:
            print("-> SnapTrade signs the raw body; remove the canonical check in app/services/webhooks.py.")
    else:
        print("-> SnapTrade signs differently from what the app expects (consumer key, base64).")
        print(f"   Matched: {matches}. Change verify_and_parse in app/services/webhooks.py to match, with a test.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
