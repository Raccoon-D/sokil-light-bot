import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

import requests
import profiles
import relay
from io import BytesIO
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv

from action_state import PREPARE_AHEAD, publish, seconds_until_check

load_dotenv()

COMMANDS_ONLY = os.getenv("BOT_COMMANDS_ONLY") == "1"
if not COMMANDS_ONLY:
    from camoufox import AsyncCamoufox
    from camoufox_captcha import solve_captcha

SOURCE_URL = "https://energy.volyn.ua/spozhyvacham/perervy-u-elektropostachanni/hrafik-vidkliuchen/#gsc.tab=0"
QUEUE = "4.1"
CURRENT_QUEUE = QUEUE
TOWN_NAME = "Сокіл"
STREET_NAME = "Молодіжна"
TZ = ZoneInfo("Europe/Kyiv")

STATE_FILE = Path("state.json")
SUBSCRIBERS_FILE = Path(os.getenv("SUBSCRIBERS_FILE", "subscribers.enc"))

PROXY_URL = os.getenv("PROXY_URL", "").strip() or None
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
SHARED_DEDUPE_KEY = os.getenv("SHARED_DEDUPE_KEY", "").strip()
SYNC_STATE = os.getenv("BOT_SYNC_STATE") == "1"
RUN_ONCE = os.getenv("RUN_ONCE", "0").strip().lower() in {"1", "true", "yes"}
RELAY_RUN = RUN_ONCE and SYNC_STATE and os.getenv("GITHUB_ACTIONS") == "true" and bool(BOT_TOKEN)
PUBLIC_ROWS = {}
REFRESH_PUBLIC = False
CHECK_EVERY_SECONDS = int(os.getenv("CHECK_EVERY_SECONDS", "300"))
REMINDER_MINUTES = 30

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

TIME_RE = re.compile(
    r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)\s*[-–—]\s*([01]?\d|2[0-3]|24(?=:00)):([0-5]\d)(?!\d)"
)
DATE_DMY_RE = re.compile(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{4})(?!\d)")
DATE_YMD_RE = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
QUEUE_RE = re.compile(r"(?<![\d.])([1-6]\.[1-2])(?!\d)")

MONTHS_UK_GENITIVE = {
    1: "січня",
    2: "лютого",
    3: "березня",
    4: "квітня",
    5: "травня",
    6: "червня",
    7: "липня",
    8: "серпня",
    9: "вересня",
    10: "жовтня",
    11: "листопада",
    12: "грудня",
}


def build_camoufox_proxy(proxy_url):
    if not proxy_url:
        return None
    normalized = proxy_url if "://" in proxy_url else f"http://{proxy_url}"
    parsed = urlparse(normalized)
    if not parsed.hostname:
        return {"server": normalized}
    scheme = parsed.scheme or "http"
    server = f"{scheme}://{parsed.hostname}"
    if parsed.port:
        server = f"{server}:{parsed.port}"
    cfg = {"server": server}
    if parsed.username:
        cfg["username"] = unquote(parsed.username)
    if parsed.password:
        cfg["password"] = unquote(parsed.password)
    return cfg


def load_state():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("last_signature", "")
            if not isinstance(data.get("announced_deliveries"), dict):
                data["announced_deliveries"] = {}
            if not isinstance(data.get("announced_reminders"), dict):
                data["announced_reminders"] = {}
            return data
    except FileNotFoundError:
        if SYNC_STATE:
            raise
    else:
        raise ValueError("Invalid state.json")
    return {"last_signature": "", "announced_deliveries": {}, "announced_reminders": {}}


def save_state(state):
    temp_file = STATE_FILE.with_suffix(".tmp")
    temp_file.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_file.replace(STATE_FILE)


async def begin_check():
    """All schedules share one rolling 15-minute interval, including late and queued jobs."""
    state = load_state()
    now = int(datetime.now(TZ).timestamp())
    remaining = seconds_until_check(state, now)
    if remaining > 0:
        # Absorb small differences in runner startup without missing a full interval.
        if remaining > PREPARE_AHEAD:
            logging.info("Повторну перевірку пропущено. До наступної ще %s с.", remaining)
            return False
        logging.info("До наступної перевірки залишилося %s с.", remaining)
        await asyncio.sleep(remaining)
    state["last_check_started_at"] = int(datetime.now(TZ).timestamp())
    save_state(state)
    # Confirm that GitHub can save the new state before sending any alerts.
    publish()
    return True


def location_id(town, street, queue=None):
    address = f"{town.strip().casefold()}|{street.strip().casefold()}"
    if queue:
        return hmac.new(BOT_TOKEN.encode(), f"{address}|{queue}".encode(), hashlib.sha256).hexdigest()[:20]
    return hashlib.sha256(address.encode("utf-8")).hexdigest()[:20]


def previous_schedule(state, location_key):
    signatures = state.get("last_signature_by_location", {})
    if signatures:
        return signatures.get(location_key, "")
    # Legacy single-address state belongs only to the original subscription.
    return state.get("last_signature", "") if location_key == location_id("Сокіл", "Молодіжна") else ""


def save_location_signature(location_key, signature):
    state = load_state()
    state.setdefault("last_signature_by_location", {})[location_key] = signature
    state["last_signature"] = signature
    save_state(state)


def shared_dedupe_key(kind, location_key, chat_id, event_key):
    if not SHARED_DEDUPE_KEY:
        return None
    payload = f"{kind}|{location_key}|{int(chat_id)}|{event_key}".encode("utf-8")
    return hmac.new(SHARED_DEDUPE_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def _trim_dedupe_map(data, field, keep=5000):
    values = data.setdefault(field, {})
    if len(values) > keep:
        data[field] = dict(list(values.items())[-keep:])


def _new_subscriber_state():
    # Keep the old CHAT_ID as the first subscriber on the first run only.
    subscribers = []
    if CHAT_ID:
        try:
            subscribers.append(int(CHAT_ID))
        except ValueError:
            logging.warning("CHAT_ID має бути числом; пропускаю початкового підписника.")
    last_signature = load_state().get("last_signature", "")
    deliveries = {}
    if last_signature:
        for chat_id in subscribers:
            deliveries[str(chat_id)] = {
                "signature": last_signature,
                "text_sent": True,
                "photo_sent": True,
            }
    return {
        "subscribers": subscribers,
        "last_update_id": 0,
        "deliveries": deliveries,
        "reminders_sent": {},
        "locations": {str(chat_id): {"town": TOWN_NAME, "street": STREET_NAME} for chat_id in subscribers},
        "setup": {},
        "last_check": {},
    }


def _subscriber_fernet():
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required to encrypt subscriber state.")
    key_material = hmac.new(
        BOT_TOKEN.encode("utf-8"),
        b"Raccoon-D/sokil-light-bot/subscribers/v1",
        hashlib.sha256,
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key_material))


def load_subscriber_state():
    fernet = _subscriber_fernet()
    try:
        encrypted_data = SUBSCRIBERS_FILE.read_bytes()
    except FileNotFoundError:
        return _new_subscriber_state()

    try:
        decrypted_data = fernet.decrypt(encrypted_data).decode("utf-8")
        data = json.loads(decrypted_data)
        if not isinstance(data, dict):
            raise ValueError("subscriber state must be a JSON object")
        subscribers = data.get("subscribers", [])
        if not isinstance(subscribers, list):
            subscribers = []
        valid_ids = []
        for chat_id in subscribers:
            try:
                valid_ids.append(int(chat_id))
            except (TypeError, ValueError):
                continue
        data["subscribers"] = sorted(set(valid_ids))
        try:
            data["last_update_id"] = int(data.get("last_update_id", 0))
        except (TypeError, ValueError):
            data["last_update_id"] = 0
        if not isinstance(data.get("deliveries"), dict):
            data["deliveries"] = {}
        if not isinstance(data.get("reminders_sent"), dict):
            data["reminders_sent"] = {}
        if not isinstance(data.get("locations"), dict):
            data["locations"] = {}
        if not isinstance(data.get("setup"), dict):
            data["setup"] = {}
        if not isinstance(data.get("last_check"), dict):
            data["last_check"] = {}
        clean_locations = {}
        for raw_id, location in data["locations"].items():
            if not isinstance(location, dict):
                continue
            if location.get("waiting") or ("queue" in location and location.get("queue") not in profiles.QUEUES):
                clean_locations[str(raw_id)] = {"waiting": True}
                continue
            town = str(location.get("town", "")).strip()[:80]
            street = str(location.get("street", "")).strip()[:100]
            if town == street == "" and location.get("queue") in profiles.QUEUES:
                clean_locations[str(raw_id)] = profiles.queue_only(location["queue"])
                continue
            if town and street:
                clean_locations[str(raw_id)] = {"town": town, "street": street}
                if "queue" in location:
                    clean_locations[str(raw_id)]["queue"] = location["queue"]
        data["locations"] = clean_locations
        for chat_id in data["subscribers"]:
            data["locations"].setdefault(
                str(chat_id), {"town": TOWN_NAME, "street": STREET_NAME}
            )
        return data
    except InvalidToken as e:
        raise RuntimeError("Could not decrypt subscribers.enc; check TELEGRAM_BOT_TOKEN.") from e
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as e:
        raise RuntimeError("subscribers.enc is damaged; refusing to overwrite it.") from e


def save_subscriber_state(data):
    fernet = _subscriber_fernet()
    temp_file = SUBSCRIBERS_FILE.with_suffix(".tmp")
    plaintext = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    temp_file.write_bytes(fernet.encrypt(plaintext))
    temp_file.replace(SUBSCRIBERS_FILE)


def ensure_subscriber_state():
    if not SUBSCRIBERS_FILE.exists():
        save_subscriber_state(_new_subscriber_state())


def add_subscriber(chat_id, waiting=False):
    data = load_subscriber_state()
    chat_id = int(chat_id)
    if chat_id in data["subscribers"]:
        return False
    data["subscribers"].append(chat_id)
    data["subscribers"] = sorted(set(data["subscribers"]))
    data["locations"][str(chat_id)] = (
        {"waiting": True} if waiting else {"town": TOWN_NAME, "street": STREET_NAME}
    )
    save_subscriber_state(data)
    return True


def remove_subscriber(chat_id):
    data = load_subscriber_state()
    chat_id = int(chat_id)
    if chat_id not in data["subscribers"]:
        return False
    data["subscribers"].remove(chat_id)
    data.setdefault("deliveries", {}).pop(str(chat_id), None)
    data.setdefault("reminders_sent", {}).pop(str(chat_id), None)
    data.setdefault("locations", {}).pop(str(chat_id), None)
    data.setdefault("setup", {}).pop(str(chat_id), None)
    data.setdefault("last_check", {}).pop(str(chat_id), None)
    data.get("choice_versions", {}).pop(str(chat_id), None)
    data.setdefault("pending_choices", {}).pop(str(chat_id), None)
    save_subscriber_state(data)
    return True


def set_last_update_id(update_id):
    data = load_subscriber_state()
    data["last_update_id"] = int(update_id)
    save_subscriber_state(data)


def set_subscriber_location(chat_id, town, street, queue):
    if queue not in profiles.QUEUES or int(chat_id) <= 0:
        raise ValueError("Invalid private choice")
    data = load_subscriber_state()
    key = str(chat_id)
    target = {"town": town, "street": street, "queue": queue}
    if chat_id not in data["subscribers"]:
        data["subscribers"].append(chat_id)
    data["setup"].pop(key, None)
    changed = data["locations"].get(key) != target
    if changed:
        data["locations"][key] = target
        # A new selection must not inherit an old receipt when returning to an address.
        data.setdefault("choice_versions", {})[key] = os.urandom(16).hex()
        for field in ("deliveries", "reminders_sent", "last_check"):
            data[field].pop(key, None)
    if changed or not data["deliveries"].get(key, {}).get("text_sent"):
        # Re-selecting an undelivered schedule is also an explicit retry.
        data.setdefault("pending_choices", {})[key] = True
    save_subscriber_state(data)
    return changed


def subscriber_location(chat_id, data=None):
    if data is None:
        data = load_subscriber_state()
    loc = data["locations"].get(str(chat_id))
    return loc if loc and not loc.get("waiting") else None


def parse_date(text):
    m_ymd = DATE_YMD_RE.search(text)
    if m_ymd:
        try:
            return date(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)))
        except ValueError:
            pass
    m_dmy = DATE_DMY_RE.search(text)
    if m_dmy:
        try:
            return date(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1)))
        except ValueError:
            pass
    return None


def extract_update_stamp(page_text):
    m = re.search(r"Оновлено:\s*([^\n]+)", page_text)
    return m.group(1).strip() if m else "не вказано"


def extract_schedule_date(page_text, fallback_date):
    match = re.search(
        r"ГПВ\s+на\s+(\d{1,2}[./-]\d{1,2}[./-]\d{4}|\d{4}-\d{1,2}-\d{1,2})",
        page_text, re.I,
    )
    if match:
        parsed = parse_date(match.group(1))
        if parsed:
            return parsed
    # "Оновлено" is the publication timestamp, not the schedule's date.
    return fallback_date


def extract_queue_for_address(page_text, town_name, street_name):
    queue_pattern = re.compile(r"(?<![\d.])([1-6]\.[1-2])(?!\d)")
    labeled_pattern = re.compile(r"(?:черга|група)\s*[:№]?\s*([1-6]\.[1-2])", re.IGNORECASE)
    lines = page_text.splitlines()
    candidates = []
    for index, line in enumerate(lines):
        low = line.casefold()
        if "фільтр:" in low or town_name.casefold() in low or street_name.casefold() in low:
            context = " ".join(lines[max(0, index - 1): min(len(lines), index + 2)])
            labeled = labeled_pattern.findall(context)
            candidates.extend(labeled or queue_pattern.findall(context))
    unique = list(dict.fromkeys(candidates))
    if len(unique) == 1:
        return unique[0]
    all_queues = list(dict.fromkeys(queue_pattern.findall(page_text)))
    return all_queues[0] if len(all_queues) == 1 else None


def _house_sort_key(item):
    m = re.match(r"^(\d+)([а-яіїєґa-z]*)$", item.strip(), flags=re.IGNORECASE)
    if m:
        return (int(m.group(1)), m.group(2).lower())
    return (999999, item.lower())


def extract_houses(page_text):
    tokens = []
    seen = set()
    for raw_line in page_text.splitlines():
        line = re.sub(r"\s*\|\s*", " | ", re.sub(r"[ \t]+", " ", raw_line)).strip()
        if not line:
            continue
        low = line.lower()
        if "молодіжна" in low or ("сокіл" in low and QUEUE_RE.search(line)):
            segment = line
            if "|" in line:
                parts = [p.strip() for p in line.split("|")]
                for idx, part in enumerate(parts):
                    if "молодіжна" in part.lower() and idx + 1 < len(parts):
                        segment = parts[idx + 1]
                        break
            else:
                m = re.search(r"Молодіжна\s+(.+?)(?:\s+4\.1\b|$)", line, flags=re.IGNORECASE)
                if m:
                    segment = m.group(1)

            for part in re.split(r"[,;]+", segment):
                cleaned = re.sub(r"[<>]", "", part).strip()
                cleaned = re.sub(r"\b4\.1\b", "", cleaned).strip()
                if not cleaned or not re.search(r"\d", cleaned):
                    continue
                if TIME_RE.search(cleaned) or DATE_YMD_RE.search(cleaned) or DATE_DMY_RE.search(cleaned):
                    continue
                if cleaned not in seen:
                    seen.add(cleaned)
                    tokens.append(cleaned)

    return sorted(tokens, key=_house_sort_key)


def extract_events(page_text, default_date, queue=None):
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in page_text.splitlines()]
    lines = [line for line in lines if line]
    current_date = extract_schedule_date(page_text, default_date)
    events = []

    for idx, line in enumerate(lines):
        found_date = parse_date(line)
        if found_date and not TIME_RE.search(line) and "Оновлено:" not in line:
            current_date = found_date

        low = line.lower()
        neighbor = " | ".join(lines[max(0, idx - 1) : min(len(lines), idx + 2)])
        queue_pattern = QUEUE_RE if queue is None else re.compile(
            rf"(?<![\d.]){re.escape(queue)}(?!\d)"
        )
        has_queue = bool(queue_pattern.search(line) or queue_pattern.search(neighbor))
        has_addr = ("сокіл" in low or "молодіжна" in low or "фільтр:" in low)
        if not (has_queue and (has_addr or TIME_RE.search(line) or TIME_RE.search(neighbor))):
            continue

        row_date = parse_date(line) or parse_date(neighbor) or current_date
        for m in TIME_RE.finditer(line + " " + neighbor):
            sh, sm, eh, em = map(int, m.groups())
            start = datetime.combine(row_date, time(sh, sm), TZ)
            end = datetime.combine(row_date, time(eh % 24, em), TZ)
            if end <= start:
                end += timedelta(days=1)
            events.append((start, end))

    unique = {(s.isoformat(), e.isoformat()): (s, e) for s, e in events}
    return sorted(unique.values(), key=lambda x: x[0])


def format_uk_date(d):
    month_name = MONTHS_UK_GENITIVE.get(d.month, d.strftime("%m"))
    return f"{d.day} {month_name} {d.year}"


def telegram_send(chat_id, message, reply_markup=None):
    safe_msg = html.unescape(message)[:4000]
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {"chat_id": chat_id, "text": safe_msg, "disable_web_page_preview": True}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    r = requests.post(
        url,
        json=payload,
        timeout=20,
    )
    r.raise_for_status()
    payload = r.json()
    if not payload.get("ok"):
        raise RuntimeError("Telegram sendMessage failed")


def telegram_send_menu(chat_id, message):
    state = load_subscriber_state()
    subscribed = int(chat_id) in state.get("subscribers", [])
    setup = state["setup"].get(str(chat_id), {})
    telegram_send(chat_id, message, profiles.keyboard(subscribed, setup.get("step") == "queue"))


def telegram_answer_callback(callback_id):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/answerCallbackQuery"
    response = requests.post(url, json={"callback_query_id": callback_id}, timeout=10)
    response.raise_for_status()


def telegram_send_photo(chat_id, photo_path, caption=""):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    memory = isinstance(photo_path, bytes)
    with (BytesIO(photo_path) if memory else open(photo_path, "rb")) as f:
        r = requests.post(
            url,
            data={"chat_id": chat_id, "caption": caption[:1000]},
            files={"photo": ("schedule.png", f, "image/png")},
            timeout=30,
        )
    r.raise_for_status()
    payload = r.json()
    if not payload.get("ok"):
        raise RuntimeError("Telegram sendPhoto failed")


def telegram_get_updates(offset, timeout=25):
    if RELAY_RUN:
        batch = relay.read_inbox(BOT_TOKEN, offset)
        if batch is not None:
            return batch
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates"
    r = requests.get(
        url,
        params={
            "offset": offset,
            "timeout": timeout,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        },
        timeout=timeout + 10,
    )
    r.raise_for_status()
    payload = r.json()
    if not payload.get("ok"):
        raise RuntimeError("Telegram getUpdates failed")
    return payload.get("result", [])


def _is_unreachable_chat_error(error):
    response = getattr(error, "response", None)
    if response is None:
        return False
    try:
        description = response.json().get("description", "").lower()
    except (ValueError, AttributeError):
        return False
    return any(
        phrase in description
        for phrase in (
            "bot was blocked by the user",
            "user is deactivated",
            "chat not found",
            "bot can't initiate conversation",
        )
    )


def delivery_pending(state, chat_id):
    """Recover unconfirmed sends, including receipts saved before retries were added."""
    receipt = state["deliveries"].get(str(chat_id), {})
    return receipt.get("text_sent") is False and not receipt.get("superseded")


def needs_check(state, chat_id):
    key = str(chat_id)
    if delivery_pending(state, chat_id):
        return True
    pending = state.get("pending_choices", {}).get(key)
    return pending is True or pending == "retry"


def has_pending_checks():
    state = load_subscriber_state()
    return any(needs_check(state, cid) and subscriber_location(cid, state)
               for cid in state["subscribers"])


async def _send_to_subscriber(chat_id, message, signature, photo_path=None, caption=""):
    has_photo = (bool(photo_path) if isinstance(photo_path, bytes) else
                 photo_path is not None and photo_path.exists()) and len(message) <= 950
    state = load_subscriber_state()
    delivery_key = str(chat_id)
    delivery = state["deliveries"].get(delivery_key, {})

    if delivery.get("signature") != signature:
        delivery = {
            "signature": signature,
            "message": message,
            "text_sent": False,
            "photo_sent": not has_photo,
        }
        state["deliveries"][delivery_key] = delivery
        save_subscriber_state(state)
    else:
        # Prefer the latest filtered hours when a retry crosses an outage boundary.
        message = message or delivery.get("message")
        if not message:
            return "failed"
        delivery["message"] = message
        delivery.pop("superseded", None)

    if delivery.get("text_sent"):
        return "already_sent"

    try:
        if has_photo:
            try:
                await asyncio.to_thread(telegram_send_photo, chat_id, photo_path, message)
                delivery["photo_sent"] = True
            except Exception as exc:
                # A timeout may mean the photo already arrived. Only retry definitive rejections.
                if getattr(getattr(exc, "response", None), "status_code", None) not in (400, 413):
                    raise
                logging.warning("Telegram відхилив фото, надсилаю текст.")
                await asyncio.to_thread(telegram_send, chat_id, message)
        else:
            await asyncio.to_thread(telegram_send, chat_id, message)
            delivery["photo_sent"] = True
    except Exception as e:
        logging.warning("Повідомлення не надіслано одному підписнику (%s).", type(e).__name__)
        if _is_unreachable_chat_error(e):
            remove_subscriber(chat_id)
            logging.info("Видалив недоступний чат зі списку підписників.")
        elif isinstance(e, (ConnectionError, getattr(requests, "ConnectionError", ConnectionError))):
            return "connection_failed"
        return "failed"

    delivery["text_sent"] = True
    state = load_subscriber_state()
    state["deliveries"][delivery_key] = delivery
    save_subscriber_state(state)
    return "sent"


async def broadcast_to_subscribers(message, signature, photo_path=None, caption="", recipient_ids=None, shared_location_key=None):
    state = load_subscriber_state()
    subscribers = state["subscribers"] if recipient_ids is None else [cid for cid in recipient_ids if cid in state["subscribers"]]
    if not subscribers:
        logging.info("Немає підписників. Щоб отримувати графік, відкрийте бота й надішліть /start.")
        return {"sent": 0, "skipped": 0, "failed": 0}

    logging.info("Перевіряю сповіщення для підписників: %s", len(subscribers))
    sent = skipped = failed = 0
    for chat_id in subscribers:
        version = state.get("choice_versions", {}).get(str(chat_id))
        kind = f"alert:{version}" if version else "alert"
        shared_key = (
            shared_dedupe_key(kind, shared_location_key, chat_id, signature)
            if shared_location_key else None
        )
        # An old shared receipt for A must not hide A after A -> cancelled -> A.
        last_delivery = state["deliveries"].get(str(chat_id), {})
        if (shared_key and last_delivery.get("signature") in (None, signature)
                and last_delivery.get("text_sent", True)
                and load_state().get("announced_deliveries", {}).get(shared_key) == signature):
            skipped += 1
            logging.info("Дублікат сповіщення пропущено для підписника.")
            continue

        result = await _send_to_subscriber(chat_id, message, signature, photo_path, caption)
        if result == "connection_failed":
            # One bounded retry. If the upload failed, fall back to a smaller text request.
            logging.warning("Збій з’єднання з Telegram. Повторюю доставку текстом через 3 с.")
            await asyncio.sleep(3)
            result = await _send_to_subscriber(chat_id, message, signature)
        if result == "sent":
            sent += 1
        elif result == "already_sent":
            skipped += 1
        else:
            failed += 1
        if shared_key and result in {"sent", "already_sent"}:
            shared_state = load_state()
            shared_state.setdefault("announced_deliveries", {})[shared_key] = signature
            _trim_dedupe_map(shared_state, "announced_deliveries")
            save_state(shared_state)
        await asyncio.sleep(0.05)
    logging.info(
        "Telegram: надіслано %s; пропущено %s; помилок %s.",
        sent,
        skipped,
        failed,
    )
    return {"sent": sent, "skipped": skipped, "failed": failed}


async def send_due_reminders(events, now=None, recipient_ids=None, shared_location_key=None,
                             route=None, schedule_signature=None):
    town, street, queue = route or (TOWN_NAME, STREET_NAME, CURRENT_QUEUE)
    now = now or datetime.now(TZ)
    all_subscribers = load_subscriber_state()["subscribers"]
    subscribers = all_subscribers if recipient_ids is None else [cid for cid in recipient_ids if cid in all_subscribers]
    reminder_limit = timedelta(minutes=REMINDER_MINUTES)

    for start, end in events:
        until_start = start - now
        if until_start <= timedelta(0) or until_start > reminder_limit:
            continue

        reminder_key = f"{start.isoformat()}|{end.isoformat()}"
        message = (
            f"⏰ НАГАДУВАННЯ · {format_uk_date(start.date())}\n"
            f"Відключення за графіком: {start:%H:%M}–{end_label(start, end)}.\n"
            f"{address_line(town, street)}🔌 Черга {queue}\n"
            f"Початок може зміститися; перевір актуальний графік."
        )

        for chat_id in subscribers:
            delivery_key = str(chat_id)
            shared_key = (
                shared_dedupe_key("reminder", shared_location_key, chat_id, reminder_key)
                if shared_location_key else None
            )
            if shared_key and load_state().get("announced_reminders", {}).get(shared_key) == reminder_key:
                continue
            state = load_subscriber_state()
            if schedule_signature is not None:
                delivery = state["deliveries"].get(delivery_key, {})
                if delivery.get("signature") != schedule_signature or not delivery.get("text_sent"):
                    continue
            sent = state["reminders_sent"].get(delivery_key, [])
            if reminder_key in sent:
                continue

            try:
                await asyncio.to_thread(telegram_send, chat_id, message)
            except Exception as e:
                logging.warning("Нагадування не надіслано одному підписнику (%s).", type(e).__name__)
                if _is_unreachable_chat_error(e):
                    remove_subscriber(chat_id)
                continue

            state = load_subscriber_state()
            sent = state["reminders_sent"].setdefault(delivery_key, [])
            if reminder_key not in sent:
                sent.append(reminder_key)
            state["reminders_sent"][delivery_key] = sent[-200:]
            save_subscriber_state(state)
            if shared_key:
                shared_state = load_state()
                shared_state.setdefault("announced_reminders", {})[shared_key] = reminder_key
                _trim_dedupe_map(shared_state, "announced_reminders")
                save_state(shared_state)
            await asyncio.sleep(0.05)


async def _reply_to_user(chat_id, message, with_menu=False):
    try:
        sender = telegram_send_menu if with_menu else telegram_send
        await asyncio.to_thread(sender, chat_id, message)
        logging.info("Telegram підтвердив приватну відповідь.")
    except Exception as e:
        logging.warning("Не вдалося відповісти в Telegram (%s).", type(e).__name__)


async def handle_private(chat_id, message):
    key = str(chat_id)
    text = (message.get("text") or "").strip()
    text = profiles.BUTTONS.get(text, text)
    state = load_subscriber_state()
    loc = subscriber_location(chat_id, state)
    setup = state["setup"].get(key, {})
    step = setup.get("step")
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""

    async def reply(body):
        await _reply_to_user(chat_id, body, with_menu=True)

    async def prompt(draft, body):
        if chat_id not in state["subscribers"]:
            state["subscribers"].append(chat_id)
            state["locations"][key] = {"waiting": True}
        state["setup"][key] = draft
        save_subscriber_state(state)
        await reply(body)

    async def choose(target):
        changed = set_subscriber_location(chat_id, **target)
        if message.get("_quick_reply") and RELAY_RUN:
            # Telegram already returned a quick preview. Still send the verified
            # personal card after the address search.
            return
        title = "✅ Вибір збережено" if changed else "✅ Цей графік уже вибрано"
        if not changed and not state["deliveries"].get(key, {}).get("text_sent"):
            title = "⏳ Вибір збережено. Перевірю графік повторно."
        await reply(f"{title}\n{profiles.describe(target)}\nСповіщення приходитимуть у цей чат.")

    target = profiles.parse_choice(message)
    if target:
        await choose(target)
    elif "web_app_data" in message or text.startswith("/start q_"):
        await reply("Не вдалося прочитати вибір. Відкрий «Налаштувати графік» ще раз.")
    elif cmd in {"/stop", "/unsubscribe"}:
        remove_subscriber(chat_id)
        await reply("Сповіщення вимкнено.")
    elif cmd == "/test":
        await reply("✅ Тест успішний. Зв’язок працює.")
    elif cmd in {"/start", "/subscribe"} and not loc:
        await prompt({"step": "queue"}, "Ви підписалися на сповіщення ⚡\nВідкрий «Налаштувати графік» або надішли номер черги, наприклад 4.2. Можна також вказати адресу\n4.2, Луцьк, Лесі Українки\n\nДо вибору адреси графіки не надходитимуть.")
    elif cmd in {"/status", "/menu", "/start", "/subscribe", "/help"}:
        stamp = state["last_check"].get(key)
        details = profiles.describe(loc)
        if loc and cmd == "/status" and not state["deliveries"].get(key, {}).get("text_sent"):
            state.setdefault("pending_choices", {})[key] = True
            save_subscriber_state(state)
            details += "\n⏳ Перевірю графік під час цього запуску."
        elif loc and delivery_pending(state, chat_id):
            details += "\n⏳ Доставку не підтверджено. Повторю під час наступної перевірки."
        elif loc and stamp:
            details += f"\n🕒 {stamp}"
        await reply(details + "\n\nНатисни «Налаштувати графік» або напиши лише номер черги, наприклад 4.2.")
    elif cmd == "/cancel":
        state["setup"].pop(key, None)
        save_subscriber_state(state)
        await reply("Зміни скасовано.\n" + profiles.describe(loc))
    elif cmd == "/settings":
        await prompt({"step": "town"}, "Введи місто або село без скорочень.")
    elif cmd == "/queue":
        await prompt({"step": "queue"}, "Вибери чергу або напиши її номер.")
    elif text.replace(",", ".") in profiles.QUEUES:
        queue = text.replace(",", ".")
        address = setup if step == "queue" and setup.get("street") else None
        if address:
            await choose({"town": address["town"], "street": address["street"], "queue": queue})
        else:
            await choose(profiles.queue_only(queue))
    elif not cmd and step == "town" and profiles.address(text, True):
        await prompt({"step": "street", "town": profiles.address(text, True), "queue": setup.get("queue")},
                     "Введи вулицю без «вул.» і номера будинку.")
    elif not cmd and step == "street" and profiles.address(text):
        new = {"town": setup["town"], "street": profiles.address(text)}
        if setup.get("queue") in profiles.QUEUES:
            await choose(dict(new, queue=setup["queue"]))
        else:
            await prompt(dict(new, step="queue"), "Вибери чергу.")
    elif text:
        await reply("Надішли номер черги (наприклад 4.2) або вкажи адресу\n4.2, Луцьк, Лесі Українки")


async def handle_telegram_update(update):
    callback = update.get("callback_query") or {}
    if callback:
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        if chat.get("type") != "private" or not chat.get("id"):
            return
        callback_id = callback.get("id")
        if (callback.get("from") or {}).get("id") != chat["id"]:
            return
        if callback_id:
            try:
                await asyncio.to_thread(telegram_answer_callback, callback_id)
            except Exception:
                logging.info("Обробляю стару кнопку без підтвердження натискання.")
        action = callback.get("data")
        if action in {"start", "settings", "menu", "test", "status", "stop"}:
            await handle_private(chat["id"], {"text": "/" + action})
        return

    message = update.get("message") or {}
    chat = message.get("chat") or {}
    text = (message.get("text") or "").strip()
    chat_id = chat.get("id")
    if chat_id is None:
        return

    if chat.get("type") in {"group", "supergroup"}:
        if not text.startswith("/"):
            return
        group_command = text.split()[0].split("@")[0].lower()
        if group_command in {"/start", "/subscribe"}:
            added = add_subscriber(chat_id)
            answer = (
                "✅ Цю групу підключено до сповіщень."
                if added else "Ця група вже підписана на сповіщення."
            )
            await _reply_to_user(chat_id, answer)
        elif group_command in {"/stop", "/unsubscribe"}:
            removed = remove_subscriber(chat_id)
            answer = (
                "Сповіщення для цієї групи вимкнено."
                if removed else "Ця група не була підписана."
            )
            await _reply_to_user(chat_id, answer)
        return

    if chat.get("type") != "private" or not isinstance(chat_id, int) or chat_id <= 0:
        return
    if (message.get("from") or {}).get("id", chat_id) != chat_id:
        return
    await handle_private(chat_id, message)


async def process_telegram_updates_once(timeout=25):
    state = load_subscriber_state()
    offset = state["last_update_id"] + 1
    updates = await asyncio.to_thread(telegram_get_updates, offset, timeout)
    for update in updates:
        update_id = update.get("update_id")
        if not isinstance(update_id, int) or update_id < offset:
            continue
        try:
            await handle_telegram_update(update)
        except Exception as e:
            # Requests exceptions can contain the full Telegram API URL, including the bot token.
            logging.warning("Помилка обробки команди Telegram (%s).", type(e).__name__)
        set_last_update_id(update_id)
        offset = update_id + 1
    return len(updates)


async def poll_before_check(wait_for_setup=True):
    timeout = 0
    deadline = None
    while True:
        try:
            count = await process_telegram_updates_once(timeout=timeout)
        except Exception as exc:
            logging.warning("Не вдалося прочитати команди (%s).", type(exc).__name__)
            return
        if SYNC_STATE:
            publish()
        if not wait_for_setup or (RELAY_RUN and relay.webhook_active):
            return
        if count == 100:
            timeout = 0
            continue
        if deadline is None:
            if not count or not load_subscriber_state()["setup"]:
                return
            deadline = asyncio.get_running_loop().time() + 120
        remaining = int(deadline - asyncio.get_running_loop().time())
        if remaining <= 0 or not load_subscriber_state()["setup"]:
            return
        timeout = min(remaining, 25)


async def telegram_updates_loop():
    while True:
        try:
            await process_telegram_updates_once(timeout=25)
        except Exception as e:
            # Do not log exception text: HTTP errors can include the bot token URL.
            logging.warning("Не вдалося отримати оновлення Telegram (%s).", type(e).__name__)
            await asyncio.sleep(5)


async def close_accessibility_modal(page):
    for frame in page.frames:
        try:
            btn = frame.locator(
                "button:has-text('Закрити'), button[aria-label*='Закрити' i], button[aria-label*='Close' i]"
            )
            if await btn.count() > 0 and await btn.first.is_visible():
                await btn.first.click(timeout=3000)
                await page.wait_for_timeout(600)
                return
        except Exception:
            continue


async def select_schedule_date(frame, page, preferred_date, fallback_date=None):
    candidates = [preferred_date]
    if fallback_date is not None and fallback_date != preferred_date:
        candidates.append(fallback_date)

    selects = frame.locator("select:visible")
    for candidate in candidates:
        variants = [
            candidate.strftime("%Y-%m-%d"),
            candidate.strftime("%d.%m.%Y"),
            candidate.strftime("%d-%m-%Y"),
        ]
        for i in range(await selects.count()):
            sel = selects.nth(i)
            try:
                options = sel.locator("option")
                for j in range(await options.count()):
                    opt = options.nth(j)
                    txt = ((await opt.inner_text()) or "").strip()
                    val = ((await opt.get_attribute("value")) or "").strip()
                    if any(v in txt or v in val for v in variants):
                        await sel.select_option(index=j)
                        await page.wait_for_timeout(600)
                        if candidate == preferred_date:
                            logging.info("Обрано бажану дату графіка: %s", txt or val)
                        else:
                            logging.info("Графік на бажану дату ще не знайдено; обрано доступну дату: %s", txt or val)
                        return candidate
            except Exception:
                continue
    return None


async def _fill_single_field(inp, page, value):
    try:
        await inp.scroll_into_view_if_needed(timeout=4000)
    except Exception:
        pass
    await page.wait_for_timeout(150)

    try:
        await inp.click(timeout=3000)
        await inp.fill("")
        await inp.type(value, delay=60, timeout=5000)
        await page.wait_for_timeout(200)
        return True
    except Exception:
        pass

    handle = await inp.element_handle(timeout=3000)
    if handle:
        await page.evaluate(
            """([el, val]) => {
                el.scrollIntoView({block: 'center', inline: 'center'});
                el.focus();
                el.value = '';
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.value = val;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }""",
            [handle, value],
        )
        await page.wait_for_timeout(200)
        return True
    return False


async def click_select_button(frame, page):
    candidates = frame.locator(
        "button:has-text('Вибрати'), input[type='submit'][value*='Вибрати'], "
        "input[type='button'][value*='Вибрати'], a:has-text('Вибрати')"
    )
    for i in range(await candidates.count()):
        btn = candidates.nth(i)
        try:
            if await btn.is_visible():
                await btn.scroll_into_view_if_needed(timeout=3000)
                await page.wait_for_timeout(200)
                await btn.click(timeout=4000)
                logging.info("Натиснуто кнопку 'Вибрати'.")
                return True
        except Exception:
            continue

    try:
        clicked_js = await frame.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('button, input[type="submit"], input[type="button"], a'));
                const target = els.find(el => {
                    const t = (el.innerText || el.value || '').trim();
                    const r = el.getBoundingClientRect();
                    return t.includes('Вибрати') && r.width > 0 && r.height > 0;
                });
                if (!target) return false;
                target.scrollIntoView({block: 'center'});
                target.click();
                return true;
            }"""
        )
        if clicked_js:
            logging.info("Натиснуто кнопку 'Вибрати' через JS.")
            return True
    except Exception:
        pass
    return False


async def _wait_for_filter_result(page, timeout_ms=10000):
    deadline = asyncio.get_running_loop().time() + (timeout_ms / 1000.0)
    while asyncio.get_running_loop().time() < deadline:
        for frame in page.frames:
            try:
                txt = (await frame.evaluate("() => document.body ? document.body.innerText : ''")) or ""
                low = txt.lower()
                if "фільтр:" in low or ("молодіжна" in low and ("4.1" in low or bool(TIME_RE.search(txt)))):
                    return True
            except Exception:
                continue
        await page.wait_for_timeout(350)
    return False


async def fill_address_in_frame(frame, page, preferred_date, fallback_date, town_name=None, street_name=None):
    town_name = town_name or TOWN_NAME
    street_name = street_name or STREET_NAME
    selected_date = await select_schedule_date(frame, page, preferred_date, fallback_date)

    town_candidates = frame.locator(
        "input[placeholder*='населен' i]:visible, "
        "input[aria-label*='населен' i]:visible, "
        "input[name*='town' i]:visible, input[name*='city' i]:visible"
    )
    street_candidates = frame.locator(
        "input[placeholder*='вулиц' i]:visible, "
        "input[aria-label*='вулиц' i]:visible, "
        "input[name*='street' i]:visible"
    )
    all_inputs = frame.locator("input[type='text']:visible, input:not([type]):visible")

    town_inp = (
        town_candidates.first
        if await town_candidates.count() > 0
        else (all_inputs.nth(0) if await all_inputs.count() > 0 else None)
    )
    street_inp = (
        street_candidates.first
        if await street_candidates.count() > 0
        else (all_inputs.nth(1) if await all_inputs.count() > 1 else None)
    )

    if town_inp is None and street_inp is None:
        return False, selected_date

    try:
        if town_inp is not None:
            await _fill_single_field(town_inp, page, town_name)
            await page.wait_for_timeout(250)

        if street_inp is not None:
            await _fill_single_field(street_inp, page, street_name)
            await page.wait_for_timeout(250)

        clicked = await click_select_button(frame, page)
        if clicked:
            await _wait_for_filter_result(page, timeout_ms=10000)
        return clicked, selected_date
    except Exception as e:
        logging.warning("Помилка заповнення форми (%s).", type(e).__name__)
    return False, selected_date


def upcoming_events(events, now=None):
    now = now or datetime.now(TZ)
    return [(start, end) for start, end in events if end > now]


def should_check_next_day(schedule_date, today, events, now=None):
    return schedule_date == today and not upcoming_events(events, now)


async def collect_page_text(page):
    texts = []
    for frame in page.frames:
        try:
            rows_text = await frame.evaluate(
                """() => {
                    const rows = Array.from(document.querySelectorAll('tr'))
                        .map(r => Array.from(r.querySelectorAll('th, td')).map(c => (c.innerText || '').replace(/\\s+/g, ' ').trim()).join(' | '))
                        .filter(Boolean).join('\\n');
                    return (rows + '\\n' + (document.body ? document.body.innerText : '')).trim();
                }"""
            )
            if rows_text:
                texts.append(rows_text)
        except Exception:
            continue
    return "\n---\n".join(texts)


async def fetch_address_schedule_for_date(page, target_date, town_name=None, street_name=None):
    town_name = town_name or TOWN_NAME
    street_name = street_name or STREET_NAME
    try:
        await page.goto(SOURCE_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        logging.warning("Не вдалося повторно відкрити форму (%s).", type(e).__name__)
        return ""

    await page.wait_for_timeout(1500)
    await close_accessibility_modal(page)

    for frame in page.frames:
        try:
            selected_date = await select_schedule_date(
                frame, page, target_date, None
            )
            if selected_date != target_date:
                continue

            if town_name == TOWN_NAME and street_name == STREET_NAME:
                filled, confirmed_date = await fill_address_in_frame(frame, page, target_date, None)
            else:
                filled, confirmed_date = await fill_address_in_frame(
                    frame, page, target_date, None, town_name, street_name
                )
            if not filled or confirmed_date != target_date:
                continue

            await _wait_for_filter_result(page, timeout_ms=10000)
            await page.wait_for_timeout(500)
            return await collect_page_text(page)
        except Exception as e:
            logging.warning(
                "Не вдалося перевірити дату %s у формі (%s).",
                target_date.isoformat(),
                type(e).__name__,
            )

    logging.info(
        "Не вдалося вибрати дату %s у формі джерела.",
        target_date.isoformat(),
    )
    return ""


async def launch_browser_context(kwargs, proxy_cfg):
    browser = AsyncCamoufox(**kwargs)
    try:
        return browser, await browser.__aenter__()
    except Exception as e:
        if not proxy_cfg:
            raise

        logging.warning(
            "Не вдалося запустити браузер через проксі (%s); повторюю без проксі.",
            type(e).__name__,
        )
        fallback_kwargs = dict(kwargs)
        fallback_kwargs.pop("proxy", None)
        fallback_kwargs["geoip"] = False
        browser = AsyncCamoufox(**fallback_kwargs)
        return browser, await browser.__aenter__()


def record_public(day, groups, stamp):
    """Only dated queue intervals enter the public preview cache."""
    if not RELAY_RUN or not re.fullmatch(r"\d\d[.\-]\d\d[.\-]\d{4} \d\d:\d\d", stamp):
        return
    for queue, lines in groups.items():
        try:
            events = selected_events(day, lines)
        except ValueError:
            continue
        if queue not in profiles.QUEUES or not events:
            continue
        PUBLIC_ROWS[day, queue] = {
            "date": day.isoformat(), "queue": queue, "stamp": stamp,
            "times": [[f"{start:%H:%M}", end_label(start, end)] for start, end in events],
        }


async def refresh_queues(page, day):
    for street in dict.fromkeys(profiles.QUEUE_STREETS.values()):
        if all((day, q) in PUBLIC_ROWS for q, s in profiles.QUEUE_STREETS.items() if s == street):
            continue
        text = await fetch_address_schedule_for_date(page, day, "Луцьк", street)
        if text:
            record_public(day, profiles.rows(text, "Луцьк", street, day), extract_update_stamp(text))


async def fetch_site_data(town_name=None, street_name=None, *, personal=False):
    global REFRESH_PUBLIC
    town_name = town_name or TOWN_NAME
    street_name = street_name or STREET_NAME
    today = datetime.now(TZ).date()
    tomorrow = today + timedelta(days=1)
    kwargs = {
        "headless": True,
        "geoip": bool(PROXY_URL),
        "locale": "uk-UA",
        "os": "windows",
        "i_know_what_im_doing": True,
        "config": {"forceScopeAccess": True},
        "disable_coop": True,
    }
    proxy_cfg = build_camoufox_proxy(PROXY_URL)
    if proxy_cfg:
        kwargs["proxy"] = proxy_cfg

    browser, ctx = await launch_browser_context(kwargs, proxy_cfg)
    try:
        page = await ctx.new_page(viewport={"width": 1366, "height": 1400})
        try:
            await page.goto(SOURCE_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            logging.warning("Помилка завантаження сторінки (%s).", type(e).__name__)

        solved = False
        for attempt in range(1, 5):
            await page.wait_for_timeout(3500 if attempt == 1 else 6000)
            logging.info("Спроба %s/4 вирішення Cloudflare...", attempt)
            try:
                solved = await solve_captcha(page, captcha_type="cloudflare", challenge_type="interstitial")
            except Exception as e:
                logging.warning("Помилка solve_captcha (%s/4, %s).", attempt, type(e).__name__)
                solved = False
            if solved:
                break
            if attempt < 4:
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception:
                    await page.wait_for_timeout(4000)

        await page.wait_for_timeout(2000)
        await close_accessibility_modal(page)
        selected_schedule_date = None
        selected_frame = None
        for frame in page.frames:
            try:
                if town_name == TOWN_NAME and street_name == STREET_NAME:
                    filled, selected_date = await fill_address_in_frame(frame, page, today, tomorrow)
                else:
                    filled, selected_date = await fill_address_in_frame(
                        frame, page, today, tomorrow, town_name, street_name
                    )
                if filled:
                    selected_schedule_date = selected_date
                    selected_frame = frame
                    break
            except Exception:
                continue
        await close_accessibility_modal(page)

        full_text = await collect_page_text(page)
        # Only the dated address rows confirm a search. The independent overview
        # and the "Оновлено" timestamp can legitimately refer to another day.
        schedule_date = selected_schedule_date or today
        rows = profiles.rows(full_text, town_name, street_name, schedule_date)
        record_public(schedule_date, rows, extract_update_stamp(full_text))
        if not rows and schedule_date == today:
            tomorrow_rows = profiles.rows(full_text, town_name, street_name, tomorrow)
            if tomorrow_rows:
                schedule_date, rows = tomorrow, tomorrow_rows

        if personal:
            days = []
            if selected_frame is not None:
                if rows:
                    days.append((schedule_date, rows, extract_update_stamp(full_text)))
                if schedule_date == today:
                    future = await fetch_address_schedule_for_date(page, tomorrow, town_name, street_name)
                    future_rows = profiles.rows(future or "", town_name, street_name, tomorrow)
                    if future_rows:
                        days.append((tomorrow, future_rows, extract_update_stamp(future)))
                        record_public(tomorrow, future_rows, extract_update_stamp(future))
            return days

        now = datetime.now(TZ)
        if selected_frame is not None and schedule_date == today and len(rows) <= 1:
            events = selected_events(today, next(iter(rows.values()), []))
            pending_cancellation = rows and find_removed_nearest_event(
                previous_schedule(load_state(), location_id(town_name, street_name)), events, today, now
            )
            if should_check_next_day(schedule_date, today, events, now) and not pending_cancellation:
                future = await fetch_address_schedule_for_date(page, tomorrow, town_name, street_name)
                future_rows = profiles.rows(future or "", town_name, street_name, tomorrow)
                if len(future_rows) == 1:
                    full_text, schedule_date, rows = future, tomorrow, future_rows
                    record_public(tomorrow, future_rows, extract_update_stamp(future))

        if not rows:
            # A completed address filter can legitimately contain no schedule.
            # Never infer a cancellation from a missing or partial table.
            if selected_frame is not None and "фільтр:" in full_text.casefold():
                return None, schedule_date
            return "", schedule_date
    finally:
        if REFRESH_PUBLIC and PUBLIC_ROWS:
            REFRESH_PUBLIC = False
            try:
                await asyncio.wait_for(refresh_queues(page, today), timeout=75)
                if any(d == tomorrow for d, q in PUBLIC_ROWS):
                    await asyncio.wait_for(refresh_queues(page, tomorrow), timeout=75)
            except Exception as exc:
                logging.warning("Часткове оновлення швидких відповідей (%s).", type(exc).__name__)
        try:
            await browser.__aexit__(None, None, None)
        except Exception:
            pass

    return full_text, schedule_date


def nearest_event_change(previous_signature, current_events, schedule_date, now=None):
    """Return (cancelled slot, revised slot), using the old times for each notice."""
    if not previous_signature:
        return None, None

    parts = previous_signature.split("|")
    if len(parts) >= 5 and parts[2] == schedule_date.isoformat():
        interval_text = parts[4]
    elif len(parts) >= 3 and parts[0] == schedule_date.isoformat():
        interval_text = parts[2]
    else:
        return None, None

    now = now or datetime.now(TZ)
    previous_events = []
    for match in TIME_RE.finditer(interval_text):
        sh, sm, eh, em = map(int, match.groups())
        start = datetime.combine(schedule_date, time(sh, sm), TZ)
        end = datetime.combine(schedule_date, time(eh % 24, em), TZ)
        if end <= start:
            end += timedelta(days=1)
        previous_events.append((start, end))

    nearest = next((event for event in sorted(previous_events) if event[0] > now), None)
    if nearest is None or nearest in current_events:
        return None, None

    # A changed start/end, a split or a new slot is a revision. Only report
    # cancellation when what remains is unrelated and already in the old plan.
    for start, end in current_events:
        if end <= now:
            continue
        if (start < nearest[1] and end > nearest[0]) or (start, end) not in previous_events:
            return None, nearest
    return nearest, None


def find_removed_nearest_event(previous_signature, current_events, schedule_date, now=None):
    removed, _ = nearest_event_change(previous_signature, current_events, schedule_date, now)
    return removed


def end_label(start, end):
    return "24:00" if end.date() > start.date() and end.time() == time.min else end.strftime("%H:%M")


def address_line(town, street):
    return f"📍 {town} · вул. {street}\n" if town and street else ""


def format_styled_message(schedule_date, events, houses, source_updated_at="не вказано",
                          today=None, removed_event=None, route=None, revised_event=None):
    town, street, queue = route or (TOWN_NAME, STREET_NAME, CURRENT_QUEUE)
    today = today or datetime.now(TZ).date()
    if schedule_date == today + timedelta(days=1):
        headline = "🔔 ГРАФІК НА ЗАВТРА ВЖЕ ОПУБЛІКОВАНО"
    elif schedule_date > today:
        headline = f"🔔 ОПУБЛІКОВАНО ГРАФІК НА {format_uk_date(schedule_date)}"
    else:
        headline = "⚡️ ВІДКЛЮЧЕННЯ СВІТЛА"

    times_block = "\n".join(f"• {s:%H:%M}–{end_label(s, e)}" for s, e in events)
    change_notice = ""
    if revised_event is not None:
        old_start, old_end = revised_event
        change_notice = (
            f"🕓 ЧАС ВІДКЛЮЧЕННЯ ЗМІНЕНО\n"
            f"Було: {old_start:%H:%M}–{end_label(old_start, old_end)}\n\n"
        )
    elif removed_event is not None:
        removed_start, removed_end = removed_event
        change_notice = (
            f"✅ НАЙБЛИЖЧЕ ВІДКЛЮЧЕННЯ СКАСОВАНО\n"
            f"Було заплановано: {removed_start:%H:%M}–{end_label(removed_start, removed_end)}\n\n"
        )

    return (
        f"{change_notice}{headline}\n"
        f"{address_line(town, street)}"
        f"🔌 Черга {queue} · {format_uk_date(schedule_date)}\n\n"
        f"🔴 Час відключень\n{times_block}\n\n"
        f"🕓 Джерело оновлено: {source_updated_at}\n"
        f"🔗 energy.volyn.ua"
    )


def format_cancellation_message(schedule_date, source_updated_at="не вказано", removed_event=None, route=None):
    town, street, queue = route or (TOWN_NAME, STREET_NAME, CURRENT_QUEUE)
    removed_notice = ""
    if removed_event is not None:
        removed_start, removed_end = removed_event
        removed_notice = f"Найближче відключення {removed_start:%H:%M}–{end_label(removed_start, removed_end)} скасовано.\n\n"
    return (
        f"✅ ГРАФІК ЗМІНИВСЯ\n"
        f"{address_line(town, street)}"
        f"🔌 Черга {queue} · {format_uk_date(schedule_date)}\n\n"
        f"{removed_notice}"
        f"У новому графіку заплановані відключення більше не зазначені.\n\n"
        f"🕓 Джерело оновлено: {source_updated_at}\n"
        f"🔗 energy.volyn.ua"
    )


def has_filtered_target_context(page_text, town=None, street=None):
    low = page_text.lower()
    return (
        "фільтр:" in low
        and (town or TOWN_NAME).lower() in low
        and (street or STREET_NAME).lower() in low
        and bool(QUEUE_RE.search(page_text))
    )


def selected_events(day, lines):
    events = set()
    for line in lines:
        if line.strip() in {"", "-", "—"} or "відсутні" in line.casefold():
            continue
        matches = list(TIME_RE.finditer(line))
        if not matches:
            raise ValueError("Unrecognized schedule interval")
        for match in matches:
            sh, sm, eh, em = map(int, match.groups())
            start = datetime.combine(day, time(sh, sm), TZ)
            end = datetime.combine(day, time(eh % 24, em), TZ)
            if end <= start:
                end += timedelta(days=1)
            events.add((start, end))
    return sorted(events)


def pick_schedule(days, queue, previous_signature, now):
    result = None
    for day, groups, updated in days:
        if queue not in groups:
            continue
        events = selected_events(day, groups[queue])
        result = day, events, updated
        if (day != now.date() or upcoming_events(events, now)
                or find_removed_nearest_event(previous_signature, events, day, now)):
            break
    return result


def subscriber_route(chat_id, data):
    loc = subscriber_location(chat_id, data)
    return (loc["town"], loc["street"], loc.get("queue")) if loc else None


async def choice_notice(recipients, message):
    data = load_subscriber_state()
    for chat_id in recipients:
        if data.get("pending_choices", {}).get(str(chat_id)) is True:
            await _reply_to_user(chat_id, message, with_menu=True)


def render_schedule(*args, **kwargs):
    # Inbox-only runs don't need image dependencies.
    from schedule_images import render_card
    return render_card(*args, **kwargs)


async def check_location(town_name, street_name, recipient_ids, selected_queue=None, cache=None):
    location_key = location_id(town_name, street_name, selected_queue)
    previous_signature = previous_schedule(load_state(), location_key)
    logging.info("Перевіряю графік для групи підписників.")
    if selected_queue:
        queue_only = not town_name and not street_name
        key = ("Луцьк", profiles.QUEUE_STREETS[selected_queue]) if queue_only else (town_name, street_name)
        if cache is None:
            cache = {}
        # Only the raw rows are shared. Rendering happens after queue selection.
        if key not in cache:
            cache[key] = await fetch_site_data(*key, personal=True)
        now = datetime.now(TZ)
        days = cache[key]
        chosen = pick_schedule(days, selected_queue, previous_signature, now)
        if not chosen:
            if queue_only:
                await choice_notice(recipient_ids, f"Чергу {selected_queue} збережено. Підтвердженого графіка поки немає. Перевірю ще раз під час наступного оновлення.")
                return "немає даних"
            options = sorted({q for _, groups, _ in days for q in groups})
            if options:
                await choice_notice(recipient_ids, f"Для цієї адреси знайдено інші черги — {', '.join(options)}. "
                                    "Перевір вибір через «Налаштувати графік».")
                return "чергу не підтверджено"
            await choice_notice(recipient_ids, "Поки що немає підтвердженого графіка для цієї адреси. "
                                "Перевір назви міста та вулиці. Спробую ще раз під час наступної перевірки.")
            return "немає даних"
        schedule_date, events, source_updated_at = chosen
        current_queue = selected_queue
    else:
        text, schedule_date = await fetch_site_data(town_name, street_name)
        if text is None:
            return "у фільтрі немає підтвердженого графіка"
        if not text.strip():
            return "джерело недоступне"
        now = datetime.now(TZ)
        groups = profiles.rows(text, town_name, street_name, schedule_date)
        if groups:
            if len(groups) != 1:
                return "чергу не підтверджено"
            current_queue, lines = next(iter(groups.items()))
            events = selected_events(schedule_date, lines)
        else:
            if any(k in text for k in ("Триває перевірка безпеки", "Трохи зачекайте",
                                       "Cloudflare", "Ray ID:", "Verify you are human")):
                return "джерело недоступне"
            current_queue = extract_queue_for_address(text, town_name, street_name)
            if current_queue is None:
                return "чергу не підтверджено"
            events = extract_events(text, schedule_date, current_queue)
        source_updated_at = extract_update_stamp(text)
        if not events and not has_filtered_target_context(text, town_name, street_name):
            return "немає даних"

    route = (town_name, street_name, current_queue)
    upcoming = upcoming_events(events, now)
    logging.info("events_count=%s | future_events_count=%s", len(events), len(upcoming))
    # A private change or /stop can arrive while the address form is loading.
    # Apply those updates before the final recipient filter, including reminders.
    if RELAY_RUN and relay.webhook_active:
        await poll_before_check(wait_for_setup=False)
    current = load_subscriber_state()
    recipient_ids = [cid for cid in recipient_ids if cid in current["subscribers"]
                     and subscriber_route(cid, current) == (town_name, street_name, selected_queue)]
    if not recipient_ids:
        return "немає одержувачів"
    removed_event, revised_event = nearest_event_change(previous_signature, events, schedule_date, now)

    async def send_schedule(message, signature):
        # Render once per route, and only if a subscriber needs this version.
        receipts = current.get("deliveries", {})

        def delivered(cid):
            last = receipts.get(str(cid), {})
            return last.get("signature") == signature and last.get("text_sent")

        picture = None
        if len(message) <= 950 and not all(delivered(cid) for cid in recipient_ids):
            try:
                picture = await asyncio.to_thread(
                    render_schedule, schedule_date, format_uk_date(schedule_date), route,
                    events, upcoming, source_updated_at,
                    tomorrow=schedule_date == now.date() + timedelta(days=1),
                    changed=bool(removed_event or revised_event),
                )
            except Exception as exc:
                logging.warning("Надсилаю графік текстом, картка недоступна (%s).", type(exc).__name__)
        return await broadcast_to_subscribers(
            message, signature, picture, recipient_ids=recipient_ids, shared_location_key=location_key
        )

    if not upcoming and not removed_event:
        await choice_notice(recipient_ids, f"Для черги {current_queue} на {format_uk_date(schedule_date)} "
                            "у графіку немає майбутніх відключень.")

    if not events:
        empty_signature = f"{schedule_date.isoformat()}|{current_queue}|none"
        active_prefix = f"{schedule_date.isoformat()}|{current_queue}|"
        had_active_schedule = (
            previous_signature.startswith(active_prefix)
            and previous_signature != empty_signature
        )
        cancelled = had_active_schedule and (schedule_date != now.date() or removed_event is not None)
        if cancelled:
            await send_schedule(
                format_cancellation_message(schedule_date, source_updated_at, removed_event, route=route),
                f"{empty_signature}|cancelled",
            )
            logging.info("Графік для цієї черги більше не має відключень; надіслав повідомлення про оновлення.")
        else:
            logging.info("Відключень у підтвердженому графіку немає.")
        save_location_signature(location_key, empty_signature)
        return None if cancelled else "немає майбутніх відключень"

    intervals_sig = ",".join(f"{s:%H:%M}-{end_label(s, e)}" for s, e in events)
    signature = f"{schedule_date.isoformat()}|{current_queue}|{intervals_sig}"

    if removed_event is not None:
        logging.info(
            "Найближче майбутнє відключення скасовано: %s–%s",
            removed_event[0].strftime("%H:%M"),
            removed_event[1].strftime("%H:%M"),
        )

    if schedule_date == now.date() and not upcoming:
        if removed_event is not None:
            message = format_cancellation_message(
                schedule_date, source_updated_at, removed_event, route=route
            )
            await send_schedule(message, signature)
        else:
            logging.info("На сьогодні залишилися лише минулі інтервали; повторне застаріле сповіщення пропускаю.")
            save_location_signature(location_key, signature)
            return "немає майбутніх відключень"
        save_location_signature(location_key, signature)
        return

    msg = format_styled_message(
        schedule_date, upcoming, [], source_updated_at, removed_event=removed_event,
        route=route, revised_event=revised_event
    )
    if previous_signature == signature:
        logging.info("Розклад той самий; перевіряю лише невдалі надсилання.")

    await send_schedule(msg, signature)
    save_location_signature(location_key, signature)
    await send_due_reminders(upcoming, recipient_ids=recipient_ids, shared_location_key=location_key,
                             route=route, schedule_signature=signature)


async def check_once(pending_only=False, only_chats=None):
    global REFRESH_PUBLIC
    state = load_subscriber_state()
    groups, cache = {}, {}
    # New choices should not wait behind every unchanged subscription.
    for chat_id in sorted(state["subscribers"], key=lambda cid: not needs_check(state, cid)):
        if only_chats is not None and chat_id not in only_chats:
            continue
        route = subscriber_route(chat_id, state)
        if not route:
            continue
        if pending_only and not needs_check(state, chat_id):
            continue
        groups.setdefault(route, []).append(chat_id)
    logging.info("Груп для перевірки: %s. Очікують на графік: %s.", len(groups),
                 sum(needs_check(state, cid) for group in groups.values() for cid in group))
    refresh_due = RELAY_RUN and not pending_only
    for route, recipients in groups.items():
        town, street, queue = route
        if refresh_due and (route == next(reversed(groups)) or not any(needs_check(state, cid) for cid in recipients)):
            REFRESH_PUBLIC, refresh_due = True, False
        try:
            result = await check_location(town, street, recipients, queue, cache) or "перевірка виконана"
        except Exception as e:
            logging.error("Не вдалося перевірити графік (%s).", type(e).__name__)
            result = "помилка перевірки"
            await choice_notice(recipients, "Не вдалося отримати графік. Вибір збережено, повторю під час наступної перевірки.")
        logging.info("Результат перевірки групи: %s.", result)
        data = load_subscriber_state()
        stamp = datetime.now(TZ).strftime("%d.%m.%Y %H:%M") + " · "
        for chat_id in recipients:
            if chat_id in data["subscribers"] and subscriber_route(chat_id, data) == route:
                key = str(chat_id)
                if result == "немає майбутніх відключень" and delivery_pending(data, chat_id):
                    data["deliveries"][key]["superseded"] = True
                if delivery_pending(data, chat_id):
                    data["last_check"][key] = stamp + "доставку не підтверджено"
                    logging.warning("Графік залишився в черзі повторної доставки.")
                else:
                    data["last_check"][key] = stamp + result
                pending = data.setdefault("pending_choices", {})
                if key in pending and result in {"помилка перевірки", "джерело недоступне", "немає даних"}:
                    # One priority retry, then normal scheduled checks. Do not repeat the notice.
                    pending[key] = "retry" if pending[key] is True else "scheduled"
                else:
                    pending.pop(key, None)
        save_subscriber_state(data)
        if SYNC_STATE:
            publish()


async def run_action_checks(pending_only):
    """Pick up choices made during browser setup and during a long check."""
    await poll_before_check(wait_for_setup=False)
    await check_once(pending_only=pending_only)
    # One bounded catch-up pass. Never restart unchanged routes or retry
    # unsuccessful lookups repeatedly within the same Actions run.
    await poll_before_check(wait_for_setup=False)
    state = load_subscriber_state()
    late = {cid for cid in state["subscribers"]
            if state.get("pending_choices", {}).get(str(cid)) is True}
    if late:
        logging.info("Нових виборів під час перевірки: %s.", len(late))
        await check_once(pending_only=True, only_chats=late)
    if RELAY_RUN:
        try:
            await asyncio.to_thread(relay.sync, BOT_TOKEN, list(PUBLIC_ROWS.values()))
        except Exception as exc:
            logging.warning("Швидкі відповіді не оновлено (%s).", type(exc).__name__)


async def schedule_check_loop():
    while True:
        try:
            await check_once()
        except Exception as e:
            logging.error("Помилка перевірки (%s).", type(e).__name__)
        await asyncio.sleep(CHECK_EVERY_SECONDS)


async def main():
    if COMMANDS_ONLY and not (SYNC_STATE and RUN_ONCE):
        raise SystemExit("Commands-only mode requires a single synchronized run.")
    if not BOT_TOKEN:
        raise SystemExit("Заповни TELEGRAM_BOT_TOKEN.")
    if SYNC_STATE and not SUBSCRIBERS_FILE.is_file():
        raise SystemExit("Немає файлу підписок. Перевірку зупинено.")
    if CHECK_EVERY_SECONDS <= 0:
        raise SystemExit("CHECK_EVERY_SECONDS має бути більшим за нуль.")
    _subscriber_fernet()
    ensure_subscriber_state()
    if RUN_ONCE:
        if SYNC_STATE:
            load_state()
            load_subscriber_state()
        stage = os.getenv("BOT_STAGE", "")
        if stage not in {"full", "pending"}:
            await poll_before_check()
        if SYNC_STATE:
            if COMMANDS_ONLY:
                pending = has_pending_checks()
                if stage == "inbox":
                    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                        print(f"pending={int(pending)}", file=output)
                return
            if stage in {"pending", "full"}:
                await run_action_checks(pending_only=stage == "pending" or not await begin_check())
                return
            if not await begin_check():
                if has_pending_checks():
                    await check_once(pending_only=True)
                return
        try:
            await check_once()
        except Exception as e:
            logging.error("Перевірка завершилася помилкою (%s).", type(e).__name__)
            raise SystemExit(1)
        return
    await asyncio.gather(schedule_check_loop(), telegram_updates_loop())


if __name__ == "__main__":
    asyncio.run(main())
