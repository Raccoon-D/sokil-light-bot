"""Input validation and address-specific rows for personal outage schedules."""
import base64
import json
import re
import unicodedata


APP = "https://my-light-volyn.loosecedar128.chatgpt.site/?via=keyboard"
QUEUES = [f"{a}.{b}" for a in range(1, 7) for b in (1, 2)]
BUTTONS = {"🔌 Черга": "/queue", "📍 Адреса": "/settings", "📋 Мій графік": "/status",
           "🔕 Відписатися": "/stop", "🔔 Підписатися": "/start", "Скасувати": "/cancel"}


# Public search rows from the Volyn directory. Never displayed as user addresses.
# Each result must also match the requested queue and date in the live table.
QUEUE_STREETS = {
    **dict.fromkeys(("2.2", "3.1", "3.2", "4.1", "4.2", "5.2", "6.1", "6.2"), "Рівненська"),
    **dict.fromkeys(("1.1", "2.1", "5.1"), "Захисників України"),
    "1.2": "Бічна",
}


def queue_only(queue):
    return {"town": "", "street": "", "queue": queue}


def keyboard(active, picking=False):
    rows = [[{"text": "⚡ Налаштувати графік", "web_app": {"url": APP}}]]
    if picking:
        rows.extend([QUEUES[i:i+4] for i in range(0, len(QUEUES), 4)])
        rows.append(["Скасувати"])
    elif active:
        rows.extend([["🔌 Черга", "📍 Адреса"], ["📋 Мій графік", "🔕 Відписатися"]])
    else:
        rows.append(["🔔 Підписатися"])
    return {"keyboard": rows, "is_persistent": True, "resize_keyboard": True}


def address(text, town=False):
    if not isinstance(text, str) or len(text) > (80 if town else 100):
        return None
    if any(unicodedata.category(c).startswith("C") or c in "|,;<>/" for c in text):
        return None
    prefix = r"^(?:м\.|с\.|смт\.?|місто|село)\s+" if town else r"^(?:вул\.?|вулиця)\s+"
    text = re.sub(prefix, "", " ".join(text.split()), flags=re.I)
    return text if any(c.isalnum() for c in text) else None


def parse_choice(message):
    """Decode the choice only. The recipient must come from Telegram's private chat."""
    try:
        if "web_app_data" in message:
            raw = message["web_app_data"]["data"]
            if not isinstance(raw, str) or len(raw) > 1024:
                return None
            item = json.loads(raw)
            if isinstance(item, dict) and set(item) == {"queue"} and item["queue"] in QUEUES:
                return queue_only(item["queue"])
            if not isinstance(item, dict) or set(item) != {"town", "street", "queue"}:
                return None
            town, street, queue = item["town"], item["street"], item["queue"]
        else:
            text = message.get("text", "").strip()
            if text.startswith("/start "):
                if not re.fullmatch(r"/start q_[A-Za-z0-9_-]{1,62}", text):
                    return None
                code = text.split("q_", 1)[1]
                text = base64.b64decode(code + "=" * (-len(code) % 4), altchars=b"-_", validate=True).decode("cp1251")
                if text in QUEUES:
                    return queue_only(text)
            queue, town, street = (part.strip() for part in text.split(","))
        town, street = address(town, True), address(street)
        if town and street and queue in QUEUES:
            return {"town": town, "street": street, "queue": queue}
    except (TypeError, AttributeError, ValueError, KeyError, RecursionError):
        pass
    return None


def describe(loc):
    if not loc or loc.get("waiting"):
        return "Графік ще не вибрано."
    if not loc.get("town") and loc.get("queue") in QUEUES:
        return f"🔌 Черга {loc['queue']} · Волинська область"
    return f"📍 {loc['town']} · {loc['street']}\n🔌 Черга {loc.get('queue') or 'за адресою'}"


def norm(value):
    return " ".join(value.casefold().replace("’", "'").replace("ʼ", "'").split())


def rows(text, town, street, day):
    """Read just the seven fields of each result. Ignore the page's free text."""
    result = {}
    for row in text.splitlines():
        cols = [part.strip() for part in row.split("|")]
        if len(cols) != 7 or (norm(cols[1]), norm(cols[2])) != (norm(town), norm(street)):
            continue
        if cols[4] in QUEUES and cols[5] in (day.isoformat(), day.strftime("%d.%m.%Y")):
            result.setdefault(cols[4], []).append(cols[6])
    return result
