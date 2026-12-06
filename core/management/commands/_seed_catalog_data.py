"""Realistic Kyiv dataset specifications for `seed_demo_data`.

Contains 8 Ukrainian categories, 22 Kyiv venues across 12 districts (daytime,
night-shift, 24/7, paused, unverified, individual commissions, rich menus with
single/multiple modifiers and stop-list items), 14 couriers, and 18 clients.
"""

from __future__ import annotations

from datetime import time
from decimal import Decimal

from accounts.models import CourierTransportType
from catalog.models import ModifierSelectionType

CATEGORY_SPECS: list[tuple[str, str, int, tuple[int, int, int]]] = [
    ("Піца", "pizza", 1, (217, 70, 38)),
    ("Бургери та стрітфуд", "burgers", 2, (180, 83, 9)),
    ("Суші та Азія", "sushi-asia", 3, (15, 118, 110)),
    ("Українська та європейська кухня", "ukrainian-european", 4, (29, 78, 216)),
    ("Кав'ярні та пекарні", "coffee-bakery", 5, (120, 53, 15)),
    ("Супермаркети та продукти", "supermarkets", 6, (5, 150, 105)),
    ("Аптеки", "pharmacies", 7, (2, 132, 199)),
    ("Зоотовари та квіти", "pets-flowers", 8, (147, 51, 234)),
]


def _pizza_size_group() -> dict:
    return {
        "name": "Розмір",
        "selection_type": ModifierSelectionType.SINGLE,
        "is_required": True,
        "modifiers": [
            ("30 см", Decimal("0.00"), True),
            ("40 см", Decimal("45.00"), True),
        ],
    }


def _pizza_extras_group(include_stoplist: bool = False) -> dict:
    mods = [
        ("Подвійний сир", Decimal("35.00"), True),
        ("Пепероні", Decimal("40.00"), True),
        ("Халапеньйо", Decimal("20.00"), True),
    ]
    if include_stoplist:
        mods.append(("Трюфельна олія (стоп-лист)", Decimal("50.00"), False))
    return {
        "name": "Добавки",
        "selection_type": ModifierSelectionType.MULTIPLE,
        "is_required": False,
        "modifiers": mods,
    }


def _burger_doneness_group() -> dict:
    return {
        "name": "Просмаження котлети",
        "selection_type": ModifierSelectionType.SINGLE,
        "is_required": True,
        "modifiers": [
            ("Medium", Decimal("0.00"), True),
            ("Well Done", Decimal("0.00"), True),
        ],
    }


def _burger_extras_group(include_stoplist: bool = False) -> dict:
    mods = [
        ("Сир чеддер", Decimal("25.00"), True),
        ("Хрусткий бекон", Decimal("35.00"), True),
        ("Соус барбекю", Decimal("18.00"), True),
    ]
    if include_stoplist:
        mods.append(("Сир брі (стоп-лист)", Decimal("45.00"), False))
    return {
        "name": "Додатково до бургера",
        "selection_type": ModifierSelectionType.MULTIPLE,
        "is_required": False,
        "modifiers": mods,
    }


def _spicy_group() -> dict:
    return {
        "name": "Гострота",
        "selection_type": ModifierSelectionType.SINGLE,
        "is_required": True,
        "modifiers": [
            ("Лагідний", Decimal("0.00"), True),
            ("Гострий", Decimal("10.00"), True),
        ],
    }


def _coffee_milk_group() -> dict:
    return {
        "name": "Молоко",
        "selection_type": ModifierSelectionType.SINGLE,
        "is_required": True,
        "modifiers": [
            ("Класичне коров'яче", Decimal("0.00"), True),
            ("Вівсяне", Decimal("20.00"), True),
            ("Кокосове", Decimal("25.00"), True),
        ],
    }


def _coffee_syrup_group() -> dict:
    return {
        "name": "Сиропи та додатки",
        "selection_type": ModifierSelectionType.MULTIPLE,
        "is_required": False,
        "modifiers": [
            ("Солона карамель", Decimal("15.00"), True),
            ("Ванільний сироп", Decimal("15.00"), True),
            ("Додатковий еспресо-шот", Decimal("25.00"), True),
        ],
    }


def _cutlery_group() -> dict:
    return {
        "name": "Прибори та соуси",
        "selection_type": ModifierSelectionType.MULTIPLE,
        "is_required": False,
        "modifiers": [
            ("Навчальні палички", Decimal("0.00"), True),
            ("Додатковий соєвий соус", Decimal("15.00"), True),
            ("Імбир та васабі+", Decimal("20.00"), True),
        ],
    }


VENUE_SPECS: list[dict] = [
    # 1. Preserved flagship 24/7 Pizza (Khreshchatyk / Center)
    {
        "key": "pizza",
        "email": "partner.pizza@smartdelivery.local",
        "owner_name": "Ірина Мельник",
        "phone": "+380671000101",
        "category_slug": "pizza",
        "name": "Піца Неаполь 24/7",
        "description": "Неаполітанська піца з дров'яної печі, паста та напої з цілодобовою доставкою по Києву.",
        "address_text": "м. Київ, вул. Хрещатик, 14",
        "latitude": Decimal("50.450100"),
        "longitude": Decimal("30.523400"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "all_day",
        "commission_override": None,
        "default_prep_minutes": 25,
        "min_order_amount": Decimal("180.00"),
        "payout_details": "UA213223130000026007233566001",
        "sections": [
            (
                "Піца",
                [
                    ("Піца Маргарита", Decimal("180.00"), "Томатний соус, моцарела, свіжий базилік.", True, [_pizza_size_group(), _pizza_extras_group(include_stoplist=True)]),
                    ("Піца Діавола", Decimal("230.00"), "Гостра салямі, перець чилі, моцарела.", True, [_pizza_size_group(), _pizza_extras_group()]),
                    ("Піца Чотири Сири", Decimal("245.00"), "Моцарела, горгонзола, пармезан, емменталь, вершковий соус.", True, [_pizza_size_group()]),
                    ("Піца Прошуто Фунгі", Decimal("255.00"), "Шинка прошуто, печериці, томати пелаті, орегано.", True, [_pizza_size_group()]),
                ],
            ),
            (
                "Закуски та салати",
                [
                    ("Фокача з розмарином", Decimal("95.00"), "Тепла італійська паляниця з оливковою олією та морською сіллю.", True, []),
                    ("Салат Цезар із куркою", Decimal("195.00"), "Мікс салату, куряче філе гриль, пармезан, грінки.", True, []),
                ],
            ),
            (
                "Напої та десерти",
                [
                    ("Кола 0.5 л", Decimal("45.00"), "Охолоджений газований напій.", True, []),
                    ("Лимонад цитрусовий 0.5 л", Decimal("75.00"), "Домашній лимонад із лимона, апельсина та м'яти.", True, []),
                    ("Тірамісу (тимчасово немає)", Decimal("125.00"), "Італійський десерт з маскарпоне — у стоп-листі.", False, []),
                ],
            ),
        ],
    },
    # 2. Preserved Night-Shift Wok & Ramen (Podil, 18:00-02:00, 12% override)
    {
        "key": "wok",
        "email": "partner.wok@smartdelivery.local",
        "owner_name": "Андрій Коваль",
        "phone": "+380671000102",
        "category_slug": "sushi-asia",
        "name": "Нічний Вок & Рамен",
        "description": "Вечірня та нічна доставка азійської кухні з Подолу: рамен, вок-локшина, гьодза (18:00–02:00).",
        "address_text": "м. Київ, вул. Сагайдачного, 25",
        "latitude": Decimal("50.464200"),
        "longitude": Decimal("30.518000"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "night",
        "opens_at": time(18, 0),
        "closes_at": time(2, 0),
        "commission_override": Decimal("12.00"),
        "default_prep_minutes": 25,
        "min_order_amount": Decimal("200.00"),
        "payout_details": "UA843052990000026004016800102",
        "sections": [
            (
                "Вок та рамен",
                [
                    (
                        "Рамен зі свининою",
                        Decimal("245.00"),
                        "Насичений бульйон тонкоцу, локшина, яйце аджітама, норі.",
                        True,
                        [
                            _spicy_group(),
                            {
                                "name": "Додаткові топінги",
                                "selection_type": ModifierSelectionType.MULTIPLE,
                                "is_required": False,
                                "modifiers": [
                                    ("Додаткове яйце", Decimal("25.00"), True),
                                    ("Кунжутна олія", Decimal("15.00"), True),
                                    ("Гриби шіїтаке", Decimal("35.00"), True),
                                ],
                            },
                        ],
                    ),
                    ("Удон з куркою теріякі", Decimal("215.00"), "Пшенична локшина, філе курки, овочі вок, кунжут.", True, [_spicy_group()]),
                    ("Пад Тай із креветками", Decimal("275.00"), "Рисова локшина, тигрові креветки, арахіс, лайм.", True, [_spicy_group()]),
                    ("Смажений рис із яловичиною", Decimal("230.00"), "Рис жасмин, мармурова яловичина, соус унагі, яйце.", True, []),
                ],
            ),
            (
                "Закуски та напої",
                [
                    ("Гьодза зі свининою (6 шт)", Decimal("155.00"), "Смажені японські пельмені з кунжутним соусом.", True, []),
                    ("Спрінг-роли з овочами", Decimal("135.00"), "Хрусткі роли із кисло-солодким соусом.", True, []),
                    ("Комбуча манго-маракуя 0.33 л", Decimal("85.00"), "Натуральний ферментований напій.", True, []),
                    ("Мочі матча (стоп-лист)", Decimal("110.00"), "Японський десерт із зеленим чаєм.", False, []),
                ],
            ),
        ],
    },
    # 3. Preserved 24/7 Supermarket (KPI, 10% override)
    {
        "key": "market",
        "email": "partner.market@smartdelivery.local",
        "owner_name": "Оксана Ткаченко",
        "phone": "+380671000103",
        "category_slug": "supermarkets",
        "name": "Свіжий Маркет 24/7",
        "description": "Цілодобовий продуктовий маркет біля КПІ: свіжі овочі, фрукти, молочка, випічка та напої.",
        "address_text": "м. Київ, просп. Берестейський, 37",
        "latitude": Decimal("50.448800"),
        "longitude": Decimal("30.456900"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "all_day",
        "commission_override": Decimal("10.00"),
        "default_prep_minutes": 15,
        "min_order_amount": Decimal("150.00"),
        "payout_details": "UA443052990000026008023400103",
        "sections": [
            (
                "Продукти",
                [
                    ("Фруктовий набір 1.5 кг", Decimal("220.00"), "Яблука, банани, апельсини, груші.", True, []),
                    ("Зернова кава 250 г", Decimal("190.00"), "100% арабіка середнього обсмаження.", True, []),
                    ("Молоко фермерське 2.5% 1 л", Decimal("52.00"), "Пастеризоване коров'яче молоко.", True, []),
                    ("Сир Гауда нарізка 200 г", Decimal("115.00"), "Витриманий голландський сир.", True, []),
                    ("Овочевий кошик 2 кг", Decimal("175.00"), "Томати, огірки, перець солодкий, зелень.", True, []),
                ],
            ),
            (
                "Випічка",
                [
                    ("Круасан вершковий", Decimal("65.00"), "Свіжа випічка з вершковим маслом.", True, []),
                    ("Чіабата оливкова", Decimal("46.00"), "Хрусткий італійський хліб.", True, []),
                    ("Багет гречаний (стоп-лист)", Decimal("48.00"), "Тимчасово немає у продажу.", False, []),
                ],
            ),
        ],
    },
    # 4. Preserved 24/7 Pharmacy (Bessarabka / Center)
    {
        "key": "pharmacy",
        "email": "partner.pharmacy@smartdelivery.local",
        "owner_name": "Сергій Лисенко",
        "phone": "+380671000104",
        "category_slug": "pharmacies",
        "name": "Аптека Здоров'я 24/7",
        "description": "Цілодобова аптека у центрі Києва: вітаміни, аптечки, термометри та догляд.",
        "address_text": "м. Київ, Бессарабська площа, 2",
        "latitude": Decimal("50.442200"),
        "longitude": Decimal("30.519500"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "all_day",
        "commission_override": None,
        "default_prep_minutes": 15,
        "min_order_amount": Decimal("120.00"),
        "payout_details": "UA193223130000026001122334104",
        "sections": [
            (
                "Перша допомога",
                [
                    ("Домашня міні-аптечка", Decimal("310.00"), "Бинт, пластирі, антисептик, серветки.", True, []),
                    ("Термометр електронний", Decimal("245.00"), "Точне вимірювання за 60 секунд, водостійкий.", True, []),
                    ("Антисептик-спрей 100 мл", Decimal("78.00"), "Засіб для дезінфекції рук із пантенолом.", True, []),
                ],
            ),
            (
                "Вітаміни та догляд",
                [
                    ("Вітамін C 500 мг (30 табл.)", Decimal("165.00"), "Харчова добавка для підтримки імунітету.", True, []),
                    ("Вітамін D3 2000 МО (60 капс.)", Decimal("285.00"), "Щоденна підтримка кісток та імунної системи.", True, []),
                    ("Магній B6 Антистрес (50 табл.)", Decimal("230.00"), "Підтримка нервової системи та сну.", True, []),
                    ("Ізотонічний спрей для носа (стоп-лист)", Decimal("190.00"), "Морська вода — очікуємо поставку.", False, []),
                ],
            ),
        ],
    },
    # 5. 24/7 Burgers (Pechersk)
    {
        "key": "burger24",
        "email": "partner.burger24@smartdelivery.local",
        "owner_name": "Роман Дорош",
        "phone": "+380671000106",
        "category_slug": "burgers",
        "name": "Київський Бургер 24/7",
        "description": "Соковиті крафтові бургери з мармурової яловичини, картопля фрі та авторські соуси цілодобово.",
        "address_text": "м. Київ, вул. Велика Васильківська, 65",
        "latitude": Decimal("50.431800"),
        "longitude": Decimal("30.516200"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "all_day",
        "commission_override": None,
        "default_prep_minutes": 20,
        "min_order_amount": Decimal("200.00"),
        "payout_details": "UA333052990000026005091200106",
        "sections": [
            (
                "Бургери",
                [
                    ("Київський Класік Бургер", Decimal("225.00"), "Яловича котлета, чеддер, маринований огірок, фірмовий соус.", True, [_burger_doneness_group(), _burger_extras_group(include_stoplist=True)]),
                    ("Дабл Бекон Чізбургер", Decimal("285.00"), "Подвійна котлета, подвійний чеддер, хрусткий бекон.", True, [_burger_doneness_group(), _burger_extras_group()]),
                    ("Кріспі Чікен Бургер", Decimal("195.00"), "Куряче стегно в паніровці, салат айсберг, часниковий соус.", True, [_burger_extras_group()]),
                    ("Трюфельний Бургер", Decimal("295.00"), "Яловичина, карамелізована цибуля, трюфельний айолі.", True, [_burger_doneness_group()]),
                ],
            ),
            (
                "Гарніри та напої",
                [
                    ("Картопля фрі велика", Decimal("95.00"), "Золотиста картопля фрі з морською сіллю та кетчупом.", True, []),
                    ("Батат фрі з пармезаном", Decimal("135.00"), "Солодкий батат із сирним соусом.", True, []),
                    ("Мілкшейк солона карамель", Decimal("115.00"), "Густий молочний коктейль власного приготування.", True, []),
                ],
            ),
        ],
    },
    # 6. 24/7 Sushi (Obolon, 13.5% override)
    {
        "key": "sushi24",
        "email": "partner.sushi24@smartdelivery.local",
        "owner_name": "Катерина Самойленко",
        "phone": "+380671000107",
        "category_slug": "sushi-asia",
        "name": "Токіо Експрес Суші 24/7",
        "description": "Свіжі роли Філадельфія, сети на компанію та супи місо з цілодобовою доставкою по Оболоні та центру.",
        "address_text": "м. Київ, просп. Володимира Івасюка, 16",
        "latitude": Decimal("50.501500"),
        "longitude": Decimal("30.509400"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "all_day",
        "commission_override": Decimal("13.50"),
        "default_prep_minutes": 30,
        "min_order_amount": Decimal("250.00"),
        "payout_details": "UA513052990000026003112200107",
        "sections": [
            (
                "Фірмові роли",
                [
                    ("Філадельфія Класік з лососем", Decimal("295.00"), "Охолоджений лосось, крем-сир, авокадо, огірок (8 шт).", True, [_cutlery_group()]),
                    ("Зелений Дракон з вугром", Decimal("340.00"), "Вугор унагі, авокадо, крем-сир, кунжут (8 шт).", True, [_cutlery_group()]),
                    ("Каліфорнія з креветкою", Decimal("265.00"), "Тигрова креветка, ікра тобіко, авокадо (8 шт).", True, [_cutlery_group()]),
                ],
            ),
            (
                "Сети та супи",
                [
                    ("Сет Токіо (24 шт)", Decimal("690.00"), "Філадельфія, Каліфорнія, Макі з лососем — ідеально на двох.", True, [_cutlery_group()]),
                    ("Місо суп із лососем", Decimal("135.00"), "Бульйон даші, тофу, водорості вакаме, лосось.", True, []),
                    ("Том Ям із морепродуктами", Decimal("285.00"), "Креветки, кальмар, кокосове молоко, рис жасмин.", True, [_spicy_group()]),
                    ("Рол із тунцем та манго (стоп-лист)", Decimal("315.00"), "Тимчасово відсутній свіжий тунець.", False, []),
                ],
            ),
        ],
    },
    # 7. 24/7 Pharmacy Left Bank (Livoberezhna)
    {
        "key": "pharma_left",
        "email": "partner.pharma.left@smartdelivery.local",
        "owner_name": "Віктор Захарченко",
        "phone": "+380671000108",
        "category_slug": "pharmacies",
        "name": "Аптека Пульс 24/7",
        "description": "Цілодобова аптека на Лівобережній: швидка доставка безрецептурних засобів, дитячого догляду та вітамінів.",
        "address_text": "м. Київ, вул. Раїси Окіпної, 4",
        "latitude": Decimal("50.451400"),
        "longitude": Decimal("30.598200"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "all_day",
        "commission_override": None,
        "default_prep_minutes": 15,
        "min_order_amount": Decimal("100.00"),
        "payout_details": "UA773052990000026006789000108",
        "sections": [
            (
                "Проти застуди та догляд",
                [
                    ("Фіточай Імбир-Малина (20 пак.)", Decimal("95.00"), "Натуральний зігріваючий збір.", True, []),
                    ("Пластирі бактерицидні набір 40 шт", Decimal("89.00"), "Водостійкі пластирі різних розмірів.", True, []),
                    ("Електролітний комплекс (10 саше)", Decimal("195.00"), "Швидке відновлення водно-сольового балансу.", True, []),
                ],
            ),
            (
                "Вітаміни та гігієна",
                [
                    ("Омега-3 1000 мг (60 капс.)", Decimal("340.00"), "Риб'ячий жир високого очищення.", True, []),
                    ("Крем-бальзам із пантенолом 75 мл", Decimal("145.00"), "Відновлення та зволоження чутливої шкіри.", True, []),
                    ("Тонометр на зап'ястя", Decimal("890.00"), "Автоматичний вимірювач тиску та пульсу.", True, []),
                ],
            ),
        ],
    },
    # 8. 24/7 Supermarket Pozniaky (9.5% override)
    {
        "key": "minimarket",
        "email": "partner.minimarket@smartdelivery.local",
        "owner_name": "Юлія Кравчук",
        "phone": "+380671000109",
        "category_slug": "supermarkets",
        "name": "Експрес Гастроном Позняки 24/7",
        "description": "Швидка доставка продуктів на Позняках за 25 хвилин: бакалія, сири, напої та фермерська молочка.",
        "address_text": "м. Київ, просп. Петра Григоренка, 28",
        "latitude": Decimal("50.402100"),
        "longitude": Decimal("30.633500"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "all_day",
        "commission_override": Decimal("9.50"),
        "default_prep_minutes": 15,
        "min_order_amount": Decimal("180.00"),
        "payout_details": "UA923052990000026009988700109",
        "sections": [
            (
                "Свіжі продукти",
                [
                    ("Набір для сніданку (яйця, тости, масло)", Decimal("245.00"), "Яйця С0 10 шт, тостовий хліб, масло 82.5%.", True, []),
                    ("Авокадо Хасс (2 шт)", Decimal("155.00"), "Стигле кремове авокадо.", True, []),
                    ("Філе лосося слабосолене 180 г", Decimal("275.00"), "Атлантичний лосось у вакуумній упаковці.", True, []),
                ],
            ),
            (
                "Напої та снеки",
                [
                    ("Вода мінеральна 6 х 1.5 л", Decimal("168.00"), "Упаковка негазованої карпатської води.", True, []),
                    ("Сік апельсиновий прямого віджиму 1 л", Decimal("135.00"), "100% натуральний сік без цукру.", True, []),
                    ("Горіховий мікс преміум 200 г", Decimal("210.00"), "Мигдаль, кеш'ю, фундук, волоський горіх.", True, []),
                ],
            ),
        ],
    },
    # 9. Night-Shift Pizza (Pechersk, 18:00-02:00)
    {
        "key": "nightpizza",
        "email": "partner.nightpizza@smartdelivery.local",
        "owner_name": "Олег Сидоренко",
        "phone": "+380671000110",
        "category_slug": "pizza",
        "name": "Піцерія Вечірній Рим",
        "description": "Римська піца на хрусткому тісті з тривалою ферментацією — доставка щовечора та вночі (18:00–02:00).",
        "address_text": "м. Київ, бул. Лесі Українки, 24",
        "latitude": Decimal("50.428200"),
        "longitude": Decimal("30.537800"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "night",
        "opens_at": time(18, 0),
        "closes_at": time(2, 0),
        "commission_override": None,
        "default_prep_minutes": 25,
        "min_order_amount": Decimal("220.00"),
        "payout_details": "UA143052990000026001010100110",
        "sections": [
            (
                "Римська піца",
                [
                    ("Римська Пепероні", Decimal("255.00"), "Подвійна пепероні, томати Сан-Марцано, моцарела.", True, [_pizza_size_group(), _pizza_extras_group()]),
                    ("Римська з грушею та горгонзолою", Decimal("265.00"), "Вершковий соус, карамелізована груша, горгонзола, волоський горіх.", True, [_pizza_size_group()]),
                    ("Римська Карбонара", Decimal("260.00"), "Панчета, пармезан, моцарела, чорний перець.", True, [_pizza_size_group()]),
                ],
            ),
            (
                "Антипасті та напої",
                [
                    ("Брускети з томатами та песто (4 шт)", Decimal("165.00"), "Хрусткий хліб, чері, базилік, соус песто.", True, []),
                    ("Оливки Каламата мариновані", Decimal("120.00"), "З розмарином та цедрою лимона.", True, []),
                    ("Італійський лимонад Сан-Пеллегріно", Decimal("85.00"), "Апельсин або лимон 0.33 л.", True, []),
                ],
            ),
        ],
    },
    # 10. Night-Shift Grill & Streetfood (Lukianivka, 17:00-02:00)
    {
        "key": "nightgrill",
        "email": "partner.nightgrill@smartdelivery.local",
        "owner_name": "Тимур Громов",
        "phone": "+380671000111",
        "category_slug": "burgers",
        "name": "Дим і Вугілля Гриль-Бар",
        "description": "Соковиті ребра BBQ, стейк-бургери та крильця на вугіллі — вечірня та нічна доставка з Лук'янівки.",
        "address_text": "м. Київ, вул. Юрія Іллєнка, 12",
        "latitude": Decimal("50.463800"),
        "longitude": Decimal("30.482000"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "night",
        "opens_at": time(17, 0),
        "closes_at": time(2, 0),
        "commission_override": None,
        "default_prep_minutes": 35,
        "min_order_amount": Decimal("250.00"),
        "payout_details": "UA613052990000026002020200111",
        "sections": [
            (
                "Гриль та BBQ",
                [
                    ("Свинячі ребра BBQ 450 г", Decimal("345.00"), "Томлені ребра в глазурі бурбон-барбекю з коул-слоу.", True, [_spicy_group()]),
                    ("Курячі крильця Баффало (10 шт)", Decimal("235.00"), "Із соусом блю-чіз та паличками селери.", True, [_spicy_group()]),
                    ("Бріскет Бургер", Decimal("295.00"), "Копчена яловичина 12 годин, чеддер, маринована цибуля.", True, [_burger_extras_group()]),
                ],
            ),
            (
                "Гарніри та соуси",
                [
                    ("Кукурудза на грилі з вершковим маслом", Decimal("110.00"), "Ароматна солодка кукурудза з паприкою.", True, []),
                    ("Картопля по-селянськи з часником", Decimal("98.00"), "Запечена з кропом і паприкою.", True, []),
                    ("Квас крафтовий 0.5 л", Decimal("68.00"), "Охолоджений темний хлібний квас.", True, []),
                ],
            ),
        ],
    },
    # 11. Daytime Pizza (Lukianivka, 10:00-23:00)
    {
        "key": "trattoria",
        "email": "partner.trattoria@smartdelivery.local",
        "owner_name": "Світлана Морозова",
        "phone": "+380671000112",
        "category_slug": "pizza",
        "name": "Траторія Белла Рома",
        "description": "Сімейна італійська траторія: піца з печі, свіжа паста ручної роботи та равіолі.",
        "address_text": "м. Київ, вул. Січових Стрільців, 52",
        "latitude": Decimal("50.456900"),
        "longitude": Decimal("30.491500"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(10, 0),
        "closes_at": time(23, 0),
        "commission_override": None,
        "default_prep_minutes": 30,
        "min_order_amount": Decimal("200.00"),
        "payout_details": "UA283052990000026003030300112",
        "sections": [
            (
                "Піца",
                [
                    ("Піца Капрічоза", Decimal("240.00"), "Шинка, артишоки, печериці, оливки, моцарела.", True, [_pizza_size_group()]),
                    ("Піца Кватро Стаджоні", Decimal("255.00"), "Чотири смаки на одній піці з томатним соусом.", True, [_pizza_size_group()]),
                    ("Піца з тунцем та червоною цибулею", Decimal("265.00"), "Тунець, каперси, моцарела, базилік.", True, [_pizza_size_group()]),
                ],
            ),
            (
                "Паста та десерти",
                [
                    ("Тальятеле Болоньєзе", Decimal("225.00"), "Повільно тушкований м'ясний рагу, пармезан.", True, []),
                    ("Паста Карбонара класична", Decimal("230.00"), "Гуанчале, пекоріно романо, жовток.", True, []),
                    ("Панакота з ягідним кулі", Decimal("130.00"), "Ніжний вершковий десерт із малиною.", True, []),
                ],
            ),
        ],
    },
    # 12. Daytime Streetfood / Burgers (Podil, 10:00-22:30)
    {
        "key": "streetburger",
        "email": "partner.streetburger@smartdelivery.local",
        "owner_name": "Арсеній Білик",
        "phone": "+380671000113",
        "category_slug": "burgers",
        "name": "Смаш Бургер Поділ",
        "description": "Хрусткі смаш-бургери на картопляній булочці бріош, хот-доги та домашні лимонади.",
        "address_text": "м. Київ, вул. Нижній Вал, 33",
        "latitude": Decimal("50.467300"),
        "longitude": Decimal("30.513100"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(10, 0),
        "closes_at": time(22, 30),
        "commission_override": None,
        "default_prep_minutes": 20,
        "min_order_amount": Decimal("180.00"),
        "payout_details": "UA393052990000026004040400113",
        "sections": [
            (
                "Смаш-бургери",
                [
                    ("Дабл Смаш Чіз", Decimal("235.00"), "Дві тонкі яловичі котлети з хрусткою скоринкою, подвійний чеддер.", True, [_burger_extras_group()]),
                    ("Смаш Халапеньйо", Decimal("245.00"), "Пікантний смаш із перцем халапеньйо та соусом шрірача.", True, [_burger_extras_group()]),
                    ("Веджі Смаш із фалафелем", Decimal("195.00"), "Хрусткий фалафель, гуакамоле, салат ромен.", True, []),
                ],
            ),
            (
                "Стрітфуд та напої",
                [
                    ("Хот-дог Нью-Йорк", Decimal("145.00"), "Фермерська сосиска, карамелізована цибуля, діжонська гірчиця.", True, []),
                    ("Цибулеві кільця в паніровці", Decimal("105.00"), "Із часниковим соусом айолі.", True, []),
                    ("Айс-матча лате 0.35 л", Decimal("98.00"), "Холодний напій на вівсяному молоці.", True, []),
                ],
            ),
        ],
    },
    # 13. Daytime Ukrainian Cuisine (Solomianka, 09:00-22:00)
    {
        "key": "kyivbistro",
        "email": "partner.kyivbistro@smartdelivery.local",
        "owner_name": "Галина Яременко",
        "phone": "+380671000114",
        "category_slug": "ukrainian-european",
        "name": "Борщ & Вареники",
        "description": "Справжня українська кухня на Солом'янці: борщ у хлібі, вареники ручної ліпки, котлета по-київськи.",
        "address_text": "м. Київ, вул. Солом'янська, 15А",
        "latitude": Decimal("50.427000"),
        "longitude": Decimal("30.478900"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(9, 0),
        "closes_at": time(22, 0),
        "commission_override": None,
        "default_prep_minutes": 25,
        "min_order_amount": Decimal("160.00"),
        "payout_details": "UA453052990000026005050500114",
        "sections": [
            (
                "Перші та основні страви",
                [
                    (
                        "Український борщ із пампушками",
                        Decimal("165.00"),
                        "Насичений борщ на яловичому бульйоні зі сметаною, салом та часниковими пампушками.",
                        True,
                        [
                            {
                                "name": "Подача борщу",
                                "selection_type": ModifierSelectionType.SINGLE,
                                "is_required": True,
                                "modifiers": [
                                    ("Класична зі сметаною", Decimal("0.00"), True),
                                    ("Пісний (без м'яса та сала)", Decimal("0.00"), True),
                                ],
                            }
                        ],
                    ),
                    ("Котлета по-київськи з пюре", Decimal("245.00"), "Хрустка куряча котлета із зеленим маслом та вершковим пюре.", True, []),
                    ("Деруни з білими грибами", Decimal("185.00"), "Картопляні деруни у вершково-грибному соусі.", True, []),
                ],
            ),
            (
                "Вареники та напої",
                [
                    ("Вареники з картоплею та шкварками", Decimal("145.00"), "Подаються зі смаженою цибулею та сметаною.", True, []),
                    ("Вареники з вишнею на пару", Decimal("155.00"), "Пухкі вареники з вишневим соусом.", True, []),
                    ("Узвар домашній 0.5 л", Decimal("55.00"), "Із сухофруктів яблук, груш та чорносливу.", True, []),
                    ("Сирники зі згущеним молоком (стоп-лист)", Decimal("140.00"), "Доступні лише на сніданок.", False, []),
                ],
            ),
        ],
    },
    # 14. Daytime Ukrainian & European (Holosiievo, 09:00-21:30)
    {
        "key": "puzata",
        "email": "partner.puzata@smartdelivery.local",
        "owner_name": "Богдан Олійник",
        "phone": "+380671000115",
        "category_slug": "ukrainian-european",
        "name": "Українська Кухня Голосієво",
        "description": "Домашні обіди, комплексні набори, гриль-овочі та теплі супи біля Голосіївського парку.",
        "address_text": "м. Київ, Голосіївський просп., 68",
        "latitude": Decimal("50.395800"),
        "longitude": Decimal("30.506700"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(9, 0),
        "closes_at": time(21, 30),
        "commission_override": None,
        "default_prep_minutes": 20,
        "min_order_amount": Decimal("150.00"),
        "payout_details": "UA563052990000026006060600115",
        "sections": [
            (
                "Комплексні обіди та гаряче",
                [
                    ("Бізнес-ланч Домашній", Decimal("235.00"), "Солянка збірна, гречка з курячою відбивною, салат із капусти.", True, []),
                    ("Бограч закарпатський", Decimal("195.00"), "Густий пряний суп із яловичини та паприки.", True, []),
                    ("Голубці в томатно-сметанному соусі", Decimal("175.00"), "Класичні домашні голубці зі свининою та рисом.", True, []),
                ],
            ),
            (
                "Салати та випічка",
                [
                    ("Салат Грецький із фетою", Decimal("165.00"), "Свіжі овочі, сир фета, оливки, орегано.", True, []),
                    ("Млинці з куркою та грибами", Decimal("155.00"), "Ніжні млинці у вершковому соусі.", True, []),
                    ("Компот ягідний 0.5 л", Decimal("52.00"), "Смородина, полуниця, вишня.", True, []),
                ],
            ),
        ],
    },
    # 15. Daytime Coffee & Bakery (Teremky, 08:00-21:00)
    {
        "key": "bakery",
        "email": "partner.bakery@smartdelivery.local",
        "owner_name": "Дарина Кушнір",
        "phone": "+380671000116",
        "category_slug": "coffee-bakery",
        "name": "Хліб та Круасан Пекарня",
        "description": "Реміснича пекарня на Теремках: хрусткі круасани, тарти, хліб на заквасці та спешалті кава.",
        "address_text": "м. Київ, просп. Академіка Глушкова, 13Б",
        "latitude": Decimal("50.371200"),
        "longitude": Decimal("30.454800"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(8, 0),
        "closes_at": time(21, 0),
        "commission_override": None,
        "default_prep_minutes": 15,
        "min_order_amount": Decimal("140.00"),
        "payout_details": "UA673052990000026007070700116",
        "sections": [
            (
                "Випічка та десерти",
                [
                    ("Круасан із мигдальним кремом", Decimal("115.00"), "Хрусткий круасан із франжипаном та пелюстками мигдалю.", True, []),
                    ("Круасан із лососем та авокадо", Decimal("195.00"), "Слабосолений лосось, крем-сир, свіжий огірок.", True, []),
                    ("Чізкейк Сан-Себастьян", Decimal("165.00"), "Баскський чізкейк із гарячим шоколадом.", True, []),
                    ("Хліб житній на заквасці 650 г", Decimal("82.00"), "Повільна ферментація 24 години.", True, []),
                ],
            ),
            (
                "Кава та чай",
                [
                    ("Капучино 250 мл", Decimal("78.00"), "Свіжообсмажена арабіка з ніжною молочною пінкою.", True, [_coffee_milk_group(), _coffee_syrup_group()]),
                    ("Флет Уайт 200 мл", Decimal("85.00"), "Подвійний еспресо та шовкове молоко.", True, [_coffee_milk_group()]),
                    ("Обліпиховий чай 350 мл", Decimal("92.00"), "Натуральна обліпиха, апельсин, мед, чебрець.", True, []),
                ],
            ),
        ],
    },
    # 16. Daytime Specialty Coffee (Podil, 08:00-20:30)
    {
        "key": "coffee_podil",
        "email": "partner.coffee.podil@smartdelivery.local",
        "owner_name": "Максим Руденко",
        "phone": "+380671000117",
        "category_slug": "coffee-bakery",
        "name": "Спешалті Кава на Подолі",
        "description": "Альтернативна кава, фільтр, сніданки цілий день та свіжа випічка на Спаській.",
        "address_text": "м. Київ, вул. Спаська, 9",
        "latitude": Decimal("50.466000"),
        "longitude": Decimal("30.517200"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(8, 0),
        "closes_at": time(20, 30),
        "commission_override": None,
        "default_prep_minutes": 15,
        "min_order_amount": Decimal("140.00"),
        "payout_details": "UA783052990000026008080800117",
        "sections": [
            (
                "Спешалті напої",
                [
                    ("Лате Солона Карамель 300 мл", Decimal("95.00"), "Еспресо Ефіопія, домашня карамель.", True, [_coffee_milk_group(), _coffee_syrup_group()]),
                    ("Фільтр-кава дня 250 мл", Decimal("75.00"), "Кенія мита обробка, ноти смородини та цитрусу.", True, []),
                    ("Матча Тонік 300 мл", Decimal("115.00"), "Церемоніальна матча з крафтовим тоніком та лаймом.", True, []),
                ],
            ),
            (
                "Сніданки та десерти",
                [
                    ("Авокадо-тост із яйцем пашот", Decimal("215.00"), "На цільнозерновому хлібі з мікрогріном.", True, []),
                    ("Гранола з грецьким йогуртом та ягодами", Decimal("155.00"), "Медова гранола, чорниця, мигдаль.", True, []),
                    ("Брауні з вишнею та пеканом", Decimal("120.00"), "Вологий шоколадний десерт без глютену.", True, []),
                ],
            ),
        ],
    },
    # 17. Daytime Pet Shop (Pozniaky, 11% override, 09:00-21:00)
    {
        "key": "petshop",
        "email": "partner.petshop@smartdelivery.local",
        "owner_name": "Аліна Коваленко",
        "phone": "+380671000118",
        "category_slug": "pets-flowers",
        "name": "Лапка Зоомаркет",
        "description": "Корми супер-преміум класу, ласощі, іграшки та наповнювачі для котів і собак з доставкою до дверей.",
        "address_text": "м. Київ, вул. Олександра Мишуги, 6",
        "latitude": Decimal("50.396500"),
        "longitude": Decimal("30.635200"),
        "verified": True,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(9, 0),
        "closes_at": time(21, 0),
        "commission_override": Decimal("11.00"),
        "default_prep_minutes": 15,
        "min_order_amount": Decimal("200.00"),
        "payout_details": "UA893052990000026009090900118",
        "sections": [
            (
                "Для котів",
                [
                    ("Корм сухий для котів Лосось 1.5 кг", Decimal("485.00"), "Гіпоалергенна формула для стерилізованих котів.", True, []),
                    ("Наповнювач тофу зелений чай 6 л", Decimal("265.00"), "Екологічний, можна змивати у каналізацію.", True, []),
                    ("Крем-ласощі для котів (5 стіків)", Decimal("110.00"), "Із тунцем та лососем.", True, []),
                ],
            ),
            (
                "Для собак",
                [
                    ("Корм для малих порід Індичка 2 кг", Decimal("540.00"), "Збалансований раціон із хондропротекторами.", True, []),
                    ("Кісточка жувальна з яловичиною", Decimal("135.00"), "Очищення зубів та корисна розвага.", True, []),
                    ("Іграшка канат бавовняний", Decimal("165.00"), "Міцна іграшка для активних прогулянок.", True, []),
                ],
            ),
        ],
    },
    # 18. Verified PAUSED Flowers (Center, is_accepting_orders=False)
    {
        "key": "flowers_paused",
        "email": "partner.flowers@smartdelivery.local",
        "owner_name": "Вікторія Лісова",
        "phone": "+380671000119",
        "category_slug": "pets-flowers",
        "name": "Квіткова Майстерня «Флора»",
        "description": "Авторські букети, сезонні квіти та подарункові композиції (тимчасова пауза на прийом замовлень).",
        "address_text": "м. Київ, вул. Шота Руставелі, 19",
        "latitude": Decimal("50.438800"),
        "longitude": Decimal("30.520800"),
        "verified": True,
        "is_accepting_orders": False,
        "schedule_kind": "daytime",
        "opens_at": time(9, 0),
        "closes_at": time(21, 0),
        "commission_override": None,
        "default_prep_minutes": 25,
        "min_order_amount": Decimal("400.00"),
        "payout_details": "UA153052990000026001111100119",
        "sections": [
            (
                "Букети",
                [
                    ("Букет «Весняний настрій» (15 тюльпанів)", Decimal("780.00"), "Свіжі голландські тюльпани в крафтовому пакуванні.", True, []),
                    ("Букет півонієподібних троянд (9 шт)", Decimal("1150.00"), "Ніжні кремові троянди з евкаліптом.", True, []),
                    ("Композиція в капелюшній коробці", Decimal("1350.00"), "Гортензія, кущова троянда, фрезія.", True, []),
                ],
            ),
            (
                "Подарунки та листівки",
                [
                    ("Ароматична свічка «Лаванда та кедр»", Decimal("390.00"), "Соєвий віск, ручна робота.", True, []),
                    ("Листівка авторська з підписом", Decimal("65.00"), "Вкажіть текст привітання в коментарі.", True, []),
                    ("Міні-букет сухоцвітів", Decimal("420.00"), "Стильний декор для дому чи офісу.", True, []),
                ],
            ),
        ],
    },
    # 19. Verified PAUSED Bistro (Pozniaky, is_accepting_orders=False)
    {
        "key": "bistro_paused",
        "email": "partner.european@smartdelivery.local",
        "owner_name": "Євгенія Тимошенко",
        "phone": "+380671000120",
        "category_slug": "ukrainian-european",
        "name": "Бістро Прованс",
        "description": "Французька та середземноморська кухня: кіші, супи-пюре, стейк лосося (зараз на паузі переобліку).",
        "address_text": "м. Київ, вул. Михайла Драгоманова, 17",
        "latitude": Decimal("50.411000"),
        "longitude": Decimal("30.638000"),
        "verified": True,
        "is_accepting_orders": False,
        "schedule_kind": "daytime",
        "opens_at": time(10, 0),
        "closes_at": time(22, 0),
        "commission_override": None,
        "default_prep_minutes": 30,
        "min_order_amount": Decimal("220.00"),
        "payout_details": "UA263052990000026002222200120",
        "sections": [
            (
                "Основні страви",
                [
                    ("Стейк лосося зі шпинатом", Decimal("365.00"), "Запечений лосось із вершковим соусом та спаржею.", True, []),
                    ("Крем-суп із гарбуза та насіння", Decimal("145.00"), "З кокосовими вершками та грінками.", True, []),
                    ("Кіш Лорен із куркою та брокколі", Decimal("175.00"), "Французький відкритий пиріг.", True, []),
                ],
            ),
            (
                "Салати та десерти",
                [
                    ("Салат Нісуаз із тунцем", Decimal("245.00"), "Тунець, перепелині яйця, стручкова квасоля.", True, []),
                    ("Профітролі з ванільним кремом", Decimal("145.00"), "Із соусом із темного шоколаду.", True, []),
                    ("Фреш грейпфрутовий 0.3 л", Decimal("110.00"), "Свіжовичавлений сік.", True, []),
                ],
            ),
        ],
    },
    # 20. Preserved UNVERIFIED Partner 1 (Golden Gate)
    {
        "key": "pending",
        "email": "partner.pending@smartdelivery.local",
        "owner_name": "Наталія Савченко",
        "phone": "+380671000105",
        "category_slug": "coffee-bakery",
        "name": "Кав'ярня Ранкова (очікує верифікації)",
        "description": "Авторська кава, сніданки та круасани біля Золотих Воріт — заклад на перевірці адміністратора.",
        "address_text": "м. Київ, вул. Ярославів Вал, 11",
        "latitude": Decimal("50.451800"),
        "longitude": Decimal("30.511400"),
        "verified": False,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(8, 0),
        "closes_at": time(20, 0),
        "commission_override": None,
        "default_prep_minutes": 15,
        "min_order_amount": Decimal("120.00"),
        "payout_details": "UA313052990000026003333300105",
        "sections": [
            (
                "Кава",
                [
                    ("Капучино Ранковий", Decimal("75.00"), "М'який купаж арабіки.", True, [_coffee_milk_group()]),
                    ("Раф Ванільний", Decimal("95.00"), "На натуральних вершках із бурбонською ваніллю.", True, []),
                ],
            ),
            (
                "Сніданки",
                [
                    ("Сирники з ягодами", Decimal("155.00"), "Подаються зі сметаною та медом.", True, []),
                    ("Круасан із шинкою та сиром", Decimal("125.00"), "Теплий ситний сніданок.", True, []),
                    ("Смузі-боул манго-банан", Decimal("165.00"), "Із насінням чіа та кокосом.", True, []),
                    ("Мафін чорничний", Decimal("68.00"), "Домашня випічка з ягодами.", True, []),
                ],
            ),
        ],
    },
    # 21. UNVERIFIED Partner 2 (Obolon Sushi)
    {
        "key": "pending_sushi",
        "email": "partner.pending.sushi@smartdelivery.local",
        "owner_name": "Кирило Нестеренко",
        "phone": "+380671000121",
        "category_slug": "sushi-asia",
        "name": "Осака Суші Бар (очікує верифікації)",
        "description": "Новий суші-бар на Оболоні — очікує підтвердження адміністратора для запуску в каталозі.",
        "address_text": "м. Київ, вул. Левка Лук'яненка, 21",
        "latitude": Decimal("50.511800"),
        "longitude": Decimal("30.498100"),
        "verified": False,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(11, 0),
        "closes_at": time(23, 0),
        "commission_override": None,
        "default_prep_minutes": 30,
        "min_order_amount": Decimal("250.00"),
        "payout_details": "",
        "sections": [
            (
                "Роли",
                [
                    ("Осака Філадельфія", Decimal("290.00"), "Лосось, крем-сир, огірок.", True, [_cutlery_group()]),
                    ("Запечений рол із креветкою", Decimal("310.00"), "Під сирною шапкою унагі.", True, [_cutlery_group()]),
                    ("Макі з авокадо", Decimal("130.00"), "Класичний овочевий рол.", True, []),
                ],
            ),
            (
                "Закуски",
                [
                    ("Чука салат із горіховим соусом", Decimal("135.00"), "Водорості хіяші вакаме, кунжут.", True, []),
                    ("Едамаме з морською сіллю", Decimal("125.00"), "Теплі стручки соєвих бобів.", True, []),
                    ("Рамуне японський лимонад", Decimal("95.00"), "Оригінальний смак юдзу.", True, []),
                ],
            ),
        ],
    },
    # 22. UNVERIFIED Partner 3 (Shuliavka Farm Market)
    {
        "key": "pending_market",
        "email": "partner.pending.market@smartdelivery.local",
        "owner_name": "Петро Довженко",
        "phone": "+380671000122",
        "category_slug": "supermarkets",
        "name": "Фермерська Лавка (очікує верифікації)",
        "description": "Крафтові сири, карпатський мед та фермерське м'ясо на Шулявці — заявка на верифікацію.",
        "address_text": "м. Київ, вул. Вадима Гетьмана, 27",
        "latitude": Decimal("50.445500"),
        "longitude": Decimal("30.443000"),
        "verified": False,
        "is_accepting_orders": True,
        "schedule_kind": "daytime",
        "opens_at": time(8, 0),
        "closes_at": time(22, 0),
        "commission_override": None,
        "default_prep_minutes": 15,
        "min_order_amount": Decimal("200.00"),
        "payout_details": "",
        "sections": [
            (
                "Сири та молочка",
                [
                    ("Бринза карпатська 300 г", Decimal("155.00"), "Натуральний овечий сир.", True, []),
                    ("Сир сулугуні копчений 250 г", Decimal("145.00"), "Домашнього копчення.", True, []),
                    ("Сметана фермерська 350 г", Decimal("72.00"), "Густа домашня сметана 20%.", True, []),
                ],
            ),
            (
                "Бакалія",
                [
                    ("Мед липовий Карпати 500 г", Decimal("220.00"), "Натуральний мед з пасіки.", True, []),
                    ("Ковбаса домашня запечена 400 г", Decimal("245.00"), "Свинина, часник, чорний перець.", True, []),
                    ("Яблучна пастила без цукру 150 г", Decimal("115.00"), "Корисний солодкий перекус.", True, []),
                ],
            ),
        ],
    },
]

COURIER_SPECS: list[dict] = [
    # Preserved main 3 couriers
    {"key": "courier1", "email": "courier1@smartdelivery.local", "full_name": "Дмитро Шевченко", "phone": "+380931000201", "transport": CourierTransportType.BICYCLE, "verified": True, "final_online": True, "payout_details": "UA113220010000026201000000201"},
    {"key": "courier2", "email": "courier2@smartdelivery.local", "full_name": "Богдан Кравченко", "phone": "+380931000202", "transport": CourierTransportType.SCOOTER, "verified": True, "final_online": True, "payout_details": "UA223220010000026201000000202"},
    {"key": "pending", "email": "courier.pending@smartdelivery.local", "full_name": "Артем Павленко", "phone": "+380931000203", "transport": CourierTransportType.FOOT, "verified": False, "final_online": False, "payout_details": ""},
    # New realistic couriers (4..14)
    {"key": "courier3", "email": "courier3@smartdelivery.local", "full_name": "Владислав Бондар", "phone": "+380931000204", "transport": CourierTransportType.CAR, "verified": True, "final_online": True, "payout_details": "UA333220010000026201000000204"},
    {"key": "courier4", "email": "courier4@smartdelivery.local", "full_name": "Максим Савчук", "phone": "+380931000205", "transport": CourierTransportType.SCOOTER, "verified": True, "final_online": True, "payout_details": "UA443220010000026201000000205"},
    {"key": "courier5", "email": "courier5@smartdelivery.local", "full_name": "Олег Мороз", "phone": "+380931000206", "transport": CourierTransportType.CAR, "verified": True, "final_online": True, "payout_details": "UA553220010000026201000000206"},
    {"key": "courier6", "email": "courier6@smartdelivery.local", "full_name": "Ростислав Козак", "phone": "+380931000207", "transport": CourierTransportType.BICYCLE, "verified": True, "final_online": True, "payout_details": "UA663220010000026201000000207"},
    {"key": "courier7", "email": "courier7@smartdelivery.local", "full_name": "Тарас Мельничук", "phone": "+380931000208", "transport": CourierTransportType.SCOOTER, "verified": True, "final_online": True, "payout_details": "UA773220010000026201000000208"},
    {"key": "courier8", "email": "courier8@smartdelivery.local", "full_name": "Іван Поліщук", "phone": "+380931000209", "transport": CourierTransportType.CAR, "verified": True, "final_online": True, "payout_details": "UA883220010000026201000000209"},
    {"key": "courier9", "email": "courier9@smartdelivery.local", "full_name": "Назар Гнатюк", "phone": "+380931000210", "transport": CourierTransportType.BICYCLE, "verified": True, "final_online": False, "payout_details": "UA993220010000026201000000210"},
    {"key": "courier10", "email": "courier10@smartdelivery.local", "full_name": "Денис Литвин", "phone": "+380931000211", "transport": CourierTransportType.FOOT, "verified": True, "final_online": False, "payout_details": "UA103220010000026201000000211"},
    {"key": "courier11", "email": "courier11@smartdelivery.local", "full_name": "Юрій Романюк", "phone": "+380931000212", "transport": CourierTransportType.CAR, "verified": True, "final_online": False, "payout_details": "UA123220010000026201000000212"},
    {"key": "pending2", "email": "courier.pending2@smartdelivery.local", "full_name": "Віталій Ткач", "phone": "+380931000213", "transport": CourierTransportType.BICYCLE, "verified": False, "final_online": False, "payout_details": ""},
    {"key": "pending3", "email": "courier.pending3@smartdelivery.local", "full_name": "Євгеній Дорошенко", "phone": "+380931000214", "transport": CourierTransportType.CAR, "verified": False, "final_online": False, "payout_details": ""},
]

CLIENT_SPECS: list[dict] = [
    # Preserved main 2 clients
    {"key": "client1", "email": "client1@smartdelivery.local", "full_name": "Олена Коваленко", "phone": "+380501000301", "lat": Decimal("50.449500"), "lng": Decimal("30.461200"), "address": "м. Київ, вул. Політехнічна, 14Б, кв. 24", "entrance": "1", "floor": "5", "apartment": "24", "intercom": "24К", "notes": "Зателефонувати за 5 хв до прибуття."},
    {"key": "client2", "email": "client2@smartdelivery.local", "full_name": "Максим Бондаренко", "phone": "+380501000302", "lat": Decimal("50.448900"), "lng": Decimal("30.513300"), "address": "м. Київ, вул. Володимирська, 42, під'їзд 2", "entrance": "2", "floor": "2", "apartment": "12", "intercom": "42#", "notes": "Вхід з двору, офіс 12."},
    # New realistic clients across Kyiv districts (3..18)
    {"key": "client3", "email": "anna.savchenko@smartdelivery.local", "full_name": "Анна Савченко", "phone": "+380501000303", "lat": Decimal("50.463100"), "lng": Decimal("30.516500"), "address": "м. Київ, вул. Хорива, 18, кв. 9", "entrance": "1", "floor": "3", "apartment": "9", "intercom": "9", "notes": "Поділ, код воріт 1450."},
    {"key": "client4", "email": "oleksandr.tkachuk@smartdelivery.local", "full_name": "Олександр Ткачук", "phone": "+380501000304", "lat": Decimal("50.430500"), "lng": Decimal("30.525000"), "address": "м. Київ, вул. Євгена Коновальця, 31, кв. 48", "entrance": "3", "floor": "8", "apartment": "48", "intercom": "48В", "notes": "Печерськ, залишити консьєржу при потребі."},
    {"key": "client5", "email": "sofiia.melnyk@smartdelivery.local", "full_name": "Софія Мельник", "phone": "+380501000305", "lat": Decimal("50.506200"), "lng": Decimal("30.502100"), "address": "м. Київ, Оболонський просп., 22, кв. 112", "entrance": "2", "floor": "11", "apartment": "112", "intercom": "112#", "notes": "Ліфт працює за магнітним ключем — зателефонуйте."},
    {"key": "client6", "email": "ihor.petrenko@smartdelivery.local", "full_name": "Ігор Петренко", "phone": "+380501000306", "lat": Decimal("50.398500"), "lng": Decimal("30.631000"), "address": "м. Київ, вул. Анни Ахматової, 14А, кв. 76", "entrance": "1", "floor": "14", "apartment": "76", "intercom": "76", "notes": "Позняки, в'їзд з боку двору."},
    {"key": "client7", "email": "mariia.levchenko@smartdelivery.local", "full_name": "Марія Левченко", "phone": "+380501000307", "lat": Decimal("50.460800"), "lng": Decimal("30.487500"), "address": "м. Київ, вул. Дмитрівська, 69, кв. 33", "entrance": "2", "floor": "6", "apartment": "33", "intercom": "33#", "notes": "Лук'янівка, тихий дзвінок — спить дитина."},
    {"key": "client8", "email": "andrii.havryliuk@smartdelivery.local", "full_name": "Андрій Гаврилюк", "phone": "+380501000308", "lat": Decimal("50.429200"), "lng": Decimal("30.474100"), "address": "м. Київ, вул. Липківського, 37В, кв. 91", "entrance": "4", "floor": "9", "apartment": "91", "intercom": "91К", "notes": "Солом'янка, ЖК Династія."},
    {"key": "client9", "email": "kateryna.marchenko@smartdelivery.local", "full_name": "Катерина Марченко", "phone": "+380501000309", "lat": Decimal("50.399200"), "lng": Decimal("30.511200"), "address": "м. Київ, вул. Васильківська, 28, кв. 17", "entrance": "1", "floor": "4", "apartment": "17", "intercom": "17", "notes": "Голосієво, метро Васильківська."},
    {"key": "client10", "email": "denys.kravtsov@smartdelivery.local", "full_name": "Денис Кравцов", "phone": "+380501000310", "lat": Decimal("50.374800"), "lng": Decimal("30.459000"), "address": "м. Київ, вул. Академіка Заболотного, 15, кв. 54", "entrance": "2", "floor": "7", "apartment": "54", "intercom": "54", "notes": "Теремки, біля ТРЦ Магелан."},
    {"key": "client11", "email": "yuliia.ponomarenko@smartdelivery.local", "full_name": "Юлія Пономаренко", "phone": "+380501000311", "lat": Decimal("50.453000"), "lng": Decimal("30.594000"), "address": "м. Київ, вул. Євгена Сверстюка, 6, кв. 88", "entrance": "1", "floor": "10", "apartment": "88", "intercom": "88#", "notes": "Лівобережна, ЖК Галактика."},
    {"key": "client12", "email": "vitalii.stepanenko@smartdelivery.local", "full_name": "Віталій Степаненко", "phone": "+380501000312", "lat": Decimal("50.446500"), "lng": Decimal("30.521000"), "address": "м. Київ, вул. Прорізна, 10, офіс 4", "entrance": "1", "floor": "2", "apartment": "4", "intercom": "4", "notes": "Центр, бізнес-вхід з арки."},
    {"key": "client13", "email": "olha.honcharuk@smartdelivery.local", "full_name": "Ольга Гончарук", "phone": "+380501000313", "lat": Decimal("50.443500"), "lng": Decimal("30.506000"), "address": "м. Київ, бульв. Тараса Шевченка, 36, кв. 15", "entrance": "2", "floor": "5", "apartment": "15", "intercom": "15#", "notes": "Університет, біля ботсаду."},
    {"key": "client14", "email": "serhii.vlasenko@smartdelivery.local", "full_name": "Сергій Власенко", "phone": "+380501000314", "lat": Decimal("50.436800"), "lng": Decimal("30.517500"), "address": "м. Київ, вул. Саксаганського, 44, кв. 21", "entrance": "1", "floor": "4", "apartment": "21", "intercom": "21", "notes": "Олімпійська, подзвонити біля під'їзду."},
    {"key": "client15", "email": "tetiana.romanenko@smartdelivery.local", "full_name": "Тетяна Романенко", "phone": "+380501000315", "lat": Decimal("50.441000"), "lng": Decimal("30.527000"), "address": "м. Київ, вул. Басейна, 12, кв. 6", "entrance": "1", "floor": "3", "apartment": "6", "intercom": "6", "notes": "Бессарабка, біля Арени."},
    {"key": "client16", "email": "pavlo.hrytsenko@smartdelivery.local", "full_name": "Павло Гриценко", "phone": "+380501000316", "lat": Decimal("50.498000"), "lng": Decimal("30.514000"), "address": "м. Київ, Оболонська набережна, 11, кв. 19", "entrance": "2", "floor": "5", "apartment": "19", "intercom": "19#", "notes": "Оболонь, вхід з набережної."},
    {"key": "client17", "email": "nadiia.klymenko@smartdelivery.local", "full_name": "Надія Клименко", "phone": "+380501000317", "lat": Decimal("50.447200"), "lng": Decimal("30.464500"), "address": "м. Київ, просп. Берестейський, 26, кв. 103", "entrance": "3", "floor": "12", "apartment": "103", "intercom": "103", "notes": "КПІ, біля Smart Plaza."},
    {"key": "client18", "email": "ruslan.zaitsev@smartdelivery.local", "full_name": "Руслан Зайцев", "phone": "+380501000318", "lat": Decimal("50.405000"), "lng": Decimal("30.629000"), "address": "м. Київ, вул. Срібнокільська, 12, кв. 62", "entrance": "1", "floor": "9", "apartment": "62", "intercom": "62#", "notes": "Позняки, метро Осокорки."},
]
