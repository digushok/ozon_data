"""База SQLite: описание таблиц (оно же — словарь данных), создание и запись с upsert.

Каждая таблица описана один раз в TABLES: из описания строятся CREATE TABLE, уникальный ключ
для upsert, фильтр периода при выгрузке и docs/03_data_dictionary.md.
"""
from contextlib import contextmanager
from operator import itemgetter
import sqlite3
import threading

from . import config


def T(name, title, kind, source, key, columns, period=None, note="", indexes=()):
    return {"name": name, "title": title, "kind": kind, "source": source, "key": key,
            "columns": columns, "period": period, "note": note, "indexes": list(indexes)}


SHOP = ("shop", "TEXT", "Внутренний ключ магазина; название — в dim_shop")
COLLECTED = ("collected_at", "TEXT", "Когда строка записана или обновлена, UTC (ISO 8601)")

TABLES = [
    # ---------------- служебные ----------------
    T("runs", "Запуски сборщика", "service", "программа", ["run_id"], [
        ("run_id", "INTEGER", "Номер запуска"),
        ("trigger", "TEXT", "schedule — по расписанию, manual — кнопкой или из командной строки, fresh — по просьбе «Поставок» (вкладка «Цены»), export и export_mart — перед выгрузкой (второй — с пересчётом витрины)"),
        ("what", "TEXT", "Что собиралось (группы через запятую)"),
        ("shops", "TEXT", "Магазины через запятую"),
        ("started_at", "TEXT", "Начало, UTC"),
        ("finished_at", "TEXT", "Конец, UTC"),
        ("status", "TEXT", "running, ok, partial (часть методов упала), error, stopped (остановлен кнопкой, с 1.18.0)"),
        ("summary", "TEXT", "Короткий отчёт: что собрано, сколько строк, что упало"),
    ], period="started_at"),
    T("run_methods", "Результат каждого сборщика в запуске", "service", "программа",
      ["run_id", "shop", "collector"], [
        ("run_id", "INTEGER", "Номер запуска (runs.run_id)"), SHOP,
        ("collector", "TEXT", "Сборщик (prices, products, …)"),
        ("status", "TEXT", "ok, skipped (нет прав или подписки, ключи не заданы), error"),
        ("rows", "INTEGER", "Сколько строк записано; пусто — сборщик не отработал (ошибка, нет доступа), это не «0 строк»"),
        ("requests", "INTEGER", "Сколько запросов к Озону (для competitors_wb — к WB)"),
        ("seconds", "REAL", "Длительность"),
        ("error", "TEXT", "Текст ошибки"),
        ("started_at", "TEXT", "Начало, UTC"),
        ("outcome", "TEXT", "Итог подробнее (с 1.8.0): data — есть строки, empty — источник ответил успешно, но пусто, "
            "no_access — нет прав или подписки (отзывы, вопросы…), not_configured — ключи не заданы, "
            "parallel — не повторялся: собран параллельным запуском того же магазина (с 1.17.0), "
            "stopped — сбор остановлен кнопкой (с 1.18.0), "
            "error — ошибка источника (нет наблюдения)"),
    ], period="started_at"),
    T("source_observation", "Наблюдения источников: что собрано в каждом слоте, а что нет (с 1.8.0)", "service",
      "программа", ["shop", "collector", "slot"], [
        SHOP, ("collector", "TEXT", "Сборщик (источник): prices, postings, reviews, …"),
        ("slot", "TEXT", "Плановый слот запуска по Москве, YYYY-MM-DDTHH:MM; повтор того же слота обновляет строку"),
        ("date_msk", "TEXT", "День слота по Москве"),
        ("status", "TEXT", "data — есть (строки записаны); empty — успешно, пусто (законный ноль: нет продаж, акций…); "
            "missing — пропуск, нет наблюдения (ошибка источника); no_access — нет доступа (подписка, права); "
            "not_configured — ключи не заданы. Успешное наблюдение повтором слота с ошибкой не затирается"),
        ("rows", "INTEGER", "Сколько строк записано (только для data и empty)"),
        ("run_id", "INTEGER", "Запуск (runs.run_id)"),
        ("error", "TEXT", "Текст ошибки для missing и no_access"),
        ("observed_at", "TEXT", "Когда записано, UTC"),
    ], period="date_msk"),
    T("snapshot_slots", "Плановые слоты снимков", "service", "программа", ["shop", "kind", "slot"], [
        SHOP,
        ("kind", "TEXT", "prices — снимки цен (каждые N часов), daily — ежедневный сбор"),
        ("slot", "TEXT", "Плановое время слота по Москве, YYYY-MM-DDTHH:MM"),
        ("status", "TEXT", "ok, partial, failed, stopped (остановлен кнопкой, с 1.18.0), missed (программа была выключена — не догоняется)"),
        ("run_id", "INTEGER", "Запуск, который закрыл слот"),
        ("done_at", "TEXT", "Когда слот закрыт, UTC"),
    ], period="slot"),
    T("raw_responses", "Сырые ответы Озона (указатели на файлы)", "service", "все методы", ["id"], [
        ("id", "INTEGER", "Номер"), SHOP,
        ("api", "TEXT", "seller, performance, ozon_public или wb_public"),
        ("method", "TEXT", "Путь метода, например /v5/product/info/prices"),
        ("http_status", "INTEGER", "HTTP-код ответа"),
        ("file", "TEXT", "Файл относительно папки raw/ (JSON, сжатый gzip)"),
        ("run_id", "INTEGER", "Запуск"),
        COLLECTED,
    ], period="collected_at"),
    T("probe_results", "Проверка доступа к методам", "service", "пробный режим",
      ["shop", "api", "method"], [
        SHOP, ("api", "TEXT", "seller, performance, ozon_public или wb_public (открытая карточка WB)"),
        ("method", "TEXT", "Путь метода"),
        ("block", "TEXT", "Блок данных (Товары, Цены, …)"),
        ("seq", "INTEGER", "Порядок проверки"),
        ("status", "TEXT", "ok, no_access (403/401 — нет прав или подписки), error, not_configured, "
                           "skipped (WB недоступен — не ошибка магазина)"),
        ("http_status", "INTEGER", "HTTP-код"),
        ("message", "TEXT", "Ответ Озона или пояснение"),
        COLLECTED,
    ]),
    T("dim_shop", "Магазины: внутренний ключ и название", "dim", "настройки программы", ["shop"], [
        ("shop", "TEXT", "Внутренний ключ магазина — тот же, что в колонке shop всех таблиц"),
        ("name", "TEXT", "Название магазина из «Настроек» — его показывать людям"),
        ("enabled", "INTEGER", "1 — магазин есть в настройках и включён, 0 — выключен или удалён (история остаётся)"),
        ("updated_at", "TEXT", "Когда строка записана или обновлена, UTC (ISO 8601)"),
    ], note="Обновляется при сохранении, переименовании и удалении магазина и в начале каждого сбора. "
            "Ключей API и других секретов здесь нет."),
    T("sku_groups", "Группы SKU (партии одной модели)", "dim", "программа предлагает, можно править",
      ["shop", "sku"], [
        SHOP, ("sku", "INTEGER", "SKU Ozon"),
        ("offer_id", "TEXT", "Артикул"),
        ("group_key", "TEXT", "Группа — одна модель, у каждой партии которой свой SKU"),
        ("source", "TEXT", "auto — предложено программой, manual — задано вручную или новой партией «Характеристик Ozon» "
            "(программа не меняет)"),
        COLLECTED,
        ("group_name", "TEXT", "Отображаемое имя группы (с 1.8.0): для ключа-даты из ранних версий («2026-10-26») — "
            "«Тип 26.10.2026», иначе совпадает с group_key. Ключ group_key не меняется — по нему связаны история, "
            "витрина и конкуренты"),
    ], note="С 1.8.0 группу получают и проданные товары, которых нет среди карточек: архивные (берутся по SKU из "
            "заказов через /v3/product/info/list) и совсем без карточки (группа по названию и артикулу из заказа)."),
    T("dim_category", "Категории и типы товаров Озона", "dim", "/v1/description-category/tree",
      ["description_category_id", "type_id"], [
        ("description_category_id", "INTEGER", "ID категории (как в dim_product)"),
        ("category_name", "TEXT", "Название категории"),
        ("type_id", "INTEGER", "ID типа товара (как в dim_product)"),
        ("type_name", "TEXT", "Тип товара — например «Карта памяти»; по нему автогруппы не смешивают разные товары"),
        COLLECTED,
    ], note="Загружается, когда у товаров появляется тип, которого ещё нет в справочнике."),
    # ---------------- справочники ----------------
    T("dim_product", "Товары", "dim", "/v3/product/list + /v3/product/info/list", ["shop", "product_id"], [
        SHOP,
        ("product_id", "INTEGER", "ID товара Ozon (product_id)"),
        ("sku", "INTEGER", "SKU Ozon (основной; при FBO и FBS с одним SKU — схема SDS)"),
        ("offer_id", "TEXT", "Артикул продавца"),
        ("name", "TEXT", "Название"),
        ("barcode", "TEXT", "Штрихкоды через запятую"),
        ("description_category_id", "INTEGER", "ID категории"),
        ("type_id", "INTEGER", "ID типа товара"),
        ("model_id", "INTEGER", "ID модели (объединённая карточка)"),
        ("created_at", "TEXT", "Когда товар создан в Озоне"),
        ("updated_at", "TEXT", "Когда товар последний раз менялся"),
        ("is_archived", "INTEGER", "1 — в архиве (вручную или автоматически)"),
        ("is_discounted", "INTEGER", "1 — уценённый товар"),
        ("is_super", "INTEGER", "1 — супер-товар"),
        ("status", "TEXT", "Статус товара (status_name)"),
        ("moderate_status", "TEXT", "Статус модерации"),
        ("visible", "INTEGER", "1 — виден покупателям (есть цена и остаток)"),
        ("vat", "TEXT", "Ставка НДС"),
        ("volume_weight", "REAL", "Объёмный вес"),
        ("stock_fbo", "INTEGER", "Остаток на складах Озона (FBO) по /v3/product/info/list, шт"),
        ("stock_fbs", "INTEGER", "Остаток на своём складе с доставкой Озона (FBS), шт"),
        ("stock_rfbs", "INTEGER", "Остаток на своём складе с доставкой не Озона (rFBS), шт"),
        ("rfbs_only", "INTEGER", "1 — товар продаётся только по rFBS: программа его не собирает и не показывает "
                                 "(ozondata/rfbs.py)"),
        ("first_seen_at", "TEXT", "Когда программа впервые увидела товар, UTC"),
        COLLECTED,
    ]),
    T("dim_sku", "SKU и связь с товаром и артикулом", "dim", "/v3/product/info/list (sources)",
      ["shop", "sku"], [
        SHOP, ("sku", "INTEGER", "SKU Ozon"),
        ("product_id", "INTEGER", "ID товара"),
        ("offer_id", "TEXT", "Артикул"),
        ("source", "TEXT", "Схема SKU: SDS, FBO, FBS"),
        ("first_seen_at", "TEXT", "Когда программа впервые увидела SKU, UTC"),
        COLLECTED,
    ]),
    # ---------------- снимки ----------------
    T("snap_price", "Снимки цен и индекса цен", "snapshot", "/v5/product/info/prices",
      ["shop", "slot", "product_id"], [
        SHOP,
        ("slot", "TEXT", "Слот снимка по Москве, YYYY-MM-DDTHH:MM"),
        ("snapshot_at", "TEXT", "Фактическое время снимка, UTC"),
        ("date_msk", "TEXT", "Дата снимка по Москве"),
        ("product_id", "INTEGER", "ID товара"),
        ("sku", "INTEGER", "SKU (из справочника товаров)"),
        ("offer_id", "TEXT", "Артикул"),
        ("price", "REAL", "Цена продавца без акций (выше неё цену для покупателя не поднимут)"),
        ("old_price", "REAL", "Цена до скидки — зачёркнутая"),
        ("min_price", "REAL", "Минимальная цена (порог для автоакций и стратегий)"),
        ("marketing_seller_price", "REAL", "Цена с учётом акций продавца, без скидки за счёт Ozon"),
        ("net_price", "REAL", "Себестоимость, если указана"),
        ("retail_price", "REAL", "Цена поставщика по договору"),
        ("currency", "TEXT", "Валюта цен"),
        ("auto_action_enabled", "INTEGER", "1 — включено автоприменение акций"),
        ("auto_add_to_actions_enabled", "INTEGER", "1 — включено автодобавление в акции"),
        ("ozon_actions_exist", "INTEGER", "1 — к товару можно применить акцию за счёт Ozon"),
        ("seller_actions_count", "INTEGER", "Сколько маркетинговых акций продавца действует"),
        ("seller_actions_json", "TEXT", "Акции продавца: название, даты, скидка (JSON)"),
        ("color_index", "TEXT", "Итоговый индекс цены: SUPER, GREEN, YELLOW, RED, WITHOUT_INDEX"),
        ("idx_ozon_value", "REAL", "Индекс цены относительно конкурентов на Ozon"),
        ("idx_ozon_color", "TEXT", "Цвет индекса на Ozon"),
        ("idx_ozon_min_price", "REAL", "Минимальная цена конкурентов на Ozon (в валюте продавца)"),
        ("idx_external_value", "REAL", "Индекс относительно других площадок"),
        ("idx_external_color", "TEXT", "Цвет индекса по другим площадкам"),
        ("idx_external_min_price", "REAL", "Минимальная цена конкурентов на других площадках"),
        ("idx_self_value", "REAL", "Индекс относительно вашей цены на других площадках"),
        ("idx_self_color", "TEXT", "Цвет индекса по вашим площадкам"),
        ("idx_self_min_price", "REAL", "Ваша минимальная цена на других площадках"),
        ("sales_percent_fbo", "REAL", "Комиссия за продажу FBO, %"),
        ("fbo_deliv_to_customer", "REAL", "Последняя миля FBO, ₽"),
        ("fbo_direct_flow_min", "REAL", "Магистраль FBO от, ₽"),
        ("fbo_direct_flow_max", "REAL", "Магистраль FBO до, ₽"),
        ("fbo_return_flow", "REAL", "Возврат и отмена FBO, ₽"),
        ("acquiring", "REAL", "Максимальная комиссия за эквайринг, ₽"),
        ("volume_weight", "REAL", "Объёмный вес"),
        COLLECTED,
    ], period="date_msk", indexes=[("shop", "product_id", "slot")]),
    T("snap_price_details", "Снимки цены покупателя (Premium Pro)", "snapshot", "/v1/product/prices/details",
      ["shop", "slot", "sku"], [
        SHOP,
        ("slot", "TEXT", "Слот снимка по Москве"),
        ("snapshot_at", "TEXT", "Фактическое время снимка, UTC"),
        ("date_msk", "TEXT", "Дата снимка по Москве"),
        ("sku", "INTEGER", "SKU"),
        ("offer_id", "TEXT", "Артикул"),
        ("customer_price", "REAL", "Цена, которую видит покупатель"),
        ("price", "REAL", "Цена продавца без акций"),
        ("ozon_discount_percent", "REAL", "Скидка за счёт Ozon, %"),
        ("buyer_to_seller_ratio", "REAL", "customer_price / price"),
        ("external_min_price", "REAL", "Минимальная цена конкурента (по первому индексу)"),
        ("external_price_index", "REAL", "Индекс цены относительно конкурента"),
        ("external_url", "TEXT", "Ссылка на товар конкурента"),
        ("self_min_price", "REAL", "Ваша минимальная цена на других площадках"),
        ("self_price_index", "REAL", "Индекс относительно ваших площадок"),
        ("wb_index", "REAL", "Индекс цены на Wildberries"),
        ("wb_min_price", "REAL", "Минимальная цена на Wildberries"),
        ("indexes_json", "TEXT", "Все индексы как пришли (JSON)"),
        COLLECTED,
    ], period="date_msk"),
    # ---------------- заказы ----------------
    T("hist_posting", "Отправления: покупатель, оплата, доставка, отмена — как отчёт заказов в ЛК", "history",
      "/v3/posting/fbo/list, /v4/posting/fbs/list (with analytics_data, financial_data)", ["shop", "posting_number"], [
        SHOP,
        ("posting_number", "TEXT", "Номер отправления"),
        ("scheme", "TEXT", "Схема: FBO или FBS (rFBS с версии 1.3.0 не собирается, старое удаляется)"),
        ("order_id", "INTEGER", "ID заказа"),
        ("order_number", "TEXT", "Номер заказа"),
        ("created_at", "TEXT", "Создано, UTC"),
        ("in_process_at", "TEXT", "Начало обработки, UTC"),
        ("date_msk", "TEXT", "Дата заказа по Москве"),
        ("status", "TEXT", "Статус: awaiting_packaging, delivering, delivered, cancelled…"),
        ("substatus", "TEXT", "Подстатус"),
        ("payment_type", "TEXT", "Способ оплаты: картой онлайн, карта Ozon Банка, СБП, Ozon Рассрочка, SberPay…"),
        ("is_ozon_bank", "INTEGER", "1 — оплата картой Ozon Банка (в т.ч. автосписание при выдаче)"),
        ("is_premium", "INTEGER", "1 — у покупателя подписка Ozon Premium"),
        ("is_legal", "INTEGER", "1 — покупатель юрлицо"),
        ("delivery_type", "TEXT", "Способ доставки: ПВЗ, курьер, постамат…"),
        ("city", "TEXT", "Город доставки"),
        ("region", "TEXT", "Регион доставки (FBS/rFBS)"),
        ("cluster_from", "TEXT", "Кластер отправки"),
        ("cluster_to", "TEXT", "Кластер доставки"),
        ("warehouse_id", "INTEGER", "ID склада отправки"),
        ("warehouse_name", "TEXT", "Склад отправки"),
        ("delivery_date_begin", "TEXT", "Начало доставки покупателю, UTC"),
        ("delivery_date_end", "TEXT", "Ожидаемая дата доставки, UTC"),
        ("cancel_reason", "TEXT", "Причина отмены"),
        ("cancellation_initiator", "TEXT", "Кто отменил: Продавец, Клиент, Ozon, Система…"),
        ("cancellation_type", "TEXT", "Тип отмены"),
        ("is_external", "INTEGER", "1 — заказ с внешней платформы"),
        ("platform_name", "TEXT", "Внешняя платформа"),
        ("items", "INTEGER", "Товаров в отправлении, шт"),
        ("amount", "REAL", "Сумма по цене продавца с его акциями, ₽"),
        ("customer_amount", "REAL", "Заплатил покупатель, ₽ (по товарам, где Озон указал цену покупателя)"),
        ("ozon_discount_pct", "REAL", "Скидка за счёт Озона в заказе, % от цены продавца"),
        ("payout", "REAL", "Выплата продавцу, ₽"),
        COLLECTED,
    ], period="date_msk", note="Обновляется вместе с hist_posting_item. Данные о юрлице (ИНН) не собираются."),
    T("hist_posting_item", "Отправления: товары в заказах по схемам FBO / FBS", "history",
      "/v3/posting/fbo/list, /v4/posting/fbs/list", ["shop", "posting_number", "sku"], [
        SHOP,
        ("scheme", "TEXT", "Схема: FBO или FBS (rFBS программа не учитывает)"),
        ("posting_number", "TEXT", "Номер отправления"),
        ("order_number", "TEXT", "Номер заказа"),
        ("sku", "INTEGER", "SKU"),
        ("offer_id", "TEXT", "Артикул"),
        ("name", "TEXT", "Название товара"),
        ("created_at", "TEXT", "Создано / начало обработки, UTC"),
        ("date_msk", "TEXT", "Дата заказа по Москве"),
        ("status", "TEXT", "Статус отправления"),
        ("quantity", "REAL", "Количество"),
        ("price", "REAL", "Цена товара с акциями продавца (без акций за счёт Озона), ₽ за шт"),
        ("old_price", "REAL", "Цена до скидок (зачёркнутая), ₽ за шт"),
        ("customer_price", "REAL", "Цена для покупателя со скидками продавца и Озона (сколько он заплатил), ₽ за шт"),
        ("ozon_discount_pct", "REAL", "Скидка за счёт Озона, % = (цена продавца − цена покупателя) / цена продавца × 100"),
        ("buyer_discount_pct", "REAL", "Вся скидка покупателю, % = (зачёркнутая цена − цена покупателя) / зачёркнутая × 100"),
        ("total_discount_value", "REAL", "Скидка продавца от зачёркнутой цены, ₽"),
        ("total_discount_percent", "REAL", "Скидка продавца от зачёркнутой цены, %"),
        ("commission_amount", "REAL", "Комиссия Озона за товар, ₽"),
        ("commission_percent", "REAL", "Комиссия Озона, %"),
        ("payout", "REAL", "Выплата продавцу, ₽"),
        ("actions", "TEXT", "Акции, в которых продан товар (JSON-список названий)"),
        ("is_marketplace_buyout", "INTEGER", "1 — товар выкупил Озон"),
        COLLECTED,
        ("price_source", "TEXT", "Откуда price (с 1.8.0): posting_product_price — цена позиции в отправлении "
            "(products.price), financial_data_price — из финансовых данных отправления. Это фактическая цена позиции "
            "заказа, а не настройка цены в кабинете (та — snap_price.marketing_seller_price)"),
        ("customer_price_source", "TEXT", "Откуда customer_price (с 1.8.0): fbo_report — «Оплачено покупателем» из отчёта "
            "ЛК, api_financial_data — из ответа API заказов; пусто — неизвестно"),
    ], period="date_msk", note="При первом сборе по схеме — за последний год, дальше — последние 30 дней "
                               "(статусы и отмены успевают обновиться). Сведения о покупателе и доставке — hist_posting. "
                               "По ней определяется, какие товары продавались по выбранным схемам.",
      indexes=[("shop", "sku", "scheme")]),
    T("hist_fbo_report", "Отчёт «Заказы со склада Ozon» (как CSV в ЛК): сколько заплатил покупатель", "history",
      "/v1/report/postings/create (FBO)", ["shop", "posting_number", "sku"], [
        SHOP,
        ("posting_number", "TEXT", "Номер отправления"),
        ("order_number", "TEXT", "Номер заказа"),
        ("sku", "INTEGER", "SKU"),
        ("offer_id", "TEXT", "Артикул"),
        ("name", "TEXT", "Название товара"),
        ("processed_at", "TEXT", "Принят в обработку (время Москвы, как в отчёте)"),
        ("date_msk", "TEXT", "Дата заказа по Москве"),
        ("shipment_date", "TEXT", "Дата отгрузки"),
        ("status", "TEXT", "Статус (как в ЛК)"),
        ("delivery_date", "TEXT", "Дата доставки покупателю"),
        ("handed_to_delivery_at", "TEXT", "Фактическая дата передачи в доставку"),
        ("quantity", "REAL", "Количество"),
        ("paid_total", "REAL", "Оплачено покупателем, ₽ (за строку)"),
        ("customer_price", "REAL", "Оплачено покупателем за 1 шт, ₽ = paid_total / quantity"),
        ("tariff_base", "REAL", "Сумма для расчёта тарифа, ₽"),
        ("currency", "TEXT", "Валюта покупателя"),
        ("cluster_from", "TEXT", "Кластер отгрузки"),
        ("cluster_to", "TEXT", "Кластер доставки (покупателя)"),
        ("warehouse_name", "TEXT", "Склад отгрузки"),
        ("region", "TEXT", "Регион доставки"),
        ("city", "TEXT", "Город доставки"),
        ("delivery_method", "TEXT", "Способ доставки"),
        ("client_segment", "TEXT", "Сегмент клиента (Премиум / Не премиум)"),
        ("payment_method", "TEXT", "Способ оплаты"),
        ("is_legal", "INTEGER", "1 — юрлицо"),
        COLLECTED,
        ("first_seen_at", "TEXT", "Когда программа впервые увидела строку в отчёте, UTC"),
        ("paid_first_seen_at", "TEXT", "Когда программа впервые увидела «Оплачено покупателем» больше нуля, UTC "
                                       "(для отчёта о задержке оплаты: python -m ozondata paycheck)"),
    ], period="date_msk", note="Первый сбор — за год кусками по 30 дней, дальше — последние 30 дней. «Оплачено "
                               "покупателем» переносится в hist_posting_item.customer_price (API заказов его не отдаёт)."),
    T("hist_return", "Возвраты и отмены по отправлениям", "history", "/v1/returns/list", ["shop", "return_id"], [
        SHOP,
        ("return_id", "INTEGER", "ID возврата"),
        ("schema", "TEXT", "Схема: FBO или FBS"),
        ("type", "TEXT", "Тип: Cancellation — отмена до вручения, FullReturn / PartialReturn — отказ при вручении, "
                         "ClientReturn — возврат после покупки, Unknown — технический"),
        ("posting_number", "TEXT", "Номер отправления (по нему возврат привязан к заказу и дню заказа)"),
        ("order_number", "TEXT", "Номер заказа"),
        ("order_id", "INTEGER", "ID заказа"),
        ("sku", "INTEGER", "SKU"),
        ("offer_id", "TEXT", "Артикул"),
        ("name", "TEXT", "Название товара"),
        ("quantity", "REAL", "Возвращено, шт"),
        ("price", "REAL", "Цена товара по данным возврата, ₽"),
        ("reason", "TEXT", "Причина возврата или отмены"),
        ("status", "TEXT", "Статус возврата"),
        ("status_sys", "TEXT", "Системное название статуса"),
        ("status_changed_at", "TEXT", "Когда статус изменился, UTC"),
        ("return_date", "TEXT", "Когда покупатель вернул товар, UTC"),
        ("return_date_msk", "TEXT", "То же, дата по Москве"),
        ("final_moment", "TEXT", "Когда возврат прибыл на склад или выдан продавцу, UTC"),
        ("compensated_at", "TEXT", "Когда продавцу компенсировали возврат, UTC"),
        COLLECTED,
    ], period="return_date_msk", note="Первый сбор — за год, дальше каждый день — последние 30 дней по дате изменения "
                                      "статуса. Витрина вычитает возвраты из заказов того дня, когда заказ сделан.",
      indexes=[("shop", "posting_number")]),
    # ---------------- остатки, акции, рейтинг ----------------
    T("snap_stock_cluster", "Остатки FBO по кластерам и складам (снимок раз в день)", "snapshot",
      "/v1/analytics/stocks", ["shop", "date_msk", "sku", "cluster_id", "warehouse_id"], [
        SHOP, ("date_msk", "TEXT", "Дата снимка по Москве"), ("snapshot_at", "TEXT", "Момент снимка, UTC"),
        ("sku", "INTEGER", "SKU"), ("cluster_id", "INTEGER", "ID кластера (0 — не указан)"),
        ("warehouse_id", "INTEGER", "ID склада (0 — не указан)"), ("offer_id", "TEXT", "Артикул"),
        ("cluster_name", "TEXT", "Кластер"), ("warehouse_name", "TEXT", "Склад"),
        ("available", "INTEGER", "Доступно к продаже, шт"), ("valid", "INTEGER", "Готовится к продаже, шт"),
        ("transit", "INTEGER", "В поставках в пути, шт"), ("requested", "INTEGER", "В заявках на поставку, шт"),
        ("replenishment", "INTEGER", "В перемещении между складами, шт"),
        ("returns_in", "INTEGER", "В процессе возврата от покупателей, шт"),
        ("not_sold", "INTEGER", "Снято с продажи, шт"),
        ("ads", "REAL", "Среднесуточные продажи за 28 дней по всем кластерам, шт"),
        ("ads_cluster", "REAL", "Среднесуточные продажи за 28 дней в кластере, шт"),
        ("idc", "REAL", "На сколько дней хватит остатка (все кластеры)"),
        ("idc_cluster", "REAL", "На сколько дней хватит остатка в кластере"),
        ("days_without_sales", "INTEGER", "Дней без продаж (все кластеры)"),
        ("days_without_sales_cluster", "INTEGER", "Дней без продаж в кластере"),
        ("turnover_grade", "TEXT", "Статус ликвидности (все кластеры)"),
        ("turnover_grade_cluster", "TEXT", "Статус ликвидности в кластере"),
        COLLECTED,
    ], period="date_msk", indexes=[("shop", "sku", "warehouse_id", "date_msk")], note="Остатки в реальном времени на момент сбора; один снимок в день (повторный сбор "
                               "в тот же день его обновляет)."),
    T("stock_log", "Остатки FBO по товарам: каждый ответ Озона с точным временем (с 2.6.0)", "history",
      "/v1/analytics/stocks", ["shop", "sku", "at"], [
        SHOP, ("sku", "INTEGER", "SKU"), ("at", "TEXT", "Когда Озон ответил, UTC"),
        ("available", "INTEGER", "Доступно к продаже, шт — сумма по складам"),
        ("valid", "INTEGER", "Готовится к продаже, шт"), ("transit", "INTEGER", "В поставках в пути, шт"),
        ("requested", "INTEGER", "В заявках на поставку, шт"),
        ("replenishment", "INTEGER", "В перемещении между складами, шт"),
        ("returns_in", "INTEGER", "В процессе возврата от покупателей, шт"),
        ("not_sold", "INTEGER", "Снято с продажи, шт"), ("other", "INTEGER", "Прочее, шт"),
        ("raw_id", "INTEGER", "Сырой ответ (raw_responses.id)"),
    ], period="at", indexes=[("shop", "raw_id")], note="snap_stock_cluster хранит один снимок в день, здесь — все, вместе со сборами по просьбе вкладки "
                         "«Цены» «Поставок». Нет строки — Озон в этом ответе о товаре промолчал."),
    T("hist_local_sale", "Локальность продаж по товарам и кластерам доставки, по дням", "history",
      "/v1/analytics/local-sale/items-clusters/info", ["shop", "date_msk", "sku", "cluster_to_id"], [
        SHOP, ("date_msk", "TEXT", "День"), ("sku", "INTEGER", "SKU"),
        ("cluster_to_id", "INTEGER", "Кластер доставки (макролокальный)"),
        ("local_index", "REAL", "Индекс локальных продаж, %"),
        ("local_qty", "INTEGER", "Доставлено локально, шт"), ("total_qty", "INTEGER", "Доставлено всего, шт"),
        ("overpayment", "REAL", "Переплата за логистику, ₽"),
        ("non_local_delivery", "REAL", "Наценка за нелокальную продажу, ₽"),
        ("impact_share", "REAL", "Доля влияния на переплату, %"),
        ("recommended_supply", "INTEGER", "Рекомендуемая поставка, шт"),
        ("attention_level", "TEXT", "Уровень внимания по Озону"),
        COLLECTED,
    ], period="date_msk", note="Метод Озона в бета-версии. Первый сбор — 14 дней, дальше последние 3 дня."),
    T("snap_action", "Акции Озона (снимок раз в день)", "snapshot", "/v1/actions",
      ["shop", "date_msk", "action_id"], [
        SHOP, ("date_msk", "TEXT", "Дата снимка"), ("action_id", "INTEGER", "ID акции"),
        ("title", "TEXT", "Название"), ("action_type", "TEXT", "Тип акции"),
        ("date_start", "TEXT", "Начало"), ("date_end", "TEXT", "Окончание"),
        ("freeze_date", "TEXT", "Дата заморозки цен"), ("is_participating", "INTEGER", "1 — вы участвуете"),
        ("participating_products_count", "INTEGER", "Товаров участвует"),
        ("potential_products_count", "INTEGER", "Товаров может участвовать"),
        ("discount_type", "TEXT", "Тип скидки"), ("discount_value", "REAL", "Размер скидки"),
        ("is_voucher_action", "INTEGER", "1 — нужен промокод"), ("with_targeting", "INTEGER", "1 — для части покупателей"),
        COLLECTED,
    ], period="date_msk"),
    T("snap_action_product", "Товары в акциях Озона (снимок раз в день)", "snapshot", "/v2/actions/products",
      ["shop", "date_msk", "action_id", "product_id"], [
        SHOP, ("date_msk", "TEXT", "Дата снимка"), ("action_id", "INTEGER", "ID акции"),
        ("product_id", "INTEGER", "ID товара"), ("sku", "INTEGER", "SKU"),
        ("action_price", "REAL", "Цена по акции, ₽"), ("price", "REAL", "Цена товара, ₽"),
        ("max_action_price", "REAL", "Максимальная цена для участия, ₽"),
        ("marketplace_seller_price", "REAL", "Цена с акциями продавца, ₽"),
        ("min_seller_price", "REAL", "Минимальная цена продавца, ₽"),
        ("current_boost", "REAL", "Бустинг, %"), ("add_mode", "TEXT", "Как добавлен: вручную или автоматически"),
        ("is_quarantined", "INTEGER", "1 — в карантине"), ("stock", "INTEGER", "Остаток для акции «Скидка на сток»"),
        COLLECTED,
        ("min_boost", "REAL", "Минимальный бустинг, % (акции «Эластичный бустинг» / «Максимальный бустинг»)"),
        ("max_boost", "REAL", "Максимальный бустинг, %"),
        ("price_min_elastic", "REAL", "Эластичный бустинг: нижняя граница цены, ₽ (заполнена только у этих акций)"),
        ("price_max_elastic", "REAL", "Эластичный бустинг: верхняя граница цены, ₽"),
    ], period="date_msk", note="Колонки min_boost … price_max_elastic — с версии 1.6.0; по ним и названию акции "
                               "витрина определяет эластичный бустинг (elastic_boost)."),
    T("snap_pricing_strategy", "Стратегии ценообразования Озона по товарам (снимок раз в день)", "snapshot",
      "/v1/pricing-strategy/list + /v1/pricing-strategy/products/list", ["shop", "date_msk", "product_id"], [
        SHOP, ("date_msk", "TEXT", "Дата снимка по Москве"),
        ("product_id", "INTEGER", "ID товара"), ("sku", "INTEGER", "SKU (из справочника товаров)"),
        ("strategy_id", "TEXT", "ID стратегии"), ("strategy_name", "TEXT", "Название стратегии"),
        ("strategy_type", "TEXT", "MIN_EXT_PRICE — системная (по минимальной цене на других площадках), "
                                  "COMP_PRICE — своя (по выбранным конкурентам)"),
        ("enabled", "INTEGER", "1 — стратегия включена"),
        ("strategy_updated_at", "TEXT", "Когда стратегию последний раз меняли"),
        COLLECTED,
    ], period="date_msk", note="Строка есть только у товаров, добавленных в стратегию; товар без строки в день, "
                               "когда сбор прошёл, — без стратегии (mart_daily_sku.pricing_strategy = none)."),
    T("hist_seller_rating", "Рейтинги продавца по дням", "history", "/v1/rating/summary, /v1/rating/history",
      ["shop", "date_msk", "rating"], [
        SHOP, ("date_msk", "TEXT", "День"), ("rating", "TEXT", "Системное название (rating_on_time, "
                                                                 "rating_price_green, localization_index…)"),
        ("name", "TEXT", "Название"), ("group_name", "TEXT", "Группа"),
        ("value", "REAL", "Значение"), ("past_value", "REAL", "Прошлое значение (по summary)"),
        ("status", "TEXT", "Статус: OK / WARNING / CRITICAL, danger, warning, premium"),
        ("value_type", "TEXT", "Тип: INDEX, PERCENT, TIME, RATING, FLAG"),
        ("good_direction", "TEXT", "Каким должно быть значение, чтобы считалось хорошим"),
        ("change_direction", "TEXT", "Как изменилось"), ("change_meaning", "TEXT", "Хорошо это или плохо"),
        ("danger_threshold", "REAL", "Порог блокировки"), ("warning_threshold", "REAL", "Порог предупреждения"),
        ("premium_threshold", "REAL", "Порог для Premium-программы"),
        ("source", "TEXT", "summary — текущее значение, history — история"),
        COLLECTED,
    ], period="date_msk", note="Первый сбор — история за 90 дней. Сюда же — индекс локализации и подписки."),
    T("snap_content_rating", "Контент-рейтинг карточек (раз в день)", "snapshot", "/v1/product/rating-by-sku",
      ["shop", "date_msk", "sku"], [
        SHOP, ("date_msk", "TEXT", "Дата снимка"), ("sku", "INTEGER", "SKU"),
        ("rating", "REAL", "Контент-рейтинг, 0–100"), ("groups_json", "TEXT", "Рейтинг по группам характеристик"),
        COLLECTED,
    ], period="date_msk"),
    T("hist_review", "Отзывы покупателей на свои товары (без текста)", "history", "/v2/review/list",
      ["shop", "review_id"], [
        SHOP, ("review_id", "TEXT", "Идентификатор отзыва Озона"),
        ("sku", "INTEGER", "SKU"),
        ("rating", "INTEGER", "Оценка покупателя, 1–5"),
        ("published_at", "TEXT", "Когда отзыв опубликован, UTC"),
        ("date_msk", "TEXT", "День публикации по Москве"),
        ("status", "TEXT", "Статус отзыва у продавца: NEW, VIEWED, PROCESSED"),
        ("order_status", "TEXT", "Статус заказа, на который оставлен отзыв: DELIVERED, CANCELLED"),
        ("is_rating_participant", "INTEGER", "1 — отзыв участвует в рейтинге товара (по нему считается product_rating)"),
        COLLECTED,
    ], period="date_msk", indexes=[("shop", "sku", "date_msk")],
      note="Нужна подписка «Управление отзывами» или Premium Pro, без неё сбор пропускается (skipped). Первый сбор — "
           "все отзывы, дальше — опубликованные за последние 30 дней (или history_days, если больше): обновляется "
           "статус. Текст отзыва не хранится. Средняя оценка и число отзывов по дням — в mart_daily_sku (product_*)."),
    T("hist_question", "Вопросы покупателей о своих товарах (без текста)", "history", "/v1/question/list",
      ["shop", "question_id"], [
        SHOP, ("question_id", "TEXT", "Идентификатор вопроса Озона"),
        ("sku", "INTEGER", "SKU"),
        ("published_at", "TEXT", "Когда вопрос опубликован, UTC"),
        ("date_msk", "TEXT", "День публикации по Москве"),
        ("status", "TEXT", "Статус у продавца: NEW, VIEWED, PROCESSED, UNPROCESSED"),
        ("answers_count", "INTEGER", "Ответов на вопрос"),
        COLLECTED,
    ], period="date_msk", indexes=[("shop", "sku", "date_msk")],
      note="Метод доступен с подпиской Premium Plus (по документации); без доступа сбор пропускается (skipped). "
           "Первый сбор — все вопросы, дальше — за последние 30 дней. Текст и имя автора не хранятся."),
    # ---------------- аналитика продаж ----------------
    T("hist_analytics_sku_day", "Аналитика продаж по SKU и дням (как «Аналитика → Продажи» в ЛК)", "history",
      "/v1/analytics/data", ["shop", "date_msk", "sku"], [
        SHOP,
        ("date_msk", "TEXT", "Дата"),
        ("sku", "INTEGER", "SKU"),
        ("name", "TEXT", "Название товара из отчёта"),
        ("revenue", "REAL", "Заказано на сумму, ₽"),
        ("ordered_units", "REAL", "Заказано, шт"),
        ("hits_view_search", "REAL", "Показы в поиске и каталоге (Premium)"),
        ("hits_view_pdp", "REAL", "Показы на карточке товара (Premium)"),
        ("hits_view", "REAL", "Всего показов (Premium)"),
        ("hits_tocart_search", "REAL", "В корзину из поиска и каталога (Premium)"),
        ("hits_tocart_pdp", "REAL", "В корзину из карточки (Premium)"),
        ("hits_tocart", "REAL", "Всего в корзину (Premium)"),
        ("session_view", "REAL", "Уникальные посетители (Premium)"),
        ("conv_tocart", "REAL", "Конверсия в корзину, % (Premium)"),
        ("returns", "REAL", "Возвращено, шт (Premium)"),
        ("cancellations", "REAL", "Отменено, шт (Premium)"),
        ("delivered_units", "REAL", "Доставлено, шт (Premium)"),
        ("position_category", "REAL", "Средняя позиция в поиске и каталоге (Premium)"),
        COLLECTED,
    ], period="date_msk", note="Каждый день перекачиваются последние 14 дней."),
    # ---------------- реклама ----------------
    T("ad_campaigns", "Рекламные кампании (снимок раз в день)", "snapshot", "Performance /api/client/campaign",
      ["shop", "date_msk", "campaign_id"], [
        SHOP,
        ("date_msk", "TEXT", "Дата снимка по Москве"),
        ("campaign_id", "TEXT", "ID кампании"),
        ("title", "TEXT", "Название"),
        ("adv_object_type", "TEXT", "Тип: SKU — оплата за клик, SEARCH_PROMO — оплата за заказ, BANNER, VIDEO_BANNER"),
        ("payment_type", "TEXT", "CPC / CPM / CPO"),
        ("state", "TEXT", "Состояние (CAMPAIGN_STATE_RUNNING и т.д.)"),
        ("placement", "TEXT", "Размещение"),
        ("strategy", "TEXT", "Стратегия (автостратегия, целевой расход …)"),
        ("budget", "REAL", "Бюджет, ₽"),
        ("daily_budget", "REAL", "Дневной бюджет, ₽"),
        ("weekly_budget", "REAL", "Недельный бюджет, ₽"),
        ("from_date", "TEXT", "Дата старта"),
        ("to_date", "TEXT", "Дата окончания"),
        ("is_autocreated", "INTEGER", "1 — создана автоматически"),
        ("raw_json", "TEXT", "Кампания как пришла (JSON)"),
        COLLECTED,
    ], period="date_msk"),
    T("snap_ad_control", "Настройки рекламы в момент сбора цен", "snapshot",
      "/api/client/campaign и /api/client/campaign/{id}/v2/products",
      ["shop", "slot", "campaign_id", "sku"], [
        SHOP, ("slot", "TEXT", "Слот цен МСК"), ("date_msk", "TEXT", "Дата МСК"),
        ("snapshot_at", "TEXT", "Время наблюдения UTC, не время изменения"),
        ("campaign_id", "TEXT", "Кампания"), ("sku", "INTEGER", "0 — кампания, иначе товар"),
        ("state", "TEXT", "Статус кампании"), ("strategy", "TEXT", "Стратегия"),
        ("budget", "REAL", "Бюджет, ₽"), ("daily_budget", "REAL", "В день, ₽"),
        ("weekly_budget", "REAL", "В неделю, ₽"), ("payment", "TEXT", "CPC / CPO"),
        ("bid", "REAL", "Ставка за клик в ₽ или за заказ в %"),
        ("target_cir", "REAL", "Целевой ДРР, %"), ("enabled", "INTEGER", "Явное состояние продвижения"),
        COLLECTED,
    ], period="date_msk"),
    T("snap_ad_bid", "Ставки рекламы по товарам (снимок раз в день)", "snapshot",
      "/api/client/campaign/{id}/v2/products, /api/client/campaign/search_promo/v2/products",
      ["shop", "date_msk", "campaign_id", "sku"], [
        SHOP,
        ("date_msk", "TEXT", "Дата снимка по Москве"),
        ("snapshot_at", "TEXT", "Когда снят, UTC"),
        ("campaign_id", "TEXT", "Кампания (для «оплаты за заказ» — search_promo)"),
        ("sku", "INTEGER", "SKU"),
        ("payment", "TEXT", "CPC — оплата за клик, CPO — оплата за заказ"),
        ("bid", "REAL", "Ставка: CPC — ₽ за клик, CPO — % от цены"),
        ("bid_rub", "REAL", "CPO: ставка в ₽ за заказ"),
        ("target_cir", "REAL", "CPC, стратегия «Целевой расход»: целевая доля расходов, %"),
        ("top_position", "TEXT", "CPC, стратегия «Вывод в топ»: диапазон позиций"),
        ("enabled", "INTEGER", "CPO: 1 — продвижение товара включено"),
        ("visibility_index", "TEXT", "CPO: индекс видимости"),
        ("bid_changed_at", "TEXT", "CPO: когда Озон в последний раз отметил смену ставки"),
        COLLECTED,
    ]),
    T("hist_ad_campaign_day", "Реклама по кампаниям и дням", "history",
      "Performance /api/client/statistics/daily/json + /expense/json", ["shop", "date_msk", "campaign_id"], [
        SHOP,
        ("date_msk", "TEXT", "Дата"),
        ("campaign_id", "TEXT", "ID кампании"),
        ("title", "TEXT", "Название кампании"),
        ("views", "REAL", "Показы"),
        ("clicks", "REAL", "Клики"),
        ("expense", "REAL", "Расход, ₽"),
        ("expense_bonus", "REAL", "Расход бонусами, ₽"),
        ("expense_account", "REAL", "Расход со счёта, ₽"),
        ("avg_bid", "REAL", "Средняя ставка, ₽"),
        ("orders", "REAL", "Заказы, шт"),
        ("orders_money", "REAL", "Заказы, ₽"),
        COLLECTED,
    ], period="date_msk", note="Включает баннеры и расход, который нельзя разнести по товарам."),
    T("hist_ad_sku_day", "Реклама «оплата за клик» по товарам и дням", "history",
      "Performance /api/client/statistics/json (groupBy=DATE) и /statistics/products/sku",
      ["shop", "date_msk", "campaign_id", "sku"], [
        SHOP,
        ("date_msk", "TEXT", "Дата"),
        ("campaign_id", "TEXT", "ID кампании"),
        ("sku", "INTEGER", "SKU"),
        ("title", "TEXT", "Название товара"),
        ("price", "REAL", "Цена товара, ₽"),
        ("views", "REAL", "Показы"),
        ("clicks", "REAL", "Клики"),
        ("to_cart", "REAL", "В корзину"),
        ("expense", "REAL", "Расход, ₽"),
        ("orders", "REAL", "Заказы, шт"),
        ("sales", "REAL", "Заказы, ₽"),
        ("model_orders", "REAL", "Заказы модели (объединённой карточки), шт"),
        ("model_sales", "REAL", "Заказы модели, ₽"),
        ("avg_cpc", "REAL", "Средняя цена клика, ₽"),
        ("ctr", "REAL", "CTR, %"),
        ("drr", "REAL", "ДРР по данным Озона, %"),
        ("source", "TEXT", "report — асинхронный отчёт, products_sku — быстрый метод за вчера"),
        ("extra_json", "TEXT", "Остальные поля строки отчёта"),
        COLLECTED,
    ], period="date_msk"),
    T("hist_ad_cpo_order", "Реклама «оплата за заказ»: каждый заказ", "history",
      "Performance /api/client/statistic/orders/generate/json и /statistics/all_sku_promo/orders/generate/json",
      ["shop", "report", "order_key", "sku"], [
        SHOP,
        ("report", "TEXT", "selected — выбранные товары, all_sku — все товары"),
        ("order_key", "TEXT", "ID или номер заказа (ключ)"),
        ("date_msk", "TEXT", "Дата заказа"),
        ("order_id", "TEXT", "ID заказа"),
        ("order_number", "TEXT", "Номер заказа"),
        ("sku", "INTEGER", "SKU купленного товара"),
        ("adv_sku", "INTEGER", "SKU продвигаемого товара"),
        ("offer_id", "TEXT", "Артикул"),
        ("title", "TEXT", "Название"),
        ("source", "TEXT", "Источник заказа (поиск / рекомендации)"),
        ("quantity", "REAL", "Количество"),
        ("price", "REAL", "Стоимость, ₽"),
        ("sale_price", "REAL", "Стоимость продажи, ₽"),
        ("bid_percent", "REAL", "Ставка, %"),
        ("bid_rub", "REAL", "Ставка, ₽"),
        ("expense", "REAL", "Расход, ₽"),
        ("extra_json", "TEXT", "Остальные поля строки отчёта"),
        COLLECTED,
    ], period="date_msk"),
    # ---------------- витрина ----------------
    T("mart_daily_sku", "Витрина по дням: магазин × SKU × дата", "mart",
      "считается из снимков и истории после каждого сбора", ["shop", "sku", "date_msk"], [
        SHOP,
        ("date_msk", "TEXT", "Дата по Москве"),
        ("sku", "INTEGER", "SKU"),
        ("product_id", "INTEGER", "ID товара"),
        ("offer_id", "TEXT", "Артикул"),
        ("name", "TEXT", "Название товара"),
        ("group_key", "TEXT", "Группа SKU (модель) — sku_groups"),
        ("price_eod", "REAL", "Цена продавца без акций на конец дня (последний снимок дня)"),
        ("old_price_eod", "REAL", "Зачёркнутая цена на конец дня"),
        ("min_price_eod", "REAL", "Минимальная цена на конец дня"),
        ("seller_price_eod", "REAL", "Цена с акциями продавца (marketing_seller_price) на конец дня"),
        ("seller_price_avg", "REAL", "Средняя цена с акциями продавца по снимкам дня"),
        ("customer_price_eod", "REAL", "Цена покупателя на конец дня (Premium Pro)"),
        ("customer_price_avg", "REAL", "Средняя цена покупателя по снимкам дня"),
        ("buyer_share_eod", "REAL", "Доля: цена покупателя / цена с акциями продавца, конец дня"),
        ("buyer_share_avg", "REAL", "Та же доля, среднее по снимкам дня"),
        ("ozon_discount_pct_eod", "REAL", "Скидка за счёт Ozon, %, конец дня"),
        ("color_index_eod", "TEXT", "Индекс цены (цвет) на конец дня"),
        ("color_index_score_eod", "INTEGER", "Индекс цены на конец дня числом: 4 — супервыгодная (SUPER), 3 — выгодная "
            "(GREEN), 2 — умеренная (YELLOW), 1 — невыгодная (RED); без индекса — пусто"),
        ("idx_ozon_value_eod", "REAL", "Индекс цены относительно конкурентов на Ozon, конец дня"),
        ("idx_external_value_eod", "REAL", "Индекс относительно других площадок, конец дня"),
        ("auto_action_enabled_eod", "INTEGER", "Автоприменение акций включено, конец дня"),
        ("seller_actions_count_eod", "INTEGER", "Сколько акций продавца действует, конец дня"),
        ("price_changes", "INTEGER", "Сколько раз за день менялась цена с акциями продавца (по снимкам)"),
        ("revenue", "REAL", "Заказано на сумму, ₽ (аналитика)"),
        ("ordered_units", "REAL", "Заказано, шт"),
        ("hits_view", "REAL", "Показы товара всего (Premium)"),
        ("hits_tocart", "REAL", "Добавления в корзину (Premium)"),
        ("session_view", "REAL", "Уникальные посетители (Premium)"),
        ("conv_tocart", "REAL", "Конверсия в корзину, % (Premium)"),
        ("position_category", "REAL", "Позиция в поиске и каталоге (Premium)"),
        ("ads_expense_cpc", "REAL", "Расход на рекламу «оплата за клик», ₽"),
        ("ads_expense_cpo", "REAL", "Расход на рекламу «оплата за заказ», ₽"),
        ("ads_expense", "REAL", "Расход на рекламу по товару всего, ₽"),
        ("ads_views", "REAL", "Показы в рекламе"),
        ("ads_clicks", "REAL", "Клики в рекламе"),
        ("ads_orders", "REAL", "Заказы из рекламы, шт"),
        ("ads_sales", "REAL", "Заказы из рекламы, ₽"),
        ("drr_total", "REAL", "ДРР общий, % = расход на рекламу / заказано на сумму × 100"),
        ("drr_ads", "REAL", "ДРР по рекламным заказам, % = расход / заказы из рекламы × 100"),
        ("ads_share", "REAL", "Доля заказов из рекламы, % (по сумме)"),
        ("orders_qty", "REAL", "Заказано по отправлениям выбранных схем, шт (без отмен)"),
        ("orders_sum", "REAL", "Заказано по отправлениям выбранных схем, ₽ по цене продавца с его акциями (без отмен)"),
        ("orders_old_sum", "REAL", "То же по зачёркнутой цене, ₽"),
        ("orders_returned_qty", "REAL", "Из заказов дня потом вернули или отказались при вручении, шт"),
        ("orders_returned_sum", "REAL", "То же, ₽ по цене продавца"),
        ("orders_net_sum", "REAL", "Заказы дня после отмен и возвратов, ₽ = orders_sum − orders_returned_sum"),
        ("drr_net", "REAL", "ДРР после отмен и возвратов, % = расход на рекламу / orders_net_sum × 100"),
        ("orders_customer_sum", "REAL", "Заплатили покупатели, ₽ (заказы, где Озон указал цену покупателя)"),
        ("orders_customer_qty", "REAL", "Шт в этих заказах"),
        ("orders_customer_seller_sum", "REAL", "Те же заказы по цене продавца с его акциями, ₽"),
        ("orders_customer_old_sum", "REAL", "Те же заказы по зачёркнутой цене, ₽"),
        ("orders_ozon_discount_sum", "REAL", "Скидка за счёт Озона в этих заказах, ₽ = по цене продавца − заплатили"),
        ("orders_buyer_discount_sum", "REAL", "Вся скидка покупателю в этих заказах, ₽ = по зачёркнутой цене − заплатили"),
        ("ozon_discount_orders_pct", "REAL", "Скидка за счёт Озона в заказах, % от цены продавца"),
        ("buyer_discount_orders_pct", "REAL", "Вся скидка покупателю в заказах, % от зачёркнутой цены"),
        ("customer_order_price_avg", "REAL", "Средняя цена, которую заплатил покупатель, ₽ за шт"),
        ("customer_paid_share", "REAL", "Покупатель заплатил, % от цены продавца (100 − скидка за счёт Озона)"),
        ("orders_payout", "REAL", "Выплата продавцу по этим заказам, ₽"),
        ("orders_commission", "REAL", "Комиссия Озона по этим заказам, ₽"),
        ("orders_premium_qty", "REAL", "Из них покупателям с Ozon Premium, шт"),
        ("orders_ozon_bank_qty", "REAL", "Из них оплачено картой Ozon Банка, шт"),
        ("orders_legal_qty", "REAL", "Из них юрлицам, шт"),
        ("orders_all_qty", "REAL", "Все заказанные шт вместе с отменами"),
        ("orders_cancelled_qty", "REAL", "Отменено, шт"),
        ("order_price_avg", "REAL", "Средняя цена продавца в заказах, ₽ = orders_sum / orders_qty"),
        ("premium_share", "REAL", "Доля покупателей с Premium, % (по шт)"),
        ("ozon_bank_share", "REAL", "Доля оплат картой Ozon Банка, % (по шт)"),
        ("cancel_share", "REAL", "Доля отмен, % (по шт)"),
        ("stock_available", "REAL", "Остаток FBO, доступный к продаже, шт (все кластеры)"),
        ("stock_transit", "REAL", "Остаток в пути и в заявках, шт"),
        ("stock_clusters", "INTEGER", "В скольких кластерах товар есть в наличии"),
        ("stock_idc", "REAL", "На сколько дней хватит остатка"),
        ("local_qty", "REAL", "Доставлено локально, шт"),
        ("local_total_qty", "REAL", "Доставлено всего (для индекса локальности), шт"),
        ("local_index", "REAL", "Индекс локальных продаж товара, %"),
        ("local_overpayment", "REAL", "Переплата за нелокальную логистику, ₽"),
        ("ozon_actions", "INTEGER", "В скольких акциях Озона участвует товар"),
        ("action_price_min", "REAL", "Самая низкая цена товара по акции Озона, ₽"),
        ("content_rating", "REAL", "Контент-рейтинг карточки, 0–100"),
        ("product_rating", "REAL", "Средняя оценка товара на конец дня, 1–5: отзывы, опубликованные до конца дня "
                                   "по Москве и участвующие в рейтинге (hist_review); пусто — отзывов нет"),
        ("product_reviews", "INTEGER", "Отзывов на товар всего на конец дня (hist_review; 0 — отзывы собираются, "
                                       "но их нет; пусто — отзывы не собираются)"),
        ("product_reviews_new", "INTEGER", "Новых отзывов за день (опубликованы в этот день по Москве)"),
        ("shop_localization", "REAL", "Индекс локализации магазина, % (одинаков для всех товаров магазина)"),
        ("shop_review_avg", "REAL", "Средняя оценка товаров магазина (рейтинг продавца)"),
        ("shop_price_green", "REAL", "Рейтинг продавца: доля выгодного индекса цен"),
        ("fin_revenue", "REAL", "Финансы: продажи минус возвраты по начислениям Озона (цена продавца), ₽ — на дату начисления"),
        ("fin_qty", "REAL", "Финансы: продано минус возвращено по начислениям, шт"),
        ("fin_commission", "REAL", "Финансы: комиссия Озона, ₽ (минус — расход)"),
        ("fin_logistics", "REAL", "Финансы: логистика и доставка, ₽"),
        ("fin_services", "REAL", "Финансы: прочие услуги Озона по товару (хранение, баллы, соинвестирование…), ₽"),
        ("fin_payout", "REAL", "Финансы: начислено Озоном по товару итого (без рекламы), ₽"),
        ("cogs", "REAL", "Себестоимость, ₽: продано минус возвращено, плюс возвраты карт памяти и флешек (возврат = "
            "потеря товара), плюс списанное Озоном (утилизация, брак, потери)"),
        ("cogs_missing_qty", "REAL", "Штук в расчёте себестоимости, у которых она не задана"),
        ("fin_returned_qty", "REAL", "Финансы: возвращено по начислениям, шт"),
        ("disposed_qty", "REAL", "Списано Озоном за день: утилизация, брак, потери, шт (hist_disposal)"),
        ("cogs_returns", "REAL", "В том числе себестоимость возвращённых карт памяти и флешек, ₽"),
        ("cogs_disposed", "REAL", "В том числе себестоимость списанного, ₽ (без штук, уже вычтенных при продаже)"),
        ("vat", "REAL", "НДС с продаж, ₽ (по ставке магазина)"),
        ("tax", "REAL", "Налог, ₽ (по настройке магазина; с прибыли — без учёта убытков других дней)"),
        ("profit", "REAL", "Чистая прибыль по товару: начислено − себестоимость − реклама − НДС − налог, ₽"),
        ("profit_margin", "REAL", "Рентабельность: прибыль / продажи, %"),
        ("comp_ozon_count", "INTEGER", "Конкуренты Ozon группы с ценой"),
        ("comp_ozon_min", "REAL", "Минимальная публичная цена группы на Ozon, ₽"),
        ("comp_ozon_median", "REAL", "Медиана публичных цен группы на Ozon, ₽"),
        ("comp_ozon_gap_median", "REAL", "Наша цена к медиане конкурентов Ozon, %"),
        ("comp_wb_count", "INTEGER", "Конкуренты WB группы: сколько с ценой в этот день (последний снимок дня, status=ok, "
                                     "price>0; одинаково для всех SKU группы)"),
        ("comp_wb_min", "REAL", "Минимальная цена конкурентов группы на WB, ₽"),
        ("comp_wb_median", "REAL", "Медиана цен конкурентов группы на WB, ₽"),
        ("comp_wb_in_stock", "INTEGER", "Сколько из этих конкурентов WB в наличии"),
        ("comp_wb_gap_median", "REAL", "Наша цена к медиане конкурентов WB, % = (customer_price_eod или "
                                       "seller_price_eod) / comp_wb_median − 1"),
        # ---- с версии 1.6.0: акции, состав оплаты, корзины, доставка, карточка, рынок ----
        ("action_days", "INTEGER", "Сколько дней подряд (включая этот) товар участвует в акциях Озона по снимкам "
                                   "snap_action_product; 0 — акции собирались, товара в них нет"),
        ("boost_max", "REAL", "Максимальный бустинг товара в акциях Озона за день (current_boost), %"),
        ("elastic_boost", "INTEGER", "1 — товар в акции «Эластичный бустинг» (название или тип акции содержит "
                                     "«эластичн»/ELASTIC или у товара есть границы цены price_min/max_elastic)"),
        ("action_units_share", "REAL", "Доля заказанных за день штук, проданных с акцией Озона "
                                       "(непустой hist_posting_item.actions), % — все заказы дня, включая отменённые"),
        ("paid_known_share", "REAL", "Доля заказанных штук без отмен, у которых уже известна цена покупателя "
                                     "(customer_price), % — растёт со временем, пока Озон выкладывает отчёт; "
                                     "это показатель полноты данных, а не признак дня"),
        ("multi_item_share", "REAL", "Доля заказанных за день штук из заказов, где больше одной штуки (по всем "
                                     "отправлениям заказа: число строк hist_posting_item и hist_posting.items), %"),
        ("top_cluster_share", "REAL", "Доля штук дня, ушедших в самый частый кластер доставки товара за прошлые "
                                      "28 дней (без этого дня, по hist_posting.cluster_to), %"),
        ("clusters_to_count", "INTEGER", "В сколько разных кластеров доставки заказан товар за день"),
        ("fin_points", "REAL", "Финансы: баллы за скидки по начислениям (bonus) за день, ₽ — на дату начисления"),
        ("fin_partner", "REAL", "Финансы: партнёрские программы по начислениям (coinvestment) за день, ₽"),
        ("pricing_strategy", "TEXT", "Стратегия ценообразования Озона на день: none — товар не в стратегии "
                                     "(или стратегия выключена), иначе «тип: название» (MIN_EXT_PRICE / COMP_PRICE); "
                                     "пусто — стратегии в этот день не собирались"),
        ("card_age_days", "INTEGER", "Дней с создания карточки (dim_product.created_at, по Москве)"),
        ("in_stock_since", "TEXT", "Дата, когда у товара впервые был остаток FBO (снимки остатков) или заказ FBO — "
                                   "что раньше, не позже этого дня"),
        ("questions_total", "INTEGER", "Вопросов покупателей о товаре всего на конец дня (hist_question; "
                                       "пусто — вопросы не собираются)"),
        ("questions_new", "INTEGER", "Новых вопросов за день"),
        ("ads_expense_search", "REAL", "Реклама: продвижение в поиске, ₽ — «оплата за заказ» (SEARCH_PROMO) и "
                                       "«оплата за клик» с размещением «поиск» (PLACEMENT_TOP_PROMOTION)"),
        ("ads_expense_banner", "REAL", "Реклама: трафареты, ₽ — «оплата за клик» с остальными размещениями "
                                       "(поиск и рекомендации, карточка, главная). Баннеры по товарам Озон не "
                                       "раскладывает — они только в hist_ad_campaign_day"),
        ("comp_wb_in_stock_change", "INTEGER", "Конкуренты WB группы: изменение числа конкурентов в наличии к "
                                               "предыдущему дню по одним и тем же конкурентам (добавленный или убранный из "
                                               "списка не считается); пусто — вчера снимка не было"),
        ("snapshots", "INTEGER", "Сколько снимков цен было за день"),
        ("snapshot_missed", "INTEGER", "1 — в этот день были пропущенные слоты снимков"),
        COLLECTED,
    ], period="date_msk",
      note="Колонки заказов, выручки, ДРР, остатков, акций, рейтинга добавляются по мере подключения блоков."),

    # ---------------- финансы ----------------
    T("dim_accrual_type", "Справочник типов начислений Озона", "dictionary", "/v1/finance/accrual/types", ["type_id"], [
        ("type_id", "INTEGER", "Тип начисления"),
        ("name", "TEXT", "Название"),
        ("description", "TEXT", "Описание"),
        ("bucket", "TEXT", "Статья в отчёте о прибыли: commission, logistics, storage, ads, bonus, services, other"),
        COLLECTED,
    ]),
    T("hist_accrual", "Начисления Озона по дням (финансы)", "history", "/v1/finance/accrual/by-day",
      ["shop", "accrual_id", "line"], [
        SHOP,
        ("date_msk", "TEXT", "Дата начисления"),
        ("accrual_id", "INTEGER", "Начисление"),
        ("unit_number", "TEXT", "Номер отправления или услуги (например, рекламного договора)"),
        ("category", "TEXT", "POSTING — по отправлению, ITEM — по товару, NON_ITEM — по магазину без товара, "
                             "CONTAINER_FEES — по контейнеру"),
        ("delivery_schema", "TEXT", "Схема (FBO, FBS…) для начислений по отправлению"),
        ("sku", "INTEGER", "SKU (для начислений по товару)"),
        ("quantity", "REAL", "Штук"),
        ("line", "TEXT", "Строка начисления: total — итог; p:SKU:поле — по товару в отправлении; "
                         "p:SKU:svc:тип — услуга доставки; i:SKU:тип — по товару; n:тип — по магазину; c:тип — контейнер"),
        ("kind", "TEXT", "total, seller_price, sale_price, sale_amount, sale_commission, commission, bonus, coinvestment, "
                         "delivery_total, delivery_service, item_fee, non_item_fee, container_fee"),
        ("type_id", "INTEGER", "Тип начисления (dim_accrual_type)"),
        ("amount", "REAL", "Сумма, ₽ (минус — списание с продавца)"),
        COLLECTED,
    ], period="date_msk", indexes=[("shop", "sku", "date_msk"), ("shop", "unit_number")],
      note="Итог начисления (line=total) — то, что Озон зачисляет или списывает; прибыль считается от него. "
           "Остальные строки — разбивка на продажи, комиссию, логистику и услуги."),
    T("fin_days", "Финансы: за какие дни начисления загружены", "service", "программа", ["shop", "date_msk"], [
        SHOP,
        ("date_msk", "TEXT", "Дата"),
        ("accruals", "INTEGER", "Начислений за день"),
        ("revision", "TEXT", "Версия загрузки для проверки дневных итогов"),
        ("totals_key", "TEXT", "Версия дневных итогов"),
        ("totals_json", "TEXT", "Суммы начислений по статьям за день"),
        ("mart_pending", "INTEGER", "День ещё не учтён в витрине"),
        COLLECTED,
    ], period="date_msk"),
    T("hist_disposal", "Списанные товары FBO: утилизация, брак, потери", "history",
      "/v1/analytics/decommissioned-goods", ["shop", "row_key"], [
        SHOP,
        ("row_key", "TEXT", "Ключ строки: у Озона номера нет — дата, SKU, отправление, поставка, причина и порядковый номер"),
        ("date_msk", "TEXT", "Дата списания по Москве"),
        ("sku", "INTEGER", "SKU"),
        ("posting_number", "TEXT", "Отправление (возврат или отмена); пусто — товар списан со склада"),
        ("supply_id", "INTEGER", "Поставка"),
        ("schema", "TEXT", "FBO или FBS"),
        ("reason", "TEXT", "Причина: RETURNS_AUTO_VALID / RETURNS_AUTO_INVALID — автоутилизация возвратов и отмен, "
            "AUTODISPOSAL_STOCK — автоутилизация со стока, SELLER_UTILIZATION — по заявке продавца, OZON_LOSS — потеря "
            "по вине Озона, OZON_DEFECT — брак по вине Озона, DAMAGED_BY_CUSTOMER — повредил покупатель и другие"),
        ("quantity", "REAL", "Списано, шт"),
        ("disposal_fee", "REAL", "Начисление за утилизацию, ₽ (для справки: в прибыль идёт из hist_accrual)"),
        ("compensation_type", "TEXT", "NO_COMPENSATION — без компенсации, PRELIMINARY_COMPENSATION — предварительная, "
            "CLOSED_COMPENSATION — выплачена"),
        ("compensation_price", "REAL", "Выплаченная компенсация, ₽ (для справки: в прибыль идёт из hist_accrual)"),
        COLLECTED,
    ], period="date_msk", indexes=[("shop", "posting_number")],
      note="Первый сбор — за год, дальше — последние 45 дней: период заменяется целиком."),
    T("dim_cost", "Себестоимость товаров (вносится вручную во вкладке «Финансы»)", "manual", "пользователь",
      ["shop", "sku"], [
        SHOP,
        ("sku", "INTEGER", "SKU"),
        ("offer_id", "TEXT", "Артикул"),
        ("cost", "REAL", "Себестоимость одной штуки, ₽ (закупка, доставка до склада, упаковка…)"),
        COLLECTED,
    ]),

    T("dim_cost_supply", "Себестоимость по поставкам на Озон (вносится вручную во вкладке «Финансы»)", "manual",
      "пользователь", ["shop", "order_id", "sku"], [
        SHOP,
        ("order_id", "INTEGER", "ID заявки на поставку (hist_supply_order.order_id)"),
        ("sku", "INTEGER", "SKU"),
        ("cost", "REAL", "Себестоимость одной штуки в этой поставке, ₽"),
        COLLECTED,
    ], note="Проданное списывается по очереди поставок (ozondata/lots.py)."),

    T("dim_cost_cabinet", "Себестоимость из личного кабинета Озона (net_price в ценах)", "derived",
      "программа (из snap_price.net_price, /v5/product/info/prices)", ["shop", "sku"], [
        SHOP,
        ("sku", "INTEGER", "SKU"),
        ("product_id", "INTEGER", "ID товара"),
        ("offer_id", "TEXT", "Артикул"),
        ("cost", "REAL", "Себестоимость одной штуки, ₽, как указана в ЛК (последний снимок цен; 0 и пусто — не указана)"),
        ("slot", "TEXT", "Слот снимка цен, из которого взято значение (по Москве)"),
        ("changed_at", "TEXT", "Когда программа увидела это значение впервые, UTC"),
        COLLECTED,
    ], note="Обновляется после каждого сбора по последнему снимку цен. Для прибыли себестоимость, вписанная "
            "вручную (dim_cost), главнее; эта берётся, только если ручной нет. Значение одно на товар — "
            "прибыль за все дни пересчитывается, когда оно меняется."),

    # ---------------- конкуренты ----------------
    T("dim_competitor", "Конкуренты групп SKU (вносятся вручную в карточке группы)", "manual", "пользователь",
      ["shop", "group_key", "marketplace", "article"], [
        SHOP,
        ("group_key", "TEXT", "Группа SKU (sku_groups.group_key); конкурент задаётся внутри магазина"),
        ("marketplace", "TEXT", "wb или ozon"),
        ("article", "TEXT", "nm_id на WB или SKU на Ozon"),
        ("url", "TEXT", "Ссылка, которую ввёл пользователь"),
        ("note", "TEXT", "Пометка пользователя"),
        ("active", "INTEGER", "1 — собирать, 0 — пауза (строка не удаляется, чтобы история не теряла смысл)"),
        ("added_at", "TEXT", "Когда добавлен, UTC"),
        COLLECTED,
    ]),
    T("snap_competitor_price", "Снимки цен конкурентов на WB и Ozon (раз в день)", "snapshot",
      "открытые карточки WB и Ozon", ["shop", "group_key", "marketplace", "article", "slot"], [
        SHOP,
        ("group_key", "TEXT", "Группа SKU, как в dim_competitor"),
        ("marketplace", "TEXT", "wb или ozon"),
        ("article", "TEXT", "nm_id WB или SKU Ozon"),
        ("slot", "TEXT", "Слот снимка по Москве, YYYY-MM-DDTHH:MM"),
        ("snapshot_at", "TEXT", "Фактическое время снимка, UTC"),
        ("date_msk", "TEXT", "Дата снимка по Москве"),
        ("name", "TEXT", "Название товара конкурента"),
        ("brand", "TEXT", "Бренд"),
        ("seller", "TEXT", "Продавец, если есть в ответе"),
        ("price", "REAL", "Цена для покупателя на витрине, ₽ (без персональных скидок и кошелька)"),
        ("price_basic", "REAL", "Цена до скидки, ₽"),
        ("in_stock", "INTEGER", "Остаток, шт., если есть в ответе; 0 — нет в наличии"),
        ("rating", "REAL", "Рейтинг товара"),
        ("feedbacks", "INTEGER", "Число отзывов"),
        ("status", "TEXT", "ok, not_found (карточки нет), error, blocked, limited, no_price, wrong_sku, out_of_stock"),
        COLLECTED,
    ], period="date_msk", indexes=[("shop", "group_key", "date_msk")],
      note="Цены WB в ответе — в копейках, в таблице — в рублях. Медиана и минимум по группе — в mart_daily_sku "
           "(comp_wb_* и comp_ozon_*)."),

    # ---------------- журнал событий и скидка Озона ----------------
    T("events", "Журнал событий: что менялось у товаров, групп и магазина", "derived",
      "программа (по снимкам цен, акций, остатков, рекламы и заказам) + ручные записи", ["shop", "event_key"], [
        SHOP,
        ("event_key", "TEXT", "Ключ события: авто — тип:SKU:время, ручное — m:номер"),
        ("at", "TEXT", "Когда произошло, UTC (для авто — первый заказ по новой цене или момент снимка)"),
        ("at_msk", "TEXT", "То же по Москве"),
        ("date_msk", "TEXT", "Дата по Москве"),
        ("scope", "TEXT", "sku — товар, group — группа SKU, shop — весь магазин"),
        ("sku", "INTEGER", "SKU (для scope=sku)"),
        ("offer_id", "TEXT", "Артикул"),
        ("group_key", "TEXT", "Группа SKU"),
        ("cluster", "TEXT", "Кластер (для событий по остаткам и ручных «кластер не принимает»)"),
        ("type", "TEXT", "Тип: seller_price, buyer_price, action_in, action_out, auto_action, price_index, "
                         "cluster_in, cluster_out, stock_low, ad_campaign, ad_bid, competitor_price (медиана цен "
                         "конкурентов группы на WB изменилась к прошлому дню); ручные: card_fail, "
                         "returns_unchecked, cluster_refused, clearance, price_reason, experiment (эксперимент), "
                         "other; с 1.6.0 авто: competitor_stock (конкурент WB пропал из наличия или появился)"),
        ("title", "TEXT", "Описание по-русски"),
        ("old_value", "TEXT", "Было"),
        ("new_value", "TEXT", "Стало"),
        ("change_pct", "REAL", "Изменение, % (для цен и ставок)"),
        ("source", "TEXT", "auto — найдено программой, manual — внесено вручную"),
        ("precision", "TEXT", "Точность времени: order — по заказу, snapshot — между двумя снимками, day — только день"),
        ("detail", "TEXT", "Подробности"),
        ("comment", "TEXT", "Комментарий (ручной; у авто-событий его тоже можно дописать)"),
        COLLECTED,
        ("exp_change", "TEXT", "Эксперимент: что менялось — price (цена), action (акция), ads (реклама), "
                               "supply (поставка); можно несколько через запятую"),
        ("exp_goal", "TEXT", "Эксперимент: зачем, что проверяем"),
        ("control_sku", "INTEGER", "Эксперимент: контрольный SKU (необязательно)"),
        ("value_source", "TEXT", "Откуда значения было/стало (с 1.8.0): cabinet_marketing_seller_price — настройка "
            "в кабинете по снимкам цен (цена с акциями продавца), cabinet_price — то же без акций (у товара нет "
            "marketing_seller_price ни в одном снимке), order_item_price — фактическая цена позиции заказа "
            "(hist_posting_item.price), order_customer_price — оплачено покупателем. Настройка и фактическая цена — "
            "разные величины, их не сравнивают между собой"),
    ], period="date_msk", indexes=[("shop", "type"), ("shop", "sku")],
      note="Авто-события пересчитываются после каждого сбора; ручные хранятся, пока их не удалят. "
           "«Поставки» читают эту таблицу как календарь исключений."),
    T("ads_alert", "Уведомления: резкий рост расхода на рекламу (с 1.11.0)", "derived",
      "программа (по hist_ad_campaign_day)", ["shop", "date_msk", "subject"], [
        SHOP,
        ("date_msk", "TEXT", "День расхода по Москве"),
        ("subject", "TEXT", "Что выросло: shop — весь магазин, g:<группа> — группа SKU, c:<кампания> — кампания "
                            "без одной группы (смешанные товары, «оплата за заказ»)"),
        ("kind", "TEXT", "shop, group, campaign"),
        ("title", "TEXT", "Название группы или кампании"),
        ("expense", "REAL", "Расход за день, ₽ (за сегодня — пока что)"),
        ("baseline", "REAL", "Обычный день, ₽ — медиана расхода за предыдущие ads_alert_days дней"),
        ("ratio", "REAL", "Во сколько раз больше обычного"),
        ("partial", "INTEGER", "1 — день ещё идёт (расход неполный)"),
        ("first_seen_at", "TEXT", "Когда уведомление появилось, UTC"),
        ("updated_at", "TEXT", "Когда пересчитано, UTC"),
        ("dismissed_at", "TEXT", "Когда нажали «Понятно» (в любой программе), UTC; пусто — показывается"),
        COLLECTED,
        ("at_minute", "INTEGER", "С 1.14.0: за сегодня — к какому часу сравнивали (минуты от полуночи по Москве): "
                                 "расход к этому часу против расхода прошлых дней к тому же часу; пусто — целый день"),
    ], period="date_msk",
      note="Пересчитывается после каждого сбора. Действующие (сегодня и вчера, не скрытые) — также в "
           "DATA_DIR/alerts.json: его читают «Поставки», «Аналитика» и «Характеристики»."),
    T("snap_ad_spend", "Расход рекламы с начала дня по снимкам (с 1.14.0)", "snapshot",
      "Performance /api/client/statistics/daily/json за сегодня, каждые N часов (сбор ads_today)",
      ["shop", "snapshot_at", "campaign_id"], [
        SHOP,
        ("snapshot_at", "TEXT", "Когда снят, UTC"),
        ("date_msk", "TEXT", "День по Москве"),
        ("minute", "INTEGER", "Минута дня по Москве, когда снят (0…1439)"),
        ("campaign_id", "TEXT", "ID кампании"),
        ("expense", "REAL", "Расход с начала дня до момента снимка, ₽"),
        COLLECTED,
    ], period="date_msk", indexes=[("shop", "date_msk")],
      note="Для сравнения «к этому часу» в уведомлениях о росте расхода (adalert): сколько было потрачено к тому же "
           "часу в прошлые дни. Озон отдаёт расход только по дням, поэтому почасовой ход дня копится из своих снимков."),
    T("event_windows", "События: показатели до и после (окна N часов в те же часы суток)", "derived",
      "программа (по заказам FBO)", ["shop", "event_key", "hours"], [
        SHOP,
        ("event_key", "TEXT", "Ключ события (events.event_key)"),
        ("hours", "INTEGER", "Длина окна N, часов"),
        ("type", "TEXT", "Тип события"),
        ("scope", "TEXT", "sku, group, shop"),
        ("sku", "INTEGER", "SKU"),
        ("group_key", "TEXT", "Группа SKU"),
        ("date_msk", "TEXT", "Дата события по Москве"),
        ("before_from", "TEXT", "Окно «до»: начало, UTC (на целое число суток раньше — те же часы суток)"),
        ("before_to", "TEXT", "Окно «до»: конец, UTC"),
        ("after_from", "TEXT", "Окно «после»: начало (момент события), UTC"),
        ("after_to", "TEXT", "Окно «после»: конец, UTC"),
        ("complete", "INTEGER", "1 — окно «после» уже прошло целиком"),
        ("orders_before", "REAL", "Заказано до, шт (без отмен)"),
        ("orders_after", "REAL", "Заказано после, шт"),
        ("orders_change_pct", "REAL", "Изменение заказов, %"),
        ("seller_price_before", "REAL", "Средняя цена продавца до, ₽"),
        ("seller_price_after", "REAL", "Средняя цена продавца после, ₽"),
        ("buyer_price_before", "REAL", "Средняя цена для покупателя (оплачено) до, ₽"),
        ("buyer_price_after", "REAL", "Средняя цена для покупателя после, ₽"),
        ("ozon_disc_before", "REAL", "Скидка Озона до, % (1 − оплачено / цена продавца)"),
        ("ozon_disc_after", "REAL", "Скидка Озона после, %"),
        ("ozon_disc_change", "REAL", "Изменение скидки Озона, п.п."),
        ("group_share_before", "REAL", "Доля товара в заказах группы до, %"),
        ("group_share_after", "REAL", "Доля товара в заказах группы после, %"),
        COLLECTED,
    ], period="date_msk"),
    T("discount_batch", "Скидка Озона: старт партии (группы SKU)", "derived", "программа (по заказам FBO)",
      ["shop", "group_key"], [
        SHOP,
        ("group_key", "TEXT", "Группа SKU (партия)"),
        ("category", "TEXT", "Тип товара — для сравнения с прошлыми партиями того же типа"),
        ("skus", "INTEGER", "SKU в группе"),
        ("first_sale_date", "TEXT", "Первая продажа"),
        ("first_price", "REAL", "Цена продавца в первой продаже, ₽"),
        ("start_date", "TEXT", "День 0 — старт партии по Москве"),
        ("start_price", "REAL", "Цена продавца в день старта, ₽"),
        ("start_rule", "TEXT", "manual — задано вручную; action — первый день, когда не меньше половины "
                               "проданных штук группы прошли с акцией Озона (или, если по заказам не видно, — первый "
                               "день участия SKU группы в акции по снимкам); drop — первый день, когда цена стала на "
                               "promo_drop_pct% ниже первой продажи; first_sale — ничего из этого, взята первая продажа"),
        ("last_date", "TEXT", "Последний день с заказами"),
        COLLECTED,
        ("action_start_date", "TEXT", "Старт по акции Озона (правило action), даже если день 0 задан иначе; "
                                      "пусто — по акции не определился"),
        ("presale_days", "INTEGER", "Дней с продажами до старта по акции (обычно продажи по завышенной цене); "
                                    "пусто — старт по акции не определился"),
    ], note="Старт ищется только по «основным» SKU группы — тем, что начали продаваться в первые 7 дней партии: "
            "SKU, добавленные позже (новые цвета), день 0 не сдвигают."),
    T("batch_start", "Старт партии — общий источник для всех потребителей (с 1.8.0)", "derived",
      "программа (по заказам FBO и снимкам акций)", ["shop", "group_key"], [
        SHOP,
        ("group_key", "TEXT", "Группа SKU (партия), как в sku_groups"),
        ("start_date", "TEXT", "День 0 — старт партии по Москве; то же, что discount_batch.start_date. Одна дата на "
            "партию: соседние программы берут старт отсюда, а не считают сами"),
        ("start_price", "REAL", "Рабочая цена: цена продавца в первом заказе дня старта, ₽"),
        ("start_rule", "TEXT", "manual, action, drop или first_sale (как discount_batch.start_rule)"),
        ("action_start_date", "TEXT", "Первый день настоящей акции Озона (≥ половины штук; «Округление» не акция)"),
        ("action_confirmed", "INTEGER", "1 — в день старта товар продан с настоящей акцией или был в акции по снимкам; "
            "0 — не подтверждено (старт по падению цены, первой продаже или вручную)"),
        ("confirm_source", "TEXT", "Чем подтверждено: orders — заказы с акцией, snapshot — снимки акций, none — нет"),
        ("fact_at", "TEXT", "Когда факт произошёл: время первого заказа дня старта с настоящей акцией, UTC "
            "(для snapshot — день снимка)"),
        ("known_at", "TEXT", "Когда программа установила этот старт, UTC; не меняется, пока не поменялись дата "
            "и правило старта"),
        ("start_actions", "TEXT", "Настоящие акции в заказах дня старта (JSON-список)"),
        ("ignored_actions", "TEXT", "Что в списке акций заказов дня старта не считается акцией (JSON): «Округление»"),
        ("computed_at", "TEXT", "Когда пересчитано, UTC"),
    ], note="Пересчитывается вместе со скидкой Озона после каждого сбора (discount.rebuild)."),
    T("discount_curve", "Скидка Озона по дням жизни партии", "derived", "программа (по заказам FBO)",
      ["shop", "level", "item", "day_n"], [
        SHOP,
        ("level", "TEXT", "group — группа SKU, sku — товар, shop — среднее по магазину (все партии)"),
        ("item", "TEXT", "Группа SKU / SKU / пусто для магазина"),
        ("group_key", "TEXT", "Группа SKU"),
        ("day_n", "INTEGER", "День жизни партии (0 — старт)"),
        ("date_msk", "TEXT", "Дата (для группы и товара)"),
        ("units", "REAL", "Штук с известной ценой покупателя (оплата > 0)"),
        ("paid_share_median", "REAL", "Доля, которую заплатил покупатель: медиана, % от цены продавца"),
        ("paid_share_p25", "REAL", "Доля оплаты: 25-й перцентиль, %"),
        ("paid_share_p75", "REAL", "Доля оплаты: 75-й перцентиль, %"),
        ("paid_share_mean", "REAL", "Доля оплаты по суммам в рублях, % = Σ оплачено / Σ цена продавца"),
        ("ozon_disc_median", "REAL", "Скидка Озона: медиана, % (100 − доля оплаты)"),
        ("ozon_disc_mean", "REAL", "Скидка Озона по суммам в рублях, % = 100 − Σ оплачено / Σ цена продавца "
            "(дорогие штуки весят больше)"),
        ("seller_price_avg", "REAL", "Средняя цена продавца, ₽"),
        ("buyer_price_avg", "REAL", "Средняя цена для покупателя, ₽"),
        ("batches", "INTEGER", "Для магазина: сколько партий дали данные в этот день"),
        COLLECTED,
        ("ozon_disc_unit_mean", "REAL", "Скидка Озона: среднее по штукам, % (с 1.8.0) = 100 − среднее долей оплаты "
            "штук; ozon_disc_mean — по суммам в рублях. На (100 ₽, оплачено 50, 1 шт) и (200, 150, 2 шт): 33,33 и 30,00"),
        ("units_paid_zero", "REAL", "Штук, за которые «Оплачено покупателем» 0 по отчёту ЛК (с 1.8.0) — в доли и скидку "
            "не входят"),
        ("units_paid_unknown", "REAL", "Штук с неизвестной оплатой (отчёта ещё нет) или без цены продавца (с 1.8.0) — "
            "в доли и скидку не входят"),
        ("method", "TEXT", "Как посчитано (с 1.8.0): медиана, перцентили и unit_mean — по штукам; mean — по суммам "
            "в рублях (1 − Σ оплачено / Σ цена продавца); ноль и неизвестная оплата исключены и посчитаны отдельно"),
    ], note="Медиана, перцентили и ozon_disc_unit_mean — по штукам (заказ из 3 шт весит втрое); ozon_disc_mean и "
            "paid_share_mean — по суммам в рублях. Метод подписан в колонке method."),
    T("discount_recent", "Скидка Озона по магазину за последние недели (запасной вариант)", "derived",
      "программа (по заказам FBO)", ["shop", "days"], [
        SHOP,
        ("days", "INTEGER", "Период: 14 или 28 дней до вчера"),
        ("date_from", "TEXT", "С"),
        ("date_to", "TEXT", "По"),
        ("units", "REAL", "Штук"),
        ("paid_share_median", "REAL", "Доля оплаты: медиана, %"),
        ("paid_share_p25", "REAL", "25-й перцентиль, %"),
        ("paid_share_p75", "REAL", "75-й перцентиль, %"),
        ("ozon_disc_median", "REAL", "Скидка Озона: медиана, %"),
        ("ozon_disc_mean", "REAL", "Скидка Озона по суммам в рублях, % = 100 − Σ оплачено / Σ цена продавца"),
        COLLECTED,
        ("ozon_disc_unit_mean", "REAL", "Скидка Озона: среднее по штукам, % (с 1.8.0) = 100 − среднее долей оплаты "
            "штук; ozon_disc_mean — по суммам в рублях. На (100 ₽, оплачено 50, 1 шт) и (200, 150, 2 шт): 33,33 и 30,00"),
        ("units_paid_zero", "REAL", "Штук, за которые «Оплачено покупателем» 0 по отчёту ЛК (с 1.8.0) — в доли и скидку "
            "не входят"),
        ("units_paid_unknown", "REAL", "Штук с неизвестной оплатой (отчёта ещё нет) или без цены продавца (с 1.8.0) — "
            "в доли и скидку не входят"),
        ("method", "TEXT", "Как посчитано (с 1.8.0): медиана, перцентили и unit_mean — по штукам; mean — по суммам "
            "в рублях (1 − Σ оплачено / Σ цена продавца); ноль и неизвестная оплата исключены и посчитаны отдельно"),
    ]),
    T("discount_event_effect", "Скидка Озона: как меняется после событий (по журналу)", "derived",
      "программа (event_windows)", ["shop", "type", "hours"], [
        SHOP,
        ("type", "TEXT", "Тип события"),
        ("hours", "INTEGER", "Окно N, часов"),
        ("events", "INTEGER", "Событий с данными до и после"),
        ("disc_change_median", "REAL", "Изменение скидки Озона: медиана, п.п."),
        ("disc_change_p25", "REAL", "25-й перцентиль, п.п."),
        ("disc_change_p75", "REAL", "75-й перцентиль, п.п."),
        ("orders_change_median", "REAL", "Изменение заказов: медиана, %"),
        COLLECTED,
    ]),
    # ---------------- заявки на поставку FBO (с 1.9.0, только чтение) ----------------
    T("hist_supply_order", "Заявки на поставку FBO: статус, склад и кластер, таймслот, приёмка (строка — поставка)",
      "history", "/v3/supply-order/list + /v3/supply-order/get + /v1/supply-order/act/product/get",
      ["shop", "order_id", "supply_id"], [
        SHOP, ("order_id", "INTEGER", "ID заявки на поставку"),
        ("supply_id", "INTEGER", "ID поставки внутри заявки (у заявки через вРЦ их может быть несколько — по кластерам); "
            "0 — у заявки ещё нет поставок"),
        ("order_number", "TEXT", "Номер заявки, как в ЛК"),
        ("created_at", "TEXT", "Когда заявка создана, UTC"),
        ("created_date_msk", "TEXT", "День создания по Москве"),
        ("state", "TEXT", "Статус заявки: DATA_FILLING (заполнение), READY_TO_SUPPLY (готова к отгрузке), "
            "ACCEPTED_AT_SUPPLY_WAREHOUSE (принята в пункте отгрузки), IN_TRANSIT (в пути), ACCEPTANCE_AT_STORAGE_WAREHOUSE "
            "(приёмка на складе), REPORTS_CONFIRMATION_AWAITING (ждёт согласования актов), REPORT_REJECTED, COMPLETED "
            "(завершена), REJECTED_AT_SUPPLY_WAREHOUSE, CANCELLED, OVERDUE (просрочена)"),
        ("state_updated_at", "TEXT", "Когда Озон обновил статус, UTC"),
        ("supply_state", "TEXT", "Статус этой поставки (те же значения)"),
        ("state_history", "TEXT", "Все смены статусов, которые видела программа: JSON [{state, at}] (как "
            "hist_supply_order_state)"),
        ("dropoff_warehouse_id", "INTEGER", "Пункт отгрузки (откуда везут)"),
        ("dropoff_warehouse_name", "TEXT", "Пункт отгрузки: название"),
        ("storage_warehouse_id", "INTEGER", "Склад хранения назначения"),
        ("storage_warehouse_name", "TEXT", "Склад хранения назначения: название"),
        ("cluster_id", "INTEGER", "Кластер размещения (macrolocal_cluster_id)"),
        ("cluster_name", "TEXT", "Кластер: название из snap_stock_cluster (пусто, если по кластеру ещё нет остатков)"),
        ("bundle_id", "TEXT", "ID товарного состава поставки (для /v1/supply-order/bundle)"),
        ("timeslot_from", "TEXT", "Таймслот: начало, по местному времени склада (как отдаёт Озон)"),
        ("timeslot_to", "TEXT", "Таймслот: конец, по местному времени склада"),
        ("timeslot_tz_offset", "INTEGER", "Смещение местного времени склада от UTC, секунд"),
        ("eta_date", "TEXT", "Плановое прибытие: дата начала таймслота (местная); без таймслота — arrival_date"),
        ("arrival_date", "TEXT", "Дата прибытия на склад хранения из ответа Озона (поле устаревшее, бывает пустым)"),
        ("accepted_at", "TEXT", "Фактическая приёмка, UTC: когда статус сменился на ACCEPTANCE_AT_STORAGE_WAREHOUSE; "
            "если этот статус программа не застала — дата первого увиденного статуса после приёмки (верхняя граница)"),
        ("accepted_date", "TEXT", "День фактической приёмки по Москве"),
        ("accepted_source", "TEXT", "Откуда accepted_at: state_acceptance — точная смена статуса; state_completed, "
            "state_reports_confirmation_awaiting, state_report_rejected — первый увиденный поздний статус"),
        ("items_count", "INTEGER", "Сколько разных товаров (SKU) в поставке"),
        ("qty_declared", "INTEGER", "Заявлено штук (по составу /v1/supply-order/bundle)"),
        ("qty_accepted", "INTEGER", "Принято штук по акту приёмки; пусто — приёмка не закончена или акта ещё нет"),
        ("is_closed", "INTEGER", "1 — заявка закрыта (завершена и акт получен, отменена, отклонена, просрочена): "
            "больше не запрашивается"),
        ("act_checked_at", "TEXT", "Когда Озон последний раз отвечал на запрос акта приёмки, UTC (с 2.15.1)"),
        ("first_seen_at", "TEXT", "Когда программа впервые увидела заявку, UTC"),
        COLLECTED,
    ], period="created_date_msk", indexes=[("shop", "state"), ("shop", "cluster_id")],
      note="Незакрытые заявки обновляются при каждом сборе (раз в день и при ручном), закрытые не трогаются. Программа "
           "ничего не создаёт и не меняет в Озоне."),
    T("hist_supply_order_item", "Заявки на поставку FBO: состав (SKU, заявлено и принято)", "history",
      "/v1/supply-order/bundle + /v1/supply-order/act/product/get", ["shop", "order_id", "supply_id", "sku"], [
        SHOP, ("order_id", "INTEGER", "ID заявки (hist_supply_order.order_id)"),
        ("supply_id", "INTEGER", "ID поставки"), ("sku", "INTEGER", "SKU"),
        ("offer_id", "TEXT", "Артикул"), ("product_id", "INTEGER", "ID товара"),
        ("qty_declared", "INTEGER", "Заявлено штук"),
        ("qty_accepted", "INTEGER", "Принято штук по акту приёмки (fact_quantity); пусто — ещё не принято"),
        COLLECTED,
    ], indexes=[("shop", "sku")]),
    T("hist_supply_order_state", "Заявки на поставку FBO: смены статусов", "history", "/v3/supply-order/get",
      ["shop", "order_id", "state"], [
        SHOP, ("order_id", "INTEGER", "ID заявки"), ("state", "TEXT", "Статус (как hist_supply_order.state)"),
        ("state_updated_at", "TEXT", "Когда Озон перевёл заявку в этот статус, UTC (state_updated_date)"),
        ("seen_at", "TEXT", "Когда программа впервые увидела этот статус, UTC"),
        COLLECTED,
    ], note="Статус, который заявка прошла между двумя сборами, программа не видит — в истории его не будет."),
    T("mart_supply_eta", "Что едет на склады Озона: SKU × кластер × ожидаемая дата (витрина заявок)", "derived",
      "программа (hist_supply_order)", ["shop", "sku", "cluster_id", "eta_date", "stage"], [
        SHOP, ("sku", "INTEGER", "SKU"), ("offer_id", "TEXT", "Артикул"),
        ("cluster_id", "INTEGER", "Кластер размещения"), ("cluster_name", "TEXT", "Кластер: название"),
        ("eta_date", "TEXT", "Ожидаемое прибытие: дата таймслота (пусто — таймслот ещё не выбран)"),
        ("stage", "TEXT", "в заявке (DATA_FILLING, READY_TO_SUPPLY), в пути (ACCEPTED_AT_SUPPLY_WAREHOUSE, IN_TRANSIT), "
            "приёмка (ACCEPTANCE_AT_STORAGE_WAREHOUSE — на складе, но ещё не в продаже)"),
        ("qty", "INTEGER", "Едет штук (заявлено в незакрытых заявках)"),
        ("orders", "INTEGER", "Сколько заявок"), ("order_ids", "TEXT", "ID заявок через запятую"),
        ("computed_at", "TEXT", "Когда пересчитано, UTC"),
    ], note="Пересчитывается после каждого сбора заявок целиком."),
    T("supply_lead_time", "Фактический срок поставки по кластерам (за 60 дней)", "derived",
      "программа (hist_supply_order)", ["shop", "cluster_id"], [
        SHOP, ("cluster_id", "INTEGER", "Кластер размещения"), ("cluster_name", "TEXT", "Кластер: название"),
        ("orders", "INTEGER", "Заявок, принятых за окно"),
        ("median_days", "REAL", "Медиана дней от создания заявки до фактической приёмки (accepted_at − created_at)"),
        ("p25_days", "REAL", "25-й перцентиль, дней"), ("p75_days", "REAL", "75-й перцентиль, дней"),
        ("min_days", "REAL", "Самая быстрая, дней"), ("max_days", "REAL", "Самая долгая, дней"),
        ("window_from", "TEXT", "Окно: приёмка с (по Москве)"), ("window_to", "TEXT", "Окно: по"),
        ("computed_at", "TEXT", "Когда пересчитано, UTC"),
        ("stock_supplies", "INTEGER", "Поставок, дошедших до продажи за окно (по supply_arrival)"),
        ("stock_median_days", "REAL", "Медиана дней от начала приёмки до дня, когда остаток вырос на привезённое"),
        ("stock_max_days", "REAL", "Самый долгий путь от начала приёмки до продажи, дней"),
    ]),
    T("dim_cluster", "Кластеры Озона: кластер размещения (как в заявках) → кластер остатков и его склады", "dictionary",
      "/v1/cluster/list", ["macrolocal_cluster_id"], [
        ("macrolocal_cluster_id", "INTEGER", "Кластер размещения (hist_supply_order.cluster_id)"),
        ("cluster_id", "INTEGER", "ID кластера в ответе Озона (id)"),
        ("cluster_name", "TEXT", "Название кластера"),
        ("cluster_type", "TEXT", "CLUSTER_TYPE_OZON — Россия, CLUSTER_TYPE_CIS — СНГ"),
        ("warehouse_ids", "TEXT", "Склады кластера через запятую"),
        COLLECTED,
    ], note="Обновляется при сборе заявок на поставку (с 1.21.0). У кросс-докинга Озон не отдаёт склад хранения — "
            "поставка привязывается к складам своего кластера по этой таблице."),
    T("supply_arrival", "Поставка на складе: начало приёмки и когда остаток вырос на привезённое", "derived",
      "программа (hist_supply_order, hist_supply_order_state, snap_stock_cluster, hist_posting)",
      ["shop", "order_id", "supply_id", "sku"], [
        SHOP, ("order_id", "INTEGER", "ID заявки"), ("supply_id", "INTEGER", "ID поставки"), ("sku", "INTEGER", "SKU"),
        ("offer_id", "TEXT", "Артикул"), ("order_number", "TEXT", "Номер заявки"),
        ("state", "TEXT", "Статус заявки сейчас"),
        ("cluster_id", "INTEGER", "Кластер размещения"), ("cluster_name", "TEXT", "Кластер: название"),
        ("storage_warehouse_id", "INTEGER", "Склад хранения назначения"),
        ("storage_warehouse_name", "TEXT", "Склад назначения: название"),
        ("acceptance_started_at", "TEXT", "Начало «приёмки на складе», UTC"),
        ("acceptance_started_date", "TEXT", "Начало приёмки, дата по Москве"),
        ("acceptance_started_source", "TEXT", "Откуда время: ozon_state_time — время смены статуса от Озона; "
                                               "first_seen — когда программа впервые увидела статус; "
                                               "later_state — приёмку не застали, взято время следующего статуса "
                                               "(верхняя граница)"),
        ("qty_declared", "INTEGER", "Заявлено, шт"), ("qty_accepted", "INTEGER", "Принято по акту, шт"),
        ("qty_expected", "INTEGER", "Ждём в продаже, шт: принято по акту, а пока акта нет — заявлено"),
        ("stock_before_date", "TEXT", "Дата последнего снимка остатков до начала приёмки"),
        ("stock_before", "INTEGER", "Доступно на складе назначения до приёмки, шт (нет строки в снимке — 0)"),
        ("first_rise_date", "TEXT", "Первый снимок, где доступный остаток вырос (с поправкой на продажи)"),
        ("stocked_date", "TEXT", "Первый снимок, где остаток вырос на всё привезённое (qty_expected)"),
        ("stock_rise", "INTEGER", "Прирост, шт: остаток − остаток до приёмки + продано со склада с того снимка "
                                  "(на день stocked_date, а пока не дошло — на последний снимок)"),
        ("sold_since", "INTEGER", "Продано со склада назначения с последнего снимка до приёмки, шт (без отмен)"),
        ("stock_rise_share", "REAL", "Доля привезённого, появившаяся в продаже (stock_rise / qty_expected)"),
        ("days_to_stock", "INTEGER", "Дней от начала приёмки до stocked_date (снимки раз в день — «не позже чем»)"),
        ("overlap_orders", "TEXT", "Другие заявки того же SKU на тот же склад с приёмкой в это же время — прирост "
                                   "общий, срок менее точен"),
        ("status", "TEXT", "в продаже / частично в продаже / приёмка, остаток не вырос / "
                           "нет снимка остатков до приёмки / неизвестен склад"),
        ("computed_at", "TEXT", "Когда пересчитано, UTC"),
    ], note="Остатки снимаются раз в день, поэтому дата «в продаже» точна до дня. Прирост может включать "
            "перемещения между складами и возвраты покупателей."),
]

TABLE_BY_NAME = {t["name"]: t for t in TABLES}

_local = threading.local()
_init_lock = threading.Lock()
_initialized = set()


def connect(path=None):
    """Отдельное соединение на поток. WAL — чтобы интерфейс читал, пока идёт сбор."""
    path = path or config.DB_PATH
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    c = conns.get(path)
    if c is None:
        c = sqlite3.connect(path, timeout=60, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA foreign_keys=OFF")
        # память: кэш страниц на соединение и чтение файла базы через mmap (общий кэш ОС для всех потоков)
        c.execute("PRAGMA cache_size=%d" % -(config.DB_CACHE_MB * 1024))
        c.execute("PRAGMA mmap_size=%d" % (config.DB_MMAP_MB * 1024 * 1024))
        c.execute("PRAGMA temp_store=FILE")
        conns[path] = c
        with _init_lock:
            if path not in _initialized:
                init(c)
                _initialized.add(path)
        _watch(c)
    return c


def _watch(c):
    ev = getattr(_local, "cancel", None)
    c.set_progress_handler(ev.is_set if ev is not None else None, 5000)


def checkpoint():
    ev = getattr(_local, "cancel", None)
    if ev is not None and ev.is_set():
        from .http import Stopped
        raise Stopped()


@contextmanager
def cancellable(event):
    """Только соединения потока. Запись итогового статуса идёт вне этого блока."""
    prev = getattr(_local, "cancel", None)
    _local.cancel = event
    for c in getattr(_local, "conns", {}).values():
        _watch(c)
    try:
        checkpoint()
        yield
        checkpoint()
    except sqlite3.OperationalError:
        checkpoint()
        raise
    finally:
        _local.cancel = prev
        for c in getattr(_local, "conns", {}).values():
            _watch(c)
            if event.is_set() and c.in_transaction:
                c.rollback()


_heavy = threading.RLock()


@contextmanager
def heavy(lock=None):
    """Один тяжёлый расчёт за раз. Ожидание можно отменить."""
    lock = lock or _heavy
    checkpoint()
    while not lock.acquire(timeout=.05):
        checkpoint()
    try:
        checkpoint()
        yield
    finally:
        lock.release()


@contextmanager
def transaction(c):
    if c.in_transaction:
        yield
        return
    if getattr(_local, "cancel", None) is None:
        c.execute("BEGIN IMMEDIATE")
    else:
        # SQLite не вызывает progress_handler, пока ждёт другой записи.
        c.execute("PRAGMA busy_timeout=100")
        try:
            for attempt in range(600):
                checkpoint()
                try:
                    c.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as err:
                    if (getattr(err, "sqlite_errorcode", 0) & 255) != sqlite3.SQLITE_BUSY or attempt == 599:
                        raise
        finally:
            c.execute("PRAGMA busy_timeout=60000")
    try:
        yield
        checkpoint()
        c.execute("COMMIT")
    except BaseException:
        if c.in_transaction:
            c.rollback()
        raise


def connected():
    return bool(getattr(_local, "conns", None))


def close_all():
    for c in (getattr(_local, "conns", None) or {}).values():
        c.close()
    _local.conns = {}


def _ddl(t):
    cols = []
    for name, typ, _ in t["columns"]:
        if t["key"] == [name] and typ == "INTEGER" and name in ("run_id", "id"):
            cols.append("%s INTEGER PRIMARY KEY AUTOINCREMENT" % name)
        else:
            cols.append("%s %s" % (name, typ))
    return "CREATE TABLE IF NOT EXISTS %s (%s)" % (t["name"], ", ".join(cols))


def init(c):
    for t in TABLES:
        c.execute(_ddl(t))
        have = {r[1] for r in c.execute("PRAGMA table_info(%s)" % t["name"])}
        for name, typ, _ in t["columns"]:          # новые колонки в старой базе
            if name not in have:
                c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (t["name"], name, typ))
        if not (len(t["key"]) == 1 and t["key"][0] in ("run_id", "id")):
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_%s ON %s (%s)"
                      % (t["name"], t["name"], ", ".join(t["key"])))
        for cols in t.get("indexes") or []:
            c.execute("CREATE INDEX IF NOT EXISTS ix_%s_%s ON %s (%s)"
                      % (t["name"], "_".join(cols), t["name"], ", ".join(cols)))
        if t["period"] and "shop" in [x[0] for x in t["columns"]]:
            c.execute("CREATE INDEX IF NOT EXISTS ix_%s_period ON %s (shop, %s)"
                      % (t["name"], t["name"], t["period"]))
    # Старые записи rFBS удаляются после сбора. Обычно эти индексы пусты.
    c.execute("CREATE INDEX IF NOT EXISTS ix_rfbs_items ON hist_posting_item(shop,sku) WHERE scheme='rFBS'")
    c.execute("CREATE INDEX IF NOT EXISTS ix_rfbs_heads ON hist_posting(shop) WHERE scheme='rFBS'")
    c.execute("""CREATE INDEX IF NOT EXISTS ix_rfbs_returns ON hist_return(shop)
                 WHERE UPPER(COALESCE(schema,''))='RFBS'""")


KEEP_ON_UPDATE = ("first_seen_at",)
KEEP_FIRST_SET = ("paid_first_seen_at",)      # запоминается первое непустое значение


def upsert(table, rows, c=None):
    """Запись по естественному ключу: повторный запуск обновляет строку, а не добавляет дубль."""
    if not rows:
        return 0
    c = c or connect()
    t = TABLE_BY_NAME[table]
    names = [x[0] for x in t["columns"]]
    stamp = config.iso(config.now_utc())
    first_seen = "first_seen_at" in names
    for r in rows:
        r.setdefault("collected_at", stamp)
        if first_seen:
            r.setdefault("first_seen_at", stamp)
    cols = [n for n in names if any(n in r for r in rows)]
    upd = [n for n in cols if n not in t["key"] and n not in KEEP_ON_UPDATE]
    sql = "INSERT INTO %s (%s) VALUES %%s ON CONFLICT (%s) DO %s" % (
        table, ", ".join(cols), ", ".join(t["key"]),
        ("UPDATE SET " + ", ".join(("%s=COALESCE(%s.%s, excluded.%s)" % (n, table, n, n)) if n in KEEP_FIRST_SET
                                   else "%s=excluded.%s" % (n, n) for n in upd)) if upd else "NOTHING")
    # Один и тот же запрос на пачку. Ограничиваем размер и число параметров в кэше SQLite.
    marks = "(" + ",".join("?" * len(cols)) + ")"
    size = max(1, min(64, min(2048, c.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)) // len(cols)))
    full = len(rows) // size * size
    with transaction(c):
        if full:
            batch = sql % ",".join([marks] * size)
            for i in range(0, full, size):
                checkpoint()
                c.execute(batch, [r.get(n) for r in rows[i:i + size] for n in cols])
        if full < len(rows):
            checkpoint()
            c.executemany(sql % marks, ([r.get(n) for n in cols] for r in rows[full:]))
    return len(rows)


def changed(table, rows, cols):
    """Какие строки новые или отличаются от записанных в базе по колонкам cols: [(новая, старая или None)].
    Вызывать до upsert: по этим строкам видно, какие дни витрины надо пересчитать."""
    if not rows:
        return []
    key = TABLE_BY_NAME[table]["key"]
    fields = list(dict.fromkeys(key + list(cols)))
    identity = itemgetter(*key)
    positions = [(fields.index(n), n) for n in cols]
    old, ids = {}, sorted({r[key[1]] for r in rows})
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for o in tuples("SELECT %s FROM %s WHERE shop=? AND %s IN (%s)" % (
                ", ".join(fields), table, key[1], ",".join("?" * len(part))),
                [rows[0]["shop"]] + part):
            old[o[:len(key)]] = o
    out = []
    for r in rows:
        o = old.get(identity(r))
        if o is None or any(o[i] != r.get(n) for i, n in positions):
            out.append((r, None if o is None else dict(zip(fields, o))))
    return out


def insert(table, row, c=None):
    c = c or connect()
    cols = list(row)
    cur = c.execute("INSERT INTO %s (%s) VALUES (%s)" % (table, ", ".join(cols), ", ".join("?" * len(cols))),
                    tuple(row[k] for k in cols))
    return cur.lastrowid


def update(table, key, values, c=None):
    c = c or connect()
    sets = ", ".join("%s=?" % k for k in values)
    where = " AND ".join("%s=?" % k for k in key)
    c.execute("UPDATE %s SET %s WHERE %s" % (table, sets, where), tuple(values.values()) + tuple(key.values()))


def _batches(sql, args, c):
    """Курсор без sqlite3.Row, строки — пачками: на сотнях тысяч строк это треть времени чтения."""
    cursor = (c or connect()).cursor()
    cursor.row_factory = None
    try:
        cursor.execute(sql, args)
        while True:
            checkpoint()
            part = cursor.fetchmany(256)
            if not part:
                return
            yield [x[0] for x in cursor.description], part
    finally:
        cursor.close()


def stream(sql, args=(), c=None):
    for names, part in _batches(sql, args, c):
        if len(set(names)) < len(names):          # одноимённые колонки: берётся первая, как в sqlite3.Row
            first = [names.index(n) for n in dict.fromkeys(names)]
            names, part = [names[i] for i in first], [[r[i] for i in first] for r in part]
        for r in part:
            yield dict(zip(names, r))


def tuples(sql, args=(), c=None):
    """То же, но строки — кортежи: для расчётов, которые проходят все заказы или остатки."""
    for _, part in _batches(sql, args, c):
        yield from part


def rows(sql, args=(), c=None):
    return list(stream(sql, args, c))


def counts(c=None):
    c = c or connect()
    out = {}
    for t in TABLES:
        out[t["name"]] = c.execute("SELECT COUNT(*) FROM %s" % t["name"]).fetchone()[0]
    return out
