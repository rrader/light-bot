---
name: light-bot
description: >-
  Керує та діагностує сервіс моніторингу електропостачання та графіків відключень Light Bot (light.rmn.pp.ua): REST API, статус світла (Київ / Вінниця), графіки Yasno (Kyiv DSO 902) та ВОЕ, фонові воркери сповіщень у Telegram, інтеграцію з Home Assistant (вебхуки та REST сенсори), деплой на monica та динамічні черги (group_dynamic).
---

# Light Bot Skill

Цей скіл містить інженерні інструкції, архітектурний опис, регламент розгортання та правила діагностики для сервісу **Light Bot** — системи моніторингу наявності електроенергії, відстеження змін у графіках відключень Yasno / ВОЕ та сповіщень у Telegram і Home Assistant.

> [!IMPORTANT]
> **Публічний репозиторій**: Репозиторій `light-bot` є відкритим (open-source). Будь-які секрети (токени Telegram, API Bearer-токени, паролі, точні ідентифікатори приватних каналів, URL вебхуків Home Assistant) суворо заборонено комітити в репозиторій чи додавати до цього скіла. Усі облікові дані керуються виключно через локальні `.env` файли (додані до `.gitignore`) або зашифровані файли (`.enc`).

---

## 1. Архітектура та компоненти системи

Light Bot побудований за розподіленою клієнт-серверною моделлю:

```mermaid
flowchart TD
    subgraph Sources ["Джерела телеметрії (Watchdogs)"]
        HA_Rep["Київ: Home Assistant (Synology NAS)\n(вольтметр щитка + розетка бойлера)"]
        KN["Вінниця: Keenetic Duo\n(monitor_keenetic.sh)"]
    end

    subgraph ServerMonica ["Сервер monica (Docker / Caddy)"]
        Flask["Flask REST API (порт 5000)\nlight.rmn.pp.ua"]
        SQLite[("SQLite /data/light_bot.db\n(power_events + voltage_readings)")]
        MultiGroup["MultiGroupScheduleManager\n(фоновий воркер)"]
        TelegramBot["TelegramChannelBot"]
    end

    subgraph Providers ["ОСР та постачальники"]
        Yasno["Yasno Blackout API\n(Київ DSO 902, 60 черг)"]
        VOE["Вінницяобленерго / Svitlo Proxy"]
    end

    subgraph Consumers ["Споживачі даних"]
        HA["Home Assistant (Synology NAS)\nREST poller + Webhooks"]
        TGChannels["Telegram-канали\n(сповіщення та попередження)"]
        WebClients["Веб-клієнти / Публічне API\n(po2.kyiv.ua / Swagger UI)"]
    end

    HA_Rep -- "POST /power-status (before/after relay + voltage)" --> Flask
    KN -- "POST /power-status (Bearer legacy)" --> Flask
    Flask --> SQLite
    Flask -- "Миттєві Webhooks" --> HA
    MultiGroup -- "Опитування розкладів" --> Yasno
    MultiGroup -- "Опитування розкладів" --> VOE
    MultiGroup --> TelegramBot
    TelegramBot --> TGChannels
    HA -- "GET /power-status/{location}" --> Flask
    WebClients -- "GET /api/* (CORS)" --> Flask
```

### Джерела телеметрії та логіка станів реле:
Для локації Київ (`home`) моніторинг переведено на Home Assistant:
- **`before_relay` (до реле):** Zigbee-вольтметр щитка (`sensor.hallway_voltmetr_u_shchitku_napruga`). Фіксує наявність напруги на вході в квартиру та передає числове значення напруги (`voltage`).
- **`after_relay` (після реле):** Zigbee-розетка бойлера (`sensor.bathroom_boiler_napruga` / `switch.bathroom_boiler`). Фіксує наявність живлення після силового захисного реле квартири (Зубр тощо). Враховується таймаут 35 секунд на `last_reported`, оскільки Zigbee-пристрої не відвалюються в `unavailable` миттєво.
- **Таблиця станів на сервері:**
  | `before_relay` | `after_relay` | Резолв статусу | Опис та реакція |
  |---|---|---|---|
  | `true` | `true` | `on` | **Світло є** (мережа в нормі, споживачі живляться) |
  | `true` | `false` | `unstable` | **В мережі нестабільна напруга** (реле відімкнуло навантаження через стрибок або просідання) |
  | `false` | `true` | 400 error | **Неможливий стан** (відхиляється бекендом) |
  | `false` | `false` | `off` | **Світла нема** (повне знеструмлення мережі) |
- **Зворотна сумісність:** локації без розрізнення реле (наприклад, Вінниця) продовжують надсилати стандартне поле `status: "on"|"off"`.
- **Збереження телеметрії:** кожен запит із напругою та джерелом (`source: "ha"`) фіксується в таблиці `voltage_readings`, а зміни стану — у `power_events`.
- **Інваріант розрахунку тривалості (Effective Duration & Debounce):**
  - При знеструмленні Zigbee-пристрої оновлюються несинхронно: розетка бойлера (`after_relay`) відвалюється на ~20 секунд раніше за вольтметр щитка (`before_relay`), створюючи короткочасний транзитний стан `unstable`.
  - Цей стан придушується менеджером тривог (`UnstableAlertManager`, дебаунс 180 с), тому в Telegram не публікується.
  - Щоб Telegram-повідомлення `🔴 Світло зникло` або `🟢 Світло з'явилося` показувало реальний час, скільки світло було увімкнене/вимкнене (а не 19-20 секунд затримки Zigbee чи бліпу), функції `find_effective_power_on_timestamp` та `find_effective_power_off_timestamp` у `server.py` розмотують історію подій `power_events` назад повз транзитні сплески (`unstable` < 180 с).
  - Стан фактично надісланих у Telegram сповіщень фіксується у таблиці `location_notification_state`.
- **Багатоджерельний Any-ON кворум (`source_states` + Freshness TTL):**
  - Мета моніторингу `home` — показувати наявність світла **в будинку загалом**, а не лише в одній квартирі.
  - Кожне джерело (`ha`, `Yegor`, тощо) зберігає свій останній стан у таблиці SQLite `source_states` (`(location, source)`), захищеній per-location `threading.Lock` у `_handle_power_status_update`.
  - Старі/позапорядкові запити з `telemetry_timestamp` меншим за вже збережений для цього `(location, source)` ігноруються (`ignored_stale: true`).
  - Свіжими вважаються джерела з `updated_at` не старіше `SOURCE_STALE_SECONDS` (за замовчуванням `300` с).
  - Агрегація по свіжих джерелах має пріоритет **`on > unstable > off`**: будинок вважається `on`, якщо хоча б одне живе джерело каже `on`, і переходить у `off` лише тоді, коли **всі** живі джерела кажуть `off`.

### Основні сервіси та файли
- **Точка входу**: `main.py` — запускає веб-сервер Flask та фоновий планувальник розкладів.
- **REST API & Swagger**: `src/light_bot/core/api_blueprint.py` — публічне API, Swagger UI (`/api/docs`), специфікація OpenAPI 3.1 (`/api/openapi.json`) та `llms.txt`.
- **Сервер обробки статусів**: `src/light_bot/core/server.py` — ендпоінти прийому телеметрії від роутерів (`/power-status`), перевірка автентифікації та відправка вебхуків у Home Assistant.
- **Менеджер графіків**: `src/light_bot/services/multi_group_schedule_manager.py` — координатор per-group сендерів, відстеження змін у розкладах, попередження за 30 хв до відключення.
- **Клієнти постачальників**:
  - `src/light_bot/api/yasno/` — клієнт Yasno Blackout API (Київ DSO 902).
  - `src/light_bot/api/voe/` — клієнт Вінницяобленерго (VOE).
  - `src/light_bot/api/composite_client.py` — агрегація розкладів між різними провайдерами та містами.
- **Моделі конфігурацій**: `src/light_bot/models/group_config.py` — валідація, безпечні суфікси файлів та підтримка `group_dynamic`.

---

## 2. Публічне REST API (`https://light.rmn.pp.ua`)

Усі GET-ендпоінти у просторі `/api/` є публічними, підтримують CORS (зокрема для `po2.kyiv.ua`) і не вимагають токена авторизації.

| Метод | Ендпоінт | Опис |
|---|---|---|
| `GET` | `/health` | Базова перевірка працездатності контейнера |
| `GET` | `/api/docs` | Інтерактивний Swagger UI |
| `GET` | `/api/openapi.json` | Повна специфікація OpenAPI 3.1 |
| `GET` | `/api/llms.txt` | Машиночитний маніфест API для AI-агентів |
| `GET` | `/api/power-status` | Поточний стан електромережі за замовчуванням (Київ / home) |
| `GET` | `/api/power-status/<location_id>` | Стан електромережі для локації (`home` або `vinnytsia`) |
| `GET` | `/api/locations` | Список усіх активних локацій з їхнім статусом та часом |
| `GET` | `/api/events?limit=50&location=home` | Історія переходів (увімкнено/вимкнено) та тривалість |
| `GET` | `/api/history?days=30` | Добова агрегована статистика (тривалість відключень у секундах) |
| `GET` | `/api/stats` | Метрики доступності електроенергії (uptime %) |
| `GET` | `/api/schedule` | Актуальний графік відключень на сьогодні та завтра |
| `POST` | `/power-status` | Прийом статусу від роутерів (`Authorization: Bearer <TOKEN>`) |

### Nursery radiator Mini App

- Батарея — окремий режим Mini App, відкривається кнопкою з каналу через Telegram deep link із `startapp=radiator`. Він має показувати лише батарейний екран; звичайний `/app/home` залишається сторінкою електрики. Публічні вебмаршрути `/radiator` та `/app/radiator` також повинні відкривати саме батарейний режим.
- Клієнт вмикає режим за `Telegram.WebApp.initDataUnsafe.start_param === 'radiator'`, ховає електричний dashboard до запуску основного JS і не завантажує його дані. Кнопки історії Home Assistant мають використовувати deep link Mini App `https://t.me/<bot_username>/<app_short_name>?startapp=radiator`; не додавати дані батареї на сторінку електропостачання.
- `/api/nursery-radiator` — серверний proxy до Home Assistant з allowlist сутностей (температура батареї, стан опалення, тренд, виміри напруги поза допустимим діапазоном). HA token зберігається тільки на сервері в `.env`; клієнту не віддавати токен чи сирі звичайні виміри напруги. Дозволені часові межі перевіряються бекендом (до 48 годин). При недоступності HA або Recorder повертати 503; Mini App має показати зрозумілий стан недоступності.
- Графік у Telegram-повідомленнях надсилається як PNG-фото. Його можна генерувати з SVG через `resvg_py`; не надсилати SVG документом, інакше Telegram покаже вкладений файл. У Mini App графік залишається вбудованим SVG для зміни розміру без втрати чіткості.
- Макет Mini App орієнтований на вузький екран телефона: viewBox `560 × 720`, відносно великі підписи та легенда, небагато часових міток. При зміні внутрішнього SVG перевіряти також зовнішній `viewBox` і CSS `width: 100%; height: auto`; застаріла рамка з широкого графіка робить підписи фактично дрібними, навіть якщо всередині додано компактний макет.
- Період історії можна задавати початком і кінцем; навігація попередній/наступний період не повинна перевищувати серверний ліміт. Графік повторює зміст Telegram-картинки: температуру батареї, опалення як фон, тренд охолодження штрихуванням лише там, де він не збігається з `off`, доступність електрики та вертикальні інтервали виходу напруги за 207–253 В із підписаним екстремумом. Температура кімнати та окрема крива нормальної напруги не показуються.
- Автооновлення батарейної сторінки раз на хвилину має зберігати вибрані користувачем `start`/`end`, а не повертати до автоматичного поточного періоду. Позначати режим ручного діапазону окремим станом клієнта; після першого застосування та навігації передавати ці межі в API. Нумерувати асинхронні запити й ігнорувати застарілі відповіді, щоб повільний попередній запит не перезаписав новий діапазон.

---

## 3. Специфіка графіків Yasno та система 60 черг у Києві

### Як організовані групи в Yasno
1. **API розкладу**:
   ```text
   GET https://app.yasno.ua/api/blackout-service/public/shutdowns/regions/25/dsos/902/planned-outages
   ```
   У відповіді повертається JSON-словник рівно на **60 черг**: від `'1.1'` до `'60.1'`.
   Формат ключа: `N.1`, де $N \in [1..60]$ — номер черги, а `.1` — це підчерга 1.

2. **Визначення групи за адресою будинку**:
   - Пошук вулиці:
     ```text
     GET https://app.yasno.ua/api/blackout-service/public/shutdowns/addresses/v2/streets?regionId=25&dsoId=902&query=<НАЗВА>
     ```
   - Пошук будинку:
     ```text
     GET https://app.yasno.ua/api/blackout-service/public/shutdowns/addresses/v2/houses?regionId=25&cityId=&streetId=<STREET_ID>&dsoId=902&query=<НОМЕР>
     ```
   - Отримання групи:
     ```text
     GET https://app.yasno.ua/api/blackout-service/public/shutdowns/addresses/v2/group?regionId=25&dsoId=902&streetId=<STREET_ID>&houseId=<HOUSE_ID>
     ```
     Повертає: `{"group": 53, "subgroup": 1}`.

3. **Статичне vs Динамічне налаштування в Light Bot**:
   - **Статичне**: в змінній `YASNO_GROUPS` задається конкретний рядок:
     ```json
     {"id": "home", "group": "53.1", "city": "kiev", "channel": "@my_channel"}
     ```
   - **Динамічне (`group_dynamic`)**: бот сам періодично опитує адресу Yasno:
     ```json
     {"id": "home", "group_dynamic": "https://app.yasno.ua/api/blackout-service/public/shutdowns/addresses/v2/group?regionId=25&streetId=175&houseId=7999&dsoId=902", "city": "kiev"}
     ```
     Бот резолвить `{"group": 53, "subgroup": 1}` у `"53.1"` і оновлює моніторинг без перезапуску.
     Інтервал резолву: `GROUP_RESOLUTION_INTERVAL=21600` (за замовчуванням кожні 6 годин).

4. **Актуальна черга для `home` (Воскресенська 2В) та сусідні будинки:**
   - Станом на грудень 2026 адреса `вул. Воскресенська, 2В` (`houseId=9244`) належить до черги **`54.1`**.
   - До цієї самої черги `54.1` у Yasno належать сусідні будинки `12Б`, `12В`, `12Г`, `14Б`, `18`, `18А`, `18Б` по вул. Воскресенській.
   - Як зовнішній орієнтир по черзі `54.1` (коли домашній інтернет/ДБЖ недоступні) в Telegram працює канал `@elight_voskresenska_18_18a_18b` *(під час екстрених відключень фактичний час перемикання між будинками однієї черги може відрізнятися)*.

### Внутрішні технічні сповіщення

`OperationalAlertMonitor` у `src/light_bot/services/operational_alerts.py` надсилає алерти в той самий канал, що й моніторинг Yasno-адреси (`YASNO_ADDRESS_GROUP_ALERT_CHAT_ID`):
- помилки отримання графіків або відсутня налаштована група після 3 перевірок поспіль; окреме повідомлення надходить після відновлення;
- помилки API визначення групи адреси після 3 перевірок; повідомлення про відновлення надходить при наступній успішній відповіді;
- відсутність телеметрії `home` від Home Assistant понад 10 хвилин та відновлення;
- щонайменше 3 послідовні помилки відправлення в Telegram з підсумковим повідомленням після відновлення доставки. Поки Telegram недоступний, цей канал не може отримати сам алерт про Telegram; факт втрат фіксується в логах.

`ScheduleService` запускає перевірку телеметрії щохвилини, а графік перевіряє у штатному циклі. `MonitoredTelegramBot` — proxy навколо `telegram.Bot`: не присвоювати monkey patch методам PTB, бо його `Bot` використовує `__slots__` і забороняє такі зміни.

---

## 4. Інтеграція з Home Assistant (Zero-Latency Webhooks)

Для усунення затримок опитування Home Assistant інтегрований у два способи:
1. **Миттєві Webhooks при зміні стану**:
   При переході світла `on` $\leftrightarrow$ `off` сервер надсилає POST на захищений вебхук Home Assistant:
   - `HA_WEBHOOK_URL_KYIV` — вебхук для Києва.
   - `HA_WEBHOOK_URL_VINNYTSIA` — вебхук для Вінниці.
   > [!WARNING]
   > **Правило ізоляції вебхуків**: Кожна локація зобов'язана мати свій унікальний webhook ID. Заборонено спрямовувати декілька локацій на один вебхук, щоб уникнути взаємного затирання стану в Home Assistant.

2. **Резервний REST Poller у Home Assistant**:
   HA періодично опитує `https://light.rmn.pp.ua/power-status/home` сенсором `binary_sensor.svitlo_v_oseli_light_bot` (клас `power`).

---

## 5. Розгортання та експлуатація на VPS `monica`

Light Bot розгорнутий на VPS `monica` у складі загального Docker Compose стека `/root/services`:

```bash
# Перехід до каталогу сервісів
cd /root/services

# Збірка та перезапуск контейнера light-bot
docker compose --profile prod-public up -d --build light-bot

# Перегляд логів
docker logs light-bot --tail 100 -f
```

### Критичні правила розгортання:
1. **Мережа `services_default`**: Контейнер `light-bot` повинен бути підключений до спільної мережі Docker Compose, щоб Caddy міг проксіювати запити з `https://light.rmn.pp.ua` на внутрішній порт `light-bot:5000`.
2. **Томи даних (Data Mount)**: Обов'язково монтується `/root/services/light-bot/data:/data`. Там зберігаються база `light_bot.db`, хеш-файли розкладів та watchdog-файли. Без цього при перезапуску втрачається історія та виникає спам повторними сповіщеннями в Telegram.
3. **Заборона ізольованого запуску**: Ніколи не виконувати `docker compose up -d` виключно всередині `/root/services/light-bot/` без контексту кореневого compose — це створить відокремлену мережу `light-bot_default`, що призведе до `502 Bad Gateway` у Caddy.
4. **EcoFlow Smart Plug Sidecar (`ecoflow-sidecar/`):** Контейнер `light-bot-ecoflow-sidecar` (монтує `/root/services/light-bot/ecoflow-sidecar:/app/ecoflow-sidecar:ro`, запускає `ecoflow_plug_monitor.py`) для резервного моніторингу через Google Apps Script endpoint Єгора (`ECOFLOW_STATUS_URL`, `source="Yegor"`). Опитує URL раз на `60` с з переходом за редиректами, очікує JSON `{"status": "on" | "off" | "unknown", "telemetry_timestamp": "..."}`, при `unknown` зберігає попередній стан без POST, передає `telemetry_timestamp` у `/power-status` і використовує `OFFLINE_DEBOUNCE_COUNT=10` (за замовчуванням) для фільтрації флапів. Якщо не задано `ECOFLOW_STATUS_URL` або `API_TOKEN`, працює вхолосту. **Сувора заборона:** лише перевіряти статус через `GET`, ніколи не перемикати стан розетки.

---

## 6. Тестування та діагностика

```bash
# Запуск юніт-тестів у репозиторії
PYTHONPATH=src python3 -m pytest tests/ -v

# Тестування публічного API blueprint та Swagger
pytest tests/test_api_blueprint.py -v

# Перевірка живого стану через CLI
curl -s https://light.rmn.pp.ua/api/power-status | jq .

# Перевірка підключених локацій
curl -s https://light.rmn.pp.ua/api/locations | jq .
```
