# SmartDelivery

Вебзастосунок агрегатора локальної доставки їжі та товарів (ресторани, магазини, аптеки) із розділенням ролей (**клієнт**, **партнер**, **кур'єр**, **адміністратор**), суворою машиною станів замовлення (15 переходів), конкурентостійкою чергою кур'єрів та незмінним фінансовим журналом.

---

## 1. Технологічний стек та архітектура

### Технологічний стек
- **Backend:** Python 3.12+, Django 5.2 LTS, драйвер БД `psycopg[binary]` (версія 3).
- **База даних:** PostgreSQL 15+ (у `docker-compose.yml` — `postgres:16-alpine`). SQLite заборонено на рівні конфігурації навіть для тестів (`settings.py` піднімає `ImproperlyConfigured`).
- **Frontend:** серверні шаблони Django (HTML5), Bootstrap 5 (адаптивна верстка від `360px`), чистий JavaScript + Leaflet (тайли OpenStreetMap).
- **Оновлення статусів:** легкі JSON polling-ендпоінти з інтервалом до 5 секунд (без WebSocket, SSE, Redis чи Celery).
- **WSGI-сервери:** Waitress (Windows) та Gunicorn (Linux/macOS).
- **Часова зона:** збереження міток у UTC (`USE_TZ = True`), відображення та перевірка графіків роботи (включно з нічними змінами типу `18:00–02:00` та `24/7`) у `Europe/Kyiv`.

### Архітектура (модульний моноліт)
- `core` — singleton-налаштування `PlatformSettings`, грошові утиліти (`Decimal` / `ROUND_HALF_UP`), формула гаверсинуса (`core.geo`), `Europe/Kyiv` (`core.timeutils`), RBAC-декоратори, кастомні винятки, обробники 403/404/500 та management-команда `seed_demo_data`.
- `accounts` — кастомна модель `User` (вхід за email, PBKDF2-SHA256), `ClientProfile`, `CourierProfile`, реєстрація, верифікація партнерів і кур'єрів.
- `catalog` — категорії, заклади (`Venue`), 7-денні графіки (`WorkingHours`), розділи/позиції меню, групи модифікаторів (`single`/`multiple`), стоп-лист, пошук і сортування за відстанню.
- `orders` — серверний кошик у БД (`Cart*`), ідемпотентне оформлення зі знімками (`Order*`, `checkout_token`, `GeneratedField`), єдиний FSM-рушій (`orders/services.py`, 15 переходів + журнал `OrderStatusTransition`), позначка `ready_at` та команда `process_order_timeouts`.
- `courier` — self-dispatch черга кур'єрів, атомарне прийняття замовлення (умовний `UPDATE` + частковий унікальний індекс `orders_order_one_active_per_courier` у PostgreSQL), виконання доставки.
- `finance` — незмінні `OrderSettlement` та журнал проводок `LedgerEntry` (захист на рівні ORM та PostgreSQL-тригерів, корекції лише сторно), облік готівки й ліміту, виплати, взаємозалік, `ClientDebt` (блокування нових замовлень до погашення/списання) та захищена сторінка зведених показників `/admin/finance/summary/`.

> **Архітектурний інваріант:** views, JSON-ендпоінти, Django Admin та `process_order_timeouts` не змінюють `Order.status` і не створюють фінансові записи напряму — усі бізнес-дії виконуються виключно через сервісний шар (`services.py`) у межах `transaction.atomic()`.

### Технічна документація
- [Схема бази даних і моделі (PostgreSQL 15+)](docs/02_DB_SCHEMA.md)
- [Машина станів замовлення (FSM) та фінансова модель](docs/03_FSM_AND_FINANCE.md)

---

## 2. Покрокове розгортання

### Попередні вимоги
- Python 3.12+
- Docker Desktop / Docker Engine із плагіном `docker compose` (або локальний PostgreSQL 15+)
- Git

### 2.1 Windows (PowerShell)

```powershell
# 1. Створити та активувати віртуальне середовище
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Встановити залежності
python -m pip install --upgrade pip
pip install -r requirements.txt

# 3. Створити файл .env на основі шаблону (за потреби змінити SECRET_KEY та паролі)
Copy-Item .env.example .env

# 4. Запустити PostgreSQL 16 у Docker
docker compose up -d

# 5. Застосувати міграції БД (таблиці, CHECK/UNIQUE обмеження, індекси та SQL-тригери)
python manage.py migrate

# 6. (Опціонально) Створити власного суперкористувача
python manage.py createsuperuser

# 7. Наповнити демонстраційними даними (Київ; команда ідемпотентна)
python manage.py seed_demo_data

# 8. Запустити сервер розробки
python manage.py runserver
```

### 2.2 Linux / macOS (Bash/Zsh)

```bash
# 1. Створити та активувати віртуальне середовище
python3 -m venv .venv
source .venv/bin/activate

# 2. Встановити залежності
python -m pip install --upgrade pip
pip install -r requirements.txt

# 3. Створити файл .env на основі шаблону
cp .env.example .env

# 4. Запустити PostgreSQL 16 у Docker
docker compose up -d

# 5. Застосувати міграції БД
python manage.py migrate

# 6. (Опціонально) Створити власного суперкористувача
python manage.py createsuperuser

# 7. Наповнити демонстраційними даними (ідемпотентно)
python manage.py seed_demo_data

# 8. Запустити сервер розробки
python manage.py runserver
```

Після запуску:
- Клієнтський каталог: `http://127.0.0.1:8000/`
- Панель адміністратора: `http://127.0.0.1:8000/admin/`
- Зведені фінансові показники платформи (адмін): `http://127.0.0.1:8000/admin/finance/summary/`

---

## 3. Демонстраційні облікові записи (`seed_demo_data`)

Команда `python manage.py seed_demo_data` ідемпотентно створює масштабний реалістичний набір даних по Києву: **8 категорій**, **22 заклади** по 12 районах міста (денні, нічні `18:00–02:00`, цілодобові `24/7`, 2 на паузі, 3 неверифіковані, 5 з індивідуальною комісією `9.5%–13.5%`, меню з модифікаторами та стоп-листами), **14 кур'єрів** (онлайн/офлайн, неверифіковані, із готівкою на руках і досягнутим лімітом), **18 клієнтів**, **50+ замовлень** в усіх 7 статусах, повний фінансовий цикл (виплати, інкасація, взаємозалік, сторно, відкриті/погашені/списані борги), відгуки, фідбек, тікети підтримки та фінансові заявки. Якщо ви пропустили `createsuperuser`, буде створено демо-адміністратора `admin@smartdelivery.local`; інакше існуючий адміністратор зберігається без створення дублів. Повторний запуск команди безпечний і не створює дублів.

| Роль | Email | Пароль | Опис стану після `seed_demo_data` |
|---|---|---|---|
| **Адміністратор** | `admin@smartdelivery.local` | `AdminPass123!` | Повний доступ до `/admin/` та `/admin/finance/summary/` (єдиний адміністратор) |
| **Партнер (вериф., 24/7)** | `partner.pizza@smartdelivery.local` | `PartnerPass123!` | «Піца Неаполь 24/7» (Хрещатик, комісія 15%, модифікатори, стоп-лист, виплата+сторно, заявка на виплату) |
| **Партнер (вериф., нічний)** | `partner.wok@smartdelivery.local` | `PartnerPass123!` | «Нічний Вок & Рамен» (Поділ, нічна зміна `18:00–02:00`, індивідуальна комісія `12%`) |
| **Партнер (вериф., маркет)** | `partner.market@smartdelivery.local` | `PartnerPass123!` | «Свіжий Маркет 24/7» (КПІ, супермаркет, індивідуальна комісія `10%`) |
| **Партнер (вериф., аптека)** | `partner.pharmacy@smartdelivery.local` | `PartnerPass123!` | «Аптека Здоров'я 24/7» (Бессарабка, аптека, комісія 15%) |
| **Партнер (вериф., пауза)** | `partner.flowers@smartdelivery.local` | `PartnerPass123!` | «Квіткова Майстерня «Флора»» — прийом замовлень тимчасово на паузі |
| **Партнер (невериф.)** | `partner.pending@smartdelivery.local` | `PartnerPass123!` | «Кав'ярня Ранкова» — очікує верифікації адміністратором (разом із ще 2 новими закладами) |
| **Кур'єр (вериф., вільний)** | `courier1@smartdelivery.local` | `CourierPass123!` | Дмитро Шевченко (велосипед, «Онлайн», готівка на руках, завершені доставки) |
| **Кур'єр (вериф., в дорозі)** | `courier2@smartdelivery.local` | `CourierPass123!` | Богдан Кравченко (скутер, «Онлайн», активне замовлення `in_delivery`) |
| **Кур'єр (ліміт готівки)** | `courier5@smartdelivery.local` | `CourierPass123!` | Олег Мороз (авто, «Онлайн», готівка на руках ≥ 2000 грн — готівкові замовлення заблоковані) |
| **Кур'єр (невериф.)** | `courier.pending@smartdelivery.local` | `CourierPass123!` | Артем Павленко (пішки) — очікує верифікації адміністратором |
| **Клієнт (без боргу)** | `client1@smartdelivery.local` | `ClientPass123!` | Олена Коваленко (КПІ), активні та доставлені замовлення, може оформляти нові |
| **Клієнт (із боргом)** | `client2@smartdelivery.local` | `ClientPass123!` | Максим Бондаренко (Золоті Ворота), відкритий борг + тікет оскарження |
| **Клієнт (погасив борг)** | `nadiia.klymenko@smartdelivery.local` | `ClientPass123!` | Надія Клименко (КПІ), погасила борг демо-карткою та оформила нове замовлення |
| **Клієнт (списаний борг)** | `ruslan.zaitsev@smartdelivery.local` | `ClientPass123!` | Руслан Зайцев (Позняки), ручне погашення та списання боргу адміністратором |

---

## 4. Налаштування регулярної обробки таймаутів (`process_order_timeouts`)

Команда `python manage.py process_order_timeouts` щохвилини перевіряє прострочені замовлення:
- `pending_partner` довше `partner_confirm_timeout_min` → перехід **T4** (`partner_timeout`);
- `processing` без кур'єра довше `courier_search_timeout_min` від `confirmed_at` → перехід **T8** (`courier_timeout`).

Команда використовує `SELECT ... FOR UPDATE SKIP LOCKED`, тому безпечна при перекритті запусків.

### Windows Task Scheduler (PowerShell)

Виконайте в PowerShell (підставте свій шлях до проєкту):

```powershell
$ProjectDir = "C:\path\to\smartdelivery"
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "manage.py process_order_timeouts" -WorkingDirectory $ProjectDir
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration (New-TimeSpan -Days 3650)
Register-ScheduledTask -TaskName "SmartDelivery_ProcessOrderTimeouts" -Action $Action -Trigger $Trigger -Description "Щохвилинна обробка таймаутів замовлень SmartDelivery"
```

### Linux / macOS (`cron`)

Відкрийте `crontab -e` та додайте рядок (підставте свій шлях до проєкту):

```cron
* * * * * cd /path/to/smartdelivery && /path/to/smartdelivery/.venv/bin/python manage.py process_order_timeouts >> /var/log/smartdelivery_timeouts.log 2>&1
```

---

## 5. Запуск у production-режимі

Перед запуском у production (Linux / Azure / Nginx) переконайтесь, що в `.env` задано:
- `DEBUG=False`
- надійний унікальний `SECRET_KEY` (щонайменше 50 випадкових символів)
- актуальний `ALLOWED_HOSTS` (наприклад, `127.0.0.1,localhost,delivery.example.com`)
- `CSRF_TRUSTED_ORIGINS` із повною HTTPS-схемою публічного домену (наприклад, `https://delivery.example.com`)
- при роботі за TLS-термінуючим проксі (Nginx, Azure App Service / Application Gateway) заголовок `X-Forwarded-Proto: https` розпізнається автоматично (`SECURE_PROXY_SSL_HEADER=HTTP_X_FORWARDED_PROTO,https` за замовчуванням при `DEBUG=False`); за потреби ввімкніть `SECURE_SSL_REDIRECT=True` та `SECURE_HSTS_SECONDS=31536000`
- для локального тестування production-сервера без HTTPS вкажіть `SESSION_COOKIE_SECURE=False` і `CSRF_COOKIE_SECURE=False`.

Зберіть статичні файли:

```bash
python manage.py collectstatic --noinput
```

### Windows — Waitress

```powershell
.\.venv\Scripts\python.exe -m waitress --host=127.0.0.1 --port=8000 smartdelivery.wsgi:application
```

### Linux / macOS — Gunicorn

```bash
./.venv/bin/gunicorn smartdelivery.wsgi:application --bind 0.0.0.0:8000 --workers 3 --timeout 60
```

> У production статичні файли (`STATIC_ROOT=staticfiles/`) і завантажені медіа (`MEDIA_ROOT=media/`) мають роздаватися зворотним проксі (наприклад, Nginx) поверх TLS.

---

## 6. Перевірки та запуск автотестів на PostgreSQL

Переконайтеся, що контейнер PostgreSQL запущено (`docker compose up -d`), після чого виконайте:

```bash
# Системні перевірки та перевірка відсутності нестворених міграцій
python manage.py check
python manage.py makemigrations --check --dry-run

# Повний набір автотестів (моделі, тригери, FSM, архітектурні інваріанти, конкурентність, фінанси, Admin, seed_demo_data та E2E)
python manage.py test --verbosity=2
```
