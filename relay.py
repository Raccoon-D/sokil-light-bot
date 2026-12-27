"""Private Telegram webhook handoff. Only Telegram ever receives the bot token."""
import hashlib
import hmac
import logging
import os
from pathlib import Path

import requests

SITE = "https://my-light-volyn.loosecedar128.chatgpt.site"
HOOK = SITE + "/telegram"
webhook_active = False


def disabled():
    return os.getenv("BOT_RELAY") == "off" or Path("bot-relay-off.txt").exists()


def credential(token, purpose):
    return hmac.new(token.encode(), ("sokil-relay-v1/" + purpose).encode(), hashlib.sha256).hexdigest()


def fingerprint(token, purpose):
    # Public provisioning fingerprints. Neither can authenticate an HTTP request.
    return hashlib.sha256(credential(token, purpose).encode()).hexdigest()


def post(token, operation, data):
    response = requests.post(SITE + "/bridge/" + operation, json=data, timeout=12,
                             headers={"X-Worker-Key": credential(token, "worker")},
                             allow_redirects=False)
    response.raise_for_status()
    return response.json()


def telegram(token, method, **params):
    try:
        result = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                               json=params, timeout=15, allow_redirects=False)
        result.raise_for_status()
        payload = result.json()
        if payload.get("ok"):
            return payload["result"]
    except Exception:
        pass
    raise RuntimeError("Telegram configuration failed: " + method)


def read_inbox(token, offset):
    """Never drop pending Telegram updates or replace a different webhook."""
    global webhook_active
    info = telegram(token, "getWebhookInfo")
    url = info.get("url")
    if url and url != HOOK:
        raise RuntimeError("Different webhook configured")
    webhook_active = bool(url)
    if disabled() and url:
        telegram(token, "deleteWebhook", drop_pending_updates=False)
        webhook_active = False
    if not webhook_active:
        if disabled():
            # Telegram cannot replay messages that the webhook already accepted.
            # Drain those before advancing the polling cursor past them.
            try:
                updates = post(token, "inbox", {"offset": offset})["updates"]
                if updates:
                    return updates
            except Exception as error:
                logging.warning("Could not drain the relay during rollback (%s).", type(error).__name__)
        return None
    if info.get("last_error_date"):
        logging.warning("Telegram reports a webhook error at %s, pending=%s",
                        info["last_error_date"], info.get("pending_update_count"))
    batch = post(token, "inbox", {"offset": offset})
    if not isinstance(batch.get("updates"), list):
        raise RuntimeError("Bad inbox response")
    return batch["updates"]


def sync(token, rows):
    """Upload public queue times, with no addresses, chat IDs or subscriptions."""
    info = telegram(token, "getWebhookInfo")
    if info.get("url") not in ("", HOOK) or disabled():
        return
    if not info.get("url"):
        logging.info("Public relay fingerprints v1 %s %s",
                     fingerprint(token, "worker"), fingerprint(token, "telegram"))
    response = post(token, "sync", {"rows": rows})
    if response.get("saved") is not True:
        raise RuntimeError("Schedule upload failed")
    logging.info("Швидкі відповіді: синхронізовано рядків %d.", len(rows))
    if info.get("url") or not response.get("activate") or not response.get("ready"):
        return
    # Check the same ingress and header as Telegram, without generating messages.
    probe = requests.post(HOOK, headers={"X-Telegram-Bot-Api-Secret-Token": credential(token, "telegram")},
                          json={"probe": True}, timeout=10, allow_redirects=False)
    if probe.status_code != 200 or probe.json().get("ready") is not True:
        raise RuntimeError("Webhook not ready")
    if not isinstance(post(token, "inbox", {"offset": 1}).get("updates"), list):
        raise RuntimeError("Webhook inbox not ready")
    telegram(token, "setWebhook", url=HOOK, secret_token=credential(token, "telegram"),
             max_connections=1, allowed_updates=["message", "callback_query"], drop_pending_updates=False)
    if telegram(token, "getWebhookInfo").get("url") != HOOK:
        raise RuntimeError("Webhook not confirmed")
    logging.info("Telegram підтвердив увімкнення швидких відповідей.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    secret = os.environ["TELEGRAM_BOT_TOKEN"]
    if not secret:
        raise SystemExit("Missing bot credential")
    status = telegram(secret, "getWebhookInfo")
    if status.get("url") not in ("", HOOK):
        raise SystemExit("Unexpected Telegram webhook, no changes made")
    if disabled():
        if status.get("url"):
            telegram(secret, "deleteWebhook", drop_pending_updates=False)
        logging.info("Telegram polling enabled")
    elif os.getenv("RELAY_PREFLIGHT") == "1":
        logging.info("Public relay fingerprints v1 %s %s", fingerprint(secret,"worker"), fingerprint(secret,"telegram"))
        logging.info("Instant webhook active=%s", status.get("url") == HOOK)
    else:
        sync(secret, [])
        status = telegram(secret, "getWebhookInfo")
        logging.info("Instant webhook active=%s, pending=%s, error_at=%s",
                     status.get("url") == HOOK, status.get("pending_update_count"), status.get("last_error_date"))
