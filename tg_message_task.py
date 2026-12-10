import argparse
import asyncio
import fcntl
import json
import logging
import os
import re
import signal
import sys
import time
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

LOG = logging.getLogger("tg-message-task")
DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.toml")
TIME_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
SEND_TIMEOUT = 60


class SetupError(Exception):
    pass


class UnknownChatError(Exception):
    pass


class UnknownTopicError(Exception):
    pass


@dataclass(frozen=True)
class Task:
    id: str
    chat_id: int
    message: str
    interval: int
    topic_id: int | None = None
    send_on_start: bool = False


@dataclass(frozen=True)
class ScheduledRun:
    due: float
    slow_mode_wait: bool = False


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    phone: str
    tasks: tuple[Task, ...]


def load_config(path):
    with path.open("rb") as file:
        raw = tomllib.load(file)

    unknown = set(raw) - {"telegram", "tasks"}
    if unknown:
        raise SetupError(f"Неизвестные секции конфига: {', '.join(sorted(unknown))}.")
    telegram = raw.get("telegram")
    if not isinstance(telegram, dict):
        raise SetupError("Добавьте секцию [telegram] в config.toml.")
    unknown = set(telegram) - {"api_id", "api_hash", "phone"}
    if unknown:
        raise SetupError(f"Неизвестные поля в [telegram]: {', '.join(sorted(unknown))}.")
    api_id = telegram.get("api_id")
    api_hash = telegram.get("api_hash")
    phone = telegram.get("phone")
    if type(api_id) is not int or not 0 < api_id < 2**31:
        raise SetupError("telegram.api_id должен быть положительным целым числом.")
    if not isinstance(api_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
        raise SetupError("Укажите telegram.api_hash из 32 шестнадцатеричных символов.")
    if not isinstance(phone, str) or not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone):
        raise SetupError('Укажите telegram.phone в международном формате, например "+70000000000".')

    entries = raw.get("tasks", [])
    if not isinstance(entries, list):
        raise SetupError("Объявляйте каждую задачу отдельной секцией [[tasks]].")
    tasks = []
    ids = set()
    task_fields = {"id", "enabled", "chat_id", "topic_id", "message", "every", "send_on_start"}
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise SetupError(f"Задача {index} должна быть таблицей [[tasks]].")
        unknown = set(entry) - task_fields
        if unknown:
            raise SetupError(f"Задача {index} содержит неизвестные поля: {', '.join(sorted(unknown))}.")
        task_id = entry.get("id")
        if not isinstance(task_id, str) or not re.fullmatch(r"[\w-]+", task_id):
            raise SetupError(f"У задачи {index} должно быть поле id из букв, цифр, дефисов или подчёркиваний.")
        if task_id in ids:
            raise SetupError(f"Повторяющийся id задачи: {task_id}.")
        ids.add(task_id)
        enabled = entry.get("enabled", True)
        if type(enabled) is not bool:
            raise SetupError(f"У задачи {task_id} поле enabled должно быть true или false.")
        if not enabled:
            continue

        chat_id = entry.get("chat_id")
        topic_id = entry.get("topic_id")
        message = entry.get("message")
        every = entry.get("every")
        send_on_start = entry.get("send_on_start", False)
        if type(send_on_start) is not bool:
            raise SetupError(f"У задачи {task_id} поле send_on_start должно быть true или false.")
        if type(chat_id) is not int or not 0 < abs(chat_id) < 2**63:
            raise SetupError(f"У задачи {task_id} поле chat_id должно быть ненулевым целым числом.")
        if topic_id is not None and (type(topic_id) is not int or not 1 <= topic_id < 2**31):
            raise SetupError(f"У задачи {task_id} поле topic_id должно быть положительным целым числом.")
        if not isinstance(message, str) or not message.strip() or len(message) > 4096:
            raise SetupError(f"У задачи {task_id} поле message должно содержать от 1 до 4096 символов текста.")
        interval = re.fullmatch(r"([1-9][0-9]{0,8})([smhd])", every) if isinstance(every, str) else None
        if interval is None:
            raise SetupError(f'У задачи {task_id} поле every должно быть интервалом вида "45s", "30m", "6h" или "1d".')
        count, unit = interval.groups()
        tasks.append(Task(
            task_id, chat_id, message, int(count) * TIME_UNITS[unit],
            topic_id=topic_id, send_on_start=send_on_start,
        ))
    return Config(api_id, api_hash, phone, tuple(tasks))


@contextmanager
def lock_session(directory):
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / "session.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("Сессия уже используется. Остановите tg-message-task.service перед login или chats.") from None
        yield


def read_schedule(path, tasks):
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        available_at = saved["available_at"]
        previous_tasks = saved["tasks"]
        if type(available_at) is not int or available_at < 0 or not isinstance(previous_tasks, dict):
            raise ValueError
    except FileNotFoundError:
        previous_tasks, available_at = {}, 0
    except (ValueError, KeyError, TypeError):
        raise SetupError(f"Повреждено сохранённое расписание {path}.") from None

    now = time.time()
    schedule = {}
    for task in tasks:
        previous = previous_tasks.get(task.id, {})
        if isinstance(previous, dict):
            due = previous.get("due")
            if type(due) in (int, float) and 0 <= due < float("inf"):
                if previous.get("slow_mode_wait") is True and due > now:
                    schedule[task.id] = ScheduledRun(due, slow_mode_wait=True)
                    continue
                if not task.send_on_start and previous.get("interval") == task.interval:
                    schedule[task.id] = ScheduledRun(due)
                    continue
        due = now if task.send_on_start else now + task.interval
        schedule[task.id] = ScheduledRun(due)
    return schedule, available_at


def save_schedule(path, tasks, schedule, available_at):
    state = {
        "available_at": available_at,
        "tasks": {
            task.id: {
                "interval": task.interval,
                "due": schedule[task.id].due,
                "slow_mode_wait": schedule[task.id].slow_mode_wait,
            }
            for task in tasks
        },
    }
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(state, file)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


async def send_message(client, task):
    if not client.is_connected():
        await client.connect()
    try:
        peer = await client.get_input_entity(task.chat_id)
    except ValueError:
        # A numeric ID alone may be insufficient until Telethon caches the access hash.
        async for dialog in client.iter_dialogs():
            if dialog.id == task.chat_id:
                peer = dialog.input_entity
                break
        else:
            raise UnknownChatError from None
    reply_to = None
    if task.topic_id is not None:
        from telethon.tl.functions.messages import GetForumTopicsByIDRequest
        from telethon.tl.types import ForumTopic

        forum = await client(GetForumTopicsByIDRequest(peer=peer, topics=[task.topic_id]))
        if not any(isinstance(topic, ForumTopic) and topic.id == task.topic_id for topic in forum.topics):
            raise UnknownTopicError
        if task.topic_id != 1:
            reply_to = task.topic_id

    sent = await client.send_message(
        peer, task.message, reply_to=reply_to, parse_mode=None, link_preview=False
    )
    if sent is None:
        raise RuntimeError("Telegram did not return a sent message")


async def run_schedule(client, tasks, path, errors):
    schedule, available_at = read_schedule(path, tasks)
    save_schedule(path, tasks, schedule, available_at)
    LOG.info("Активных задач: %d.", len(tasks))

    while True:
        task = min(tasks, key=lambda item: schedule[item.id].due)
        now = time.time()
        delay = max(schedule[task.id].due, available_at) - now
        if delay > 0:
            await asyncio.sleep(delay)
            continue

        # Record the next attempt first. A lost response must not trigger an immediate duplicate.
        schedule[task.id] = ScheduledRun(now + task.interval)
        save_schedule(path, tasks, schedule, available_at)
        try:
            await asyncio.wait_for(send_message(client, task), timeout=SEND_TIMEOUT)
        except errors.SlowModeWaitError as exc:
            due = time.time() + max(1, exc.seconds)
            schedule[task.id] = ScheduledRun(due, slow_mode_wait=True)
            save_schedule(path, tasks, schedule, available_at)
            LOG.warning("Задача %s: медленный режим чата, пауза %d с.", task.id, exc.seconds)
        except errors.FloodWaitError as exc:
            available_at = int(time.time()) + max(1, exc.seconds) + 1
            schedule[task.id] = ScheduledRun(available_at)
            save_schedule(path, tasks, schedule, available_at)
            LOG.warning("Telegram временно ограничил отправку. Пауза для аккаунта: %d с.", exc.seconds)
        except (errors.UnauthorizedError, errors.AuthKeyError, errors.AuthKeyNotFound):
            raise SetupError("Telegram отозвал сессию. Требуется повторный вход через login.") from None
        except errors.PeerFloodError:
            raise SetupError("Telegram ограничил возможность отправки с этого аккаунта (PeerFloodError).") from None
        except UnknownChatError:
            LOG.error("Задача %s: chat_id не найден. Проверьте ID командой chats.", task.id)
        except (UnknownTopicError, errors.ChannelForumMissingError, errors.TopicDeletedError):
            LOG.error("Задача %s: тема %s недоступна в чате %s.", task.id, task.topic_id, task.chat_id)
        except (errors.RPCError, OSError, RuntimeError, ValueError) as exc:
            LOG.warning("Задача %s: отправка не подтверждена (%s).", task.id, type(exc).__name__)
        else:
            LOG.info("Задача %s: сообщение отправлено.", task.id)


async def telegram_command(command, config, directory):
    try:
        from telethon import TelegramClient, errors
    except ImportError:
        raise SetupError("Установите зависимости из requirements.txt в .venv.") from None

    client = TelegramClient(
        str(directory / "account"),
        config.api_id,
        config.api_hash,
        receive_updates=False,
        flood_sleep_threshold=0,
        raise_last_call_error=True,
    )
    try:
        async with asyncio.timeout(SEND_TIMEOUT):
            await client.connect()
            account = await client.get_me()
        if account is None and command == "login":
            await client.start(phone=config.phone)
            account = await client.get_me()
        if account is None:
            raise SetupError("Сначала выполните вход командой login.")
        if account.phone != config.phone.removeprefix("+"):
            raise SetupError("Номер сессии отличается от telegram.phone. Проверьте config.toml.")

        if command == "login":
            print("Сессия Telegram сохранена.")
        elif command == "chats":
            async for dialog in client.iter_dialogs():
                name = " ".join(dialog.name.splitlines())
                print(f"{dialog.id}\t{name}")
        else:
            await run_schedule(client, config.tasks, directory / "schedule.json", errors)
    except (errors.UnauthorizedError, errors.AuthKeyError, errors.AuthKeyNotFound):
        raise SetupError("Сессия Telegram недействительна. Требуется повторный вход через login.") from None
    except (errors.ApiIdInvalidError, errors.PhoneNumberInvalidError):
        raise SetupError("Telegram отклонил API ID, API hash или номер. Проверьте [telegram].") from None
    finally:
        await client.disconnect()


async def execute(command, config, directory):
    if command == "run":
        if not config.tasks:
            path = directory / "schedule.json"
            if path.exists():
                schedule, available_at = read_schedule(path, config.tasks)
                save_schedule(path, config.tasks, schedule, available_at)
            LOG.info("В конфиге нет активных задач.")
            return
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    await telegram_command(command, config, directory)


def main():
    parser = argparse.ArgumentParser(description="Периодическая отправка сообщений через Telegram.")
    parser.add_argument("--config", default=DEFAULT_CONFIG, type=Path, help="путь к TOML-конфигу")
    parser.add_argument("command", choices=("check", "login", "chats", "run"))
    args = parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)
    config_path = args.config.resolve()

    try:
        try:
            config = load_config(config_path)
        except FileNotFoundError:
            raise SetupError(f"Создайте {config_path} по образцу config.example.toml.") from None
        if args.command == "check":
            print(f"Конфиг принят. Активных задач: {len(config.tasks)}.")
        else:
            state_name = ".tg-message-task" if config_path.name == "config.toml" else f".{config_path.name}.tg-message-task"
            directory = config_path.with_name(state_name)
            with lock_session(directory):
                asyncio.run(execute(args.command, config, directory))
    except (SetupError, tomllib.TOMLDecodeError) as exc:
        LOG.error("%s", exc)
        return 2
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    except Exception as exc:
        LOG.error("Команда %s завершилась ошибкой (%s).", args.command, type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
