# SmartDelivery — Машина станів замовлення та фінансова модель

> Нормативна специфікація для `orders/services.py`, `courier/services.py`, `finance/services.py`. Схема даних — [02_DB_SCHEMA.md](02_DB_SCHEMA.md). Таблиця переходів відтворює Таблицю 4.1 ТЗ без жодних додаткових переходів.

---

## 1. Статуси

| Значення в коді (`OrderStatus`) | Підпис UI | Фінальний | Активний для кур'єра | У черзі кур'єрів |
|---|---|---|---|---|
| `pending_partner` | Очікує підтвердження партнера | — | — | — |
| `processing` | В обробці | — | — | так, якщо `courier_id IS NULL` (завжди за CHECK) |
| `courier_assigned` | Кур'єр призначений | — | так | — |
| `in_delivery` | В дорозі | — | так | — |
| `delivered` | Доставлено | так | — | — |
| `cancelled` | Скасовано | так | — | — |
| `delivery_failed` | Не вдалось доставити | так | — | — |

Позначка готовності — не статус, а атрибут `ready_at` («Готується» при `NULL` / «Готове до видачі» при значенні).

```mermaid
stateDiagram-v2
    [*] --> pending_partner : checkout
    pending_partner --> processing : T1 partner confirm
    pending_partner --> cancelled : T2 partner reject, T3 client, T4 system timeout, T5 admin
    processing --> courier_assigned : T6 courier atomic accept
    processing --> cancelled : T7 partner, T8 system timeout, T9 admin
    courier_assigned --> processing : T10 courier refuse or admin remove
    courier_assigned --> in_delivery : T11 courier pickup, requires ready_at
    courier_assigned --> cancelled : T12 partner or admin
    in_delivery --> delivered : T13 courier, settlement
    in_delivery --> delivery_failed : T14 courier, settlement, cash debt
    in_delivery --> cancelled : T15 admin, no settlement
    delivered --> [*]
    cancelled --> [*]
    delivery_failed --> [*]
```

---

## 2. Таблиця 15 допустимих переходів

Позначення: `now` — `django.utils.timezone.now()` всередині транзакції; «лог» — рядок `OrderStatusTransition(code, from_status, to_status, actor_role, actor, courier, reason_code, reason_text)`; «закриття» — `closed_at = now`, `closed_by_role`, `closed_by` (`NULL` для системи); «оплата: картка → refunded» означає `payment_status = 'refunded'` для `payment_method = 'card'`, для готівки статус оплати не змінюється (`pending`).

| № | `Transition` | З → У | Ініціатор (`ActorRole`) | Сервісна функція | Передумови (guards) | Побічні ефекти |
|---|---|---|---|---|---|---|
| 1 | `PARTNER_CONFIRM` | `pending_partner` → `processing` | `partner` | `orders.services.confirm_order(order_id, user)` | користувач — власник закладу замовлення, `is_active`, `is_verified`; таймаут підтвердження не минув (інакше T4 **комітиться в окремому `transaction.atomic()`**, і лише **після виходу з транзакції** піднімається `OrderUnavailable`, щоб виняток не відкотив T4) | `confirmed_at = now`; замовлення з'являється в черзі кур'єрів; лог |
| 2 | `PARTNER_REJECT` | `pending_partner` → `cancelled` | `partner` | `orders.services.reject_order(order_id, user, reason_text)` | власник закладу; **причина обов'язкова** | закриття; `outcome_reason_code = partner_rejected`, `outcome_reason_text`; оплата: картка → `refunded`; лог |
| 3 | `CLIENT_CANCEL` | `pending_partner` → `cancelled` | `client` | `orders.services.cancel_order_by_client(order_id, user, reason_text="")` | користувач — клієнт замовлення; причина необов'язкова | закриття; `client_cancelled`; оплата: картка → `refunded`; лог |
| 4 | `PARTNER_TIMEOUT` | `pending_partner` → `cancelled` | `system` | `orders.services.expire_order_if_overdue(order_id)` | `now >= created_at + partner_confirm_timeout_min` | закриття (`closed_by = NULL`); `partner_timeout` («заклад не підтвердив замовлення»); оплата: картка → `refunded`; лог (`actor = NULL`) |
| 5 | `ADMIN_CANCEL_PENDING` | `pending_partner` → `cancelled` | `admin` | `orders.services.admin_cancel_order(order_id, user, reason_text)` | `role = admin`; **причина обов'язкова** | закриття; `admin_cancelled`; оплата: картка → `refunded`; лог |
| 6 | `COURIER_ACCEPT` | `processing` → `courier_assigned` | `courier` | `courier.services.accept_order(order_id, user)` → `orders.services.assign_courier_atomic(...)` | `CourierProfile FOR UPDATE`; кур'єр `is_active`, `is_verified`, `is_online`; немає активного замовлення; для `cash`: `cash_on_hand < courier_cash_limit`; **атомарний умовний `UPDATE`** (див. §3) | `courier_id`, `courier_assigned_at = now`; замовлення зникає з черги інших; лог (`courier` = новий кур'єр) |
| 7 | `PARTNER_CANCEL_PROCESSING` | `processing` → `cancelled` | `partner` | `orders.services.cancel_order_by_partner(order_id, user, reason_text)` | власник закладу; **причина обов'язкова** | закриття; `partner_cancelled`; оплата: картка → `refunded`; лог |
| 8 | `COURIER_SEARCH_TIMEOUT` | `processing` → `cancelled` | `system` | `orders.services.expire_order_if_overdue(order_id)` | `courier_id IS NULL` і `now >= confirmed_at + courier_search_timeout_min` | закриття; `courier_timeout` («кур'єра не знайдено»); оплата: картка → `refunded`; лог |
| 9 | `ADMIN_CANCEL_PROCESSING` | `processing` → `cancelled` | `admin` | `orders.services.admin_cancel_order(...)` | **причина обов'язкова** | закриття; `admin_cancelled`; оплата: картка → `refunded`; лог |
| 10 | `COURIER_RELEASE` | `courier_assigned` → `processing` | `courier` або `admin` | `courier.services.refuse_order(order_id, user, reason_text)` / `orders.services.admin_remove_courier(order_id, user, reason_text)` → `orders.services.release_courier(...)` | кур'єр — виконавець цього замовлення (для `courier`) або `role = admin`; **причина обов'язкова** | `courier_id = NULL`, `courier_assigned_at = NULL`; **`ready_at` зберігається**; `confirmed_at` не змінюється; замовлення повертається в чергу; лог з `courier` = **попередній** кур'єр, `reason_code = courier_refused` / `admin_removed_courier` |
| 11 | `COURIER_PICKUP` | `courier_assigned` → `in_delivery` | `courier` | `courier.services.pickup_order(order_id, user)` | виконавець замовлення; **`ready_at IS NOT NULL`** | `picked_up_at = now`; лог |
| 12 | `CANCEL_BEFORE_PICKUP` | `courier_assigned` → `cancelled` | `partner` або `admin` | `orders.services.cancel_order_by_partner(...)` / `admin_cancel_order(...)` | **причина обов'язкова** | закриття; `partner_cancelled` / `admin_cancelled`; `courier_id = NULL`, `courier_assigned_at = NULL` (кур'єр звільняється); оплата: картка → `refunded`; лог з попереднім кур'єром |
| 13 | `COURIER_DELIVER` | `in_delivery` → `delivered` | `courier` | `courier.services.deliver_order(order_id, user, cash_received: bool)` | виконавець; для `cash` — **`cash_received is True`** (підтвердження отримання коштів) | закриття; оплата: готівка `pending → paid` (картка лишається `paid`); **`finance.services.settle_order(order, actor)`**: `OrderSettlement` + проводки (§6.2); кур'єр звільняється; лог |
| 14 | `COURIER_DELIVERY_FAILED` | `in_delivery` → `delivery_failed` | `courier` | `courier.services.fail_delivery(order_id, user, reason_code, reason_text)` | виконавець; `reason_code ∈ {client_unreachable, client_refused, wrong_address, other}`; для `other` коментар обов'язковий | закриття; `settle_order` (нарахування партнеру й кур'єру, **без** готівки); для `cash`: оплата `pending → unpaid` + **`ClientDebt(status=open, amount=order.total)`**; картка лишається `paid`, повернення немає; кур'єр звільняється; лог |
| 15 | `ADMIN_CANCEL_IN_DELIVERY` | `in_delivery` → `cancelled` | `admin` | `orders.services.admin_cancel_order(...)` | **причина обов'язкова** (виняткова ситуація) | закриття; `admin_cancelled`; `courier_id = NULL`, `courier_assigned_at = NULL` (відповідність CHECK `orders_order_assigned_at_pair`); оплата: картка → `refunded`; **фінансовий запис не створюється**; лог з попереднім кур'єром |

**Множина кортежів для CHECK `orders_transition_valid_tuple`** (17 записів `(code, from, to, role)`): `(1,pending_partner,processing,partner)`, `(2,pending_partner,cancelled,partner)`, `(3,pending_partner,cancelled,client)`, `(4,pending_partner,cancelled,system)`, `(5,pending_partner,cancelled,admin)`, `(6,processing,courier_assigned,courier)`, `(7,processing,cancelled,partner)`, `(8,processing,cancelled,system)`, `(9,processing,cancelled,admin)`, `(10,courier_assigned,processing,courier)`, `(10,courier_assigned,processing,admin)`, `(11,courier_assigned,in_delivery,courier)`, `(12,courier_assigned,cancelled,partner)`, `(12,courier_assigned,cancelled,admin)`, `(13,in_delivery,delivered,courier)`, `(14,in_delivery,delivery_failed,courier)`, `(15,in_delivery,cancelled,admin)`.

Трійка `(from, to, role)` однозначно визначає `code`, тому FSM-рушій знаходить перехід за нею.

**Правила, що випливають із приміток до Таблиці 4.1:**

- будь-який перехід поза таблицею → `InvalidTransition` (HTTP 409 у JSON, повідомлення в UI), стан БД не змінюється;
- з `delivered`, `cancelled`, `delivery_failed` переходів немає (додатково — тригер `orders_order_guard` заморожує фінальний рядок);
- клієнт після підтвердження закладом скасувати не може (звертається до підтримки).

### 2.1 Позначка «Готове до видачі» (`ready_at`)

| Аспект | Специфікація |
|---|---|
| Функція | `orders.services.mark_order_ready(order_id, user)` |
| Ініціатор | партнер — власник закладу |
| Допустимі статуси | `processing`, `courier_assigned` |
| Реалізація | `UPDATE orders_order SET ready_at = now() WHERE id = :id AND venue_id = :venue AND status IN ('processing','courier_assigned') AND ready_at IS NULL`; 0 рядків → якщо `ready_at` уже встановлено, операція ідемпотентна (успіх), інакше `InvalidTransition` |
| Вплив на статус | **жодного** (ТЗ 4.1.4.2); у журнал переходів не пишеться (це не перехід) |
| Наслідок | розблоковує T11 («Забрав замовлення»); при T10 зберігається; тригер забороняє зняття/зміну |

### 2.2 Єдиний FSM-рушій (структура `orders/services.py`)

```text
TRANSITIONS: dict[int, TransitionSpec]  # code -> (from_status, to_status, roles, reason_policy)

apply_transition(order: Order (already locked FOR UPDATE), to_status, actor, actor_role,
                 reason_code=None, reason_text="") -> OrderStatusTransition:
    spec = resolve(order.status, to_status, actor_role)        # InvalidTransition, якщо немає
    check_reason(spec, reason_code, reason_text)               # ValidationFailed
    previous_courier = order.courier
    mutate order fields (status, timestamps, courier, payment_status, outcome)  # за таблицею §2
    order.save(update_fields=[...])
    log = OrderStatusTransition.objects.create(code=spec.code, ..., courier=previous_courier or order.courier)
    run side effects (T13/T14 -> finance.services.settle_order / open_client_debt)
    return log
```

Кожна публічна функція: `with transaction.atomic(): lock (§8) → guards → apply_transition`. Змінювати `Order.status` дозволено **виключно** в `orders/services.py` (перевіряється архітектурним тестом).

---

## 3. Атомарне прийняття замовлення (T6)

```text
with transaction.atomic():
    profile = CourierProfile.objects.select_for_update().get(user=user)    # серіалізує дії ЦЬОГО кур'єра
    guards: user.is_active, user.is_verified, profile.is_online
    if Order.objects.filter(courier=profile, status__in=ACTIVE).exists(): raise CourierBusy
    order = Order.objects.only("payment_method", "total").get(pk=order_id)
    if order.payment_method == cash and cash_on_hand(profile) >= settings.courier_cash_limit: raise CashLimitReached
    try:
        with transaction.atomic():                                          # savepoint для IntegrityError
            updated = Order.objects.filter(
                pk=order_id, status="processing", courier__isnull=True,
                confirmed_at__gt=now - courier_search_timeout,             # не приймати прострочене
            ).update(status="courier_assigned", courier=profile, courier_assigned_at=now)
    except IntegrityError:                                                  # orders_order_one_active_per_courier
        raise CourierBusy
    if updated == 0: raise OrderUnavailable("Замовлення вже прийняв інший кур'єр або воно недоступне")
    OrderStatusTransition.objects.create(code=6, ...)
```

Відповідний SQL: `UPDATE orders_order SET status='courier_assigned', courier_id=:c, courier_assigned_at=:now WHERE id=:id AND status='processing' AND courier_id IS NULL AND confirmed_at > :deadline`. У `READ COMMITTED` конкуруючий `UPDATE` того самого рядка чекає на завершення першої транзакції, після чого PostgreSQL повторно перевіряє `WHERE` на новій версії рядка (EvalPlanQual) — умова вже хибна, змінено 0 рядків. Тому з двох кур'єрів замовлення отримує рівно один. Частковий унікальний індекс — остання лінія оборони інваріанту «≤ 1 активного замовлення».

---

## 4. Таймаути

| Таймаут | Умова відбору (використовує частковий індекс) | Перехід | Причина |
|---|---|---|---|
| Підтвердження партнером | `status='pending_partner' AND created_at <= now - partner_confirm_timeout_min` (`orders_order_pending_idx`) | T4 | `partner_timeout` |
| Пошук кур'єра | `status='processing' AND courier_id IS NULL AND confirmed_at <= now - courier_search_timeout_min` (`orders_order_queue_idx`) | T8 | `courier_timeout` |

- **Команда** `python manage.py process_order_timeouts` (планувальник щохвилини): вибирає id кандидатів; для кожного окремо `transaction.atomic()` + `select_for_update(skip_locked=True)` + повторна перевірка умови → `apply_transition(..., actor_role=system)`. `skip_locked` не дає команді блокуватися на замовленнях, з якими саме зараз працює користувач, і робить безпечним паралельний запуск двох екземплярів (перекриття cron). Виводить кількість скасованих за кожним типом.
- **Ліниві перевірки** (той самий `expire_order_if_overdue`): при polling статусу замовлення клієнтом, при завантаженні панелі партнера (для його закладу), при завантаженні черги кур'єра, а також на початку T1 і в умові `UPDATE` T6.
- Значення таймаутів читаються з `PlatformSettings` у момент перевірки.
- Таймаут пошуку кур'єра відраховується від `confirmed_at` — буквально за ТЗ («з моменту підтвердження»); повернення в чергу (T10) відлік не перезапускає.

---

## 5. Статус оплати

| Подія | `card` | `cash` |
|---|---|---|
| Оформлення | `paid` (демонстраційно) | `pending` |
| Будь-яке скасування (T2–T5, T7–T9, T12, T15) | `refunded` (без реальної операції) | без змін (`pending`) |
| T13 «Доставлено» | без змін (`paid`) | `paid` |
| T14 «Не вдалось доставити» | без змін (`paid`), кошти не повертаються | `unpaid` + `ClientDebt(open)` |

Інваріант закріплено CHECK `orders_order_payment_consistent` (02_DB_SCHEMA §6.2).

---

## 6. Фінансова модель

### 6.1 Розрахунок фінансового запису замовлення (`finance.services.settle_order`)

Виконується в тій самій транзакції, що й T13/T14 (ТЗ 4.1.5.4). Позначення: `I` — сума товарів (`items_total`), `D` — вартість доставки (`delivery_fee`), `p` — знімок відсотка (`order.commission_percent`).

$$
\text{commission} = \operatorname{round\_half\_up}\!\left(\frac{I \cdot p}{100},\ 0.01\right),\qquad
\text{partner} = I - \text{commission},\qquad
\text{courier} = D
$$

$$
\text{partner} + \text{courier} + \text{commission} = I + D \quad\text{(розподіл без залишку)}
$$

Вартість доставки (при оформленні): `distance_km = round_half_up(haversine(venue, address), 0.01)`; `D = round_half_up(base_fee + fee_per_km × distance_km, 0.01)`; оформлення заборонене, якщо `distance_km > max_delivery_distance_km`.

Формула гаверсинуса (`core.geo.haversine_km`, R = 6371 км):

$$
d = 2R \arcsin\sqrt{\sin^2\frac{\varphi_2-\varphi_1}{2} + \cos\varphi_1\cos\varphi_2\sin^2\frac{\lambda_2-\lambda_1}{2}}
$$

### 6.2 Типи проводок `LedgerEntry`

| `entry_type` | Рахунок | Знак | Коли створюється | Хто ініціює | Впливає на баланс | Впливає на готівку на руках |
|---|---|---|---|---|---|---|
| `partner_accrual` | заклад | **+** `partner_amount` | T13 і T14 | система в транзакції кур'єра (`created_by` = кур'єр) | так | — |
| `partner_payout` | заклад | **−** сума виплати | виплата партнеру | адміністратор | так | — |
| `courier_earning` | кур'єр | **+** `courier_amount` | T13 і T14 | система (`created_by` = кур'єр) | так | — |
| `courier_cash_collected` | кур'єр | **−** `I + D` | лише T13 з `cash` | система (`created_by` = кур'єр) | так (зменшує) | **збільшує** |
| `courier_cash_handover` | кур'єр | **+** облікова сума | приймання готівки | адміністратор | так (збільшує) | **зменшує** |
| `courier_payout` | кур'єр | **−** сума виплати | виплата кур'єру / утримання винагороди (взаємозалік) | адміністратор | так | — |
| *сторно будь-якого типу* | той самий | **протилежний** знак, та сама сума | виправлення помилки | адміністратор, причина обов'язкова | компенсує оригінал | компенсує оригінал (для готівкових типів) |

Набір проводок за результатом замовлення:

| Результат | `partner_accrual` | `courier_earning` | `courier_cash_collected` | `ClientDebt` |
|---|---|---|---|---|
| T13, картка | +partner | +D | — | — |
| T13, готівка | +partner | +D | −(I+D) | — |
| T14, картка | +partner | +D | — | — |
| T14, готівка | +partner | +D | — | open, I+D |
| Скасування (будь-яке) | — | — | — | — |

Усі проводки однієї фіналізації мають спільний `operation_id`.

### 6.3 Формули балансів і перевірок

Баланс партнера (закладу `v`):

$$
B_v = \sum_{e \in \text{ledger}(v)} e.\text{amount} = \sum \text{accrual} - \sum \lvert\text{payout}\rvert
$$

Баланс кур'єра `c`:

$$
B_c = \sum_{e \in \text{ledger}(c)} e.\text{amount}
$$

Готівка на руках:

$$
\text{Cash}_c = -\sum_{e \in \text{ledger}(c),\ e.\text{type} \in \{\text{cash\_collected},\ \text{cash\_handover}\}} e.\text{amount} = \text{отримана} - \text{здана}
$$

Тотожність кур'єра (контрольна, перевіряється тестами):

$$
B_c = \text{Earn}_c - \text{Payout}_c - \text{Cash}_c
$$

де `Earn` — сума `courier_earning`, `Payout` — модуль суми `courier_payout` (з урахуванням сторно). Від'ємний `B_c` означає заборгованість кур'єра перед платформою.

| Перевірка | Умова дозволу | Блокування |
|---|---|---|
| Прийняття готівкового замовлення (T6) | `Cash_c < courier_cash_limit` (ліміт «не досягнуто») | `CourierProfile FOR UPDATE` |
| Прийняття карткового замовлення | ліміт не перевіряється | `CourierProfile FOR UPDATE` |
| Виплата партнеру `a` | `0 < a <= B_v` | `Venue FOR UPDATE` |
| Виплата кур'єру `a` | `0 < a <= B_c` | `CourierProfile FOR UPDATE` |
| Приймання готівки `h` | `0 < h <= Cash_c` | `CourierProfile FOR UPDATE` |
| Взаємозалік: передано фізично `m`, утримано `r` | `h = m + r`, `0 < h <= Cash_c`, `0 <= r <= B_c + h`; при `r == 0` проводка `courier_payout` **не створюється** (CHECK `amount <> 0`) | `CourierProfile FOR UPDATE`, одна транзакція |
| Сторно | оригінал не є сторно, ще не сторнований, причина задана | без перевірки балансу (сторно відновлює стан) |
| Оформлення замовлення | у клієнта немає `ClientDebt(status=open)` | `ClientProfile FOR UPDATE` |

### 6.4 Заборгованість клієнта

| Операція | Функція | Перехід статусу | Хто |
|---|---|---|---|
| Виникнення | `finance.services.open_client_debt(order)` (з T14, cash) | → `open`, `amount = order.total` | система в транзакції кур'єра |
| Погашення клієнтом | `pay_debt_by_client(debt_id, user)` | `open` → `paid`, `close_method = client_card_demo` | клієнт (демо-оплата карткою) |
| Ручне погашення | `close_debt_by_admin(debt_id, admin, note)` | `open` → `paid`, `close_method = admin_manual` | адміністратор |
| Списання | `write_off_debt(debt_id, admin, reason)` | `open` → `written_off`, причина обов'язкова | адміністратор |

Усі закриття — умовний `UPDATE … WHERE id = :id AND status = 'open'` (0 рядків → «борг уже закрито»). Борг не створює проводок у `LedgerEntry` (журнал ведеться лише для партнерів і кур'єрів, ТЗ 4.1.5.4). Списана сума — збитки платформи.

---

## 7. Числові приклади

**Вихідні дані для всіх прикладів.** Глобальна комісія 15.00 %, індивідуальної немає. Тариф: базова ставка 40.00 грн, 10.00 грн/км, відстань 4.00 км → `D = 40.00 + 10.00 × 4.00 = 80.00`. Кошик: піца «Маргарита» 180.00 + «Розмір: 40 см» +40.00 + «Добавки: сир» +30.00 = 250.00 × 2 шт. → `I = 500.00`. До сплати клієнтом: `total = 580.00`.

Фінансовий запис (`OrderSettlement`), однаковий для (а), (б), (г), (д):

| Поле | Значення |
|---|---|
| `items_total` | 500.00 |
| `delivery_fee` | 80.00 |
| `commission_percent` | 15.00 |
| `commission_amount` | round(500.00 × 15 / 100) = **75.00** |
| `partner_amount` | 500.00 − 75.00 = **425.00** |
| `courier_amount` | **80.00** |
| Перевірка | 425.00 + 80.00 + 75.00 = 580.00 = 500.00 + 80.00 ✓ |

Стартові баланси партнера і кур'єра — 0.00, готівка на руках — 0.00.

### (а) Доставлено, картка (T13)

| # | `entry_type` | Рахунок | `amount` |
|---|---|---|---|
| 1 | `partner_accrual` | заклад | +425.00 |
| 2 | `courier_earning` | кур'єр | +80.00 |

`OrderSettlement.cash_collected = 0.00`; `payment_status`: `paid` (без змін).
Підсумок: `B_v = 425.00`; `B_c = 80.00`; `Cash_c = 0.00`. Платформа отримала 580.00 карткою, винна 425.00 + 80.00, заробила 75.00.

### (б) Доставлено, готівка (T13, кур'єр підтвердив отримання коштів)

| # | `entry_type` | Рахунок | `amount` |
|---|---|---|---|
| 1 | `partner_accrual` | заклад | +425.00 |
| 2 | `courier_earning` | кур'єр | +80.00 |
| 3 | `courier_cash_collected` | кур'єр | −580.00 |

`cash_collected = 580.00`; `payment_status`: `pending → paid`.
Підсумок: `B_v = 425.00`; `B_c = 80.00 − 580.00 = −500.00` (кур'єр винен платформі 500.00); `Cash_c = −(−580.00) = 580.00`.
Тотожність: `Earn − Payout − Cash = 80.00 − 0.00 − 580.00 = −500.00 = B_c` ✓.

### (в) Здача готівки кур'єром (продовження прикладу (б): `B_c = −500.00`, `Cash_c = 580.00`)

**(в1) Повна здача.** Кур'єр передає 580.00, адміністратор фіксує приймання.

| # | `entry_type` | `amount` | `B_c` після | `Cash_c` після |
|---|---|---|---|---|
| 4 | `courier_cash_handover` | +580.00 | +80.00 | 0.00 |
| 5 | `courier_payout` (пізніше, виплата винагороди) | −80.00 | 0.00 | 0.00 |

Перевірки: 580.00 ≤ `Cash_c` 580.00 ✓; виплата 80.00 ≤ `B_c` 80.00 ✓.

**(в2) Здача з утриманням винагороди (взаємозалік).** Кур'єр фізично передає `m = 500.00`, утримує `r = 80.00`. Функція `finance.services.accept_cash_with_netting(courier, counted=500.00, retained=80.00, admin)` створює в одній транзакції дві проводки зі спільним `operation_id` (при `retained == 0` проводка `courier_payout` не створюється, оскільки в БД діє `CHECK (amount <> 0)` — записується лише `courier_cash_handover`):

| # | `entry_type` | `amount` | `B_c` після | `Cash_c` після |
|---|---|---|---|---|
| 4 | `courier_cash_handover` | +580.00 (= m + r) | +80.00 | 0.00 |
| 5 | `courier_payout` | −80.00 | 0.00 | 0.00 |

Перевірки: `h = 580.00 ≤ Cash_c = 580.00` ✓; `r = 80.00 ≤ B_c + h = −500.00 + 580.00 = 80.00` ✓. Результат: готівки на руках немає, взаємних зобов'язань немає, хоча фізично передано лише 500.00.

**(в3) Часткова здача без взаємозаліку.** Кур'єр передає 300.00: проводка `courier_cash_handover +300.00` → `B_c = −200.00`, `Cash_c = 280.00`.

**Ліміт готівки** (приклад: адміністратор встановив `courier_cash_limit = 1000.00`). Після (б) `Cash_c = 580.00 < 1000.00` → готівкові замовлення доступні. Після ще одного готівкового замовлення на 580.00 `Cash_c = 1160.00 ≥ 1000.00` → у черзі готівкові замовлення позначено недоступними, прийняття відхиляється (`CashLimitReached`), карткові доступні. Після (в1) за обома замовленнями `Cash_c = 0.00` → обмеження знято.

### (г) Невдала доставка, картка (T14, причина `client_unreachable`)

| # | `entry_type` | Рахунок | `amount` |
|---|---|---|---|
| 1 | `partner_accrual` | заклад | +425.00 |
| 2 | `courier_earning` | кур'єр | +80.00 |

`payment_status`: `paid` (кошти не повертаються); `ClientDebt` не створюється.
Підсумок: `B_v = 425.00`, `B_c = 80.00`, `Cash_c = 0.00`. Платформа утримала 580.00, розрахується з учасниками 505.00, результат +75.00.

### (д) Невдала доставка, готівка + виникнення і закриття боргу (T14, причина `client_refused`)

| # | `entry_type` | Рахунок | `amount` |
|---|---|---|---|
| 1 | `partner_accrual` | заклад | +425.00 |
| 2 | `courier_earning` | кур'єр | +80.00 |

Проводки `courier_cash_collected` немає (кур'єр нічого не отримав). `payment_status`: `pending → unpaid`. Створюється `ClientDebt #1: amount = 580.00, status = open`.
Підсумок: `B_v = 425.00`, `B_c = 80.00`, `Cash_c = 0.00`. Клієнт бачить борг у профілі, оформлення нових замовлень заблоковано повідомленням із посиланням на погашення. Платформа без закриття боргу має −505.00 (зобов'язання перед учасниками без надходжень).

Варіанти закриття:

| Варіант | Дія | Стан боргу | Фінансовий результат платформи за замовленням |
|---|---|---|---|
| (д1) | клієнт оплачує демо-карткою в профілі | `paid`, `client_card_demo` | +580.00 − 505.00 = **+75.00** |
| (д2) | адміністратор фіксує, що клієнт сплатив поза системою | `paid`, `admin_manual` | **+75.00** |
| (д3) | адміністратор списує: «невірна позначка через збій карти, клієнт не винен» | `written_off`, причина обов'язкова | комісія 75.00 − списання 580.00 = **−505.00** (збитки платформи) |

У всіх варіантах блокування оформлення знімається; баланси партнера й кур'єра не змінюються (вони свою частину виконали).

### (е) Сторнування помилкової проводки

Заклад має `B_v = 1275.00` (три карткові замовлення по 425.00). Адміністратор мав зафіксувати виплату 425.00, але помилково ввів 1275.00.

| # | `entry_type` | `amount` | `reversal_of` | `memo` | `B_v` після |
|---|---|---|---|---|---|
| 101 | `partner_payout` | −1275.00 | — | «Виплата за тиждень» | 0.00 |
| 102 | `partner_payout` | +1275.00 | #101 | «Сторно: помилкова сума» | 1275.00 |
| 103 | `partner_payout` | −425.00 | — | «Виплата за тиждень (виправлено)» | 850.00 |

- Проводки #101 і #102 залишаються в журналі назавжди; партнер бачить усі три.
- Повторне сторно #101 відхиляється (`UNIQUE(reversal_of_id)`); сторно #102 відхиляється (тригер: сторно не можна сторнувати); сторно з іншою сумою/рахунком відхиляється (тригер дзеркальності).
- Для готівкових типів сторно коригує і готівку: помилкове `courier_cash_handover +1160.00` замість +580.00 → сторно `courier_cash_handover −1160.00` повертає `Cash_c` до попереднього значення, після чого вноситься правильна проводка +580.00.

### 7.1 Глобальна контрольна тотожність платформи

Позначення: `C` — сума `commission_amount` усіх фінансових записів; `W` — сума списаних боргів; `CardIn` — сума `total` фіналізованих (T13/T14) карткових замовлень; `CashIn` — сума `courier_cash_handover` (з урахуванням сторно); `DebtIn` — сума погашених боргів; `PayOut` — модуль суми `partner_payout` і `courier_payout`; `ΣB_v`, `ΣB_c` — суми балансів; `OD` — сума відкритих боргів.

$$
C - W = \text{CardIn} + \text{CashIn} + \text{DebtIn} - \text{PayOut} - \sum B_v - \sum B_c + OD
$$

Ліва частина — фінансовий результат платформи; права — фактичні надходження мінус виплати, мінус зобов'язання перед учасниками, плюс дебіторська заборгованість клієнтів (від'ємний `B_c` — це дебіторська заборгованість кур'єра).

| Приклад | CardIn | CashIn | DebtIn | PayOut | ΣB_v | ΣB_c | OD | Права частина | C − W |
|---|---|---|---|---|---|---|---|---|---|
| (а) | 580 | 0 | 0 | 0 | 425 | 80 | 0 | 75 | 75 − 0 = 75 ✓ |
| (б) | 0 | 0 | 0 | 0 | 425 | −500 | 0 | 75 | 75 ✓ |
| (в2) | 0 | 580 | 0 | 80 | 425 | 0 | 0 | 75 | 75 ✓ |
| (г) | 580 | 0 | 0 | 0 | 425 | 80 | 0 | 75 | 75 ✓ |
| (д) до закриття | 0 | 0 | 0 | 0 | 425 | 80 | 580 | 75 | 75 ✓ |
| (д1) | 0 | 0 | 580 | 0 | 425 | 80 | 0 | 75 | 75 ✓ |
| (д3) | 0 | 0 | 0 | 0 | 425 | 80 | 0 | −505 | 75 − 580 = −505 ✓ |

Тотожність реалізується як автотест, що проганяє сценарії (а)–(е) і перевіряє рівність після кожного кроку.

### 7.2 Граничний випадок округлення

`I = 333.33`, `p = 15.00`: `333.33 × 15 / 100 = 49.9995` → half-up → `commission = 50.00`; `partner = 283.33`; при `D = 57.50`: `283.33 + 57.50 + 50.00 = 390.83 = 333.33 + 57.50` ✓. Результат Python `Decimal.quantize(Decimal("0.01"), ROUND_HALF_UP)` збігається з `ROUND(numeric, 2)` PostgreSQL у CHECK `finance_settlement_commission_formula` (для невід'ємних значень обидва округлюють «від нуля»).

### 7.3 Зведені показники за період `[from, to)`

| Показник | Формула |
|---|---|
| Партнер: виручка за товари | Σ `OrderSettlement.items_total` замовлень закладу, `created_at ∈ період` |
| Партнер: комісія платформи | Σ `commission_amount` там само |
| Партнер: сума нарахувань | Σ `amount` проводок `partner_accrual` (з урахуванням сторно) |
| Партнер: отримані виплати | −Σ `amount` проводок `partner_payout` |
| Кур'єр: заробіток | Σ `courier_earning` |
| Кур'єр: кількість виконаних доставок | кількість `OrderSettlement` з `outcome = delivered` по замовленнях кур'єра (невдалі — окремим числом) |
| Адмін: кількість замовлень за статусами | `COUNT(*) GROUP BY status`, `created_at ∈ період` |
| Адмін: обсяг замовлень | Σ (`items_total + delivery_fee`) фінансових записів за період |
| Адмін: сума комісії | Σ `commission_amount` |
| Адмін: сума виплат | −Σ `partner_payout` − Σ `courier_payout` |
| Адмін: готівка на руках у кур'єрів | Σ `Cash_c` по всіх кур'єрах (на поточний момент) |
| Адмін: відкрита / списана заборгованість | Σ `amount` боргів `open` (поточна) / `written_off` з `closed_at ∈ період` |

---

## 8. Матриця конкурентних сценаріїв

| # | Сценарій | Механізм | Результат |
|---|---|---|---|
| 1 | Два кур'єри одночасно приймають одне замовлення | умовний `UPDATE … WHERE status='processing' AND courier_id IS NULL` | рівно один отримує 1 рядок; другий — 0 рядків → «Замовлення вже прийнято» |
| 2 | Один кур'єр приймає два замовлення з двох вкладок | `CourierProfile FOR UPDATE` серіалізує; частковий унікальний індекс | друге прийняття → `CourierBusy` |
| 3 | Прийняття vs скасування партнером (T7) | T7 тримає `Order FOR UPDATE`; `UPDATE` T6 чекає й повторно оцінює `WHERE` | T6 змінює 0 рядків → «недоступне» |
| 4 | Прийняття vs таймаут пошуку (T8) | те саме + умова `confirmed_at > deadline` в T6 | лише один із переходів відбувається |
| 5 | Забір (T11) vs скасування до забору (T12) | обидва `Order FOR UPDATE` | другий бачить новий статус → `InvalidTransition` |
| 6 | Скасування клієнтом (T3) vs підтвердження (T1) | обидва `Order FOR UPDATE` | другий → `InvalidTransition` |
| 7 | Подвійне натискання «Оформити» | `UNIQUE(checkout_token)` + `ClientProfile FOR UPDATE` | одне замовлення, повторний запит → редірект на нього |
| 8 | Дві одночасні виплати одному учаснику | `Venue`/`CourierProfile FOR UPDATE` → обчислення суми → вставка | сума виплат ніколи не перевищує баланс |
| 9 | Приймання готівки vs фіналізація готівкового замовлення | обидві операції блокують `CourierProfile` | баланс і готівка обчислюються на узгодженому стані |
| 10 | Перехід в офлайн vs прийняття | `CourierProfile FOR UPDATE` в обох | офлайн з активним замовленням неможливий |
| 11 | Створення боргу (T14) vs оформлення нового замовлення | обидва блокують `ClientProfile` | нове замовлення або створюється до боргу, або блокується боргом |
| 12 | Клієнт гасить борг, адміністратор одночасно списує | умовний `UPDATE … WHERE status='open'` | закриття відбувається один раз |
| 13 | Два екземпляри `process_order_timeouts` | `select_for_update(skip_locked=True)` + повторна перевірка | кожне замовлення скасовується один раз |
| 14 | Повторний виклик фіналізації замовлення (баг) | `UNIQUE(order)` у `OrderSettlement`, частковий `UNIQUE(order_id, entry_type)` у журналі | `IntegrityError`, відкат транзакції |

**Порядок блокувань:** `CourierProfile → Order → ClientProfile`; `ClientProfile → Cart`; `Venue` ізольовано. Дії кур'єра завжди починаються з блокування власного профілю; дії партнера, клієнта та адміністратора над замовленням профілі кур'єрів не блокують. Цикли неможливі → взаємоблокування виключені.

---

## 9. Операційні доповнення FSM і розрахунків

Кількість і склад переходів Таблиці 4.1 (T1–T15) залишилися незмінними. У межах наявних переходів додано такі виробничі гарантії:

1. **T1 (`confirm_order`):** приймає необов'язковий `estimated_prep_minutes` (`15`/`25`/`40`/`55` хв, за замовчуванням `venue.default_prep_minutes`), що відображається клієнту в реальному часі.
2. **T10 + T8 (`release_courier` → `get_courier_search_deadline`):** при відмові або знятті кур'єра фіксується `Order.requeued_at = now`. Дедлайн автоскасування T8 обчислюється як `max(confirmed_at + courier_search_timeout_min, requeued_at + requeue_grace_minutes)`, щоб замовлення не скасувалося миттєво після повернення в чергу.
3. **T13 (`deliver_order` + PIN-код вручення):** при увімкненому `PlatformSettings.require_delivery_pin` кур'єр підтверджує вручення 4-значним `Order.delivery_pin` (бачить клієнт у статусі `in_delivery` та адміністратор; ліміт 5 спроб). Для виняткових випадків у Django Admin доступні сервісні дії `admin_reset_delivery_pin_attempts` та `admin_confirm_delivery_without_pin` (виконує той самий перехід T13 із повним фінансовим розрахунком).
4. **Контекстна приватність контактів:** телефони клієнта, закладу та кур'єра передаються в UI та JSON-опитуваннях лише поки замовлення активне; після фіналізації (`delivered`, `cancelled`, `delivery_failed`) контактні телефони приховуються.
5. **Двосторонні фінансові заявки (`FinanceRequest`):** партнер і кур'єр подають заявки на виплату чи здачу готівки зі своїх фінансових кабінетів; `LedgerEntry` створюється виключно в момент схвалення заявки адміністратором (`approve_finance_request`) в `transaction.atomic()`, тому глобальна фінансова тотожність платформи (§7.1) зберігається на кожному кроці.
