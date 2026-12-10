import asyncio
import logging
import os
import secrets
from collections.abc import Mapping
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.exceptions import ClientDecodeError, TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import ChatFullInfo, LinkPreviewOptions, Message
from aiogram.utils.token import TokenValidationError, validate_token
from dotenv import load_dotenv

logger = logging.getLogger(__name__)
MAX_TEXT_LENGTH = 3000


def read_config(env: Mapping[str, str]) -> tuple[str, int | None]:
    token = env.get("BOT_TOKEN", "").strip()
    try:
        validate_token(token)
    except TokenValidationError:
        raise ValueError("Задайте корректный BOT_TOKEN.") from None

    raw_group_id = env.get("ADMIN_CHAT_ID", "").strip()
    if not raw_group_id:
        return token, None

    try:
        group_id = int(raw_group_id)
    except ValueError:
        raise ValueError("Укажите числовой ID группы в ADMIN_CHAT_ID.") from None
    if group_id >= 0:
        raise ValueError("ADMIN_CHAT_ID должен быть отрицательным ID группы.")

    return token, group_id


def is_closed_group(chat: ChatFullInfo) -> bool:
    return (
        chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
        and not chat.username
        and not chat.active_usernames
    )


def create_dispatcher(
    group_id: int | None, *, group_file: Path | None = None, setup_code: str | None = None
) -> Dispatcher:
    if group_id is None and group_file is not None:
        try:
            group_id = int(group_file.read_text(encoding="utf-8"))
            if group_id >= 0:
                raise ValueError
        except FileNotFoundError:
            setup_code = setup_code or secrets.token_hex(6)
            logger.info("Подключение группы: отправьте в закрытой группе /setup %s", setup_code)
        except (OSError, ValueError):
            raise ValueError("Не удалось прочитать сохранённый ID группы.") from None

    dispatcher = Dispatcher()
    private_chat = F.chat.type == ChatType.PRIVATE

    @dispatcher.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}), Command("setup"))
    async def setup(message: Message, command: CommandObject, bot: Bot) -> None:
        nonlocal group_id

        if group_id is not None:
            if group_id == message.chat.id:
                await message.answer("Группа уже подключена.")
            return
        if group_file is None or setup_code is None:
            return
        if not secrets.compare_digest((command.args or "").strip().encode(), setup_code.encode()):
            await message.answer("Неверный код подключения.")
            return

        try:
            chat = await bot.get_chat(message.chat.id)
        except (TelegramAPIError, ClientDecodeError) as error:
            logger.warning("Не удалось проверить группу: %s", type(error).__name__)
            await message.answer("Не удалось проверить группу. Попробуй ещё раз.")
            return
        if not is_closed_group(chat):
            await message.answer("Подключение доступно только в закрытой группе.")
            return
        if group_id is not None:
            return

        try:
            temporary_file = group_file.with_suffix(".tmp")
            temporary_file.write_text(str(chat.id), encoding="utf-8")
            temporary_file.replace(group_file)
        except OSError as error:
            logger.warning("Не удалось сохранить группу: %s", type(error).__name__)
            await message.answer("Не удалось сохранить группу. Попробуй ещё раз.")
            return

        group_id = chat.id
        await message.answer("Группа подключена.")

    @dispatcher.message(private_chat, CommandStart())
    async def start(message: Message) -> None:
        await message.answer(
            "Привет! Напиши идею или вопрос для канала одним сообщением. "
            "Участники закрытой группы увидят текст и твоё имя в Telegram."
        )

    @dispatcher.message(private_chat, F.text.startswith("/"))
    async def ignore_other_commands(message: Message) -> None:
        return

    @dispatcher.message(private_chat)
    async def submit(message: Message, bot: Bot) -> None:
        sender = message.from_user
        if sender is None:
            return

        text = (message.text or "").strip()
        if not text:
            await message.answer("Пришли идею или вопрос текстом.")
            return
        if len(text) > MAX_TEXT_LENGTH:
            await message.answer(f"Сократи сообщение до {MAX_TEXT_LENGTH} символов.")
            return
        if group_id is None:
            await message.answer("Группа пока не подключена. Попробуй позже.")
            return

        author = sender.full_name
        if sender.username:
            author += f" (@{sender.username})"

        try:
            group = await bot.get_chat(group_id)
            is_private_group = is_closed_group(group)
            if is_private_group:
                await bot.send_message(
                    chat_id=group_id,
                    text=f"От: {author}\n\n{text}",
                    parse_mode=None,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
        except (TelegramAPIError, ClientDecodeError) as error:
            logger.warning("Не удалось отправить сообщение в группу: %s", type(error).__name__)
        else:
            if is_private_group:
                await message.answer("Спасибо! Сообщение отправлено.")
                return
            logger.warning("ADMIN_CHAT_ID не указывает на закрытую группу.")

        await message.answer("Не удалось подтвердить доставку. Попробуй чуть позже.")

    return dispatcher


async def main() -> None:
    load_dotenv(Path(__file__).with_name(".env"))
    try:
        token, group_id = read_config(os.environ)
        data_dir = Path("/data")
        if not data_dir.is_dir():
            data_dir = Path(__file__).resolve().parent
        bot_id = token.split(":", 1)[0]
        dispatcher = create_dispatcher(group_id, group_file=data_dir / f".group-{bot_id}.id")
    except ValueError as error:
        raise SystemExit(str(error)) from None

    async with Bot(token=token) as bot:
        await dispatcher.start_polling(bot, close_bot_session=False)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
