import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch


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
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        BOT.STATE_FILE = root / "state.json"
        BOT.SUBSCRIBERS_FILE = root / "subscribers.enc"
        BOT.BOT_TOKEN = "123456789:fake-test-token"
        BOT.CHAT_ID = "111222333"
        BOT.REMINDER_GRACE_SECONDS = 900

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_queued_run_skips_three_minutes_but_checks_after_one_hour(self):
        now = datetime(2026, 12, 15, 10, 17, tzinfo=BOT.TZ)
        with patch.object(BOT, "datetime") as clock, patch.object(BOT, "publish") as publish:
            clock.now.return_value = now
            self.assertTrue(asyncio.run(BOT.begin_check()))
            BOT.save_location_signature("one", "today")
            clock.now.return_value = now + timedelta(minutes=3)
            self.assertFalse(asyncio.run(BOT.begin_check()))
            clock.now.return_value = now + timedelta(hours=1)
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

    def test_preparing_browser_early_still_waits_one_hour(self):
        start = datetime(2026, 12, 15, 10, 3, tzinfo=BOT.TZ)
        BOT.save_state({"last_check_started_at": int(start.timestamp())})
        with (
            patch.object(BOT, "datetime") as clock,
            patch.object(BOT, "publish") as publish,
            patch.object(BOT.asyncio, "sleep", new_callable=AsyncMock) as wait,
        ):
            clock.now.side_effect = [start + timedelta(minutes=55), start + timedelta(hours=1)]
            self.assertTrue(asyncio.run(BOT.begin_check()))
        wait.assert_awaited_once_with(300)
        publish.assert_called_once_with()
        self.assertEqual(BOT.load_state()["last_check_started_at"], int(start.timestamp()) + 3600)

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
        self.assertIn("📅 ГРАФІК НА ЗАВТРА ВЖЕ ОПУБЛІКОВАНО", message)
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
            patch.object(BOT, "fetch_site_data", new=AsyncMock(return_value=(page_text, Path("none.png"), day))),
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

    def test_failed_delivery_retries_the_same_message(self):
        BOT.ensure_subscriber_state()
        signature = "2026-12-04|4.1|08:00-09:00"
        first_message = "Оновлення графіка"
        with patch.object(BOT, "telegram_send", side_effect=[ConnectionError(), None]) as send:
            first = asyncio.run(BOT._send_to_subscriber(111222333, first_message, signature))
            second = asyncio.run(BOT._send_to_subscriber(111222333, "Інший текст", signature))
        self.assertEqual(first, "failed")
        self.assertEqual(second, "sent")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0].args[1], first_message)
        self.assertEqual(send.call_args_list[1].args[1], first_message)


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
