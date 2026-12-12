# Установка на сервер OMV

Так же, как «Поставки» и rFBS: контейнер из GitHub, данные — в папке на диске, доступ — через Tailscale.

## 1. Папка для данных

```bash
mkdir -p /srv/dev-disk-by-uuid-9e04cc1f-10cc-4f8f-a469-0c7579a5c598/config/ozon_data/data
```

Там будут база `ozon.db`, ключи магазинов `shops.json`, сырые ответы Озона `raw/`, выгрузки и журнал.
Эту папку и нужно сохранять в резервной копии.

## 2. Образ

Образ собирает GitHub при каждом изменении `version.py` в ветке `main`:
`ghcr.io/digushok/ozon_data:latest`. Один раз после первой сборки сделайте пакет публичным
(GitHub → профиль → Packages → ozon_data → Package settings → Change visibility → Public),
иначе OMV не сможет его скачать без логина.

## 3. Compose в OMV

Services → Compose → Files → Create: имя `ozon_data`, содержимое — файл `server/compose.yml`
из репозитория. Сохранить → Up.

Порты: внутри контейнера программа слушает `8765`, на сервере она доступна на `127.0.0.1:8769`.
Порт `8768` на `kucha` занят контейнером `characteristics` — его не используйте.

Проверка на сервере:

```bash
curl -fsS http://127.0.0.1:8769/api/ping
```

Должно ответить `{"ok": true}`.

## 4. Доступ через Tailscale

Tailscale на `kucha` работает в Docker-контейнере `tailscale` (сеть `host`), отдельной команды
`tailscale` на самом OMV нет — все команды запускаются через `docker exec tailscale`.

В Tailscale Serve уже заняты порты `443`, `8443` и `8444` (другие программы). Для «Статистики Ozon»
добавляем отдельный маршрут на свободном порту `10000`, ничего не сбрасывая
(не выполняйте `tailscale serve reset` — он удалит маршруты остальных программ):

```bash
docker exec tailscale tailscale serve --bg --https=10000 http://127.0.0.1:8769
```

Проверка — в списке должен появиться `:10000` → `http://127.0.0.1:8769`, а прежние `443`, `8443` и `8444` остаться:

```bash
docker exec tailscale tailscale serve status
```

Адрес программы: https://kucha.tailc40790.ts.net:10000/ (с устройств в вашей сети Tailscale).
На телефоне можно «Добавить на экран „Домой“» — откроется как приложение.

## 5. Обновление

Новая версия → в OMV: Compose → Files → ozon_data → Pull, затем Up. Данные в папке сохраняются.
О новой версии программа пишет внизу страницы.

## Процессор

Сервер — Xeon E3-1225 v5 (Skylake, 4 ядра, AVX2), 8 ГБ DDR4 (до декабря 2026 — Pentium E2180 без SSE4, из-за него программа обходится
без numpy/pandas/pyarrow: Parquet и Excel пишутся собственным кодом на чистом Python; так и осталось).

Память базы: кэш 128 МБ на соединение и чтение файла через mmap до 1 ГБ. На слабом сервере можно уменьшить
в compose.yml → environment: `OZON_DB_CACHE_MB=32`, `OZON_DB_MMAP_MB=256`.
