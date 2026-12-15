"""Input validation and address-specific rows for personal outage schedules."""
import base64
from datetime import timedelta
import html
import json
import re
import unicodedata

import requests


APP = "https://my-light-volyn.loosecedar128.chatgpt.site/?via=keyboard"
QUEUES = [f"{a}.{b}" for a in range(1, 7) for b in (1, 2)]
BUTTONS = {"🔌 Черга": "/queue", "📍 Адреса": "/settings", "📋 Мій графік": "/status",
           "🔕 Відписатися": "/stop", "🔔 Підписатися": "/start", "Скасувати": "/cancel"}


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
    return f"📍 {loc['town']} · {loc['street']}\n🔌 Черга {loc.get('queue') or 'за адресою'}"


def norm(value):
    return " ".join(value.casefold().replace("’", "'").replace("ʼ", "'").split())


def rows(page, town, street, day):
    result = {}
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", page, re.S | re.I):
        cols = [" ".join(html.unescape(re.sub("<[^>]*>", " ", c)).split())
                for c in re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S | re.I)]
        if len(cols) < 7 or (norm(cols[1]), norm(cols[2])) != (norm(town), norm(street)):
            continue
        if cols[4] in QUEUES and cols[5] in (day.isoformat(), day.strftime("%d.%m.%Y")):
            result.setdefault(cols[4], []).append(cols[6])
    return result


def load_days(source, town, street, today):
    """Submit the public search form, keeping the same session for both dates."""
    results = []
    source = source.split("#")[0]
    with requests.Session() as client:
        home = client.get(source, timeout=15)
        home.raise_for_status()
        select = re.search(r"<select\b[^>]*formGpvDate[^>]*>(.*?)</select>", home.text, re.I | re.S)
        if not select:
            raise ValueError("No schedule selector")
        dates = re.findall(r"""value=["'](\d{4}-\d\d-\d\d)["']""", select[1])
        for day in [today, today + timedelta(days=1)]:
            if day.isoformat() not in dates:
                continue
            try:
                response = client.post(source + "pagephp.php", timeout=15,
                    headers={"Referer": source},
                    data={"formGpvDate": day.isoformat(), "formCity": town, "formStreet": street,
                          "searchForm": "searchFromForm"})
                response.raise_for_status()
                page = response.content.decode("utf-8")
            except (requests.RequestException, UnicodeDecodeError):
                if results:
                    break
                raise
            groups = rows(page, town, street, day)
            if groups:
                m = re.search(r"Оновлено:\s*(\d\d[.-]\d\d[.-]\d{4} \d\d:\d\d)", page)
                results.append((day, groups, m[1] if m else "не вказано"))
    return results
