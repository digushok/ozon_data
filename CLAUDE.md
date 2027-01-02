# Памятка для разработки

- Сбор статистики Ozon FBO по нескольким магазинам. Сервер — OMV на Xeon E3-1225, 8 ГБ (раньше Pentium E2180 без SSE4):
  **никаких numpy/pandas/pyarrow/openpyxl в коде программы** (с новым процессором уже не обязательно, но образ
  лёгкий и всё работает — без нужды не добавлять), только стандартная библиотека
  (+ необязательный truststore). Parquet и XLSX — свои писатели (`ozondata/parquet.py`, `ozondata/xlsx.py`).
- Интерфейс в стиле программ «Поставки»/rFBS: `static/` (одна страница без библиотек), сервер —
  `ozondata/server.py` (ThreadingHTTPServer), расписание — `ozondata/scheduler.py` (без cron).
- Внешний экран iPhone Duo (466×678): справа система держит полосу 84 px (`env(safe-area-inset-right)`; вырез, часы, заряд — до ~250 px сверху).
  `static/duo.js` + `static/duo.css` — одинаковые в пяти программах (правишь — копируй во все): `html.duo-in` — полоса есть, содержимое левее;
  `html.duo` — в приложении с экрана «Домой» вкладки `.tabs [data-tab]` стоят кнопками в полосе. Новая вкладка — добавить значок в `ICON`. Всё с `position: fixed` — отступ `--duo-r`.
- Мобильная версия (телефон и iPhone Duo: 382 / 669 / 951 px): `static/mobile.js` + `static/mobile.css` — общие для «Поставок», «Статистики» и «Характеристик» (правишь `mobile.js` — меняй во всех трёх). Пояснения под «?», настройки свёрнуты (`window.M_CFG` в index.html), вторичные поля строк — `tr[data-mk]` + `.m-row-btn`. Новые второстепенные поля и длинные тексты на телефоне не показывать сразу.
- Ключи — только в `DATA_DIR/shops.json` (вводятся в «Настройках»). `data/`, `.env` в git не попадают.
- Новая таблица = запись в `db.TABLES` (это и словарь данных: `python -m ozondata dictionary`).
  Запись — только `db.upsert` по естественному ключу (повторный сбор не плодит дубли).
- Новый блок сбора = модуль в `ozondata/collectors/` с `register(Collector(...))`, импорт в `load_all()`,
  проба доступа в `probe.py`, ответ в `mock.py`, тест в `tests/`.
- Новый показатель для «Аналитики» = колонка в `mart_daily_sku` + расчёт в `mart.rebuild` + строка в `mart.METRICS`
  + место в `mart.THEMES` (тема, короткое название плитки, куда хорошо). Вкладка: темы → плитки (`mart.overview`,
  `/api/analytics/overview`) → один график (второй показатель — шкала справа) → таблица; свой график на каждый
  показатель не возвращать (просьба владельца 21.12.2026).
- Оформление — `static/strict.css` поверх `style.css`, как в «Поставках» (шрифт Inter, рамки), но цвет зелёный.
- Журнал событий — `ozondata/events.py` (новый детектор = функция detect_* в `rebuild`), скидка Озона —
  `ozondata/discount.py`; оба пересчитываются после сбора (`runner.derived`), пороги — в `config.DEFAULT_SETTINGS`.
- Финансы — сбор `collectors/finance.py` (начисления по дням), расчёт `ozondata/finance.py` (статьи, себестоимость
  `dim_cost`, налог из `shops.json` → `tax`, ставки с датой — `tax.periods`, `finance.tax_spans`), себестоимость по поставкам — `ozondata/lots.py` (`dim_cost_supply`, очередь с первой поставки с ценой,
  `finance.lot_costs`); прибыль по товарам — колонки витрины через `finance.mart_values`.
  С 2.13.0: возврат карт и флешек — потеря (`return_is_loss`, решение владельца), списанное Озоном — сбор
  `collectors/disposals.py` → `hist_disposal`, себестоимость один раз (`finance.disposed`), плата — только из начислений;
  таблица товаров + `finance.outside` = чистая прибыль; база налога — `tax.base` all/paid. Правки разбора начислений —
  поднять номер в `finance_precompute.signature` и `server.MART_LOGIC`. Ответ Озона по списаниям вживую не проверен.
  Отчёт во время сбора не прячем (2.13.2): `updating` в `api_finance`, день до витрины — по прошлой загрузке
  (`finance_precompute.read/not_in_mart`), `fin_days.revision` — отпечаток строк дня (не изменился — не переписывать).
  Таблица товаров (2.16.1, `renderFnItems`): столбцы — `FN_FULL`/`FN_SHORT`, телефон — пары `FN_PAIRS`; на компьютере должна влезать
  без прокрутки (новый столбец — проверить на 1280 px).
- Конкуренты WB — список `dim_competitor` (ручной, карточка группы), сбор `collectors/competitors.py` через `clients.WbClient`
  (открытая карточка card.wb.ru, адрес в `config.WB_CARD_URL`, цены в копейках), расчёт по группе — `ozondata/competitors.py`.
- Новые партии из «Характеристик Ozon» (1.23.0): `groups.apply_chars_requests` в начале `refresh_auto` читает чужой
  `config.CHARS_GROUPS` (`/characteristics/stat_groups.json`, только чтение) → группа `manual` по product_id/артикулу
  (магазин — код или Client-Id, заявки ≤ 60 дней, уже ручную не трогает). Тест — `tests/test_chars_groups.py`.
- Резервная копия («Скачать всю базу») — `ozondata/backup.py` (`/download/backup?parts=…`, временные файлы
  `exports/backup_tmp_*`); новый файл в папке данных — новая часть в `backup.PARTS`.
- Наблюдения источников — `source_observation` (пишет `runner.observe`; data/empty/missing/no_access), сводка —
  `ozondata/coverage.py`. Старт партии для всех — `batch_start` (`discount.rebuild`); «Округление» не акция —
  `discount.is_real_action`.
- Заявки на поставку FBO (только чтение) — сбор `collectors/supply.py` (закрытые не перезапрашиваются; состав после отгрузки — из
  базы `_known_items`, акты — очередь `_acts_to_ask` по `act_checked_at`, до `ACTS_SHORT`/`ACTS_FULL` за сбор, 2.15.1), витрины
  `mart_supply_eta` и `supply_lead_time` — `ozondata/supply.py`, для «Поставок» — `/api/supply`.
- Свежие данные для соседей (2.3.0) — `ozondata/fresh.py`: `/api/fresh` {client_id|shop, max_age}, `/api/fresh/status`; `skus` (2.4.1) — остатки только этих товаров одним запросом (`stocks.fresh_only`); короткий сбор
  заказов (`since_of`), остатков и цен — только устаревшие блоки (2.5.0), витрина не пересчитывается; `report` — отчёт ЛК за
  `REPORT_DAYS` дня отдельно после них, `ready` его не ждёт. Просит вкладка «Цены» «Поставок» по сети Docker `ozon`.
- Готовые расчёты (2.4.0) — `ozondata/precalc.py`: расчётные запросы страницы запоминаются (`precalc.json`, даты
  относительные) и пересчитываются после новых данных и полуночи. Новый расчётный маршрут — в `precalc.PATHS`,
  новое действие пользователя — в `precalc.CHANGES`. Долгий ответ (`PATIENCE`, 2.13.1) — `waiting`, расчёт в фоне; обрыв связи — `sendAgain` в app.js. После сбора `fresh` — не сразу, а через `LAZY` (2.5.0).
- Запросы к Озону по всем товарам — `rfbs.live_skus` (без архива старых партий), а не `active_skus`.
- Сверка методов — по сохранённым спецификациям `docs/api_specs/*.json.gz` и `docs/01_api_research.md`.
- Уведомления о росте расхода на рекламу — `ozondata/adalert.py` (`ads_alert`, `snap_ad_spend`, `alerts.json` для соседей,
  `/api/alerts`, `/alerts/dismiss`); Windows-программа «Уведомления Ozon» — `notifier/` (своя сборка `notifier.yml`,
  выпуск `notifier-vX.Y.Z`, номер — `VERSION` в `ozon_alerts.py`).
- Шкала сбора — `ozondata/progress.py` (веса шагов — прошлые секунды из `run_methods`, завершение — `progress_times.json`),
  ход внутри сборщика — `util.step(ctx, сделано, всего, подпись)`; `/api/progress` (сбор + проверка доступа);
  резервная копия в фоне — `/api/backup/start|status`, `/download/backup?job=…`.
- Сборы идут параллельно, и у одного магазина тоже (1.17.0, `runner.run`): ограничитель запросов общий на ключ
  (`clients._limiter`), замок магазин × сборщик (занятый — в конце, собранный другим запуском — `outcome=parallel`),
  витрина/события магазина — по очереди (`_fin_lock`); шкала — по ключу «магазин#запуск» (`progress`, поле `shop`).
- «Остановить» (1.18.0): `runner.stop(run_id|shop)` → Event запуска; `http.stoppable` оборачивает sleep клиентов,
  `http.check_stop` перед запросом, `http.Stopped` (BaseException) — статус запуска `stopped`; `/api/collect/stop`.
- Блоки одного сбора магазина — параллельно (1.19.0): `runner.WORKERS` потоков, порядок — `runner.AFTER`/`after_of`
  (всё после `products`; новый блок, читающий таблицы другого блока, — вписать туда), рекламный API и WB — по одному
  (`LANES`); у каждого блока свои клиенты (`made`), ход в шкале — по потоку (`runner._tl`); витрина магазина — сразу
  после его сбора (`finish_shop`). `http.RateLimiter.wait`: очередь метода отдельно от общего потока ключа.
- Движение остатков (2.6.0) — `ozondata/stockflow.py`: журнал `stock_log` (каждый ответ `/v1/analytics/stocks` по SKU с точным
  временем, `sync` — из сырых ответов), «вернулось» = конец − начало + продано − поступило; Excel —
  `/download/stockflow?group=&shop=&days=`, вкладка «Данные». Тесты — `tests/test_stockflow.py`.
- «По часам и минутам» (2.11.0) — `ozondata/bytime.py`, `/api/bytime` → файл в `exports/`: блоки показателей — `BLOCKS`, события —
  по времени события, остаток и цены — `_Last` (последний ответ не старше суток), реклама — `adalert.spent_by` (шаг ≥ часа).
  Заказы — не дальше начала последнего удачного сбора `postings`, чтобы не было ложных нулей. Тесты — `tests/test_bytime.py`.
- Свежий сбор перед выгрузкой (2.14.0) — `ozondata/freshen.py`: `/api/export/fresh` {kind: tables|bytime|stockflow, …} → job,
  `/api/export/fresh/status`; в `app.js` — `freshFirst`. Старше `MAX_AGE_MIN` (30) и период ещё меняется (`WINDOW`) —
  `runner.run(trigger="export")` без пересчёта витрины; `export_mart` — если выгружают `COUNTED`. Новая таблица, зависящая от
  чужого блока, — в `ALSO`/`COUNTED`. Сборы `fresh` («Цены») неполные и не считаются (`PARTIAL`). Тесты — `tests/test_freshen.py`.
- Ускорение сборов (2.15.0): `short` (повтор и сбор перед выгрузкой) — аналитика за `analytics.SHORT_DAYS`,
  заказы в повторе за `orders.SHORT_DAYS` (30 дней — раз в сутки, отметка `postings_wide`, 2.17.1), отчёт ЛК одним
  окном, витрина — обычное окно + `mart_days` (`util.dirty`: дни, изменившиеся задним числом; `runner._owed` — до удачного
  пересчёта); ежедневный сбор сверяет всё широко, как раньше. Новый блок, меняющий прошлые дни, зовёт `dirty` (день) или
  `mart_from` (с этого дня), сравнение с базой — `db.changed`. Куски периода одновременно — `util.ahead` (сеть в потоках,
  разбор и запись — в потоке блока). `runner.EARLY` + `ctx.wait` — блок начинает раньше, пишет после другого. По расписанию
  магазины одновременно (`scheduler._background`), `extra={"more": True}` — снимок цен без журнала (его посчитает сбор
  следом). Журнал пишет только изменения (`events._write`). Тесты — `tests/test_speed.py`.
- Тесты: `python -m unittest discover -s tests -t .` (Озон заменён `MockOzon`).
- Выпуск: VERSION и CHANGES в `version.py` + CHANGELOG.md → влить в main → GitHub соберёт образ.
