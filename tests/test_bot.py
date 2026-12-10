import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from aiogram import Bot
from aiogram.exceptions import ClientDecodeError, TelegramForbiddenError
from aiogram.methods import GetChat, SendMessage
from aiogram.types import ChatFullInfo, Update


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from main import create_dispatcher

        self.dispatcher = create_dispatcher(-1001234567890)
        self.group = ChatFullInfo.model_construct(
            id=-1001234567890, type="supergroup", accent_color_id=0, max_reaction_count=1
        )
        self.delivery_error = None
        self.session = AsyncMock(side_effect=self.telegram_response)
        self.bot = Bot("12345:test", session=self.session)

    def telegram_response(self, bot, method, **kwargs):
        if isinstance(method, GetChat):
            return self.group
        if method.chat_id == self.group.id and self.delivery_error:
            raise self.delivery_error
        return True

    async def send(self, *, chat_type="private", username=None, **content):
        update = Update.model_validate(
            {
                "update_id": 1,
                "message": {
                    "message_id": 10,
                    "date": 1,
                    "chat": {
                        "id": 42 if chat_type == "private" else -1001234567890,
                        "type": chat_type,
                    },
                    "from": {
                        "id": 42,
                        "is_bot": False,
                        "first_name": "Маша",
                        "username": username,
                    },
                    **content,
                },
            }
        )
        await self.dispatcher.feed_update(self.bot, update)
        return [
            call.args[1]
            for call in self.session.await_args_list
            if isinstance(call.args[1], SendMessage)
        ]

    async def test_start_explains_who_sees_submission(self):
        (reply,) = await self.send(text="/start")
        self.assertEqual(reply.chat_id, 42)
        self.assertIn("Участники закрытой группы", reply.text)

    async def test_sends_to_group_then_confirms_in_private(self):
        delivery, reply = await self.send(text="Вопрос: <тема>?", username="masha")
        self.assertEqual(delivery.chat_id, -1001234567890)
        self.assertIn("Маша (@masha)", delivery.text)
        self.assertIn("Вопрос: <тема>?", delivery.text)
        self.assertIsNone(delivery.parse_mode)
        self.assertEqual(reply.chat_id, 42)
        self.assertIn("Сообщение отправлено", reply.text)

    async def test_accepts_sender_without_username(self):
        delivery, _ = await self.send(text="Идея")
        self.assertEqual(delivery.text, "От: Маша\n\nИдея")

    async def test_delivers_to_basic_group(self):
        from main import create_dispatcher

        self.group = self.group.model_copy(update={"id": -123456789, "type": "group"})
        self.dispatcher = create_dispatcher(-123456789)
        delivery, reply = await self.send(text="Вопрос")
        self.assertEqual(delivery.chat_id, -123456789)
        self.assertIn("Сообщение отправлено", reply.text)

    async def test_setup_binds_once_and_survives_restart(self):
        from main import create_dispatcher

        with tempfile.TemporaryDirectory() as directory:
            group_file = Path(directory) / "group-id"
            self.dispatcher = create_dispatcher(None, group_file=group_file, setup_code="abc123")

            (reply,) = await self.send(chat_type="supergroup", text="/setup wrong")
            self.assertIn("Неверный код", reply.text)
            self.assertFalse(group_file.exists())
            self.session.reset_mock()

            (reply,) = await self.send(chat_type="supergroup", text="/setup abc123")
            self.assertEqual(reply.text, "Группа подключена.")
            self.assertEqual(group_file.read_text(), "-1001234567890")
            self.session.reset_mock()

            self.dispatcher = create_dispatcher(None, group_file=group_file)
            (reply,) = await self.send(chat_type="supergroup", text="/setup abc123")
            self.assertIn("уже подключена", reply.text)
            self.session.reset_mock()

            delivery, reply = await self.send(text="Вопрос")
            self.assertEqual(delivery.chat_id, -1001234567890)
            self.assertIn("Сообщение отправлено", reply.text)

    async def test_setup_rejects_public_group(self):
        from main import create_dispatcher

        with tempfile.TemporaryDirectory() as directory:
            group_file = Path(directory) / "group-id"
            self.dispatcher = create_dispatcher(None, group_file=group_file, setup_code="abc123")
            self.group = self.group.model_copy(update={"username": "public"})
            (reply,) = await self.send(chat_type="supergroup", text="/setup abc123")
            self.assertIn("закрытой группе", reply.text)
            self.assertFalse(group_file.exists())

    async def test_failed_group_delivery_does_not_confirm(self):
        self.delivery_error = TelegramForbiddenError(
            method=SendMessage(chat_id=-1001234567890, text="Идея"),
            message="Forbidden",
        )
        with self.assertLogs("main", level="WARNING") as logs:
            _, reply = await self.send(text="Идея")
        self.assertNotIn("Идея", "\n".join(logs.output))
        self.assertEqual(reply.chat_id, 42)
        self.assertIn("Не удалось", reply.text)

    async def test_rejects_public_group_and_channel(self):
        for chat_type, usernames in (("supergroup", ["public"]), ("channel", None)):
            with self.subTest(chat_type=chat_type):
                self.group = self.group.model_copy(
                    update={"type": chat_type, "active_usernames": usernames}
                )
                self.session.reset_mock()
                (reply,) = await self.send(text="Личный вопрос")
                self.assertEqual(reply.chat_id, 42)
                self.assertIn("Не удалось", reply.text)

    async def test_malformed_response_does_not_confirm_or_log_payload(self):
        self.delivery_error = ClientDecodeError(
            "Cannot decode response", ValueError("invalid JSON"), "private-payload"
        )
        with self.assertLogs("main", level="WARNING") as logs:
            _, reply = await self.send(text="Личный вопрос")
        self.assertIn("Не удалось", reply.text)
        self.assertNotIn("private-payload", "\n".join(logs.output))

    async def test_group_discussion_and_unknown_commands_are_ignored(self):
        self.assertEqual(await self.send(chat_type="supergroup", text="Обсуждение"), [])
        self.assertEqual(await self.send(text="/help"), [])

    async def test_photo_needs_text_even_if_caption_exists(self):
        (reply,) = await self.send(
            photo=[{"file_id": "x", "file_unique_id": "y", "width": 1, "height": 1}],
            caption="Идея",
        )
        self.assertEqual(reply.chat_id, 42)
        self.assertIn("текстом", reply.text)

    async def test_oversized_text_stays_in_private(self):
        (reply,) = await self.send(text="а" * 3001)
        self.assertEqual(reply.chat_id, 42)
        self.assertIn("3000", reply.text)


class ConfigurationTests(unittest.TestCase):
    def test_normal_launch_reads_dotenv_next_to_script(self):
        env = {
            name: value
            for name, value in os.environ.items()
            if name not in {"BOT_TOKEN", "ADMIN_CHAT_ID", "PYTHON_DOTENV_DISABLED"}
        }
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            script = project / "main.py"
            shutil.copyfile(Path(__file__).resolve().parents[1] / "main.py", script)
            (project / ".env").write_text("BOT_TOKEN=12345:test\nADMIN_CHAT_ID=42\n")
            result = subprocess.run(
                [sys.executable, str(script)], env=env, capture_output=True, text=True,
                timeout=10,
            )

        self.assertEqual(result.returncode, 1)
        self.assertIn("ADMIN_CHAT_ID", result.stderr)

    def test_missing_or_invalid_config_stops_before_polling(self):
        from main import read_config

        for env, error in (
            ({}, "BOT_TOKEN"),
            ({"BOT_TOKEN": "bad-token"}, "BOT_TOKEN"),
            ({"BOT_TOKEN": "12345:test", "ADMIN_CHAT_ID": "42"}, "ADMIN_CHAT_ID"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                read_config(env)

    def test_reads_negative_group_id(self):
        from main import read_config

        self.assertEqual(
            read_config({"BOT_TOKEN": "12345:test", "ADMIN_CHAT_ID": "-1001234567890"}),
            ("12345:test", -1001234567890),
        )

    def test_starts_with_only_a_token(self):
        from main import read_config

        self.assertEqual(read_config({"BOT_TOKEN": "12345:test"}), ("12345:test", None))
