"""Personal schedule cards. Only confirmed schedule data is passed to the renderer."""
from datetime import timedelta
from functools import lru_cache
from io import BytesIO
from math import cos, sin, pi
from pathlib import Path
import re

from PIL import Image, ImageDraw, ImageFilter, ImageFont

W = 1200
S = 2
MINT = "#53f6ce"
GOLD = "#ffbd42"
WHITE = "#f7faff"
PANEL = "#151e2b"
DIM = "#afbfce"


def duration(minutes):
    hours, rest = divmod(minutes, 60)
    return " ".join(part for part in (
        f"{hours} год" if hours or not rest else "", f"{rest} хв" if rest else ""
    ) if part)


def slots(day, events):
    """Use local civil times, including the source's 24:00 end of day."""
    result = []
    for start, end in sorted(set(events)):
        if start.date() != day or end.date() not in (day, day + timedelta(days=1)):
            raise ValueError("Wrong schedule day")
        left = start.hour * 60 + start.minute
        right = (end.date() - day).days * 1440 + end.hour * 60 + end.minute
        if not 0 < right - left <= 1440:
            raise ValueError("Invalid slot")
        result.append((left, right))
    return result


def outage_minutes(ranges):
    """Count overlapping periods once for the daily balance."""
    total = previous_end = 0
    for start, end in sorted(ranges):
        end = min(end, 1440)
        total += max(0, end - max(start, previous_end))
        previous_end = max(previous_end, end)
    return total


def hm(minutes):
    if minutes > 1440:
        minutes -= 1440
    return f"{minutes // 60:02}:{minutes % 60:02}"


def stamp_label(stamp):
    match = re.search(r"(\d{2})[.-](\d{2})[.-]\d{4}\s+(\d{1,2}:\d{2})", stamp)
    if match:
        return f"Оновлено {match[1]}.{match[2]} о {match[3]}"
    return "Оновлено " + stamp if stamp and stamp != "не вказано" else "Час оновлення невідомий"


@lru_cache(maxsize=64)
def font(size, bold=True):
    weight = "Bold" if bold else "Regular"
    for path in (
        f"/usr/share/fonts/truetype/liberation2/LiberationSans-{weight}.ttf",
        f"/usr/share/fonts/truetype/liberation/LiberationSans-{weight}.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans" + ("-Bold" if bold else "") + ".ttf",
    ):
        if Path(path).is_file():
            return ImageFont.truetype(path, size * S)
    raise OSError("No Cyrillic font available")


def size_to_fit(text, size, width, bold=True):
    chosen = font(size, bold)
    while chosen.getlength(text) > width * S and size > 22:
        size -= 2
        chosen = font(size, bold)
    if chosen.getlength(text) > width * S:
        raise ValueError("Label does not fit")
    return chosen


def address_lines(town, street):
    label = f"{town} · вул. {street}" if town and street else "Волинська область"
    if font(40).getlength(label) <= 1010 * S:
        return [label]
    # Wrap even long hyphenated names without changing the address.
    lines = []
    while label:
        pos = len(label)
        while pos and font(38).getlength(label[:pos]) > 1010 * S:
            pos -= 1
        if pos < len(label):
            pos = label.rfind(" ", 0, pos + 1) if " " in label[:pos] else pos
        if pos <= 0:
            raise ValueError("Invalid label")
        lines.append(label[:pos])
        label = label[pos:].lstrip()
    return lines


def box(*coords):
    return tuple(round(n * S) for n in coords)


def icon(draw, hour, y):
    """Weather symbols mark morning, day, evening and night by start time."""
    x = 122
    if hour < 5 or hour >= 21:
        draw.ellipse(box(x-35, y-35, x+35, y+35), fill=GOLD)
        draw.ellipse(box(x-16, y-47, x+47, y+16), fill=PANEL)
        for a, b, r in [(x+17, y-19, 9), (x+33, y-4, 5)]:
            draw.polygon([box(a, b-r), box(a+r*.36, b-r*.3), box(a+r, b),
                          box(a+r*.36, b+r*.3), box(a, b+r), box(a-r*.36, b+r*.3),
                          box(a-r, b), box(a-r*.36, b-r*.3)], fill=GOLD)
        return
    full = 9 <= hour < 17
    cy = y if full else y + 13
    color = GOLD if hour < 17 else "#ff9949"
    bounds = box(x-23, cy-23, x+23, cy+23)
    if full:
        draw.ellipse(bounds, fill=color)
    else:
        draw.pieslice(bounds, 180, 360, fill=color)
        draw.rounded_rectangle(box(x-45, cy+5, x+45, cy+10), 3*S, fill=color)
        draw.rounded_rectangle(box(x-29, cy+16, x+29, cy+21), 3*S, fill=color)
    for n in range(12 if full else 7):
        angle = -n * pi / 6
        start = box(x + 32*cos(angle), cy + 32*sin(angle))
        stop = box(x + 41*cos(angle), cy + 41*sin(angle))
        draw.line([start, stop], fill=color, width=5*S)
        for px, py in (start, stop):
            draw.ellipse((px-2*S, py-2*S, px+2*S, py+2*S), fill=color)


def render_card(day, date_label, route, events, upcoming, updated, *, tomorrow=False, changed=False):
    """One in-memory PNG per route. Display the caption's slots and the full-day total."""
    town, street, queue = route
    lines = address_lines(town, street)
    full_day, visible = slots(day, events), slots(day, upcoming)
    off = outage_minutes(full_day)
    if not set(visible).issubset(full_day):
        raise ValueError("Intervals differ from source")
    if len(visible) > 36:
        raise ValueError("Schedule too long for one photo")
    accent = "#ffae60" if changed else "#63d9ff" if tomorrow else MINT
    title = "Зміни в графіку" if changed else "Графік на завтра" if tomorrow else "Графік відключень"
    if not visible:
        accent, title = MINT, "Графік оновлено"
    top = 302 + 50 * (len(lines)-1)
    step = 136 if len(visible) <= 5 else 115
    summary = top + step * max(1, len(visible)) + 36
    separate_total = len(visible) != len(full_day) or any(end > 1440 for _, end in visible)
    if separate_total:
        summary += 50
    height = summary + 225
    base = Image.new("RGB", (W*S, height*S), "#080f19")
    draw = ImageDraw.Draw(base)
    for y in range(height):
        k = y / height
        bg = (8-int(3*k), 16-int(6*k), 27-int(10*k))
        draw.rectangle(box(0, y, W, y+1), fill=bg)
    # Subtle contour lines, confined to the margins.
    for n in range(13):
        curve = []
        for x in range(560, W+2, 4):
            t = (x - 560) / (W - 560)
            curve.append(box(x, -90 + n*6 + (181-n*3) * (1-cos(t*pi))/2 + 24*sin(2*pi*t+n*.12)))
        draw.line(curve, fill=(13, 57+4*n, 65+3*n), width=2)
        draw.line([(W*S-x, height*S-y) for x, y in curve], fill=(9, 32+2*n, 43+2*n), width=2)

    def label(x, y, value, size, width, color=WHITE, align="l", bold=True):
        face = size_to_fit(value, size, width, bold)
        draw.text(box(x, y), value, fill=color, font=face, anchor=align+"m")

    draw.polygon([box(x, y) for x,y in [(87,32),(44,86),(74,86),(64,120),(111,61),(80,61)]], fill=accent)
    label(135, 78, title, 54, 760)
    label(50, 173, date_label, 85, 750)
    pill = box(827, 128, 1150, 217)
    glow = Image.new("L", base.size)
    ImageDraw.Draw(glow).rounded_rectangle(pill, 45*S, fill=84)
    base.paste(accent, mask=glow.filter(ImageFilter.GaussianBlur(19*S)))
    draw.rounded_rectangle(pill, 45*S, fill=accent)
    label(988, 173, f"Черга {queue}", 49, 290, "#071421", "m")
    draw.ellipse(box(56,235,102,281),fill=accent)
    draw.polygon([box(59,269),box(79,292),box(99,269)],fill=accent)
    draw.ellipse(box(71,250,87,266),fill="#09101a")
    for index, line in enumerate(lines):
        label(130, 261+50*index, line, 46 if len(lines)==1 else 38, 1010)

    for i, (left, right) in enumerate(visible):
        y = top + i*step
        center = y+(step-14)//2
        draw.rounded_rectangle(box(40,y,1160,y+step-14), 30*S, fill=PANEL, outline="#202b38", width=S)
        icon(draw, left//60, center)
        label(213, center, f"{hm(left)}–{hm(right)}", 84, 562)
        label(1110, center, duration(right-left), 47, 322, "#ffbf8b", "r")
    if not visible:
        notice = "Більше відключень не заплановано" if full_day else "Без планових відключень"
        draw.rounded_rectangle(box(40,top,1160,top+step-14), 28*S, fill="#10312e")
        label(600, top+59, notice, 55, 1040, MINT, "m")
    if separate_total:
        label(58, summary-43, "За всю добу", 33, 580, DIM)

    # This is a proportion bar, not a clock. Its two ends add up to 24 hours.
    width = 1084
    bar = Image.new("RGB", (width*S, 38*S), MINT)
    split = round(width*S*(1440-off)/1440)
    if off:
        ImageDraw.Draw(bar).rectangle((split,0,width*S,38*S), fill=GOLD)
    mask = Image.new("L", bar.size)
    ImageDraw.Draw(mask).rounded_rectangle((0,0,width*S-1,38*S-1), 19*S, fill=255)
    base.paste(bar, box(58,summary), mask)
    for x, color, text in ((60,MINT,"Зі світлом "+duration(1440-off)),
                           (640,GOLD,"Без світла "+duration(off))):
        draw.ellipse(box(x,summary+74,x+31,summary+105), fill=color)
        label(x+50, summary+90, text, 43, 463, WHITE)
    draw.line([box(51,summary+141),box(1149,summary+141)], fill="#354350",width=2*S)
    y = summary+182
    draw.ellipse(box(55,y-18,91,y+18), outline=DIM, width=3*S)
    draw.line([box(73,y-11),box(73,y),box(83,y+4)], fill=DIM, width=3*S)
    label(109, y, stamp_label(updated), 35, 630, DIM, bold=False)
    label(1147, y, "Волиньобленерго", 35, 390, DIM, "r", bold=False)
    output = BytesIO()
    base.resize((W,height), Image.Resampling.LANCZOS).save(output, "PNG")
    return output.getvalue()
