# Словарь данных

Файл создаётся командой `python -m ozondata dictionary` из описания таблиц в коде (`ozondata/db.py`), поэтому всегда совпадает с базой.

Общее: `shop` — код магазина, `collected_at` — когда строка записана (UTC). Даты `date_msk` и слоты `slot` — по Москве. Таблицы связываются по `shop + sku + дата`, а где есть отправление — по `posting_number`.

## `runs` — Запуски сборщика

- Тип: служебная
- Источник: `программа`
- Ключ (повтор не создаёт дублей): `run_id`
- Период при выгрузке: по колонке `started_at`

| Колонка | Тип | Что значит |
|---|---|---|
| `run_id` | INTEGER | Номер запуска |
| `trigger` | TEXT | schedule — по расписанию, manual — кнопкой или из командной строки |
| `what` | TEXT | Что собиралось (группы через запятую) |
| `shops` | TEXT | Магазины через запятую |
| `started_at` | TEXT | Начало, UTC |
| `finished_at` | TEXT | Конец, UTC |
| `status` | TEXT | running, ok, partial (часть методов упала), error |
| `summary` | TEXT | Короткий отчёт: что собрано, сколько строк, что упало |

## `run_methods` — Результат каждого сборщика в запуске

- Тип: служебная
- Источник: `программа`
- Ключ (повтор не создаёт дублей): `run_id + shop + collector`
- Период при выгрузке: по колонке `started_at`

| Колонка | Тип | Что значит |
|---|---|---|
| `run_id` | INTEGER | Номер запуска (runs.run_id) |
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `collector` | TEXT | Сборщик (prices, products, …) |
| `status` | TEXT | ok, skipped (нет прав или подписки), error |
| `rows` | INTEGER | Сколько строк записано |
| `requests` | INTEGER | Сколько запросов к Озону |
| `seconds` | REAL | Длительность |
| `error` | TEXT | Текст ошибки |
| `started_at` | TEXT | Начало, UTC |

## `snapshot_slots` — Плановые слоты снимков

- Тип: служебная
- Источник: `программа`
- Ключ (повтор не создаёт дублей): `shop + kind + slot`
- Период при выгрузке: по колонке `slot`

| Колонка | Тип | Что значит |
|---|---|---|
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `kind` | TEXT | prices — снимки цен (каждые N часов), daily — ежедневный сбор |
| `slot` | TEXT | Плановое время слота по Москве, YYYY-MM-DDTHH:MM |
| `status` | TEXT | ok, partial, failed, missed (программа была выключена — не догоняется) |
| `run_id` | INTEGER | Запуск, который закрыл слот |
| `done_at` | TEXT | Когда слот закрыт, UTC |

## `raw_responses` — Сырые ответы Озона (указатели на файлы)

- Тип: служебная
- Источник: `все методы`
- Ключ (повтор не создаёт дублей): `id`
- Период при выгрузке: по колонке `collected_at`

| Колонка | Тип | Что значит |
|---|---|---|
| `id` | INTEGER | Номер |
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `api` | TEXT | seller или performance |
| `method` | TEXT | Путь метода, например /v5/product/info/prices |
| `http_status` | INTEGER | HTTP-код ответа |
| `file` | TEXT | Файл относительно папки raw/ (JSON, сжатый gzip) |
| `run_id` | INTEGER | Запуск |
| `collected_at` | TEXT | Когда строка записана или обновлена, UTC (ISO 8601) |

## `probe_results` — Проверка доступа к методам

- Тип: служебная
- Источник: `пробный режим`
- Ключ (повтор не создаёт дублей): `shop + api + method`

| Колонка | Тип | Что значит |
|---|---|---|
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `api` | TEXT | seller или performance |
| `method` | TEXT | Путь метода |
| `block` | TEXT | Блок данных (Товары, Цены, …) |
| `seq` | INTEGER | Порядок проверки |
| `status` | TEXT | ok, no_access (403/401 — нет прав или подписки), error, not_configured |
| `http_status` | INTEGER | HTTP-код |
| `message` | TEXT | Ответ Озона или пояснение |
| `collected_at` | TEXT | Когда строка записана или обновлена, UTC (ISO 8601) |

## `sku_groups` — Группы SKU (партии одной модели)

- Тип: справочник (текущее состояние, обновляется)
- Источник: `программа предлагает, можно править`
- Ключ (повтор не создаёт дублей): `shop + sku`

| Колонка | Тип | Что значит |
|---|---|---|
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `sku` | INTEGER | SKU Ozon |
| `offer_id` | TEXT | Артикул |
| `group_key` | TEXT | Группа — одна модель, у каждой партии которой свой SKU |
| `source` | TEXT | auto — предложено программой, manual — задано вручную (программа не меняет) |
| `collected_at` | TEXT | Когда строка записана или обновлена, UTC (ISO 8601) |

## `dim_product` — Товары

- Тип: справочник (текущее состояние, обновляется)
- Источник: `/v3/product/list + /v3/product/info/list`
- Ключ (повтор не создаёт дублей): `shop + product_id`

| Колонка | Тип | Что значит |
|---|---|---|
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `product_id` | INTEGER | ID товара Ozon (product_id) |
| `sku` | INTEGER | SKU Ozon (основной; при FBO и FBS с одним SKU — схема SDS) |
| `offer_id` | TEXT | Артикул продавца |
| `name` | TEXT | Название |
| `barcode` | TEXT | Штрихкоды через запятую |
| `description_category_id` | INTEGER | ID категории |
| `type_id` | INTEGER | ID типа товара |
| `model_id` | INTEGER | ID модели (объединённая карточка) |
| `created_at` | TEXT | Когда товар создан в Озоне |
| `updated_at` | TEXT | Когда товар последний раз менялся |
| `is_archived` | INTEGER | 1 — в архиве (вручную или автоматически) |
| `is_discounted` | INTEGER | 1 — уценённый товар |
| `is_super` | INTEGER | 1 — супер-товар |
| `status` | TEXT | Статус товара (status_name) |
| `moderate_status` | TEXT | Статус модерации |
| `visible` | INTEGER | 1 — виден покупателям (есть цена и остаток) |
| `vat` | TEXT | Ставка НДС |
| `volume_weight` | REAL | Объёмный вес |
| `first_seen_at` | TEXT | Когда программа впервые увидела товар, UTC |
| `collected_at` | TEXT | Когда строка записана или обновлена, UTC (ISO 8601) |

## `dim_sku` — SKU и связь с товаром и артикулом

- Тип: справочник (текущее состояние, обновляется)
- Источник: `/v3/product/info/list (sources)`
- Ключ (повтор не создаёт дублей): `shop + sku`

| Колонка | Тип | Что значит |
|---|---|---|
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `sku` | INTEGER | SKU Ozon |
| `product_id` | INTEGER | ID товара |
| `offer_id` | TEXT | Артикул |
| `source` | TEXT | Схема SKU: SDS, FBO, FBS |
| `first_seen_at` | TEXT | Когда программа впервые увидела SKU, UTC |
| `collected_at` | TEXT | Когда строка записана или обновлена, UTC (ISO 8601) |

## `snap_price` — Снимки цен и индекса цен

- Тип: снимок — API отдаёт только «на сейчас», сохраняется каждый запуск
- Источник: `/v5/product/info/prices`
- Ключ (повтор не создаёт дублей): `shop + slot + product_id`
- Период при выгрузке: по колонке `date_msk`

| Колонка | Тип | Что значит |
|---|---|---|
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `slot` | TEXT | Слот снимка по Москве, YYYY-MM-DDTHH:MM |
| `snapshot_at` | TEXT | Фактическое время снимка, UTC |
| `date_msk` | TEXT | Дата снимка по Москве |
| `product_id` | INTEGER | ID товара |
| `sku` | INTEGER | SKU (из справочника товаров) |
| `offer_id` | TEXT | Артикул |
| `price` | REAL | Цена продавца без акций (выше неё цену для покупателя не поднимут) |
| `old_price` | REAL | Цена до скидки — зачёркнутая |
| `min_price` | REAL | Минимальная цена (порог для автоакций и стратегий) |
| `marketing_seller_price` | REAL | Цена с учётом акций продавца, без скидки за счёт Ozon |
| `net_price` | REAL | Себестоимость, если указана |
| `retail_price` | REAL | Цена поставщика по договору |
| `currency` | TEXT | Валюта цен |
| `auto_action_enabled` | INTEGER | 1 — включено автоприменение акций |
| `auto_add_to_actions_enabled` | INTEGER | 1 — включено автодобавление в акции |
| `ozon_actions_exist` | INTEGER | 1 — к товару можно применить акцию за счёт Ozon |
| `seller_actions_count` | INTEGER | Сколько маркетинговых акций продавца действует |
| `seller_actions_json` | TEXT | Акции продавца: название, даты, скидка (JSON) |
| `color_index` | TEXT | Итоговый индекс цены: SUPER, GREEN, YELLOW, RED, WITHOUT_INDEX |
| `idx_ozon_value` | REAL | Индекс цены относительно конкурентов на Ozon |
| `idx_ozon_color` | TEXT | Цвет индекса на Ozon |
| `idx_ozon_min_price` | REAL | Минимальная цена конкурентов на Ozon (в валюте продавца) |
| `idx_external_value` | REAL | Индекс относительно других площадок |
| `idx_external_color` | TEXT | Цвет индекса по другим площадкам |
| `idx_external_min_price` | REAL | Минимальная цена конкурентов на других площадках |
| `idx_self_value` | REAL | Индекс относительно вашей цены на других площадках |
| `idx_self_color` | TEXT | Цвет индекса по вашим площадкам |
| `idx_self_min_price` | REAL | Ваша минимальная цена на других площадках |
| `sales_percent_fbo` | REAL | Комиссия за продажу FBO, % |
| `fbo_deliv_to_customer` | REAL | Последняя миля FBO, ₽ |
| `fbo_direct_flow_min` | REAL | Магистраль FBO от, ₽ |
| `fbo_direct_flow_max` | REAL | Магистраль FBO до, ₽ |
| `fbo_return_flow` | REAL | Возврат и отмена FBO, ₽ |
| `acquiring` | REAL | Максимальная комиссия за эквайринг, ₽ |
| `volume_weight` | REAL | Объёмный вес |
| `collected_at` | TEXT | Когда строка записана или обновлена, UTC (ISO 8601) |

## `snap_price_details` — Снимки цены покупателя (Premium Pro)

- Тип: снимок — API отдаёт только «на сейчас», сохраняется каждый запуск
- Источник: `/v1/product/prices/details`
- Ключ (повтор не создаёт дублей): `shop + slot + sku`
- Период при выгрузке: по колонке `date_msk`

| Колонка | Тип | Что значит |
|---|---|---|
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `slot` | TEXT | Слот снимка по Москве |
| `snapshot_at` | TEXT | Фактическое время снимка, UTC |
| `date_msk` | TEXT | Дата снимка по Москве |
| `sku` | INTEGER | SKU |
| `offer_id` | TEXT | Артикул |
| `customer_price` | REAL | Цена, которую видит покупатель |
| `price` | REAL | Цена продавца без акций |
| `ozon_discount_percent` | REAL | Скидка за счёт Ozon, % |
| `buyer_to_seller_ratio` | REAL | customer_price / price |
| `external_min_price` | REAL | Минимальная цена конкурента (по первому индексу) |
| `external_price_index` | REAL | Индекс цены относительно конкурента |
| `external_url` | TEXT | Ссылка на товар конкурента |
| `self_min_price` | REAL | Ваша минимальная цена на других площадках |
| `self_price_index` | REAL | Индекс относительно ваших площадок |
| `wb_index` | REAL | Индекс цены на Wildberries |
| `wb_min_price` | REAL | Минимальная цена на Wildberries |
| `indexes_json` | TEXT | Все индексы как пришли (JSON) |
| `collected_at` | TEXT | Когда строка записана или обновлена, UTC (ISO 8601) |

## `mart_daily_sku` — Витрина по дням: магазин × SKU × дата

- Тип: витрина — считается из других таблиц
- Источник: `считается из снимков и истории после каждого сбора`
- Ключ (повтор не создаёт дублей): `shop + sku + date_msk`
- Период при выгрузке: по колонке `date_msk`
- Колонки заказов, выручки, ДРР, остатков, акций, рейтинга добавляются по мере подключения блоков.

| Колонка | Тип | Что значит |
|---|---|---|
| `shop` | TEXT | Код магазина (M1, M2, …) из настроек |
| `date_msk` | TEXT | Дата по Москве |
| `sku` | INTEGER | SKU |
| `product_id` | INTEGER | ID товара |
| `offer_id` | TEXT | Артикул |
| `name` | TEXT | Название товара |
| `group_key` | TEXT | Группа SKU (модель) — sku_groups |
| `price_eod` | REAL | Цена продавца без акций на конец дня (последний снимок дня) |
| `old_price_eod` | REAL | Зачёркнутая цена на конец дня |
| `min_price_eod` | REAL | Минимальная цена на конец дня |
| `seller_price_eod` | REAL | Цена с акциями продавца (marketing_seller_price) на конец дня |
| `seller_price_avg` | REAL | Средняя цена с акциями продавца по снимкам дня |
| `customer_price_eod` | REAL | Цена покупателя на конец дня (Premium Pro) |
| `customer_price_avg` | REAL | Средняя цена покупателя по снимкам дня |
| `buyer_share_eod` | REAL | Доля: цена покупателя / цена с акциями продавца, конец дня |
| `buyer_share_avg` | REAL | Та же доля, среднее по снимкам дня |
| `ozon_discount_pct_eod` | REAL | Скидка за счёт Ozon, %, конец дня |
| `color_index_eod` | TEXT | Индекс цены (цвет) на конец дня |
| `idx_ozon_value_eod` | REAL | Индекс цены относительно конкурентов на Ozon, конец дня |
| `idx_external_value_eod` | REAL | Индекс относительно других площадок, конец дня |
| `auto_action_enabled_eod` | INTEGER | Автоприменение акций включено, конец дня |
| `seller_actions_count_eod` | INTEGER | Сколько акций продавца действует, конец дня |
| `price_changes` | INTEGER | Сколько раз за день менялась цена с акциями продавца (по снимкам) |
| `snapshots` | INTEGER | Сколько снимков цен было за день |
| `snapshot_missed` | INTEGER | 1 — в этот день были пропущенные слоты снимков |
| `collected_at` | TEXT | Когда строка записана или обновлена, UTC (ISO 8601) |
