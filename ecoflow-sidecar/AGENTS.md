# EcoFlow Smart Plug Sidecar (`ecoflow-sidecar`)

Сайдкар-монітор для `light-bot`, який відстежує наявність електроживлення через зовнішній **EcoFlow Smart Plug** (наприклад, розшарений сусідом пристрій).

## Сувора заборона керування станом розетки

- **КАТЕГОРИЧНО ЗАБОРОНЕНО перемикати (вмикати, вимикати, перезавантажувати чи змінювати конфігурацію) цієї розетки** — як у коді, так і через ручні або агентські API-виклики чи CLI.
- **ЛИШЕ ПЕРЕВІРЯТИ, чи вона онлайн чи офлайн** (`GET /iot-open/sign/device/list`, поле `online`).
- Пристрій належить іншій людині та може живити чуже обладнання — будь-які write-команди до EcoFlow API у цьому модулі заборонені.

## Як працює

- Скрипт `ecoflow_plug_monitor.py` використовує лише стандартну бібліотеку Python 3 (без зовнішніх залежностей).
- Періодично опитує `GET /iot-open/sign/device/list` (EcoFlow Open API, `https://api-e.ecoflow.com`).
- Має debounce на вимкнення (`OFFLINE_DEBOUNCE_COUNT=3` послідовних `offline` перевірок при інтервалі `POLL_INTERVAL_SECONDS=60`). Помилки мережі чи таймаути попередній стан не скидають.
- Надсилає `POST` на `LIGHT_BOT_URL` (у Docker-стеку: `http://light-bot:5000/power-status`) з `location="home"` і `source` (за замовчуванням `"Yegor"`).
- Якщо хоча б одна з обов'язкових змінних (`ECOFLOW_ACCESS_KEY`, `ECOFLOW_SECRET_KEY`, `ECOFLOW_DEVICE_SN`, `API_TOKEN`) не задана, контейнер переходить у режим очікування (idle sleep) без падінь і рестартів.

## Змінні середовища

- `ECOFLOW_ACCESS_KEY`, `ECOFLOW_SECRET_KEY` — ключі EcoFlow Open API (`developer-eu.ecoflow.com`).
- `ECOFLOW_DEVICE_SN` — серійний номер цільової смарт-розетки (`--list` показує прив'язані пристрої).
- `API_TOKEN` — Bearer-токен `light-bot`.
- `LIGHT_BOT_LOCATION` (за замовчуванням `home`), `LIGHT_BOT_SOURCE` (за замовчуванням `Yegor`).
- `POLL_INTERVAL_SECONDS` (за замовчуванням `60`), `OFFLINE_DEBOUNCE_COUNT` (`3`), `ONLINE_DEBOUNCE_COUNT` (`1`).
