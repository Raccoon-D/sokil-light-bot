import asyncio
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image

import schedule_images as cards

ROOT = Path(__file__).resolve().parents[1]


def _install_stub(name, **attributes):
    module = types.ModuleType(name)
    for key, value in attributes.items():
        setattr(module, key, value)
    sys.modules[name] = module


_install_stub("requests", get=lambda *args, **kwargs: None, post=lambda *args, **kwargs: None)
_install_stub("camoufox", AsyncCamoufox=object)
_install_stub("camoufox_captcha", solve_captcha=lambda *args, **kwargs: False)
_install_stub("dotenv", load_dotenv=lambda: None)

SPEC = importlib.util.spec_from_file_location("energy_bot_under_test", ROOT / "main.py")
BOT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BOT)


class SubscriberTests(unittest.TestCase):
    def test_address_table_date_wins_over_overview_and_update_time(self):
        from unittest.mock import MagicMock
        now = datetime(2026, 12, 17, 22, 17, tzinfo=BOT.TZ)
        day = date(2026, 12, 18)
        text = ("ГПВ на 17.12.2026\nОновлено: 17-12-2026 22:00\n"
                "Ковельський | Любомль | Весняна | 1 | 1.2 | 2026-12-18 | 17:00-20:00")
        page = MagicMock(frames=[object()], goto=AsyncMock(), wait_for_timeout=AsyncMock())
        ctx = MagicMock(new_page=AsyncMock(return_value=page))
        with (
            patch.object(BOT, "datetime", wraps=datetime) as clock,
            patch.object(BOT, "launch_browser_context", AsyncMock(return_value=(MagicMock(), ctx))),
            patch.object(BOT, "solve_captcha", AsyncMock(return_value=True)),
            patch.object(BOT, "close_accessibility_modal", AsyncMock()),
            patch.object(BOT, "fill_address_in_frame", AsyncMock(return_value=(True, day))),
            patch.object(BOT, "collect_page_text", AsyncMock(return_value=text)),
        ):
            clock.now.return_value = now
            days = asyncio.run(BOT.fetch_site_data("Любомль", "Весняна", personal=True))
            chosen, events, updated = BOT.pick_schedule(days, "1.2", "", now)
            self.assertEqual((chosen, updated), (day, "17-12-2026 22:00"))
            self.assertEqual(events, BOT.selected_events(day, ["17:00-20:00"]))
            _, date_used = asyncio.run(BOT.fetch_site_data("Любомль", "Весняна"))
            self.assertEqual(date_used, day)

    @unittest.skipUnless(os.getenv("TEST_SCHEDULE_BROWSER"), "Requires Playwright and Chrome")
    def test_official_table_excludes_wrong_or_unreadable_overview(self):
        from playwright.async_api import async_playwright

        async def verify():
            day = date(2026, 12, 18)
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chrome")
                page = await browser.new_page()
                # Reproduce the separate desktop/mobile frames above the address table.
                await page.set_content("""
                    <div class="container">
                      <iframe src="/schedule_queues" srcdoc="ГПВ на 17.12.2026"></iframe>
                      <iframe hidden src="/schedule_queues" srcdoc="ГПВ на 18.12.2026"></iframe>
                      <p>Оновлено: 17-12-2026 22:00</p>
                      <table><tr><td>Ковельський</td><td>Любомль</td><td>Весняна</td>
                        <td>1</td><td>1.2</td><td>2026-12-18</td><td>17:00-20:00<br></td>
                      </tr></table>
                    </div>""")
                text = await BOT.collect_page_text(page)
                rows = BOT.profiles.rows(text, "Любомль", "Весняна", day)
                self.assertEqual(rows, {"1.2": ["17:00-20:00"]})

                # Only the address table supplies the date and hours to the renderer.
                await page.locator("table").evaluate("""table => {
                    const extra = table.rows[0].cloneNode(true);
                    extra.cells[1].innerText = 'Інше місто';
                    extra.cells[6].innerText = '07:00-11:00';
                    table.tBodies[0].appendChild(extra);
                }""")
                chart = page.frame_locator("iframe:visible").locator("body")
                for title in ("ГПВ на 17.12.2026", "", "ГПВ на 18.12.2026"):
                    await chart.evaluate("(el, title) => el.innerText = title", title)
                    text = await BOT.collect_page_text(page)
                    self.assertEqual(BOT.profiles.rows(text, "Любомль", "Весняна", day), rows)
                await page.locator("td").nth(5).evaluate("el => el.innerText = '2026-12-17'")
                text = await BOT.collect_page_text(page)
                self.assertFalse(BOT.profiles.rows(text, "Любомль", "Весняна", day))
                await browser.close()

        asyncio.run(verify())

    def test_full_day_at_0632_including_2400_in_legacy_and_selected(self):
        day = date(2026, 12, 15)
        text = ("ГПВ на 15.12.2026\nКовельський | Сокіл | Молодіжна | 8 | 4.1 | "
                "2026-12-15 | 06:00-08:30 22:30-24:00")
        now = datetime(2026, 12, 15, 6, 32, tzinfo=BOT.TZ)
        for slots in (BOT.extract_events(text, day, "4.1"),
                      BOT.selected_events(day, ["06:00-08:30 22:30-24:00"])):
            upcoming = BOT.upcoming_events(slots, now)
            self.assertEqual(len(upcoming), 2)
            self.assertEqual(upcoming[-1][1].date(), day + timedelta(days=1))
            msg = BOT.format_styled_message(day, upcoming, [], today=day)
            self.assertIn("06:00–08:30", msg)
            self.assertIn("22:30–24:00", msg)
            later = now.replace(hour=20)
            self.assertEqual(BOT.upcoming_events(slots, later), slots[-1:])
            self.assertFalse(BOT.should_check_next_day(day, day, slots, later))
            self.assertIsNone(BOT.find_removed_nearest_event("2026-12-15|4.1|22:30-24:00", slots, day, later))

    def test_personal_images_are_separate_by_mode_queue_and_day(self):
        BOT.ensure_subscriber_state()
        day = datetime.now(BOT.TZ).date() + timedelta(days=1)
        rows = {"4.1": ["11:00-12:00"], "4.2": ["22:30-24:00"]}
        street = BOT.profiles.QUEUE_STREETS["4.2"]
        BOT.set_subscriber_location(10, "Луцьк", street, "4.2")
        BOT.set_subscriber_location(20, "", "", "4.2")
        BOT.set_subscriber_location(30, "", "", "4.1")

        with (patch.object(BOT, "fetch_site_data", AsyncMock(return_value=[(day, rows, "now")])) as lookup,
              patch.object(BOT, "render_schedule", wraps=BOT.render_schedule) as render,
              patch.object(BOT, "telegram_send_photo") as send):
            asyncio.run(BOT.check_once(pending_only=True))
            lookup.assert_awaited_once_with("Луцьк", street, personal=True)
            self.assertEqual(send.call_count, 3)
            self.assertEqual(len({c.args[1] for c in send.call_args_list}), 3)
            for delivered, rendered in zip(send.call_args_list, render.call_args_list):
                cid, png, caption = delivered.args
                self.assertIn(cid, {10, 20, 30})
                self.assertEqual(street in caption, cid == 10)
                self.assertEqual(rendered.args[0], day)
                self.assertEqual(rendered.args[2][:2], ("Луцьк", street) if cid == 10 else ("",""))
                self.assertEqual(rendered.args[2][2], "4.1" if cid == 30 else "4.2")
                self.assertIn("11:00–12:00" if cid == 30 else "22:30–24:00", caption)
                self.assertTrue(rendered.kwargs["tomorrow"])
                with Image.open(BytesIO(png)) as image:
                    self.assertEqual((image.format, image.width), ("PNG", 1200))
                    image.verify()

    def test_card_daily_balance_midnight_and_icons(self):
        day = date(2026, 12, 15)
        events = BOT.selected_events(day, ["06:00-08:30 11:00-13:00 17:30-20:00 22:00-24:00"])
        ranges = cards.slots(day, events)
        self.assertEqual(cards.outage_minutes(ranges), 540)
        self.assertEqual(cards.outage_minutes(ranges + [(360, 450)]), 540)
        self.assertEqual(cards.hm(ranges[-1][1]), "24:00")
        overnight = cards.slots(day, BOT.selected_events(day, ["22:30-01:00"]))
        self.assertEqual(cards.hm(overnight[0][1]), "01:00")
        self.assertEqual(cards.outage_minutes(overnight), 90)
        self.assertEqual(cards.duration(150), "2 год 30 хв")
        self.assertEqual(cards.duration(30), "30 хв")
        self.assertEqual(cards.stamp_label("14-12-2026 22:00"), "Оновлено 14.12 о 22:00")
        with self.assertRaises(ValueError):
            cards.slots(day + timedelta(days=1), events)
        with patch.object(cards, "icon", wraps=cards.icon) as icons:
            args = (day, BOT.format_uk_date(day), ("Любомль", "Весняна", "1.2"), events)
            full = BOT.render_schedule(*args, events, "14-12-2026 22:00")
            self.assertEqual([call.args[1] for call in icons.call_args_list], [6,11,17,22])
            partial = BOT.render_schedule(*args, events[2:], "15-12-2026 15:00", changed=True)
        self.assertGreater(Image.open(BytesIO(full)).height, Image.open(BytesIO(partial)).height)

    def test_long_address_wrap_and_confirmed_cancellation(self):
        town, street = "Великий населений пункт " * 3, "Довга назва вулиці " * 5
        self.assertGreater(len(cards.address_lines(town, street)), 1)
        self.assertNotIn("Луцьк", cards.address_lines("", ""))
        day = date(2026, 12, 15)
        card = BOT.render_schedule(day, BOT.format_uk_date(day), (town,street,"1.1"), [], [], "не вказано")
        Image.open(BytesIO(card)).verify()

    def test_legacy_route_sends_one_photo_and_no_repeated_render(self):
        BOT.ensure_subscriber_state()
        day = datetime.now(BOT.TZ).date() + timedelta(days=1)
        text = f"ГПВ на 17.12.2026\nРайон | Сокіл | Молодіжна | 1 | 4.1 | {day} | 17:00-20:00"
        with (patch.object(BOT, "fetch_site_data", AsyncMock(return_value=(text, day))),
              patch.object(BOT, "render_schedule", wraps=BOT.render_schedule) as render,
              patch.object(BOT, "telegram_send_photo") as photo):
            for _ in range(2):
                asyncio.run(BOT.check_once())
            photo.assert_called_once()
            render.assert_called_once()
            self.assertEqual(render.call_args.args[2], ("Сокіл", "Молодіжна", "4.1"))
            self.assertIn(BOT.format_uk_date(day), photo.call_args.args[2])

    def test_render_error_and_rejected_image_fall_back_to_text(self):
        day = datetime.now(BOT.TZ).date() + timedelta(days=1)
        BOT.ensure_subscriber_state()
        BOT.set_subscriber_location(42, "", "", "4.2")
        days = [(day, {"4.2": ["22:30-24:00"]}, "now")]
        with (patch.object(BOT, "fetch_site_data", AsyncMock(return_value=days)),
              patch.object(BOT, "render_schedule", side_effect=OSError()),
              patch.object(BOT, "telegram_send") as send):
            asyncio.run(BOT.check_once(pending_only=True))
            send.assert_called_once()
            self.assertIn("22:30–24:00", send.call_args.args[1])
        error = ValueError()
        error.response = types.SimpleNamespace(status_code=400)
        with (patch.object(BOT, "telegram_send_photo", side_effect=error),
              patch.object(BOT, "telegram_send") as send):
            for _ in range(2):
                asyncio.run(BOT._send_to_subscriber(111222333, "schedule", "sig", b"photo"))
            send.assert_called_once_with(111222333, "schedule")

    def test_queue_only_forms_and_private_delivery(self):
        import base64
        import json
        self.assertEqual(set(BOT.profiles.QUEUE_STREETS), set(BOT.profiles.QUEUES))
        for q in BOT.profiles.QUEUES:
            code = base64.urlsafe_b64encode(q.encode()).decode()
            for msg in ({"text": "/start q_" + code}, {"web_app_data": {"data": json.dumps({"queue":q})}}):
                self.assertEqual(BOT.profiles.parse_choice(msg), BOT.profiles.queue_only(q))
        BOT.ensure_subscriber_state()
        with patch.object(BOT, "telegram_send"):
            asyncio.run(BOT.handle_private(42, {"text":"4.2"}))
        self.assertEqual(BOT.subscriber_location(42), BOT.profiles.queue_only("4.2"))
        day = datetime.now(BOT.TZ).date() + timedelta(days=1)
        days = [(day, {"4.2":["22:30-24:00"], "4.1":["11:00-12:00"]}, "now")]
        with (patch.object(BOT, "fetch_site_data", new=AsyncMock(return_value=days)),
              patch.object(BOT, "telegram_send_photo") as send):
            asyncio.run(BOT.check_once(pending_only=True))
            send.assert_called_once()
            uid, _, body = send.call_args.args
            self.assertEqual(uid, 42)
            self.assertIn("22:30–24:00", body)
            for wrong in ("Рівненська", "11:00", "📍", "Луцьк"):
                self.assertNotIn(wrong, body)

    def test_all_queues_and_encoded_start(self):
        import base64
        for queue in BOT.profiles.QUEUES:
            text = queue + ",Луцьк,Лесі Українки"
            code = base64.urlsafe_b64encode(text.encode("cp1251")).decode().rstrip("=")
            choice = BOT.profiles.parse_choice({"text": "/start q_" + code})
            self.assertEqual(choice, {"queue": queue, "town": "Луцьк", "street": "Лесі Українки"})
            self.assertEqual(choice, BOT.profiles.parse_choice({"text": text}))
        self.assertIsNone(BOT.profiles.parse_choice({"text": "7.2,Луцьк,Лесі Українки"}))

    def test_private_form_and_no_fallback_for_unconfigured_private_chat(self):
        import json
        BOT.ensure_subscriber_state()
        legacy = BOT.subscriber_location(111222333)
        def update(uid, kind="private", **message):
            asyncio.run(BOT.handle_telegram_update({"message": {"chat": {"type": kind, "id": uid}, **message}}))
        selected = {"town":"Луцьк","street":"Лесі Українки","queue":"1.1"}
        with patch.object(BOT, "telegram_send") as send:
            update(42, text="/start")
            self.assertIsNone(BOT.subscriber_location(42))
            self.assertIn("web_app", send.call_args.args[2]["keyboard"][0][0])
            update(42, web_app_data={"data":json.dumps({**selected, "chat_id": 555})})
            self.assertIsNone(BOT.subscriber_location(42))
            update(-111, "group", web_app_data={"data":json.dumps(selected)})
            self.assertIsNone(BOT.subscriber_location(-111))
            update(42, web_app_data={"data":json.dumps(selected)})
            self.assertEqual(BOT.subscriber_location(42), selected)
            update(42, text="2.2")
            self.assertEqual(BOT.subscriber_location(42)["queue"], "2.2")
            self.assertEqual(BOT.subscriber_location(111222333), legacy)
            self.assertNotIn(555, BOT.load_subscriber_state()["subscribers"])

    def test_same_street_separate_personal_deliveries_and_unchanged_legacy(self):
        day = datetime.now(BOT.TZ).date() + timedelta(days=1)
        def row(street, q, intervals):
            return f"Район | Луцьк | {street} | 1 | {q} | {day} | {intervals}\n"
        html = (row("Лесі Українки","1.1","08:30-10:30 15:30-19:00") +
                row("Лесі Українки","2.2","22:30-24:00") + row("Інша","1.1","01:00-02:00"))
        groups = BOT.profiles.rows(html,"Луцьк","Лесі Українки",day)
        BOT.ensure_subscriber_state()
        for uid, queue in [(10,"1.1"),(20,"2.2")]:
            BOT.set_subscriber_location(uid, "Луцьк", "Лесі Українки", queue)
        self.assertFalse(BOT.set_subscriber_location(10, "Луцьк", "Лесі Українки", "1.1"))
        with (
            patch.object(BOT, "fetch_site_data", new=AsyncMock(return_value=[(day, groups, "now")])) as fetch,
            patch.object(BOT, "telegram_send_photo") as send,
        ):
            asyncio.run(BOT.check_once(pending_only=True))
            asyncio.run(BOT.check_once(pending_only=True))
            fetch.assert_awaited_once_with("Луцьк", "Лесі Українки", personal=True)
            messages = {call.args[0]:call.args[2] for call in send.call_args_list}
            self.assertEqual(set(messages), {10,20})
            self.assertIn("08:30–10:30", messages[10])
            self.assertNotIn("22:30", messages[10])
            self.assertNotIn("01:00", messages[10])
            self.assertIn("22:30–24:00", messages[20])
            self.assertNotIn("08:30", messages[20])
            self.assertEqual(send.call_count, 2)
            self.assertFalse(BOT.load_subscriber_state()["pending_choices"])
            self.assertEqual(BOT.subscriber_location(111222333)["street"], "Молодіжна")

    def test_last_telegram_choice_precedes_personal_lookup(self):
        BOT.ensure_subscriber_state()
        BOT.save_state({"last_check_started_at": 12345})
        updates = [{"update_id":i, "message":{"chat":{"id":45,"type":"private"},
                   "text":f"{q}, Луцьк, Лесі Українки"}} for i,q in enumerate(("1.1","2.2"),start=1)]
        with (patch.object(BOT, "telegram_get_updates", return_value=updates),
              patch.object(BOT, "RUN_ONCE", True), patch.object(BOT, "SYNC_STATE", True),
              patch.object(BOT, "COMMANDS_ONLY", True), patch.object(BOT, "publish"),
              patch.object(BOT, "telegram_send"), patch.object(BOT, "check_location", new=AsyncMock(return_value=None)) as check):
            import os
            output = BOT.STATE_FILE.with_suffix(".outputs")
            with patch.dict(os.environ, BOT_STAGE="inbox", GITHUB_OUTPUT=str(output)):
                asyncio.run(BOT.main())
            check.assert_not_awaited()
            self.assertIn("pending=1", output.read_text())
            with (patch.dict(os.environ, BOT_STAGE="pending"), patch.object(BOT, "COMMANDS_ONLY", False)):
                asyncio.run(BOT.main())
            check.assert_awaited_once()
            self.assertEqual(check.await_args.args[:4], ("Луцьк","Лесі Українки",[45],"2.2"))
            self.assertEqual(BOT.load_subscriber_state()["last_update_id"], 2)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        BOT.STATE_FILE = root / "state.json"
        BOT.SUBSCRIBERS_FILE = root / "subscribers.enc"
        BOT.BOT_TOKEN = "123456789:fake-test-token"
        BOT.CHAT_ID = "111222333"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_failed_lookup_retries_before_regular_routes_without_repeating_notice(self):
        BOT.ensure_subscriber_state()
        BOT.set_subscriber_location(999999999, "Сокіл", "Молодіжна", "4.1")
        with (patch.object(BOT, "check_location", new=AsyncMock(side_effect=[TimeoutError(), None, TimeoutError(), None])) as check,
              patch.object(BOT, "_reply_to_user", new=AsyncMock()) as notice):
            asyncio.run(BOT.check_once())
            self.assertEqual(check.await_args_list[0].args[2], [999999999])
            self.assertTrue(BOT.has_pending_checks())
            asyncio.run(BOT.check_once(pending_only=True))
            self.assertFalse(BOT.has_pending_checks())
            notice.assert_awaited_once()
            BOT.set_subscriber_location(999999999, "Сокіл", "Молодіжна", "4.1")
            self.assertTrue(BOT.has_pending_checks())
            asyncio.run(BOT.check_once(pending_only=True))
            self.assertFalse(BOT.has_pending_checks())

    def test_late_choice_checked_in_same_run_and_no_other_recipient(self):
        BOT.ensure_subscriber_state()
        updates = [{"update_id": 7, "message":{"chat":{"id": 45,"type":"private"},
                    "text":"4.1, Сокіл, Молодіжна"}}]
        with (patch.object(BOT, "telegram_get_updates", side_effect=[[], updates]),
              patch.object(BOT, "_reply_to_user", new=AsyncMock()),
              patch.object(BOT, "check_location", new=AsyncMock(return_value=None)) as check):
            asyncio.run(BOT.run_action_checks(pending_only=False))
            self.assertEqual(check.await_count, 2)
            self.assertEqual(check.await_args.args[:4], ("Сокіл", "Молодіжна", [45], "4.1"))

    def test_switch_during_lookup_skips_old_card_and_dispatches_latest_choice_only(self):
        BOT.CHAT_ID = ""
        BOT.ensure_subscriber_state()
        BOT.set_subscriber_location(47, "", "", "1.2")
        day = datetime.now(BOT.TZ).date() + timedelta(days=1)
        event = {"update_id":9, "message":{"chat":{"id":47,"type":"private"},
                 "from":{"id":47}, "text":"4.1, Сокіл, Молодіжна", "_quick_reply":True}}
        with (patch.object(BOT, "RELAY_RUN", True), patch.object(BOT.relay, "webhook_active", True),
              patch.object(BOT.relay, "sync"),
              patch.object(BOT.relay, "read_inbox", side_effect=[[], [event], [], []]),
              patch.object(BOT, "_reply_to_user", new=AsyncMock()) as reply,
              patch.object(BOT, "fetch_site_data", new=AsyncMock(side_effect=[
                  [(day, {"1.2":["18:00-21:30"]}, "now")],
                  [(day, {"4.1":["14:30-18:00"]}, "now")]])),
              patch.object(BOT,"telegram_send_photo") as photo):
            asyncio.run(BOT.run_action_checks(pending_only=True))
            reply.assert_not_awaited()
            photo.assert_called_once()
            self.assertEqual(photo.call_args.args[0],47)
            self.assertIn("14:30–18:00", photo.call_args.args[2])
            self.assertNotIn("21:30", photo.call_args.args[2])
            self.assertFalse(BOT.has_pending_checks())

    def test_relay_provisions_only_after_both_authenticated_probes(self):
        relay = BOT.relay
        token = "fake-private-value"
        with (patch.object(relay, "telegram", side_effect=[{"url": ""},True,{"url":relay.HOOK}]) as api,
              patch.object(relay, "post", side_effect=[{"saved":True,"activate":True,"ready":True},{"updates":[]}]),
              patch.object(relay.requests, "post") as hook):
            hook.return_value.status_code = 200
            hook.return_value.json.return_value = {"ready":True}
            relay.sync(token, [])
            self.assertNotIn(token, str(hook.call_args))
            self.assertEqual(api.call_args_list[1].args[1], "setWebhook")
            self.assertFalse(api.call_args_list[1].kwargs["drop_pending_updates"])
            self.assertNotEqual(relay.credential(token, "worker"), relay.credential(token, "telegram"))
        with (patch.object(relay, "telegram", return_value={"url": ""}) as api,
              patch.object(relay, "post", return_value={"saved":True,"activate":False,"ready":True})):
            relay.sync(token, [])
            api.assert_called_once_with(token, "getWebhookInfo")

    def test_rollback_drains_accepted_messages_before_polling(self):
        relay = BOT.relay
        with (patch.object(relay, "disabled", return_value=True),
              patch.object(relay, "telegram", side_effect=[{"url":relay.HOOK},True,{"url":""}]) as api,
              patch.object(relay, "post", side_effect=[{"updates":[{"update_id":7}]},{"updates":[]}])):
            self.assertEqual(relay.read_inbox("fake", 7), [{"update_id":7}])
            self.assertFalse(api.call_args_list[1].kwargs["drop_pending_updates"])
            self.assertIsNone(relay.read_inbox("fake", 8))

    def test_empty_filter_cannot_cancel_or_replace_an_existing_schedule(self):
        BOT.ensure_subscriber_state()
        key = BOT.location_id("Сокіл", "Молодіжна")
        BOT.save_location_signature(key, "2026-12-27|4.1|14:30-18:00")
        with (patch.object(BOT, "fetch_site_data", new=AsyncMock(return_value=(None,date(2026,12,27)))),
              patch.object(BOT, "broadcast_to_subscribers", new=AsyncMock()) as send):
            result = asyncio.run(BOT.check_location("Сокіл", "Молодіжна", [111222333]))
            self.assertIn("у фільтрі",result)
            self.assertEqual(BOT.previous_schedule(BOT.load_state(),key),"2026-12-27|4.1|14:30-18:00")
            send.assert_not_awaited()

    def test_relay_only_syncs_public_fields_and_ignores_unconfirmed_intervals(self):
        with patch.object(BOT, "RELAY_RUN", True), patch.object(BOT, "PUBLIC_ROWS", {}):
            BOT.record_public(date(2026,12,27), {"4.1":["14:30-18:00"], "1.1":[""], "2.1":["?"]},
                              "27-12-2026 15:00")
            self.assertEqual(list(BOT.PUBLIC_ROWS.values()), [
                {"date":"2026-12-27", "queue":"4.1", "stamp":"27-12-2026 15:00", "times":[["14:30","18:00"]]}])

    def test_queued_run_skips_three_minutes_but_checks_after_fifteen_minutes(self):
        now = datetime(2026, 12, 15, 10, 17, tzinfo=BOT.TZ)
        with patch.object(BOT, "datetime") as clock, patch.object(BOT, "publish") as publish:
            clock.now.return_value = now
            self.assertTrue(asyncio.run(BOT.begin_check()))
            BOT.save_location_signature("one", "today")
            clock.now.return_value = now + timedelta(minutes=3)
            self.assertFalse(asyncio.run(BOT.begin_check()))
            clock.now.return_value = now + timedelta(minutes=15)
            self.assertTrue(asyncio.run(BOT.begin_check()))
            self.assertEqual(publish.call_count, 2)
            self.assertEqual(BOT.previous_schedule(BOT.load_state(), "one"), "today")
            self.assertEqual(BOT.previous_schedule(BOT.load_state(), "two"), "")

    def test_lightweight_run_saves_commands_without_changing_the_check_time(self):
        BOT.ensure_subscriber_state()
        BOT.save_state({"last_check_started_at": 123456})
        with (
            patch.object(BOT, "RUN_ONCE", True),
            patch.object(BOT, "SYNC_STATE", True),
            patch.object(BOT, "COMMANDS_ONLY", True),
            patch.object(BOT, "process_telegram_updates_once", new_callable=AsyncMock) as commands,
            patch.object(BOT, "publish") as publish,
            patch.object(BOT, "begin_check", new_callable=AsyncMock) as begin,
            patch.object(BOT, "check_once", new_callable=AsyncMock) as check,
        ):
            asyncio.run(BOT.main())
        commands.assert_awaited_once_with(timeout=0)
        publish.assert_called_once_with()
        begin.assert_not_awaited()
        check.assert_not_awaited()
        self.assertEqual(BOT.load_state()["last_check_started_at"], 123456)

    def test_preparing_browser_early_still_waits_for_interval(self):
        start = datetime(2026, 12, 15, 10, 3, tzinfo=BOT.TZ)
        BOT.save_state({"last_check_started_at": int(start.timestamp())})
        with (
            patch.object(BOT, "datetime") as clock,
            patch.object(BOT, "publish") as publish,
            patch.object(BOT.asyncio, "sleep", new_callable=AsyncMock) as wait,
        ):
            clock.now.side_effect = [start + timedelta(minutes=14), start + timedelta(minutes=15)]
            self.assertTrue(asyncio.run(BOT.begin_check()))
        wait.assert_awaited_once_with(60)
        publish.assert_called_once_with()
        self.assertEqual(BOT.load_state()["last_check_started_at"], int(start.timestamp()) + 900)

    def test_return_to_same_street_with_identical_hours_only_sends_once_per_change(self):
        BOT.ensure_subscriber_state()
        day = datetime.now(BOT.TZ).date() + timedelta(days=1)
        groups = BOT.profiles.rows(f"Район | Луцьк | Перша | 1 | 1.1 | {day} | 08:30-10:30\n",
                                   "Луцьк", "Перша", day)
        self.assertIn("1.1", groups)
        with (
            patch.object(BOT, "SHARED_DEDUPE_KEY", "k" * 32),
            patch.object(BOT, "fetch_site_data", new=AsyncMock(return_value=[(day, groups, "now")])),
            patch.object(BOT, "telegram_send_photo") as send,
        ):
            for street, expected in [("Перша", 1), ("Друга", 2), ("Перша", 3), ("Перша", 3)]:
                BOT.set_subscriber_location(10, "Луцьк", street, "1.1")
                asyncio.run(BOT.check_once(pending_only=True))
                self.assertEqual(send.call_count, expected)
                self.assertEqual(send.call_args.args[0], 10)
                self.assertIn(street, send.call_args.args[2])

    def test_new_runner_respects_receipts_and_sends_changed_hours(self):
        BOT.ensure_subscriber_state()
        first = "2026-12-15|4.1|10:00-12:00"
        changed = "2026-12-15|4.1|11:00-12:00"
        with patch.object(BOT, "SHARED_DEDUPE_KEY", "k" * 32), patch.object(BOT, "telegram_send") as send:
            for signature in (first, first, changed, changed):
                asyncio.run(BOT.broadcast_to_subscribers("test", signature, shared_location_key="one"))
                BOT.save_location_signature("one", signature)
            self.assertEqual(send.call_count, 2)
            BOT.add_subscriber(444555666)
            asyncio.run(BOT.broadcast_to_subscribers("test", changed, shared_location_key="one"))
            self.assertEqual(send.call_count, 3)
            self.assertEqual(send.call_args.args[0], 444555666)

    def test_no_outage_broadcast_if_state_cannot_be_saved(self):
        BOT.ensure_subscriber_state()
        BOT.save_state({"last_signature": ""})
        with (
            patch.object(BOT, "RUN_ONCE", True),
            patch.object(BOT, "SYNC_STATE", True),
            patch.object(BOT, "process_telegram_updates_once", new_callable=AsyncMock),
            patch.object(BOT, "publish", side_effect=[None, RuntimeError("push failed")]),
            patch.object(BOT, "check_once", new_callable=AsyncMock) as check,
        ):
            with self.assertRaisesRegex(RuntimeError, "push failed"):
                asyncio.run(BOT.main())
            check.assert_not_awaited()

    def test_subscriber_state_is_encrypted_and_persistent(self):
        BOT.ensure_subscriber_state()
        encrypted = BOT.SUBSCRIBERS_FILE.read_bytes()
        self.assertNotIn(b"111222333", encrypted)
        self.assertNotIn(b"subscribers", encrypted)

        self.assertTrue(BOT.add_subscriber(444555666))
        self.assertFalse(BOT.add_subscriber(444555666))
        BOT.set_last_update_id(82)

        reloaded = BOT.load_subscriber_state()
        self.assertEqual(reloaded["subscribers"], [111222333, 444555666])
        self.assertEqual(reloaded["last_update_id"], 82)
        self.assertTrue(BOT.remove_subscriber(444555666))
        self.assertFalse(BOT.remove_subscriber(444555666))

    def test_bot_token_rotation_is_detected(self):
        BOT.ensure_subscriber_state()
        BOT.BOT_TOKEN = "different-test-token"
        with self.assertRaisesRegex(RuntimeError, "Could not decrypt"):
            BOT.load_subscriber_state()

    def test_private_start_and_stop_commands_update_subscribers(self):
        BOT.ensure_subscriber_state()
        with patch.object(BOT, "telegram_send") as send:
            asyncio.run(
                BOT.handle_telegram_update(
                    {"message": {"chat": {"id": 777888999, "type": "private"}, "text": "/start"}}
                )
            )
            self.assertIn(777888999, BOT.load_subscriber_state()["subscribers"])
            self.assertIn("підписалися", send.call_args.args[1])

            asyncio.run(
                BOT.handle_telegram_update(
                    {"message": {"chat": {"id": 777888999, "type": "private"}, "text": "/stop"}}
                )
            )
            self.assertNotIn(777888999, BOT.load_subscriber_state()["subscribers"])
            self.assertIn("вимкнено", send.call_args.args[1])

    def test_test_command_replies_to_private_chat(self):
        BOT.ensure_subscriber_state()
        with patch.object(BOT, "telegram_send") as send:
            asyncio.run(
                BOT.handle_telegram_update(
                    {"message": {"chat": {"id": 777888999, "type": "private"}, "text": "/test"}}
                )
            )
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], 777888999)
        self.assertIn("Тест успішний", send.call_args.args[1])
        self.assertNotIn(777888999, BOT.load_subscriber_state()["subscribers"])

    def test_group_start_subscribes_group(self):
        BOT.ensure_subscriber_state()
        with patch.object(BOT, "_reply_to_user", new_callable=AsyncMock) as reply:
            asyncio.run(
                BOT.handle_telegram_update(
                    {
                        "message": {
                            "chat": {"id": -123456, "type": "group"},
                            "text": "/start@EnergyBot",
                        }
                    }
                )
            )
        self.assertIn(-123456, BOT.load_subscriber_state()["subscribers"])
        reply.assert_awaited_once()
        self.assertEqual(reply.call_args.args[0], -123456)
        self.assertIn("підключено", reply.call_args.args[1])

    def test_modern_message_includes_source_update_time(self):
        day = date(2026, 12, 3)
        start = datetime(2026, 12, 3, 10, 0, tzinfo=BOT.TZ)
        end = datetime(2026, 12, 3, 12, 0, tzinfo=BOT.TZ)
        message = BOT.format_styled_message(
            day, [(start, end)], ["1", "2"], "02.12.2026 21:00", today=date(2026, 12, 2)
        )
        self.assertIn("🔔 ГРАФІК НА ЗАВТРА ВЖЕ ОПУБЛІКОВАНО", message)
        self.assertIn("3 грудня 2026", message)
        self.assertNotIn("📅", message)
        self.assertIn("10:00–12:00", message)
        self.assertIn("Джерело оновлено: 02.12.2026 21:00", message)

    def test_schedule_date_is_read_from_source_heading(self):
        text = "ГПВ на 03.12.2026\nФільтр: Сокіл | Молодіжна | 4.1"
        self.assertEqual(
            BOT.extract_schedule_date(text, date(2026, 12, 2)),
            date(2026, 12, 3),
        )

    def test_reminder_is_sent_once_inside_reminder_window(self):
        BOT.ensure_subscriber_state()
        now = datetime.now(BOT.TZ)
        event = (now + timedelta(minutes=20), now + timedelta(minutes=40))
        with patch.object(BOT, "telegram_send") as send:
            asyncio.run(BOT.send_due_reminders([event], now=now))
            asyncio.run(BOT.send_due_reminders([event], now=now))
        self.assertEqual(send.call_count, 1)
        self.assertIn("НАГАДУВАННЯ", send.call_args.args[1])

    def check_personal_schedule(self, hour, minute, intervals):
        now = datetime(2026, 12, 17, hour, minute, tzinfo=BOT.TZ)
        days = [(now.date(), {"1.2": [intervals]}, "17-12-2026 17:00")]
        with (
            patch.object(BOT, "datetime", wraps=datetime) as clock,
            patch.object(BOT, "SHARED_DEDUPE_KEY", "k" * 32),
            patch.object(BOT, "fetch_site_data", new=AsyncMock(return_value=days)),
            patch.object(BOT, "telegram_send") as send,
            patch.object(BOT, "telegram_send_photo", side_effect=lambda cid, png, body: send(cid, body)),
        ):
            clock.now.return_value = now
            asyncio.run(BOT.check_once())
            self.assertTrue(all(call.args[0] == 42 for call in send.call_args_list))
            return [call.args[1] for call in send.call_args_list]

    def test_shortened_outage_is_a_change_and_only_new_start_is_reminded(self):
        BOT.CHAT_ID = ""
        BOT.set_subscriber_location(42, "Любомль", "Весняна", "1.2")
        check = self.check_personal_schedule
        check(16, 0, "18:00-20:00")
        update, = check(17, 57, "19:30-20:00")
        self.assertNotIn("СКАСОВАНО", update)
        self.assertIn("ЧАС ВІДКЛЮЧЕННЯ ЗМІНЕНО", update)
        self.assertIn("18:00–20:00", update)
        self.assertIn("19:30–20:00", update)
        self.assertEqual(check(18, 47, "19:30-20:00"), [])
        self.assertEqual(check(18, 59, "19:30-20:00"), [])
        reminder, = check(19, 0, "19:30-20:00")
        self.assertIn("НАГАДУВАННЯ", reminder)
        self.assertIn("19:30–20:00", reminder)
        self.assertNotIn("18:00", reminder)
        self.assertEqual(check(19, 10, "19:30-20:00"), [])

    def test_cancel_then_restore_notifies_before_reminding(self):
        BOT.CHAT_ID = ""
        BOT.set_subscriber_location(42, "Любомль", "Весняна", "1.2")
        check = self.check_personal_schedule
        check(16, 0, "18:00-20:00")
        cancelled, = check(17, 31, "—")
        self.assertIn("скасовано", cancelled)
        self.assertEqual(check(17, 40, "—"), [])
        restored, reminder = check(17, 45, "18:00-20:00")
        self.assertIn("18:00–20:00", restored)
        self.assertIn("НАГАДУВАННЯ", reminder)
        self.assertEqual(check(17, 50, "18:00-20:00"), [])
        cancelled, = check(17, 55, "—")
        self.assertIn("скасовано", cancelled)

    def test_moved_split_and_extended_intervals_are_not_cancellations(self):
        now = datetime(2026, 12, 17, 16, 0, tzinfo=BOT.TZ)
        previous = "2026-12-17|1.2|18:00-20:00"
        for hours in ("18:00-21:00", "21:00-24:00", "18:00-18:30 19:30-20:00"):
            with self.subTest(hours=hours):
                events = BOT.selected_events(now.date(), [hours])
                self.assertIsNone(BOT.find_removed_nearest_event(previous, events, now.date(), now))

    def test_failed_schedule_update_does_not_send_a_standalone_reminder(self):
        BOT.CHAT_ID = ""
        BOT.set_subscriber_location(42, "Любомль", "Весняна", "1.2")
        check = self.check_personal_schedule
        check(16, 0, "18:00-20:00")
        check(17, 0, "—")
        with patch.object(BOT, "_send_to_subscriber", new=AsyncMock(return_value="failed")):
            self.assertEqual(check(17, 35, "18:00-20:00"), [])
        restored, reminder = check(17, 40, "18:00-20:00")
        self.assertIn("18:00–20:00", restored)
        self.assertIn("НАГАДУВАННЯ", reminder)

    def test_removed_nearest_future_outage_is_detected_and_explained(self):
        day = date(2026, 12, 3)
        now = datetime(2026, 12, 3, 7, 0, tzinfo=BOT.TZ)
        previous = f"{day.isoformat()}|{BOT.QUEUE}|08:00-09:30,20:00-21:00|1,2"
        current = [
            (
                datetime(2026, 12, 3, 20, 0, tzinfo=BOT.TZ),
                datetime(2026, 12, 3, 21, 0, tzinfo=BOT.TZ),
            )
        ]

        removed = BOT.find_removed_nearest_event(previous, current, day, now=now)
        self.assertEqual(
            removed,
            (
                datetime(2026, 12, 3, 8, 0, tzinfo=BOT.TZ),
                datetime(2026, 12, 3, 9, 30, tzinfo=BOT.TZ),
            ),
        )

        unchanged = BOT.find_removed_nearest_event(previous, [
            (
                datetime(2026, 12, 3, 8, 0, tzinfo=BOT.TZ),
                datetime(2026, 12, 3, 9, 30, tzinfo=BOT.TZ),
            ),
            *current,
        ], day, now=now)
        self.assertIsNone(unchanged)

        message = BOT.format_styled_message(
            day, current, [], "02.12.2026 21:00",
            today=date(2026, 12, 2), removed_event=removed,
        )
        self.assertIn("НАЙБЛИЖЧЕ ВІДКЛЮЧЕННЯ СКАСОВАНО", message)
        self.assertIn("Було заплановано: 08:00–09:30", message)
        self.assertNotIn("🏠 Будинки", message)

    def test_cancelled_schedule_notifies_once_for_confirmed_filter(self):
        day = datetime.now(BOT.TZ).date() + timedelta(days=1)
        BOT.save_state({"last_signature": f"{day.isoformat()}|{BOT.QUEUE}|10:00-12:00|1,2"})
        page_text = (
            "Фільтр: Сокіл | Молодіжна | 4.1\\n"
            f"ГПВ на {day:%d.%m.%Y}\\n"
            "Оновлено: 02.12.2026 21:00"
        )
        with (
            patch.object(BOT, "fetch_site_data", new=AsyncMock(return_value=(page_text, day))),
            patch.object(BOT, "extract_events", return_value=[]),
            patch.object(BOT, "extract_houses", return_value=[]),
            patch.object(BOT, "broadcast_to_subscribers", new=AsyncMock()) as broadcast,
        ):
            asyncio.run(BOT.check_once())
            self.assertEqual(broadcast.await_count, 1)
            self.assertIn("Джерело оновлено: 02.12.2026 21:00", broadcast.await_args.args[0])
            asyncio.run(BOT.check_once())
            self.assertEqual(broadcast.await_count, 1)

    def test_update_timestamp_is_not_used_as_schedule_date(self):
        fallback = date(2026, 12, 4)
        self.assertEqual(
            BOT.extract_schedule_date("Оновлено: 03.12.2026 21:00", fallback),
            fallback,
        )

    def test_finished_outages_are_removed_from_upcoming_list(self):
        now = datetime(2026, 12, 3, 21, 0, tzinfo=BOT.TZ)
        finished = (
            datetime(2026, 12, 3, 8, 0, tzinfo=BOT.TZ),
            datetime(2026, 12, 3, 9, 30, tzinfo=BOT.TZ),
        )
        future = (
            datetime(2026, 12, 4, 8, 0, tzinfo=BOT.TZ),
            datetime(2026, 12, 4, 9, 30, tzinfo=BOT.TZ),
        )
        self.assertEqual(BOT.upcoming_events([finished], now), [])
        self.assertTrue(BOT.should_check_next_day(date(2026, 12, 3), date(2026, 12, 3), [finished], now))
        self.assertEqual(BOT.upcoming_events([finished, future], now), [future])

    def test_recover_failed_personal_send_even_after_old_worker_cleared_choice(self):
        BOT.ensure_subscriber_state()
        day = datetime.now(BOT.TZ).date() + timedelta(days=1)
        for cid in (10, 20):
            BOT.set_subscriber_location(cid, "Місто", "Вулиця", "1.2")
        days = [(day, {"1.2":["22:30-24:00"]}, "now")]
        with (patch.object(BOT, "fetch_site_data", new=AsyncMock(return_value=days)),
              patch.object(BOT, "SHARED_DEDUPE_KEY", "k"*32),
              patch.object(BOT.asyncio, "sleep", new=AsyncMock()),
              patch.object(BOT, "render_schedule", return_value=None),
              patch.object(BOT, "telegram_send", side_effect=[ConnectionError(), ConnectionError(), None]) as send):
            asyncio.run(BOT.check_once(pending_only=True))
            self.assertEqual([c.args[0] for c in send.call_args_list], [10,10,20])
            state = BOT.load_subscriber_state()
            state["pending_choices"] = {}
            BOT.save_subscriber_state(state)
            self.assertIn("доставку не підтверджено", state["last_check"]["10"])
            self.assertTrue(BOT.has_pending_checks())
            self.assertFalse(BOT.set_subscriber_location(10, "Місто", "Вулиця", "1.2"))
            send.reset_mock(side_effect=True)
            asyncio.run(BOT.check_once(pending_only=True))
            asyncio.run(BOT.check_once(pending_only=True))
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0], 10)
            self.assertIn("22:30–24:00", send.call_args.args[1])
            self.assertFalse(BOT.has_pending_checks())

    def test_connection_error_upload_retries_text_once(self):
        BOT.ensure_subscriber_state()
        with (patch.object(BOT.asyncio, "sleep", new=AsyncMock()),
              patch.object(BOT, "telegram_send_photo", side_effect=ConnectionError()) as photo,
              patch.object(BOT, "telegram_send") as send):
            for _ in range(2):
                asyncio.run(BOT.broadcast_to_subscribers("hours", "signature", b"image"))
            photo.assert_called_once()
            send.assert_called_once_with(111222333, "hours")
            self.assertFalse(BOT.has_pending_checks())

    def test_failed_delivery_refreshes_stale_hours(self):
        BOT.ensure_subscriber_state()
        signature = "2026-12-04|4.1|08:00-09:00"
        first_message = "Оновлення графіка"
        with patch.object(BOT, "telegram_send", side_effect=[ConnectionError(), None]) as send:
            first = asyncio.run(BOT._send_to_subscriber(111222333, first_message, signature))
            second = asyncio.run(BOT._send_to_subscriber(111222333, "Інший текст", signature))
        self.assertEqual(first, "connection_failed")
        self.assertEqual(second, "sent")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0].args[1], first_message)
        self.assertEqual(send.call_args_list[1].args[1], "Інший текст")


    def test_today_is_kept_when_it_has_a_future_outage(self):
        day = date(2026, 12, 3)
        now = datetime(2026, 12, 3, 7, 0, tzinfo=BOT.TZ)
        later_today = (
            datetime(2026, 12, 3, 8, 0, tzinfo=BOT.TZ),
            datetime(2026, 12, 3, 9, 30, tzinfo=BOT.TZ),
        )
        self.assertFalse(BOT.should_check_next_day(day, day, [later_today], now))

    def test_tomorrow_check_reopens_form_and_selects_requested_date(self):
        class FakePage:
            frames = ["address-form"]

            async def goto(self, url, **kwargs):
                self.url = url

            async def wait_for_timeout(self, milliseconds):
                return None

        page = FakePage()
        tomorrow = date(2026, 12, 4)
        with (
            patch.object(BOT, "close_accessibility_modal", new=AsyncMock()),
            patch.object(BOT, "select_schedule_date", new=AsyncMock(return_value=tomorrow)) as select_date,
            patch.object(BOT, "fill_address_in_frame", new=AsyncMock(return_value=(True, tomorrow))) as fill_address,
            patch.object(BOT, "_wait_for_filter_result", new=AsyncMock()),
            patch.object(BOT, "collect_page_text", new=AsyncMock(return_value="filtered Dec 4")),
        ):
            result = asyncio.run(BOT.fetch_address_schedule_for_date(page, tomorrow))

        self.assertEqual(page.url, BOT.SOURCE_URL)
        self.assertEqual(result, "filtered Dec 4")
        select_date.assert_awaited_once_with("address-form", page, tomorrow, None)
        fill_address.assert_awaited_once_with("address-form", page, tomorrow, None)

    def test_tomorrow_is_not_submitted_when_date_option_is_missing(self):
        class FakePage:
            frames = ["address-form"]

            async def goto(self, url, **kwargs):
                self.url = url

            async def wait_for_timeout(self, milliseconds):
                return None

        page = FakePage()
        tomorrow = date(2026, 12, 4)
        with (
            patch.object(BOT, "close_accessibility_modal", new=AsyncMock()),
            patch.object(BOT, "select_schedule_date", new=AsyncMock(return_value=None)),
            patch.object(BOT, "fill_address_in_frame", new=AsyncMock()) as fill_address,
        ):
            result = asyncio.run(BOT.fetch_address_schedule_for_date(page, tomorrow))

        self.assertEqual(result, "")
        fill_address.assert_not_awaited()

    def test_proxy_startup_failure_retries_without_proxy(self):
        created = []

        class FakeBrowser:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                created.append(kwargs)

            async def __aenter__(self):
                if "proxy" in self.kwargs:
                    raise RuntimeError("proxy returned 402")
                return "browser-context"

            async def __aexit__(self, *args):
                return None

        with patch.object(BOT, "AsyncCamoufox", FakeBrowser):
            browser, context = asyncio.run(
                BOT.launch_browser_context(
                    {"geoip": True, "proxy": {"server": "http://proxy.invalid"}},
                    {"server": "http://proxy.invalid"},
                )
            )

        self.assertEqual(context, "browser-context")
        self.assertEqual(len(created), 2)
        self.assertNotIn("proxy", created[1])
        self.assertFalse(created[1]["geoip"])


if __name__ == "__main__":
    unittest.main()
