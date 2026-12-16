"""DCPay checks.

  python tools/dcpay_check.py signature   — verifies the webhook signature code on a sample (no network)
  python tools/dcpay_check.py ping        — asks DCPay to send a test webhook (POST /api/v1/webhook/test)
  python tools/dcpay_check.py invoice 1   — creates a test invoice for 1 TJS and prints the exact amount and page

Keys are read from .env (DCPAY_API_KEY), never from this file.
"""
import asyncio
import hashlib
import hmac
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import dcpay as D  # noqa: E402


def check_signature():
    secret, body, t = "whsec_example", b'{"object":"event","id":456,"type":"invoice.paid"}', 1734350400
    header = f"t={t},v1=" + hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    assert D.verify_signature(secret, header, body, now=t + 60), "valid signature rejected"
    assert not D.verify_signature(secret, header, body + b" ", now=t), "changed body accepted"
    assert not D.verify_signature("wrong", header, body, now=t), "wrong secret accepted"
    assert not D.verify_signature(secret, header, body, now=t + 301), "old timestamp accepted"
    print("✅ signature check OK:", header[:40] + "…")


async def main(cmd: str, arg: str):
    if not D.enabled():
        raise SystemExit("DCPAY_API_KEY is not set")
    try:
        if cmd == "ping":
            print(await D.dcpay.test_webhook())
        elif cmd == "invoice":
            inv = await D.dcpay.create_invoice(float(arg or 1), f"TEST-{int(time.time())}", "test", lifetime_minutes=15)
            print(f"Pay exactly {inv['amount']} TJS to {inv['card_number']} — {inv['pay_url']} (invoice {inv['id']})")
    finally:
        await D.dcpay.close()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "signature"
    if cmd == "signature":
        check_signature()
    else:
        asyncio.run(main(cmd, sys.argv[2] if len(sys.argv) > 2 else ""))
