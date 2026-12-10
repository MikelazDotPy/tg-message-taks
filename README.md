# TG Message Task

Пользовательский сервис Linux для периодической отправки текстовых сообщений из вашего аккаунта Telegram. Все задачи и параметры аккаунта задаются в `config.toml`.

## Первый запуск

Нужны Python 3.11 или новее и пользовательский systemd. Выполняйте команды из папки проекта. Если `.venv` и `config.toml` уже подготовлены, переходите к редактированию конфига.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
install -m 600 config.example.toml config.toml
```

### Регистрация приложения Telegram

Откройте **API development tools** на [my.telegram.org](https://my.telegram.org/) (нужно, чтобы IP совпадал со страной номера [для +7 подойдет Казахстан]). Для запуска сервиса на своём компьютере заполните форму так.

| Поле | Что указать |
| --- | --- |
| App title | `TGMessageTask` |
| Short name | `TGMessageTask` |
| Platform | `Desktop` |
| URL | Можно оставить пустым |
| Description | `Scheduled messages from my Telegram account on Linux` |

Нажмите **Create application** и скопируйте полученные `api_id` и `api_hash` в секцию `[telegram]` файла `config.toml`. В поле `phone` укажите номер аккаунта с `+` и кодом страны. [Инструкция Telegram по получению API ID](https://core.telegram.org/api/obtaining_api_id)

При первом входе команда `login` запросит код Telegram и при необходимости пароль двухэтапной проверки. Сессия сохранится в `.tg-message-task/account.session`. Храните этот файл и `config.toml` у себя.

```bash
.venv/bin/python tg_message_task.py check
.venv/bin/python tg_message_task.py login
.venv/bin/python tg_message_task.py chats
```

`chats` покажет ID и названия диалогов. Копируйте ID целиком, со знаком минус, если он есть. После редактирования задач включите сервис. Команда регистрирует unit, запускает его и включает автозапуск с пользовательским сеансом systemd.

```bash
.venv/bin/python tg_message_task.py check
systemctl --user enable --now "$PWD/tg-message-task.service"
```

## Задачи

Для каждого сообщения добавьте секцию `[[tasks]]`. Две секции могут отправлять разные сообщения в один и тот же чат.

```toml
[[tasks]]
id = "reminder"
enabled = true
chat_id = -1001234567890
message = "Напоминаю про встречу."
every = "6h"
send_on_start = true
```

- `id` — уникальное имя задачи. Сохраните его при правках текста, чтобы сохранить срок ближайшей отправки.
- `chat_id` — числовой ID чата. `message` — обычный текст, в том числе многострочный TOML-текст в тройных кавычках.
- `every` — целое число с единицей `s`, `m`, `h` или `d`. Например, `45s`, `30m`, `6h` или `1d`.
- `send_on_start = true` ставит задачу на отправку сразу после подключения к Telegram при каждом запуске и перезапуске сервиса. Следующая попытка назначается через `every`.
- `enabled = false` отключает задачу. Если поле опущено, задача включена. Обе задачи из образца отключены.

По умолчанию `send_on_start = false`. Новая задача впервые отправится через свой интервал, а при перезапуске сохранит ближайший срок. Изменение `every` задаёт новый срок. Если срок прошёл, пока сервис был остановлен, сервис обработает задачу один раз и продолжит с заданным интервалом.

Планировщик спит до ближайшего срока. Временный лимит Telegram или медленный режим чата откладывает отправку, в том числе при `send_on_start = true`. При обычной ошибке сервис пишет событие в журнал и снова пробует в следующий интервал.

### Отправка в тему супергруппы

Укажите ID супергруппы в `chat_id` и добавьте `topic_id` в ту же секцию `[[tasks]]`. Для нескольких тем одной супергруппы создайте отдельную задачу на каждую тему с одинаковым `chat_id` и нужным `topic_id`.

В Telegram Desktop нажмите правой кнопкой на нужную тему и выберите **Копировать ссылку на тему**. Для ссылки вида `https://t.me/c/1234567890/42` укажите `chat_id = -1001234567890` и `topic_id = 42`. У публичной группы ссылка на тему выглядит как `https://t.me/имя_группы/42`. В этом случае возьмите числовой `chat_id` из команды `chats`. [Формат ссылок на темы](https://core.telegram.org/api/links#forum-topic-links)

Пример задачи, которая пишет в тему сразу при запуске и затем раз в пять часов.

```toml
[[tasks]]
id = "topic-reminder"
chat_id = -1001234567890
topic_id = 42
message = "Напоминаю про встречу."
every = "5h"
send_on_start = true
```

Для обычного чата пропустите `topic_id`. В супергруппе с темами отправка без этого поля идёт в **Общие**, туда же указывает `topic_id = 1`. [Документация Telegram о темах](https://core.telegram.org/api/forum#forum-topics)

## Управление

| Действие | Команда |
| --- | --- |
| Проверить конфиг | `.venv/bin/python tg_message_task.py check` |
| Применить правки конфига | `systemctl --user restart tg-message-task.service` |
| Временно остановить | `systemctl --user stop tg-message-task.service` |
| Возобновить | `systemctl --user start tg-message-task.service` |
| Остановить и убрать автозапуск | `systemctl --user disable --now tg-message-task.service` |
| Повторно включить автозапуск из папки проекта | `systemctl --user enable --now "$PWD/tg-message-task.service"` |
| Посмотреть статус | `systemctl --user status tg-message-task.service` |
| Смотреть журнал | `journalctl --user -u tg-message-task.service -f` |

Перед повторным входом или запуском `chats` остановите сервис, чтобы освободить файл сессии. Если Telegram отозвал сессию, сохраните старый `account.session` под другим именем в закрытой папке и выполните `login` заново. По умолчанию пользовательский systemd запускается при входе в Linux. При выключенном или спящем компьютере отправка откладывается.
