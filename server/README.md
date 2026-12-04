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

Проверка на сервере:

```bash
curl -s http://127.0.0.1:8768/api/ping
```

## 4. Доступ через Tailscale

На сервере уже открыты «Поставки» (порт 8443) и rFBS (443). Добавляем отдельный HTTPS-порт,
ничего не сбрасывая (не выполняйте `tailscale serve reset` — он удалит и остальные программы):

```bash
tailscale serve --bg --https=10000 http://127.0.0.1:8768
```

Адрес программы: `https://<имя-сервера>.<tailnet>.ts.net:10000/`. На телефоне можно
«Добавить на экран „Домой“» — откроется как приложение.

Посмотреть, что уже опубликовано: `tailscale serve status`.

## 5. Обновление

Новая версия → в OMV: Compose → Files → ozon_data → Pull, затем Up. Данные в папке сохраняются.
О новой версии программа пишет внизу страницы.

## Процессор

Сервер на Pentium E2180 (нет SSE4): поэтому программа не использует numpy/pandas/pyarrow —
Parquet и Excel пишутся собственным кодом на чистом Python.
