![Starvell Bot](https://raw.githubusercontent.com/exfador/exfador/fdb1a880080dd2e3558e6246f057c2256d9ee6ba/assets/cxh-starvell_api.png)

# Заказы и чаты Starvell в Telegram

**Установка**<br>
[<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-windows-2c0a.svg" alt="Windows" align="absmiddle">](#установка-на-windows) [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-ubuntu-i-debian-99ff.svg" alt="Ubuntu и Debian" align="absmiddle">](#установка-на-linux-ubuntu--debian) [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-docker-2bbd.svg" alt="Docker" align="absmiddle">](#docker)

Бот показывает продажи, чаты, отзывы и статистику Starvell в Telegram. Для просмотра данных подключите Seller API. Для работы с заказами и ответов покупателям доступен отдельный режим сессии.

**Настройка**<br>
[<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-konfiguratsiya-9656.svg" alt="Конфигурация" align="absmiddle">](#конфигурация) [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-plaginy-d849.svg" alt="Плагины" align="absmiddle">](#плагины) [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-podderzhka-79a6.svg" alt="Поддержка" align="absmiddle">](#контакты)

## Что изменилось в [версии 1.5](https://github.com/exfador/starvell_api/releases/tag/1.5)

- **Seller API.** Бот проверяет продажи и чаты каждые 45 секунд. Из списка можно открыть конкретный чат на Starvell. Доступны профиль, баланс, отзывы и статистика продаж.
- **Меню.** На первом экране восемь кнопок. «Назад» возвращает на предыдущий этап, а «Главное меню» открывает начальный экран. Бот запоминает, что пользователь прошёл приветствие.
- **Оформление.** Цветные кнопки и анимированные эмодзи доступны и получателям без Premium. Если Telegram отклоняет кастомные эмодзи, бот использует обычные.
- **Плагины и шаблоны.** Удаление требует подтверждения. Каталог плагинов открывается на [CoxerHub](https://coxerhub.com/).

## Для разработчиков

[<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-klient-starvell-api-2d72.svg" alt="Клиент Starvell API" align="absmiddle">](api/) получает данные площадки, а [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-bot-na-aiogram-3-1a81.svg" alt="бот на aiogram 3" align="absmiddle">](tg_bot_exfa/) отвечает за диалоги. Данные пользователей хранятся в SQLite в файле `tg_bot_exfa/bot.sqlite3`.

[<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/nav-testy-cc16.svg" alt="Тесты" align="absmiddle">](tests/) [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/nav-zavisimosti-0502.svg" alt="Зависимости" align="absmiddle">](requirements.txt) [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/nav-zapusk-bota-f6ce.svg" alt="Запуск бота" align="absmiddle">](run_bot.py)

## Возможности

**Режим Seller API** включается при заданной переменной окружения `STARVELL_API_KEY`. Встроенные функции только читают данные. Бот не отправляет сообщения покупателям, не меняет заказы и не выполняет автовыдачу. Ключ в Telegram вводить не нужно.

**Режим сессии** используется без ключа Seller API. Ниже перечислены функции этого режима.

- **Автобамп** — подъём объявлений по расписанию мониторинга
- **Заказы** — уведомления о новых продажах, открытие заказа в браузере, **возврат средств** из Telegram
- **Чаты Starvell** — уведомления о новых сообщениях от покупателей, **ответ текстом или фото**, быстрые **шаблоны** ответов, кнопка **«Прочитано»**; ответ из Telegram отмечает чат прочитанным
- **Realtime** — события Starvell по socket.io сразу запускают проверку чатов и заказов; опрос остаётся страховкой
- **Уведомления** — отдельные переключатели: авторизация на сайте, бамп, чаты, заказы
- **Автовыдача** — привязка товаров к выдаваемым кодам/контенту при продаже
- **Шаблоны сообщений** — сохранение и вставка заготовок при переписке; переменные `{chat_id}`, `{date}`, `{time}`
- **Приветствие** — настраиваемый текст и кулдаун для приветствия новым участникам (в конфиге)
- **Префикс / водяной знак** — префикс к исходящим сообщениям на Starvell (`WATERMARK_ON`, `WATERMARK_TEXT`)
- **Плагины** — загрузка Python-модулей из каталога `plugins/`, состояние в `storage/plugins/`, регистрация slash-команд
- **Статистика** — сводка по активности в боте
- **Безопасность доступа к боту** — пароль хранится как PBKDF2-SHA256, старые MD5-хеши автоматически мигрируют после успешного входа; до 5 попыток, блокировка на 24 ч
- **Служебные команды**: `/start`, `/restart` (перезапуск процесса), `/update` (проверка тегов на GitHub), `/logs` (ZIP архива папки `logs/`)
- **Языки интерфейса**: русский и английский
- **Проверка версии** — фоновый опрос и уведомление о доступных обновлениях (сверка с репозиторием на GitHub)

---

## Стек

| Компонент   | Версия / заметка        |
|------------|-------------------------|
| Python     | рекомендуется **3.11+** |
| aiogram    | 3.30                    |
| aiohttp    | ≥ 3.9                   |
| aiosqlite  | ≥ 0.19                  |
| pydantic   | 2.x                     |

Зависимости: `requirements.txt`.

---

## Конфигурация

Файл: **`config/osnova.json`** (создаётся при первом запуске частично автоматически).

Токен для `BOT_TOKEN` выдаёт [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-botfather-b52b.svg" alt="@BotFather" align="absmiddle">](https://t.me/botfather).

Основные поля:

| Поле | Описание |
|------|----------|
| `BOT_TOKEN` | токен Telegram-бота |
| `BOT_PASSWORD` / `BOT_PASSWORD_MD5` | пароль для входа в бот; открытый пароль сохраняется как PBKDF2-SHA256, старый MD5 автоматически мигрирует после входа |
| `SESSION_COOKIE` | cookie-сессия авторизованного аккаунта Starvell (как в браузере) |
| `DEFAULT_LANGUAGE` | `ru` или `en` |
| `DEBUG` | подробные логи |
| `WATERMARK_ON`, `WATERMARK_TEXT` | водяной знак к исходящим сообщениям |
| `WELCOME_*` | приветствие: вкл/выкл, текст, кулдаун в минутах |
| `CHAT_POLL_INTERVAL`, `ORDERS_POLL_INTERVAL` | интервалы опроса чатов и заказов в секундах (по умолчанию 5 и 10) |
| `BUMP_INTERVAL` | наибольшая пауза между поднятиями лотов в секундах (по умолчанию 1800, от 300 до 86400); если Starvell сообщает кулдаун, следующее поднятие выполняется сразу после его окончания |
| `REMOTE_ANNOUNCEMENTS_ENABLED` | объявления из GitHub Gist, по умолчанию выключены. Задайте `ANNOUNCEMENTS_GIST_ID` и `ANNOUNCEMENTS_OWNER_ID` в окружении и включите настройку |
| `REALTIME_ENABLED` | подключение к событиям Starvell по socket.io (по умолчанию `true`) |
| `REALTIME_POLL_INTERVAL` | интервал страховочного опроса в секундах, пока события приходят (по умолчанию 30); до первого события опрос идёт с обычными интервалами |
| `AUTO_READ_CHATS` | отмечать чат прочитанным на Starvell сразу после доставки уведомления (по умолчанию `false`) |

Переменные окружения для настройки бота — `BOT_TOKEN`, `BOT_PASSWORD`, `BOT_PASSWORD_MD5`, `AUTHOR_USERNAME`, `CHANNEL_URL`, `CHAT_URL`, `SESSION_COOKIE`.

Для режима чтения задайте `STARVELL_API_KEY` в окружении процесса до запуска. Docker Compose подхватывает ключ из окружения или локального файла `.env`. При обновлении сохраните резервную копию настроек и базы. Вводить куки в режиме чтения не требуется.

Бот запускается в одном экземпляре: второй процесс с теми же данными завершится сообщением `Bot is already running` (блокировка `bot.lock` в каталоге данных). Токен бота, сессия Starvell и пароль маскируются в консоли и в архиве `/logs`.

`STARVELL_DATA_DIR` переносит все изменяемые данные (конфиг, SQLite, плагины и логи) в отдельный каталог. Это удобно для Docker и systemd.

---

## Установка на Windows

1. Установите **Python 3.11** (или новее): [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-python-org-9f93.svg" alt="python.org" align="absmiddle">](https://www.python.org/downloads/)  
   При установке включите **Add Python to PATH**.

2. Один раз установите зависимости: запустите **`setup_bot.bat`**.

3. Запуск: **`start_bot.bat`** (в корне проекта выполняется `python run_bot.py`).

4. При первом запуске введите токен Telegram и пароль бота, при необходимости укажите данные входа Starvell, выберите язык. В разделе **Настройки** можно изменить пароль. В режиме сессии также доступны настройки сессии и токена.

---

## Установка на Linux (Ubuntu / Debian)

Скрипт создаёт отдельное виртуальное окружение и не изменяет системный Python:

```bash
wget -O setup_starvell.sh https://raw.githubusercontent.com/exfador/starvell_api/refs/heads/main/setup_starvell.sh
chmod +x setup_starvell.sh
./setup_starvell.sh
```

После установки запустите бота так, как указано в выводе скрипта (или из каталога проекта):

```bash
.venv/bin/python run_bot.py
```

По умолчанию проект устанавливается в `./starvell_api`. Путь и версию можно задать переменными `STARVELL_INSTALL_DIR` и `STARVELL_VERSION`.

## Docker

Все изменяемые данные сохраняются в каталоге `./data` на хосте:

```bash
mkdir -p data
docker compose run --rm starvell-bot
docker compose up -d --build
docker compose logs -f
```

Пример защищённого systemd unit находится в `deploy/starvell-bot.service`; он хранит runtime-данные в `/var/lib/starvell-bot`.

## Плагины

- Каталог по умолчанию: **`plugins/`** в корне проекта.
- Состояние (отключённые плагины): **`storage/plugins/state.json`**.
- Управление: пункт **«Плагины»** в главном меню бота.

## Live smoke test Starvell

Безопасная проверка чтения авторизации, лотов, чатов, сообщений, заказов и деталей предложения:

```bash
STARVELL_SESSION='...' STARVELL_SID='...' STARVELL_MY_GAMES='14' \
python -m scripts.live_smoke
```

Скрипт не отправляет сообщения, не делает возвраты и не изменяет предложения. Сессионные значения в отчёт не выводятся. Проверки `messages_list_v2` и `orders_list` подтверждают документированные методы Starvell, которые бот использует для истории чата и статистики; описание API — в [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/text-docs-starvell-api-md-e94e.svg" alt="docs/starvell-api.md" align="absmiddle">](docs/starvell-api.md).

---

## Ответственность

Использование бота должно соответствовать правилам **Starvell** и **Telegram**. Автор и сообщество не несут ответственности за действия пользователей и возможные ограничения со стороны платформ.

## Контакты

[<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/nav-chat-podderzhki-091e.svg" alt="Чат поддержки" align="absmiddle">](https://t.me/coxerhub_ch) [<img src="https://raw.githubusercontent.com/exfador/exfador/b1d9eb9efe112dee19326035ee62d0e062d17ce2/assets/buttons/nav-novosti-proekta-59be.svg" alt="Новости проекта" align="absmiddle">](https://t.me/coxerhub)
