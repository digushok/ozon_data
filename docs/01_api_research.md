# Исследование Ozon API для сборщика статистики (FBO)

Источник: официальные спецификации с docs.ozon.ru, скачанные **4 декабря 2026**:
- Seller API: `https://docs.ozon.ru/api/seller/swagger.json` (500 методов), снимок в `docs/api_specs/seller_swagger_2026-12-04.json.gz`
- Performance API: `https://docs.ozon.ru/api/performance/swagger.json` (47 методов), снимок в `docs/api_specs/performance_swagger_2026-12-04.json.gz`

Всё ниже взято из этих файлов, не по памяти. Где документация чего-то не говорит, так и написано.

Условные обозначения:
- **И**: история, данные за период;
- **С**: снимок, только текущее состояние;
- **Подписка**: Premium, Premium Plus (P+), Premium Pro (PPro), «Управление отзывами» (УО).

## Общие лимиты

| API | Лимит |
|---|---|
| Seller API | Если у метода не указан свой лимит: **50 запросов/сек на Client-Id** суммарно на все методы. На 429 приходит заголовок `Retry-After`, а в ответах есть `Ratelimit-Remaining`. |
| Seller API | **Ключ действует 3 месяца**, дату окончания отдаёт `/v1/roles` (`expires_at`). Сборщик будет предупреждать об этом заранее. |
| Performance API | OAuth `POST /api/client/token` (client_credentials), токен живёт 1800 с. Не больше 100 000 запросов в сутки. Выгрузки статистики: не больше 62 дней в одной выгрузке, не больше 10 кампаний в отчёте, 1 одновременная выгрузка на аккаунт (5 на организацию), не больше 2000 выгрузок в сутки и не больше «активные кампании × 240». |

## Методы Seller API

### Товары и справочники
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `POST /v3/product/list` | все product_id и offer_id, фильтр по видимости и архиву | С | до 1000 за запрос; `total` отключат 7.12.2026, переходим на `total_items` | — |
| `POST /v3/product/info/list` | карточка: sku, name, barcodes, category, created_at, price, old_price, min_price, statuses, stocks, promotions, price_indexes, is_super, model_info | С | до 1000 id | — |
| `POST /v4/product/info/attributes` | характеристики, бренд, модель | С | — | — |
| `POST /v1/product/rating-by-sku` | **контент-рейтинг** карточки (это не звёзды покупателей) | С | — | — |
| `POST /v1/product/related-sku/get` | связанные SKU (FBO, FBS, уценка) | С | — | — |
| `POST /v1/description-category/tree` | дерево категорий | С | — | — |
| `POST /v1/warehouse/ozon/list`, `POST /v1/cluster/list`, `POST /v2/cluster/list` | склады Ozon, кластеры, макролокальные кластеры | С | — | — |
| `POST /v1/seller/info` | данные кабинета | С | — | — |
| `POST /v1/roles` | роли и методы ключа, `expires_at` | С | — | — |

### Цены и индекс цен
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `POST /v5/product/info/prices` | price (предельная цена без акций), old_price (зачёркнутая), min_price, **marketing_seller_price** (цена с акциями продавца, без скидки Ozon), net_price, auto_action_enabled, auto_add_to_ozon_actions_list_enabled, акции продавца, `ozon_actions_exist`, комиссии FBO (% и логистика), эквайринг, **price_indexes**: итоговый color_index и для Ozon, внешних площадок и своих площадок отдельно: min_price конкурента, индекс и цвет | С | курсор, до 1000; история цен есть **только в ЛК** (так сказано в документации) | — |
| `POST /v1/product/prices/details` | **customer_price** (цена, которую видит покупатель), **discount_percent** (скидка за счёт Ozon), индексы со ссылками на конкурентов, индекс WB | С | — | **PPro** |
| `POST /v1/pricing-strategy/product/info`, `/competitors/list` | цена конкурента для товаров в вашей стратегии ценообразования | С | — | — (нужна стратегия) |
| `POST /v1/product/info/discounted` | уценённые FBO-товары и их основной SKU | С | — | — |

> **Важно:** в v5 больше нет `marketing_price` (цены покупателя). Цену покупателя на текущий момент отдаёт только `/v1/product/prices/details`, а он требует Premium Pro. Без него фактическую цену покупателя можно брать по каждой продаже из начислений (`sale_price`), см. раздел «Финансы».

### Акции
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `GET /v1/actions` | акции Ozon: тип, даты, is_participating, кол-во товаров, discount_type/value, даты автодобавления, freeze_date | С | — | — |
| `POST /v2/actions/products` | товары в акции: action_price, max_action_price, add_mode (SELLER/AUTO), action_price_before_auto_add, marketplace_seller_price, min_seller_price, буст, website_prices | С | пагинация last_id. v1 помечен deprecated | — |
| `POST /v2/actions/candidates` | кандидаты в акцию | С | — | — |
| `POST /v2/actions/auto-add/products/list`, `/candidates` | товары в автодобавлении | С | — | — |
| `POST /v1/seller-actions/list`, `/products/list` | акции продавца и их товары | С | — | — |
| `POST /v2/actions/discounts-task/list` | заявки покупателей на скидку | И (по статусам) | beta | — |

### Заказы FBO
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `POST /v3/posting/fbo/list` | отправления: status, substatus, created_at, in_process_at, cancellation (причина, инициатор, тип), склад, способ оплаты, is_premium покупателя; `financial_data`: **cluster_from/cluster_to**, по товару price (цена с акциями, кроме акций за счёт Ozon), old_price, payout, commission, total_discount_value/percent, **список акций** | И | период в одном запросе не больше 1 года (иначе `PERIOD_IS_TOO_LONG`), курсор; общая глубина не указана, можно идти назад по годам | — |
| `POST /v2/posting/fbo/get` | одно отправление подробно | И | — | — |
| `POST /v1/report/postings/create` → `/v1/report/info` | асинхронный CSV-отчёт по отправлениям (как в ЛК) | И | — | — |
| `/v2/posting/fbo/list` | — | — | **deprecated**, используем v3 | — |

### Финансы
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `POST /v1/finance/accrual/by-day` | **все начисления за день**. По каждому товару в отправлении: **sale_price (цена покупателя)**, seller_price, sale_amount, sale_commission (комиссия по прайсу), commission (итог), **bonus (баллы за скидки)**, **coinvestment (партнёрские программы)**, доставка по услугам; также начисления без привязки к товару (реклама, хранение и т.п.) | И | **с 01.01.2022**, 1 день на запрос, last_id живёт 15 мин, данные за свежие даты ещё меняются | beta |
| `POST /v1/finance/accrual/postings` | начисления по номерам отправлений | И | — | beta |
| `POST /v1/finance/accrual/types` | справочник типов начислений | С | — | beta |
| `POST /v1/report/finance/realization/list` → `/number/create` или `/number/posting/create` → `/v1/report/info` | месячный отчёт о реализации (позаказный тоже). Строки: seller_price_per_instance, bonus, standard_fee, bank_coinvestment (зелёные цены), stars, pick_up_point_coinvestment | И | с сентября 2023, выходит до 5-го числа следующего месяца | beta |
| `POST /v1/finance/realization/by-day` | реализация за день | И | не больше 32 дней назад | **P+ / PPro** |
| `POST /v1/finance/balance` | баланс (замена cash-flow) | И | — | — |
| `POST /v1/finance/compensation`, `/decompensation` | компенсации | И | — | — |
| `/v3/finance/transaction/list`, `/totals` | — | — | **отключены с 8.09.2026**, замена: accrual/* | — |
| `/v2/finance/realization`, `/v1/finance/realization/posting` | — | — | **отключат 17.01.2027**, замена: report/finance/realization/* | — |
| `/v1/finance/cash-flow-statement/list` | — | — | **отключат 3.02.2027**, замена: finance/balance | — |

### Аналитика по дням и SKU
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `POST /v1/analytics/data` (dimension `sku`,`day`) | без подписки только `revenue`, `ordered_units`. **С P+/PPro**: показы (поиск, карточка, всего), корзины, сессии, конверсии, **position_category**, returns, cancellations, delivered_units | И | **1 запрос в минуту**, до 14 метрик и 1000 строк за запрос. **Без P+: только 3 месяца назад и 50 запросов в сутки** | частично **P+** |
| `POST /v1/analytics/product-queries` (+`/details`) | поисковые запросы, по которым находят товар | И | месяц назад по дням, раньше только по неделям и с подпиской | частично Premium |
| `POST /v1/search-queries/text`, `/top` | поисковые запросы | И | — | **PPro** |
| `POST /v1/analytics/category/comparison` | сравнение с категорией | И | — | **PPro** |
| `POST /v1/analytics/local-sale/*` | локальность продаж по кластерам | С | beta | — |

### Остатки FBO
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `POST /v1/analytics/stocks` | остатки по **складу и кластеру**: доступно, в пути (transit), в перемещении, в заявках, возвраты, брак, ads (продажи в день за 28 дн.), idc (на сколько дней хватит), turnover_grade, days_without_sales | С (в реальном времени) | — | — |
| `POST /v1/analytics/turnover/stocks` | оборачиваемость, ads за 60 дн., idc, grade | С | **1 запрос в минуту** | — |
| `POST /v1/product/info/stocks-by-warehouse/fbo` | present и reserved по складам | С | курсор | — |
| `POST /v4/product/info/stocks` | итог FBO/FBS: present, reserved | С | — | — |
| `/v2/analytics/stock_on_warehouses` | — | — | **отключат 28.12.2026**, замена: `/v1/analytics/stocks` | — |
| `POST /v1/report/placement/by-products/create` | стоимость размещения | И | не больше 5 раз в день | — |

### Поставки
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `POST /v3/supply-order/list`, `/v3/supply-order/get` | заявки, статусы, склад, таймслот (собирается с 1.9.0 → `hist_supply_order`) | И | 1800 запросов в час; get — до 50 заявок | — |
| `POST /v1/supply-order/bundle` | состав поставки по bundle_id (собирается с 1.9.0 → `hist_supply_order_item`) | И | до 100 товаров на страницу, has_next/last_id | — |
| `POST /v1/supply-order/act/*` | акты приёмки, расхождения; `/act/product/get` по supply_id — принято шт (fact_quantity), собирается с 1.9.0 | И | — | — |

### Возвраты и отмены
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `POST /v1/returns/list` (`return_schema=FBO`) | тип (отмена, полный отказ, частичный, возврат), причина, даты (return_date, final_moment и др.), склад, цена, комиссия, статус компенсации | И | до 500 на страницу, фильтр по дате создания или изменения статуса | — |
| `POST /v2/report/returns/create` | CSV-отчёт о возвратах | И | — | — |
| Отмены FBO | приходят в `/v3/posting/fbo/list` (`cancellation`) и в `/v1/returns/list` (type `Cancellation`) | И | — | — |

### Рейтинг и отзывы
| Метод | Что отдаёт | И/С | Лимиты, глубина | Подписка |
|---|---|---|---|---|
| `POST /v1/rating/summary` | текущие рейтинги продавца (в т.ч. индекс цен, отмены, вовремя), индекс локализации, **флаги premium / premium_plus** | С | — | — |
| `POST /v1/rating/history` | значения рейтингов за период, штрафные баллы | И | глубина не указана | — |
| `POST /v2/review/list`, `/v2/review/count`, `/v2/review/info`, `/v1/review/comment/list` | отзывы: sku, rating (звёзды), text, published_at, order_status | И | фильтр published_from/to | **УО или PPro** |

> Звёздного рейтинга товара отдельным полем в API нет. Его можно считать по отзывам (нужна подписка УО или PPro). Альтернатива: ручная выгрузка отзывов из ЛК в папку `inbox/`.

### Оценка и отзывы своих товаров (с версии 1.2.0)

Сверено по снимку спецификации от 4.12.2026 (`docs/api_specs/seller_swagger_2026-12-04.json.gz`; фрагмент
методов отзывов — `docs/api_specs/seller_reviews_2026-12-04.json.gz`). Свежую спецификацию 9.12.2026 скачать
не удалось: docs.ozon.ru закрыт в среде разработки.

- **Готовой средней оценки товара в Seller API нет**: в `/v3/product/info/list` полей рейтинга и числа отзывов нет,
  `/v1/product/rating-by-sku` — контент-рейтинг (заполненность карточки), а не оценка покупателей,
  `/v1/rating/*` — рейтинг продавца целиком (`rating_review_avg_score_total`). Поэтому `snap_product_rating`
  не заводится.
- **Источник — `POST /v2/review/list`** (`/v1/review/list` устаревает). Тело: `filters.{published_from, published_to,
  skus, status (ALL/NEW/VIEWED/PROCESSED), order_status}`, `limit` 20–100, `sort_dir`, `last_id`; ответ:
  `reviews[]`, `has_next`, `last_id`. Поля отзыва: `id`, `sku`, `rating`, `published_at`, `status`, `order_status`,
  `is_rating_participant` (участвует ли в рейтинге товара), `text`, число фото, видео и комментариев.
  Текст не храним.
- **Подписка**: «Управление отзывами» или Premium Pro. Без неё Озон отвечает 403 → проверка доступа ставит
  `reviews = false`, сбор «Отзывы на товары» получает статус `skipped`, а не ошибку. Проба — `/v2/review/count` и
  `/v2/review/list`.
- **Как собираем** (`collectors/reviews.py`, таблица `hist_review`, ключ `shop + review_id`): первый сбор — все
  отзывы (без фильтра по дате, по `last_id`), дальше — опубликованные за последние 30 дней (или `history_days`),
  чтобы обновить статус и подхватить поздно опубликованные. Удалённые на Озоне отзывы у нас остаются.
- **Витрина**: `product_rating` — средняя оценка отзывов с `is_rating_participant` (неизвестно — считаем участвующим),
  опубликованных до конца дня по Москве; `product_reviews` — все отзывы на конец дня; `product_reviews_new` —
  опубликованные в этот день. Отзывы после дня в его значения не попадают. Как Озон округляет и взвешивает
  оценку на витрине, не документировано, поэтому значение может немного отличаться от карточки.

## Методы Performance API (реклама)

| Метод | Что отдаёт | И/С | Лимиты, глубина |
|---|---|---|---|
| `POST /api/client/token` | токен | — | 30 мин |
| `GET /api/client/campaign` | кампании: тип (`SKU` = оплата за клик, `SEARCH_PROMO` = оплата за заказ, `BANNER`, `VIDEO_BANNER`), статус, бюджет, размещение | С | — |
| `GET /api/client/campaign/{id}/v2/products`, `POST /campaign/search_promo/v2/products` | товары и ставки в кампаниях | С | — |
| `GET /api/client/statistics/daily/json` | по кампании и дню: показы, клики, расход, заказы шт. и ₽ | И | без дат отдаёт последние 7 дней |
| `GET /api/client/statistics/expense/json` | расход по дням: всего, со счёта, бонусами | И | — |
| `POST /api/client/statistics/json` (`groupBy=DATE`) → `GET /statistics/{UUID}` → `GET /statistics/report` | асинхронный отчёт **по SKU и дням** для CPC-кампаний | И | до 62 дней и 10 кампаний за выгрузку, 1 одновременная |
| `POST /api/client/statistics/products/sku` | CPC по SKU и дню: views, clicks, toCart, expense, orders, sales, **drr**, ctr | И, но только **со вчерашнего дня** | не тратит лимиты. Поэтому снимаем каждый день, а историю берём через асинхронный отчёт |
| `GET /api/client/statistics/campaign/product/json` | сводка CPC-кампаний с ДРР и типом продвижения | И | не тратит лимиты |
| `POST /api/client/statistic/orders/generate/json`, `GET /statistics/all_sku_promo/orders/generate/json` | **оплата за заказ: каждый заказ** с SKU, стоимостью, ставкой (% и ₽) и расходом | И | асинхронно |
| `POST /api/client/statistic/products/generate/json`, `GET /statistics/all_sku_promo/products/generate/json` | оплата за заказ по товарам: расход, заказы, продажи, ДРР | И | асинхронно |

Глубину истории рекламы документация не указывает. При первом запуске пойдём назад окнами по 62 дня, пока API отдаёт данные.

## Чего API не даёт и чем заменить

| Что нужно | Статус | Замена |
|---|---|---|
| История своих цен | только в ЛК | снимки `/v5/product/info/prices` каждые 3 ч |
| Цена покупателя «сейчас» и скидка Ozon в % | только PPro | без PPro берём `sale_price` из начислений по факту продажи; плюс папка для ручных выгрузок из ЛК |
| Аналитика (показы, позиция, конверсии) | P+ | без подписки только заказы и выручка за 3 мес. Замена: ручная выгрузка «Аналитика → Продажи» из ЛК в `inbox/`, программа её подхватит |
| Отзывы и звёздный рейтинг | УО или PPro | считаем по `/v2/review/list` (с 1.2.0); без подписки — сбор пропускается |
| История остатков, индекса цен, участия в акциях | только текущее | снимки |

## Дополнение от 4.12.2026: пункты 6–8 (проверено по той же спецификации)

| Что нужно | Метод | И/С | Что есть и чего нет |
|---|---|---|---|
| Полный отчёт заказов FBO, как в ЛК | `POST /v1/report/postings/create` (`delivery_schema=fbo`, `with.additional_data`, `with.customer_data`) → `POST /v1/report/info` → XLSX по ссылке | И | Отчёт асинхронный, файл **XLSX**, ссылка живёт ограниченное время. Список колонок в документации **не приведён**. Программа сохраняет все колонки отчёта как есть (JSON) и отдельно раскладывает известные: способ оплаты, сегмент, юрлицо, регион, город, кластеры, склад, «Сумма для расчёта тарифа», «Оплачено покупателем». Точные названия колонок сверю на первом настоящем файле. В `/v3/posting/fbo/list` из нужного есть только способ оплаты, юрлицо, Premium у покупателя, склад и кластеры. Город там **только для продавцов из СНГ**, поэтому регион берём из отчёта. |
| Карточки: название, описание, фото, атрибуты | `/v3/product/info/list` (фото, статусы, ошибки), `/v1/product/info/description`, `/v4/product/info/attributes` | С | Храним хеши описания и списка фото, атрибуты как JSON. Изменения записываем в отдельную таблицу. |
| Объединение карточек | `/v3/product/info/list` → `model_info.model_id`, `/v1/product/related-sku/get` | С | Состав объединения: все SKU с одним `model_id`. |
| Контент-рейтинг | `/v1/product/rating-by-sku` | С | — |
| Рейтинг продавца по дням | `/v1/rating/summary` (каждый день) + `/v1/rating/history` | С + И | Показатели: `rating_on_time`, `rating_order_accuracy`, `rating_price_*`, `rating_review_avg_score_total`, `rating_on_time_supply_delivery`, `rating_on_time_supply_cancellation`, `rating_reaction_time`, `rating_average_response_time`, `rating_replied_dialogs_ratio` и др. Плюс индекс локализации, флаги premium/premium_plus, штрафные баллы (`with_premium_scores`). |
| Отзывы | `/v2/review/list` | И | Подписка «Управление отзывами» или Premium Pro. У вас Premium Pro в обоих магазинах, значит должно работать в обоих; проверка доступа покажет. |
| Вопросы | `/v1/question/list` | И | В документации написано **Premium Plus**; работает ли с Premium Pro, покажет проверка доступа. |
| Число отзывов и средняя оценка на дату | считаем из собранных отзывов | — | Отзывы, опубликованные до начала сбора, программа подтянет при первом запуске, если API их отдаст. |
| Автоприменение акций, минимальная цена | `/v5/product/info/prices` | С | Уже собирается каждые 3 часа. |
| Повышенная скидка с картой Ozon Банка | `/v1/seller-actions/list` (тип `OZON_ACCOUNT_DISCOUNT`) + `/v1/seller-actions/products/list` | С | Есть. Отдельной настройки «соинвестирования по Ozon Карте» в API **нет**; фактическое софинансирование видно по каждой продаже в начислениях (`bonus`, `coinvestment`). |
| Купоны (промокоды), бонусы продавца, скидка от суммы, рассрочка | `/v1/seller-actions/list` (типы `VOUCHER_DISCOUNT`, `INDIVIDUAL_DISCOUNT_BY_PRODUCTS`, `DISCOUNT_WITH_CONDITION`, `MULTI_LEVEL_DISCOUNT_ON_AMOUNT`, `INSTALLMENT`): бюджет и расход бюджета | С | Есть. |
| Скидка за количество | `/v1/product/stairway-discount/by-quantity/get` | С | Бета. |
| «Отзывы за баллы» | — | — | **В Seller API нет.** Расход баллов виден в начислениях (`/v1/finance/accrual/*`, по типу начисления). Участие: ручная таблица или выгрузка из ЛК. |
| Среднее время доставки по кластерам | — | — | **В API нет.** Предлагаю класть выгрузку из ЛК в `manual/inbox`. |
| Локальность продаж, переплата, рекомендованные поставки | `/v1/analytics/local-sale/total`, `/v1/analytics/local-sale/items-clusters/info` (рекомендуемое количество к поставке по кластеру), `/clusters-items/info` | И (за период) | Бета. |
| Товары в пути, заявки на поставку с составом и датами | `/v1/analytics/stocks` (transit, requested), `/v3/supply-order/list` и `/get`, `/v1/supply-order/bundle` | С + И | — |
| Поисковые запросы и позиции | `/v1/analytics/product-queries` (+ `/details`), `/v1/search-queries/text`, `/top` | И | Позиция и конверсия требуют Premium, запросы по тексту — Premium Pro. Подписки у вас есть. По дням данные есть только за последний месяц, дальше только по неделям, поэтому собираем каждый день. |
| Комиссии и тарифы | `/v5/product/info/prices` → `commissions` (процент FBO, последняя миля, магистраль, возврат), эквайринг; `/v3/product/info/list` → `commissions` | С | Собирается в снимке цен; в справочник категорий добавим дневной снимок. |

## Цены конкурентов на Wildberries (с версии 1.1.0)

Официального API для чужих цен нет ни у Ozon, ни у WB. У WB есть **открытая карточка товара** — тот же JSON,
который сайт загружает в браузере; ключ не нужен. Адрес неофициальный и меняется (v1 → v2 → v4).

| Что | Как |
|---|---|
| Адрес | `GET https://card.wb.ru/cards/v4/detail?appType=1&curr=rub&dest=-1257786&spp=30&hide_dtype=13&ab_testing=false&lang=ru&nm=<nm1>;<nm2>;…` |
| Запасной | если основной ответил **404**, сборщик один раз пробует `https://card.wb.ru/cards/v2/detail` (тот же набор параметров). Оба адреса и регион (`dest`) меняются переменными `OZON_WB_CARD_URL`, `OZON_WB_CARD_FALLBACK`, `OZON_WB_DEST` без новой версии программы |
| Ответ | v4 — `{"products": [...]}`, v2 — `{"data": {"products": [...]}}`; разбираются оба |
| Поля | `id` (nm_id), `name`, `brand`, `supplier` (продавец), `reviewRating` (или `rating`), `nmFeedbacks` (или `feedbacks`), `totalQuantity`, `sizes[].price.{basic, product, total}`, `sizes[].stocks[].qty`; в старых версиях цена у товара — `salePriceU`, `priceU` |
| Единицы | **цены в копейках**: `product` 79900 = 799 ₽. Берём `price.product` (цена на витрине без персональной скидки и кошелька WB — запрос без авторизации) и `price.basic` (до скидки) |
| Нет в наличии | у размеров нет `price` и `stocks`, `totalQuantity` = 0 → `price` пусто, `in_stock` = 0, статус ok |
| Нет карточки | артикула просто нет в `products` → строка со `status='not_found'` |
| Лимиты | не опубликованы. Берём с запасом: пачки по 20 артикулов, не чаще 1 запроса в 2,5 с на всю программу; 429/5xx — повтор (до 3 раз) через общий `ozondata/http.py` |

Пример структуры ответа — `docs/api_specs/wb_card_detail_sample_2026-12-09.json.gz`. **Важно:** из среды, где
писалась версия 1.1.0, card.wb.ru был недоступен (сеть закрыта), поэтому адрес v4 и форма ответа взяты из
описания формата и сверены не на живом ответе. Проверка: «Настройки → Проверка доступа» (строка «Конкуренты WB»)
и первый ежедневный сбор — каждый ответ WB сохраняется в `raw/<магазин>/wb_public/`. Если адрес сменился,
проверка покажет «пропущено» (это не ошибка магазина), а сбор «Цены конкурентов WB» — ошибку с кодом WB;
тогда меняется `OZON_WB_CARD_URL`.

Ozon-конкурентов можно хранить в списке (`marketplace='ozon'`), но цены их не собираются: открытого API
для чужих карточек Ozon нет, а сбор со страниц сайта не делаем.

## Проверка от 9.12.2026 (версия 1.6.0): акции, состав оплаты покупателя, новые показатели

Сверено по тем же снимкам спецификаций (`seller_swagger_2026-12-04.json.gz`, `performance_swagger_2026-12-04.json.gz`).
Свежую документацию скачать не удалось: docs.ozon.ru закрыт в среде разработки. Живых данных магазинов в среде
разработки нет, поэтому цифры по составу оплаты и задержке считает сама программа на сервере:
`docker exec ozon_data python -m ozondata paycheck` (раздел ниже — что именно она сравнивает).

### Акции Озона по товарам и заказам
| Что | Где | Вывод |
|---|---|---|
| Акции в заказе | `/v3/posting/fbo/list` → `financial_data.products[].actions` — список строк (названия акций) | Уже хранится в `hist_posting_item.actions`. Пустой список хранится как NULL, поэтому «акций не было» и «Озон не прислал поле» не различаются. По нему — `action_units_share` и правило старта партии `action` |
| Тип акции | `/v1/actions` → `action_type` — «Тип акции», **список значений в документации не приведён** (в примере только `DISCOUNT`; у акций продавца — `DISCOUNT`, `VOUCHER_DISCOUNT`, `OZON_ACCOUNT_DISCOUNT` и др.) | Код эластичного бустинга в `action_type` не документирован. Акции «Эластичный бустинг» и «Максимальный бустинг» упоминаются только в описаниях методов |
| Эластичный бустинг у товара | `/v2/actions/products` → `current_boost`, `min_boost`, `max_boost`, `price_min_elastic`, `price_max_elastic` | С 1.6.0 сохраняются в `snap_action_product`. `elastic_boost = 1`, если название или тип акции содержит «эластичн»/ELASTIC **или** у товара заполнены границы цены `price_min/max_elastic` (по документации они есть только у этих акций). Если на живых данных тип окажется другим — проверка по названию и границам цены всё равно сработает |
| Участие в акции по дням | только снимок (`/v2/actions/products` отдаёт текущее состояние) | `action_days` считается по ежедневным снимкам с начала сбора; раньше начала сбора серия неизвестна |

### Стратегии ценообразования
`/v1/pricing-strategy/list` (стратегии: `type` MIN_EXT_PRICE — системная, COMP_PRICE — своя; `enabled`) и
`/v1/pricing-strategy/products/list` (product_id стратегии). Подписка в документации не указана. Собирается раз
в день (`snap_pricing_strategy`, витрина `pricing_strategy`); история — только со дня начала сбора.

### Цена с Ozon Картой — **не собирается: в API её нет**
В `/v5/product/info/prices` (все поля `items[]`: `price.{price, old_price, min_price, marketing_seller_price,
net_price, retail_price, vat, …}`, `commissions`, `marketing_actions`, `price_indexes`, `acquiring`) и в
`/v1/product/prices/details` (`customer_price`, `price`, `discount_percent`, индексы) поля «цена с Ozon Картой» нет.
В спецификации нет ни одного упоминания «Ozon Карт»; есть только акция продавца `OZON_ACCOUNT_DISCOUNT`
(«повышенная скидка с картой Ozon Банка») в `/v1/seller-actions/list` — это настройка акции продавца, а не цена.
Колонка `ozon_card_price_eod` не заводится. Косвенно: `hist_posting.is_ozon_bank` (способ оплаты картой Ozon Банка)
и доля таких оплат `ozon_bank_share`.

### Вопросы покупателей
`/v1/question/list` (фильтр `date_from`/`date_to`/`status`, `last_id`, `limit` ≤ 100; поля `id`, `sku`,
`published_at`, `status`, `answers_count`, текст и автор), `/v1/question/count`, `/v1/question/top-sku`. В
документации у всех — «Доступно для продавцов с подпиской Premium Plus». С 1.6.0 сбор `questions`
(`hist_question`, без текста и автора), проверка доступа — по `/v1/question/list`; без доступа — `skipped`.

### Реклама по типам
Тип кампании — `advObjectType` (`SKU` — оплата за клик, `SEARCH_PROMO` — оплата за заказ, `BANNER`,
`VIDEO_BANNER`), место — `placement` (`PLACEMENT_TOP_PROMOTION` — поиск, `PLACEMENT_SEARCH_AND_CATEGORY` — поиск
и рекомендации, `PLACEMENT_PDP` — карточка, `PLACEMENT_OVERTOP`, `PLACEMENT_TILE_MAIN` — главная). Расход по
товарам Озон отдаёт только для «оплаты за клик» и «оплаты за заказ»; баннеры — только по кампании
(`hist_ad_campaign_day`), разложить их по товарам нельзя. Поэтому в витрине:
`ads_expense_search` = «оплата за заказ» (продвижение в поиске) + «оплата за клик» с размещением «поиск»;
`ads_expense_banner` = остальная «оплата за клик» (трафареты: поиск и рекомендации, карточка, главная).

### Новые и повторные покупатели — **не собирается: в API нет**
Ни в `/v3/posting/fbo/list`, ни в отчёте заказов, ни в начислениях нет признака первого заказа покупателя
(в спецификации нет полей вроде `first_order`, `is_first`, «новый покупатель»), а в ответе `/v3/posting/fbo/list`
нет и идентификатора покупателя, по которому можно было бы посчитать повторные заказы самим. Есть только
`is_premium` и `is_legal`, они уже в витрине.

### Состав «оплаты покупателя»
| Источник | Поле | Что говорит документация |
|---|---|---|
| `/v3/posting/fbo/list` | `financial_data.products[].price` | «Цена товара с учётом акций, кроме акций за счёт Ozon». **Поля цены покупателя нет** — поэтому `hist_posting_item.customer_price` берётся из отчёта ЛК |
| `/v1/report/postings/create` (FBO) | «Оплачено покупателем» → `hist_fbo_report.paid_total` / `customer_price` | Колонки отчёта в документации не описаны; что входит в сумму, не сказано |
| `/v1/finance/accrual/by-day` | `commission.sale_price` | «Цена покупателя» |
| — | `commission.bonus` | «Начислено баллов за скидки» — Озон доплачивает продавцу баллы, которыми покупатель оплатил часть цены |
| — | `commission.coinvestment` | «Начислено по программе партнёров» |
| `/v1/report/finance/realization/*` | `bonus`, `bank_coinvestment`, `stars`, `pick_up_point_coinvestment` | «Баллы за скидки»; «Выплаты по механикам лояльности партнёров: зелёные цены / звёзды / АПВЗ» |
| `/v1/finance/balance` | `points_for_discounts`, `partner_programs` | «Баллы за скидки», «партнёрские программы» в продажах и возвратах |

Выводы по документации:
- **Баллы Озона** — есть отдельное поле (`bonus`) в начислениях по каждому товару отправления; с 1.0.0 оно
  хранится в `hist_accrual` (kind = bonus), с 1.6.0 сумма за день — в витрине `fin_points` (на дату начисления).
  Программы партнёров (`coinvestment`) — `fin_partner`.
- **Промокоды и купоны** продавца — это акции продавца (`VOUCHER_DISCOUNT`), они входят в цену продавца
  (`marketing_seller_price`, `price` в заказе). Промокоды за счёт Озона отдельным полем **нигде не приходят**.
- **Скидка за оплату Ozon Картой** и **персональные скидки** отдельным полем **нигде не приходят**; видно только
  способ оплаты (`payment_type_group_name` → `is_ozon_bank`).
- Входят ли баллы в «Оплачено покупателем» отчёта, документация **не говорит**. Это проверяет
  `python -m ozondata paycheck`: по одним и тем же отправлениям сравнивает «Оплачено покупателем» (отчёт ЛК) с
  «Ценой покупателя» в начислениях и смотрит, равна ли разница начисленным баллам/партнёрским программам на штуку.
  Если разница ≈ баллам — «Оплачено покупателем» это деньги без баллов, а скидка Озона в витрине
  (`ozon_discount_orders_pct`, кривые скидки) включает и баллы. Если разницы нет — баллы уже внутри оплаты.
- `hist_posting_item.customer_price` и `hist_fbo_report.customer_price` по построению одно и то же (первое
  копируется из второго); `paycheck` проверяет и это (строки, где в заказах пусто, — ещё не перенесены).

### Задержка оплаты
Отчёт ЛК пересобирается каждый день за 30 дней, поэтому «Оплачено покупателем» может появиться не в день заказа.
С 1.6.0 в `hist_fbo_report` запоминаются `first_seen_at` (когда строка впервые появилась) и `paid_first_seen_at`
(когда впервые появилась оплата). `paycheck` считает распределение «дней от заказа до появления оплаты» только по
строкам, которые программа увидела не позже следующего дня после заказа (иначе за задержку сошла бы загрузка
истории), — точность сутки (сбор раз в день). Второй ряд — дней от заказа до первого начисления продажи
(`sale_price`), т. е. до доставки. Первые честные цифры появятся через несколько дней работы 1.6.0; до этого
отчёт покажет «0 строк». В витрине `paid_known_share` — доля штук без отмен, у которых цена покупателя уже
известна. Это показатель полноты данных на момент пересчёта (он растёт задним числом), поэтому ozon_ml
**не должна** брать его как признак дня — только как фильтр «день уже полный».

### Часовой пояс
`date_msk` заказа считается от `created_at` (UTC, с «Z») с переводом в Москву (UTC+3, без летнего времени):
23:30 МСК — тот же день, 00:30 МСК — следующий (тест `tests/test_v140.py::MoscowDayTest`). Время без зоны тоже
считается UTC. В отчёте ЛК «Принят в обработку» уже московское — дата берётся как есть (форматы
«2026-12-01 23:30:00» и «01.12.2026 23:30»).

### Что не зависит от будущего
Для ozon_ml значения дня D считаются только по событиям до конца D по Москве: акции и бустинг — по снимку дня
и прошлым снимкам; состав заказов, акции в заказе и кластер — по заказам дня **включая отменённые** (отмена
случается позже); главный кластер — по 28 дням до D; вопросы — по дате публикации; возраст карточки и первый
остаток — не позже D; изменение конкурентов — к D−1. Исключение — `paid_known_share` (см. выше).
