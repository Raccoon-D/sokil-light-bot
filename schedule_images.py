"""Per-search, in-memory screenshots. Never expose the queue lookup street."""
from contextlib import suppress
from html import escape
import logging


class ScheduleDays(list):
    def __init__(self):
        super().__init__()
        self.images = {}

    async def record(self, page, day, rows, updated, queues, parse_events, capture_address):
        self.append((day, rows, updated))
        if not queues:
            if capture_address:
                try:
                    image = await capture_address(page)
                    if image:
                        self.images[day, None] = image
                except Exception as exc:
                    logging.warning("Address screenshot unavailable (%s)", type(exc).__name__)
            return

        # Render in a clean document. Never fall back to an address screenshot.
        for queue in sorted(queues.intersection(rows)):
            view = None
            try:
                events = parse_events(day, rows[queue])
                if not events:
                    continue
                markup = queue_html(day, queue, events)
                view = await page.context.new_page(viewport={"width": 1080, "height": 650})
                await view.set_content(markup, wait_until="domcontentloaded", timeout=5000)
                self.images[day, queue] = await view.locator("main").screenshot(timeout=5000)
            except Exception as exc:
                logging.warning("Queue screenshot unavailable (%s)", type(exc).__name__)
            finally:
                if view is not None:
                    with suppress(Exception):
                        await view.close()


def queue_html(day, queue, events):
    """Two twelve-hour scales with precise minute boundaries and exact labels."""
    bars, intervals = [], []
    for start, end in events:
        left = start.hour * 60 + start.minute
        right = 1440 if end.date() > day else end.hour * 60 + end.minute
        if not 0 <= left < right <= 1440:
            raise ValueError("Invalid outage range")
        bars.append((left, right))
        finish = "24:00" if right == 1440 else end.strftime("%H:%M")
        intervals.append(f"<b>{start:%H:%M}–{finish}</b>")

    def strip(hour):
        ticks = "".join(f"<span>{n:02}</span>" for n in range(hour, hour + 13))
        blocks = []
        for start, stop in bars:
            left, right = max(start - hour * 60, 0), min(stop - hour * 60, 720)
            if left < right:
                blocks.append(f'<i style="left:{left/7.2:.5f}%;width:{(right-left)/7.2:.5f}%"></i>')
        return f'<section><div>{ticks}</div><article>{"".join(blocks)}</article></section>'

    return f"""<!doctype html><html lang="uk"><meta charset="utf-8">
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#101e31;font:26px Arial,sans-serif;color:#edf6ff}}
main{{width:1080px;padding:40px 48px;background:#101e31}}
header,footer,section div,aside{{display:flex;align-items:center;justify-content:space-between}}
strong{{font-size:43px;color:#101e31;background:#91ddff;padding:10px 22px;border-radius:14px}}
time{{font-size:38px;font-weight:bold}}section{{margin:30px 0}}
section div{{margin:0 -14px 9px;color:#c0cfe0;font-variant-numeric:tabular-nums}}
article{{height:56px;background:#304660;position:relative;border-radius:10px;overflow:hidden}}
i{{position:absolute;top:0;height:100%;background:#ff956f}}
article:after{{content:"";position:absolute;inset:0;background:repeating-linear-gradient(to right,transparent 0 81px,#101e3180 81px 82px)}}
aside{{flex-wrap:wrap;gap:12px;justify-content:flex-start}}
b{{color:#ffd1bb;background:#432e30;padding:10px 18px;border-radius:10px;font-size:33px}}
footer{{margin-top:32px;color:#b5c6dc;font-size:24px}}em{{display:inline-block;width:20px;height:20px;background:#ff956f;border-radius:5px;margin-right:10px}}
</style><main><header><strong>Черга {escape(queue)}</strong><time>{day:%d.%m.%Y}</time></header>
{strip(0)}{strip(12)}<aside>{''.join(intervals)}</aside>
<footer><span><em></em>Планові відключення</span><span>Дані Волиньобленерго</span></footer></main></html>"""
