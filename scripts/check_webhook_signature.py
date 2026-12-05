"""Settle DECISIONS D-011: which bytes does SnapTrade sign?

Capture one real webhook delivery (body + Signature header), e.g. from a request bin, an
ngrok/cloudflared inspector, or by temporarily logging it locally. Then run:

    uv run python -m scripts.check_webhook_signature body.json "<Signature header value>"

It reads SNAPTRADE_CONSUMER_KEY from your environment/.env and reports whether the signature
matches the canonical JSON (SnapTrade's Python example), the raw body, or neither.
Nothing is sent anywhere; the key and the body never leave your machine.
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


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    raw = Path(argv[1]).read_bytes()
    signature = argv[2].strip()
    key = get_settings().snaptrade_consumer_key
    if not key:
        print("SNAPTRADE_CONSUMER_KEY is not set (put it in .env).")
        return 2
    canonical = hmac.compare_digest(sign(key, canonical_json(json.loads(raw))), signature)
    raw_match = hmac.compare_digest(sign(key, raw), signature)
    print(f"canonical JSON (sort_keys, compact): {'MATCH' if canonical else 'no match'}")
    print(f"raw body bytes:                      {'MATCH' if raw_match else 'no match'}")
    if canonical and not raw_match:
        print("-> Keep the canonical check; remove the raw-body fallback in app/services/webhooks.py.")
    elif raw_match and not canonical:
        print("-> SnapTrade signs the raw body; remove the canonical check.")
    elif canonical and raw_match:
        print("-> Both match (SnapTrade sent canonical JSON). Keep the canonical check; drop the fallback.")
    else:
        print("-> Neither matches. Check you used the Commercial consumer key, not the OAuth client secret.")
    return 0 if (canonical or raw_match) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
