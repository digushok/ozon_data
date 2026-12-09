"""Словарь данных (markdown) из описания таблиц в db.TABLES."""
from . import db

KIND = {
    "service": "служебная",
    "dim": "справочник (текущее состояние, обновляется)",
    "snapshot": "снимок — API отдаёт только «на сейчас», сохраняется каждый запуск",
    "history": "история — за период, догружается и обновляется (upsert)",
    "mart": "витрина — считается из других таблиц",
    "manual": "вносится вручную в интерфейсе",
    "derived": "считается программой из собранного",
    "dictionary": "справочник Озона",
}


def markdown():
    out = ["# Словарь данных", "",
           "Файл создаётся командой `python -m ozondata dictionary` из описания таблиц в коде "
           "(`ozondata/db.py`), поэтому всегда совпадает с базой.", "",
           "Общее: `shop` — внутренний ключ магазина (название — в `dim_shop`), `collected_at` — когда строка записана (UTC). "
           "Даты `date_msk` и слоты `slot` — по Москве. Таблицы связываются по `shop + sku + дата`, "
           "а где есть отправление — по `posting_number`.", ""]
    for t in db.TABLES:
        out += ["## `%s` — %s" % (t["name"], t["title"]), "",
                "- Тип: %s" % KIND.get(t["kind"], t["kind"]),
                "- Источник: `%s`" % t["source"],
                "- Ключ (повтор не создаёт дублей): `%s`" % " + ".join(t["key"])]
        if t["period"]:
            out.append("- Период при выгрузке: по колонке `%s`" % t["period"])
        if t["note"]:
            out.append("- " + t["note"])
        out += ["", "| Колонка | Тип | Что значит |", "|---|---|---|"]
        for name, typ, desc in t["columns"]:
            out.append("| `%s` | %s | %s |" % (name, typ, desc.replace("|", "/")))
        out.append("")
    return "\n".join(out)
