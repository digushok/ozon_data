# Предлагаемая схема хранения (черновик, ждёт подтверждения)

## Принципы
- Одна база SQLite `data/ozon.db`. Сырые ответы лежат отдельно: `data/raw/{shop}/{method}/{YYYY-MM-DD}/{HHMMSS}_{n}.json.gz`, индекс по ним в таблице `raw_responses`. Из сырых данных можно заново собрать все таблицы (`rebuild`).
- Во всех таблицах есть `shop` (внутренний ключ магазина; название — в `dim_shop`) и `collected_at` (UTC). Даты бизнес-событий храним в **московском времени** (`date_msk`), потому что так считает ЛК Ozon.
- Связь между таблицами: `shop + sku + date`, а где есть отправление, ещё `posting_number`.
- **Снимки** (`snap_*`): ключ `shop + snapshot_at + объект`. Есть поле `slot` (например `2026-12-04T09:00`), чтобы видеть пропущенные слоты.
- **История** (`hist_*`): upsert по естественному ключу. Последнее значение перезаписывает старое; поле `first_seen_at` сохраняется.
- Деньги храним как REAL в рублях.
- Резервная копия — «Данные → Скачать всю базу» (`ozondata/backup.py`): база через SQLite backup + по выбору
  settings.json, магазины без ключей, shops.json с ключами, raw/, logs/ одним zip с README.txt.

## Служебные таблицы
| Таблица | Ключ | Назначение |
|---|---|---|
| `runs` | run_id | запуск: shop, what, started_at, finished_at, status |
| `run_methods` | run_id, shop, method | строк получено и записано, ошибка, длительность |
| `snapshot_slots` | shop, kind, slot | плановые слоты снимков: `ok`, `missed` (компьютер был выключен) или `failed` |
| `raw_responses` | id | shop, method, request_hash, path к файлу, http_status, collected_at |
| `sync_state` | shop, stream | до какой даты догружена история (для backfill и инкремента) |

## Справочники (обновляются снимком, храним текущее и историю изменений)
| Таблица | Ключ | Основные колонки |
|---|---|---|
| `dim_shop` | shop | name (название из «Настроек» — его показывать людям), enabled (0 — выключен или удалён, история остаётся), updated_at; без ключей API и секретов, обновляется при сохранении магазина и в начале сбора |
| `dim_product` | shop, product_id | sku, offer_id, name, barcode, description_category_id, type_id, brand, model_id, created_at, is_archived, is_super, **batch_group** (см. вопросы) |
| `dim_sku` | shop, sku | product_id, offer_id (связь SKU, товара и артикула; у новых партий новые SKU) |
| `dim_warehouse`, `dim_cluster` | id | имя, кластер, тип |
| `dim_action` | shop, action_id | title, action_type, date_start/end, discount_type/value, is_voucher, with_targeting |
| `dim_accrual_type` | type_id | название, группа |
| `dim_ad_campaign` | shop, campaign_id | title, adv_object_type (CPC, CPO…), state, budget, placement |

## Снимки
| Таблица | Источник | Частота | Ключ и колонки |
|---|---|---|---|
| `snap_price` | `/v5/product/info/prices` | каждые 3 ч | shop, slot, product_id → sku, offer_id, price, old_price, min_price, marketing_seller_price, net_price, auto_action_enabled, auto_add_enabled, ozon_actions_exist, seller_actions_json, sales_percent_fbo, fbo_logistics…, acquiring, color_index, idx_ozon_value/color/min_price, idx_external_value/color/min_price, idx_self_value/color/min_price |
| `snap_price_details` | `/v1/product/prices/details` (если есть PPro) | каждые 3 ч | shop, slot, sku → customer_price, ozon_discount_percent, idx… |
| `snap_action_product` | `/v2/actions/products` и `/candidates` | 1 раз в день (можно чаще) | shop, snapshot_date, action_id, product_id → status (participating или candidate), add_mode, action_price, max_action_price, alert_max_action_price, price, marketplace_seller_price, min_seller_price, boost… |
| `snap_action` | `/v1/actions` | 1 раз в день | is_participating, участвующих и потенциальных товаров |
| `snap_autoadd` | `/v2/actions/auto-add/products/list` | 1 раз в день | товары в автодобавлении |
| `snap_stock_cluster` | `/v1/analytics/stocks` | 1 раз в день | shop, snapshot_at, sku, warehouse_id → cluster_id, available, valid, transit, requested, inbound, returns…, ads, idc, turnover_grade |
| `snap_turnover` | `/v1/analytics/turnover/stocks` | 1 раз в день | sku → ads60, idc, turnover, grades |
| `snap_seller_rating` | `/v1/rating/summary` | 1 раз в день | rating → value, status, пороги; premium-флаги |
| `snap_content_rating` | `/v1/product/rating-by-sku` | 1 раз в день | sku → rating, группы |
| `snap_ad_campaign_products` | Performance: товары и ставки в кампаниях | 1 раз в день | campaign_id, sku → bid, статус |

## История (upsert, по умолчанию перезагружаем последние 14 дней)
| Таблица | Источник | Ключ | Колонки |
|---|---|---|---|
| `hist_posting` | `/v3/posting/fbo/list` | shop, posting_number | order_number, status, substatus, created_at, in_process_at, date_msk, warehouse_id, cluster_from, cluster_to, payment_type, is_premium_buyer, cancel_reason, cancel_initiator, cancel_type |
| `hist_posting_item` | там же, financial_data | shop, posting_number, sku | offer_id, qty, price (цена продавца с его акциями), old_price, total_discount_value/percent, payout, commission_amount/percent, actions_json |
| `hist_accrual` | `/v1/finance/accrual/by-day` | shop, accrual_id, sku, type_id | date, unit_number (posting), category, accrued_amount |
| `hist_accrual_item` | там же, posting.products.commission | shop, accrual_id, posting_number, sku | **sale_price (цена покупателя)**, seller_price, sale_amount, sale_commission, commission, **bonus**, **coinvestment**, delivery_total |
| `hist_realization_row` | отчёт о реализации (месячный и позаказный) | shop, report_number, row_number | sku, offer_id, seller_price_per_instance, qty, bonus, standard_fee, bank_coinvestment, stars, pup_coinvestment, total, return_* |
| `hist_analytics_daily` | `/v1/analytics/data` | shop, date, sku | revenue, ordered_units, (P+) hits_view*, hits_tocart*, session_view*, conv_*, position_category, returns, cancellations, delivered_units |
| `hist_return` | `/v1/returns/list` | shop, return_id | posting_number, sku, type, reason, return_date, final_moment, status, compensation, price |
| `hist_disposal` | `/v1/analytics/decommissioned-goods` | shop, row_key | date, sku, posting_number, reason, quantity, disposal_fee, compensation |
| `hist_supply_order` / `hist_supply_item` | `/v3/supply-order/*`, `/v1/supply-order/bundle` | shop, supply_order_id (+sku) | статус, склад, даты, количество план и факт |
| `hist_seller_rating` | `/v1/rating/history` | shop, rating, date_from | value, status |
| `hist_review` | `/v2/review/list` (если есть подписка) | shop, review_id | sku, rating, published_at, order_status, text |
| `hist_ad_daily_campaign` | `statistics/daily` + `expense` | shop, campaign_id, date | views, clicks, expense, expense_bonus, orders, revenue |
| `hist_ad_daily_sku` | `statistics/products/sku` и асинхронный отчёт | shop, campaign_id, sku, date | views, clicks, to_cart, expense, orders, sales, drr, avg_cpc |
| `hist_ad_cpo_order` | заказы в оплате за заказ (выбранные и все товары) | shop, order_number, sku, date | cost, bid_pct, bid_rub, expense, source |

## Витрина `mart_daily_sku` (shop, sku, date_msk)
Пересчитывается после каждого сбора за затронутые даты.

| Колонка | Как считается |
|---|---|
| offer_id, product_id, name, batch_group | dim_product / dim_sku |
| orders_units, orders_revenue_seller | hist_posting_item по created_at (без отменённых и с ними, двумя колонками) |
| avg_seller_price | среднее `price` из posting_item (цена продавца после его акций) |
| avg_buyer_price | среднее `sale_price` из начислений по этим отправлениям (появляется после доставки). Если есть PPro, ещё и customer_price из снимка |
| buyer_to_seller_ratio | avg_buyer_price / avg_seller_price |
| ozon_bonus_sum, coinvestment_sum | из hist_accrual_item |
| visits, impressions, position, conv_tocart… | hist_analytics_daily (P+) |
| cancellations, returns | hist_posting (cancelled) и hist_return по дате события |
| ad_spend, ad_orders, ad_revenue, drr | hist_ad_daily_sku + hist_ad_cpo_order; drr = ad_spend / orders_revenue |
| price_eod, old_price_eod, min_price_eod, color_index_eod, color_index_score_eod (SUPER 4 … RED 1), idx_ozon_value_eod | последний снимок дня из snap_price |
| in_actions_count, action_ids, max_action_discount | snap_action_product за день |
| stock_available_eod, stock_transit_eod | snap_stock_cluster (сумма по кластерам) |
| content_rating, product_rating, product_reviews, product_reviews_new | snap_content_rating, hist_review (накопительно по дате публикации) |
| snapshot_missed_flag | если в этот день есть пропущенные слоты снимков |
| action_days, boost_max, elastic_boost (1.6.0) | snap_action_product + snap_action: серия дней в акциях, MAX(current_boost), эластичный бустинг по названию/типу акции или price_min/max_elastic |
| action_units_share, multi_item_share, top_cluster_share, clusters_to_count (1.6.0) | hist_posting_item + hist_posting по всем заказам дня (с отменами): actions, состав заказа, cluster_to; главный кластер — за 28 дней до дня |
| paid_known_share (1.6.0) | доля штук без отмен с customer_price > 0 — полнота данных на момент пересчёта |
| fin_points, fin_partner (1.6.0) | hist_accrual kind=bonus / coinvestment на дату начисления |
| pricing_strategy, card_age_days, in_stock_since (1.6.0) | snap_pricing_strategy; dim_product.created_at; первый остаток FBO (snap_stock_cluster) или заказ FBO |
| questions_total, questions_new (1.6.0) | hist_question накопительно по дате публикации |
| ads_expense_search, ads_expense_banner (1.6.0) | «оплата за заказ» + «оплата за клик» с размещением «поиск» / остальная «оплата за клик» (размещение — ad_campaigns.placement) |
| comp_wb_in_stock_change (1.6.0) | snap_competitor_price: в наличии сегодня − вчера по одним и тем же конкурентам |
