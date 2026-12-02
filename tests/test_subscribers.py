import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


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

    def tearDown(self):
        self.temp_dir.cleanup()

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

    def test_group_start_does_not_add_subscriber(self):
        BOT.ensure_subscriber_state()
        asyncio.run(
            BOT.handle_telegram_update(
                {"message": {"chat": {"id": -123456, "type": "group"}, "text": "/start"}}
            )
        )
        self.assertNotIn(-123456, BOT.load_subscriber_state()["subscribers"])


if __name__ == "__main__":
    unittest.main()

