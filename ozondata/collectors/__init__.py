"""Сборщики. Каждый — функция run(ctx) → число записанных строк.

Группа (what) — то, что можно указать в `collect --what`: products, prices, …
kind: snapshot — сохраняется каждый запуск с отметкой слота; history — догрузка за период с upsert.
schedule: prices — по слотам каждые N часов; daily — раз в день и ещё раз в refresh_every_hours часов
(расписание «refresh»), кроме открытых карточек чужих сайтов (PUBLIC) — их часто спрашивать нельзя.
needs: возможность магазина (из проверки доступа); без неё сборщик пропускается со статусом skipped.
"""
from dataclasses import dataclass, field
from typing import Callable, Optional


@dataclass
class Collector:
    name: str
    title: str
    group: str
    kind: str
    schedule: str
    run: Callable
    needs: Optional[str] = None
    api: str = "seller"
    order: int = 100
    tables: list = field(default_factory=list)


REGISTRY = []
PUBLIC = ("wb_public", "ozon_public")      # без ключей, с сайтов Ozon и WB: при частых запросах блокируют


def register(**kw):
    def deco(fn):
        REGISTRY.append(Collector(run=fn, **kw))
        REGISTRY.sort(key=lambda c: c.order)
        return fn
    return deco


def load_all():
    from . import products, prices, orders, analytics, ads, stocks, actions, rating, returns, disposals, fbo_report, finance, competitors, reviews, pricing, questions, supply  # noqa: F401  (регистрация)
    return REGISTRY


def groups():
    load_all()
    seen = []
    for c in REGISTRY:
        if c.group not in seen:
            seen.append(c.group)
    return seen


def select(what="all", schedule=None):
    load_all()
    wanted = None if what in (None, "", "all") else {w.strip() for w in str(what).split(",")}
    out = []
    for c in REGISTRY:
        if wanted is not None and c.group not in wanted and c.name not in wanted:
            continue
        if schedule == "refresh":
            if c.schedule != "daily" or c.api in PUBLIC:
                continue
        elif schedule and c.schedule != schedule:
            continue
        out.append(c)
    if wanted is not None:
        known = {c.group for c in REGISTRY} | {c.name for c in REGISTRY}
        bad = wanted - known
        if bad:
            raise ValueError("Неизвестно: %s. Есть: %s" % (", ".join(sorted(bad)), ", ".join(groups())))
    return out
