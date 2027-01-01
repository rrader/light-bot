# EcoFlow Smart Plug Sidecar (`ecoflow-sidecar`)

Сайдкар-монітор для `light-bot`, який відстежує наявність електроживлення через зовнішній Google Apps Script endpoint Єгора (що читає статус **EcoFlow Smart Plug** через офіційний EcoFlow API).

## Сувора заборона керування станом розетки

- **КАТЕГОРИЧНО ЗАБОРОНЕНО перемикати (вмикати, вимикати, перезавантажувати чи змінювати конфігурацію) цієї розетки** — як у коді, так і через ручні або агентські API-виклики чи CLI.
- **ЛИШЕ ПЕРЕВІРЯТИ статус (`on` / `off` / `unknown`)** через `GET` на `ECOFLOW_STATUS_URL`.
- Пристрій належить іншій людині та може живити чуже обладнання — будь-які write-команди до EcoFlow API у цьому модулі заборонені.

## Як працює

- Скрипт `ecoflow_plug_monitor.py` використовує лише стандартну бібліотеку Python 3 (без зовнішніх залежностей).
- Періодично (раз на 60 секунд) виконує `GET` на `ECOFLOW_STATUS_URL` з автоматичним переходом за HTTP-редиректами Google Apps Script.
- Очікує JSON формату `{"status": "on" | "off" | "unknown", "telemetry_timestamp": "..."}`:
  - `on` — світло є;
  - `off` — світла немає;
  - `unknown` — EcoFlow не відповів; сайдкар зберігає попередній стан і не надсилає оновлення в `light-bot`.
- Надсилає `POST` на `LIGHT_BOT_URL` (у Docker-стеку: `http://light-bot:5000/power-status`) з `location="home"`, `source="Розетка"`, `telemetry_timestamp` та `event_timestamp` (із поля `timestamp`, коли фактично змінився стан).
- Якщо `ECOFLOW_STATUS_URL` або `API_TOKEN` не задано, контейнер переходить у режим очікування (idle sleep) без падінь і рестартів.

## Змінні середовища

- `ECOFLOW_STATUS_URL` — URL Google Apps Script (`.../exec`), що повертає JSON зі статусом розетки.
- `API_TOKEN` — Bearer-токен `light-bot`.
- `LIGHT_BOT_LOCATION` (за замовчуванням `home`), `LIGHT_BOT_SOURCE` (за замовчуванням `Розетка`).
- `POLL_INTERVAL_SECONDS` (за замовчуванням `60`), `OFFLINE_DEBOUNCE_COUNT` (`1`), `ONLINE_DEBOUNCE_COUNT` (`1`).
