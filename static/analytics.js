"use strict";
// Вкладка «Аналитика»: темы → плитки показателей → один график → таблица товар × день.
// Плитки (итог, рост к прошлому периоду, мини-график) считает сервер одним запросом (/api/analytics/overview),
// график и таблицу — /api/analytics по выбранному показателю. Второй показатель — той же картинкой, шкала справа.
// Цвета серий — фиксированный порядок, цвет закреплён за товаром (не за местом в рейтинге).

const PALETTE = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const HEAT = ["#dcf1ea", "#b9e2d5", "#8fcfbb", "#5fb89e", "#1f866b", "#0d6d55", "#084f3e"];
// есть и минус, и плюс (прибыль, изменения) — минус красным, плюс зелёным, ноль — светлый
const HEAT_NEG = ["#fde4e1", "#f9c3bc", "#f09a90", "#e06a5e", "#c8443a", "#a3261f"];
const HEAT_POS = ["#ddf3e4", "#b5e4c4", "#84cf9e", "#4fb477", "#2a9358", "#16703f"];
// main — показатель на графике, cmp — второй (сравнение) или null, more — раскрыты все плитки темы
const AN = { meta: null, data: null, datas: {}, ov: null, main: null, cmp: null, more: false, metrics: [], tableMetric: null,
  all: true, sel: [], shown: [], showTotal: true, hl: null, cache: new Map() };
const TILES = 8;         // плиток темы сразу, остальные — под «Ещё показатели»
const metaOf = (id) => AN.meta.metrics.find((m) => m.id === id);
const themeOf = (id) => AN.meta.themes.find((t) => t.metrics.some((m) => m.id === id)) || AN.meta.themes[0];
const shortOf = (id) => AN.info[id]?.short || metaOf(id).title;
// значения товара/группы по конкретному показателю
const valOf = (mid, key) => AN.vals?.[mid]?.[key];
const MAX_SEL = 20;      // в таблице — до 20 товаров
// «Все товары» — выбор по умолчанию: все товары вместе, одной линией (без линий по товарам).
// С версии 1.28 прежний сохранённый выбор сбрасывается один раз, чтобы у всех открылись все товары.
if (localStorage.getItem("anSelV") !== "all") {
  Object.keys(localStorage).filter((k) => k.startsWith("anSel:")).forEach((k) => localStorage.removeItem(k));
  localStorage.setItem("anSelV", "all");
}
// выбранные товары и группы; при «Все товары» отдельных нет — только общее «Итого»
const curSel = () => (AN.all ? [] : AN.sel);
const selItems = (tm) => curSel().map((k) => AN.byKey[k] && Object.assign({}, AN.byKey[k], valOf(tm, k) || { values: {}, total: null })).filter(Boolean);
const MAX_LINES = 8;     // на графике — первые 8 (по числу цветов)
const TOTAL_INK = "#3d4150", MAIN_INK = "#0e8a6d";
// второй показатель: при «Все товары вместе» — оранжевый, при линиях по товарам — чёрный (цвета заняты товарами)
const cmpInk = () => (AN.all ? "#e8590c" : "#0f1115");

const UNITS = {
  rub: (v) => v.toLocaleString("ru-RU", { maximumFractionDigits: 0 }) + " ₽",
  pct: (v) => v.toLocaleString("ru-RU", { maximumFractionDigits: 1 }) + " %",
  ratio: (v) => (v * 100).toLocaleString("ru-RU", { maximumFractionDigits: 1 }) + " %",
  num: (v) => v.toLocaleString("ru-RU", { maximumFractionDigits: 2 }),
  int: (v) => v.toLocaleString("ru-RU", { maximumFractionDigits: 0 }),
  // индекс цены Озона: 1–4 → текст; среднее по товарам или дням — ближайший цвет и число в скобках
  color: (v) => {
    const t = COLOR_NAMES[Math.min(4, Math.max(1, Math.round(v)))];
    return Number.isInteger(v) ? t : `${t} (${v.toLocaleString("ru-RU", { maximumFractionDigits: 1 })})`;
  },
};
const COLOR_NAMES = { 1: "невыгодная", 2: "умеренная", 3: "выгодная", 4: "супервыгодная" };
const fmtV = (v, unit) => (v == null ? "" : (UNITS[unit] || UNITS.num)(v));
const isoDay = (d) => d.toISOString().slice(0, 10);
const shortDay = (iso) => iso.slice(8, 10) + "." + iso.slice(5, 7);
const label = (it) => (it.is_group ? "Группа " + it.group : (it.offer_id || String(it.sku))) + (shopSel() ? "" : " · " + shopName(it.shop));
const groupItems = (g) => AN.data.items.filter((i) => i.shop === g.shop && i.group === g.group);
const selKey = () => "anSel:" + (shopSel() || "*") + ":*";

// days — число дней по сегодня включительно или "y" — только вчера (по Москве)
function anRange(days) {
  let to = new Date(Date.now() + 3 * 3600e3);
  if (days === "y") { to = new Date(to - 86400e3); days = 1; }
  const from = new Date(to - (days - 1) * 86400e3);
  $("#anFrom").value = isoDay(from);
  $("#anTo").value = isoDay(to);
}

function loadAnalytics() { return drawAnalytics(true); }


function setAnalyticsMeta(meta) {
  AN.meta = meta;
  AN.info = Object.fromEntries(meta.themes.flatMap((t) => t.metrics.map((m) => [m.id, m])));
  const has = (id) => meta.metrics.some((m) => m.id === id);
  if (!has(AN.main)) AN.main = [localStorage.getItem("anMain"), "revenue"].find(has) || meta.metrics[0].id;
  if (AN.cmp == null) AN.cmp = localStorage.getItem("anCmp");
  if (!has(AN.cmp) || AN.cmp === AN.main) AN.cmp = null;
  if (!$("#anFrom").value) anRange(14);
}

function readSel() {
  const saved = JSON.parse(localStorage.getItem(selKey()) || "null");
  AN.sel = Array.isArray(saved) ? saved : [];
  AN.all = !AN.sel.length;
}

// Загрузка: описание показателей, плитки темы, показатель графика (и второй). Готовые ответы 5 минут берутся из
// памяти, поэтому возврат к уже открытому показателю мгновенный. Шкала считает настоящие части и появляется,
// только если ждать дольше четверти секунды.
const CACHE_MS = 300e3;
let analyticsRequest;
async function drawAnalytics(refreshMeta = false) {
  analyticsRequest?.abort();
  const request = new AbortController();
  analyticsRequest = request;
  const shop = shopSel(), tab = $("#tab-analytics");
  const newShop = AN.metaShop !== shop;
  let done = 0, total = 1, shown = false;
  const text = () => "Загружаем аналитику · " + (shop ? shopName(shop) : "Все магазины");
  const status = () => { if (shown && !request.signal.aborted) reportStatus("#anStatus", text(), done, total); };
  const timer = setTimeout(() => { if (request.signal.aborted) return; shown = true; tab.classList.add("loading"); status(); }, 250);
  const part = async (path, body) => {
    const key = path + JSON.stringify(body), hit = AN.cache.get(key);
    const res = hit && Date.now() - hit.at < CACHE_MS ? hit.res : await api(path, body, request.signal);
    if (!hit || res !== hit.res) AN.cache.set(key, { at: Date.now(), res });
    if (AN.cache.size > 40) AN.cache.delete(AN.cache.keys().next().value);
    done += 1; status();
    return res;
  };
  if (refreshMeta) AN.cache.clear();
  if (newShop) tab.classList.add("fresh");      // цифры другого магазина не показываем
  try {
    if (refreshMeta || newShop) {
      total = 3 + (AN.cmp ? 1 : 0);
      const meta = await part("/api/analytics/meta", { shop });
      if (request.signal.aborted) return;
      setAnalyticsMeta(meta);
      AN.metaShop = shop;
    }
    readSel();
    AN.metrics = [AN.main].concat(AN.cmp ? [AN.cmp] : []);
    localStorage.setItem("anMain", AN.main);
    localStorage.setItem("anCmp", AN.cmp || "");
    const q = { shop, from: $("#anFrom").value, to: $("#anTo").value };
    if (!q.from || !q.to || q.from > q.to) throw new Error("Проверьте даты периода");
    const tiles = themeOf(AN.main).metrics.map((m) => m.id);
    const ids = AN.cmp && !tiles.includes(AN.cmp) ? tiles.concat(AN.cmp) : tiles;
    total = done + 1 + AN.metrics.length;
    const [ov, ...res] = await Promise.all([part("/api/analytics/overview", { ...q, metrics: ids, keys: AN.sel })]
      .concat(AN.metrics.map((metric) => part("/api/analytics", { metric, ...q }))));
    if (request.signal.aborted) return;
    AN.ov = ov;
    renderAnalyticsData(res);
    tab.classList.remove("loading", "fresh");
    reportStatus("#anStatus");
  } catch (err) {
    if (request.signal.aborted) return;
    tab.classList.remove("loading");
    reportStatus("#anStatus");       // остановить шкалу, на её месте — ошибка
    $("#anStatus").textContent = err.message + ". Выберите период или откройте вкладку повторно.";
    $("#anStatus").hidden = false;
    if (refreshMeta) throw err;
  } finally { clearTimeout(timer); }
}

function renderAnalyticsData(res) {
  AN.datas = Object.fromEntries(AN.metrics.map((m, i) => [m, res[i]]));
  AN.vals = Object.fromEntries(AN.metrics.map((m) => [m, Object.fromEntries(AN.datas[m].items.concat(AN.datas[m].groups || []).map((i) => [i.key, i]))]));
  AN.data = AN.datas[AN.main];
  AN.unit = metaOf(AN.main).unit;
  if (!AN.metrics.includes(AN.tableMetric)) AN.tableMetric = AN.main;
  AN.byKey = Object.fromEntries(AN.data.items.concat(AN.data.groups || []).map((i) => [i.key, i]));
  // товары, у которых за этот период нет данных, просто не показываем (сохранённый выбор остаётся)
  AN.sel = AN.sel.filter((k) => AN.byKey[k]);
  AN.all = !AN.sel.length;
  const sch = (AN.data.schemes || []).join(" + ");
  const unk = (AN.data.schemes_unknown || []).map(shopName);
  $("#anScheme").innerHTML = sch ? `Схема: <b>${esc(sch)}</b> — только товары, которые хоть раз продавались по ней` +
    (unk.length ? ` · <span class="warn-text">по ${esc(unk.join(", "))} заказы ещё не собраны — показаны все товары</span>` : "") +
    ` · <span class="link" onclick="showTab('settings')">изменить</span>` : "";
  const pt = AN.data.partial;
  $("#anPartial").innerHTML = pt ? `Сегодня (${shortDay(pt.date)}) день ещё не закончен${pt.until ? `, заказы собраны до ${esc(pt.until)}` : ""}.` +
    (AN.data.partial_excluded ? " ДРР и доли за сегодня завышены, в итог за период сегодня не входит." : "") : "";
  $("#anPartial").classList.toggle("hidden", !pt);
  renderSelection();
}

// ---------------- темы и плитки ----------------
// изменение к прошлому периоду: проценты и доли — в процентных пунктах, оценки и индексы — разницей, остальное — в %
function deltaOf(id) {
  const o = AN.ov.metrics[id], unit = metaOf(id).unit, good = AN.info[id]?.good || 0;
  if (!o || o.cmp == null || o.prev == null) return "";
  const abs = ["pct", "ratio", "color", "num"].includes(unit);
  if (!abs && !o.prev) return "";
  const diff = abs ? (o.cmp - o.prev) * (unit === "ratio" ? 100 : 1) : (o.cmp - o.prev) / Math.abs(o.prev) * 100;
  const dig = unit === "num" || unit === "color" ? 2 : 1;
  const size = Math.abs(diff).toLocaleString("ru-RU", { maximumFractionDigits: dig });
  if (size === "0") return `<em class="an-d">без изменений</em>`;
  const cls = !good ? "" : (diff > 0) === (good > 0) ? "good" : "bad";
  return `<em class="an-d ${cls}">${diff > 0 ? "▲" : "▼"} ${size}${abs ? (unit === "pct" || unit === "ratio" ? " п.п." : "") : " %"}</em>`;
}

function renderTiles() {
  const th = themeOf(AN.main), dates = AN.data.dates.filter((d) => d !== partialDay());
  $("#anThemes").innerHTML = AN.meta.themes.map((t, i) => `<button data-t="${i}" class="${t === th ? "on" : ""}" aria-pressed="${t === th}">${esc(t.title)}</button>`).join("");
  $("#anTiles").style.setProperty("--cmp", cmpInk());
  const list = th.metrics.filter((m, i) => AN.more || i < TILES || m.id === AN.main);
  $("#anTiles").innerHTML = list.map((m) => {
    const o = AN.ov.metrics[m.id] || { values: {}, total: null }, on = m.id === AN.main, cmp = m.id === AN.cmp;
    const val = o.total == null ? "—" : fmtV(o.total, metaOf(m.id).unit);
    return `<button class="an-tile${on ? " on" : ""}${cmp ? " cmp" : ""}${o.total == null ? " none" : ""}" data-m="${m.id}" aria-pressed="${on}" title="${esc(metaOf(m.id).title)}">` +
      `<span class="t">${esc(m.short)}</span><b${val.length > 13 ? ' class="long"' : ""}>${esc(val)}</b>` +
      `<span class="d">${o.total == null ? "нет данных" : deltaOf(m.id)}</span>${sparkline(o.values, dates, on ? MAIN_INK : cmp ? cmpInk() : "#a9afbd")}</button>`;
  }).join("");
  const rest = th.metrics.length - TILES;
  $("#anMore").classList.toggle("hidden", rest <= 0);
  $("#anMore").textContent = AN.more ? "Свернуть" : `Ещё показатели: ${rest}`;
  const ov = AN.ov, any = list.some((m) => ov.metrics[m.id]?.prev != null);
  $("#anCmpNote").textContent = (AN.all ? "Все товары вместе" : "Только выбранные товары") + (any
    ? `. Стрелка — к предыдущим ${ov.days} дн (${shortDay(ov.prev_from)}–${shortDay(ov.prev_to)})${partialDay() ? ", без сегодняшнего дня" : ""}`
    : ". За предыдущий такой же период данных мало, поэтому сравнения нет");
}

function setMain(id) {
  if (id === AN.main) return;
  if (id === AN.cmp) AN.cmp = AN.main;          // второй показатель стал первым — меняются местами
  if (themeOf(id) !== themeOf(AN.main)) AN.more = false;
  AN.main = AN.tableMetric = id;
  drawAnalytics();
}
function setCmp(id) {
  AN.cmp = id && id !== AN.main ? id : null;
  if (!AN.cmp) AN.tableMetric = AN.main;
  localStorage.setItem("anCmp", AN.cmp || "");
  drawAnalytics();
}

function renderHead() {
  const m = metaOf(AN.main), o = AN.ov.metrics[AN.main];
  $("#anTitle").innerHTML = `${esc(shortOf(AN.main))} <span class="an-total">${o?.total == null ? "" : esc(fmtV(o.total, m.unit))}</span> ${deltaOf(AN.main)}`;
  const n = curSel().length;
  $("#anSub").textContent = `${m.title} · ${shortDay($("#anFrom").value)}–${shortDay($("#anTo").value)} · ` +
    (n ? `выбрано: ${n}${n > MAX_LINES ? `, на графике первые ${MAX_LINES}` : ""}` : `${AN.data.items.length} тов. вместе`) + ` · ${shopSel() ? shopName(shopSel()) : "все магазины"}`;
  $("#anCmpBtn").innerHTML = AN.cmp ? `Сравнение: <b>${esc(shortOf(AN.cmp))}</b>` : "+ Сравнить с показателем";
  $("#anCmpOff").classList.toggle("hidden", !AN.cmp);
}

// ---------------- телефон: строка-сводка фильтров и шторка ----------------
function renderAnSum() {
  const k = curSel().length;
  const f = $("#anFrom").value, t = $("#anTo").value;
  $("#anSumT").textContent = `${f === t ? shortDay(f) : shortDay(f) + "–" + shortDay(t)} · ${AN.all ? "все товары вместе" : "выбрано товаров и групп: " + k}`;
}
function openSheet(open) {
  $("#tab-analytics").classList.toggle("sheet-open", open);
  document.body.classList.toggle("noscroll", open);
  if (!open) openPick(false);
}
$("#anSum").addEventListener("click", () => openSheet(true));
$("#anSheetBg").addEventListener("click", () => openSheet(false));
$("#anSheetDone").addEventListener("click", () => openSheet(false));

// ---------------- список всех показателей: выбрать главный или второй ----------------
let metMode = "main";
function renderMetPick() {
  const q = $("#anMetQ").value.trim().toLowerCase();
  const cur = metMode === "main" ? AN.main : AN.cmp;
  $("#anMetList").innerHTML = AN.meta.themes.map((t) => {
    const ms = t.metrics.filter((m) => (metMode === "main" || m.id !== AN.main) && (!q || (m.short + " " + metaOf(m.id).title + " " + t.title).toLowerCase().includes(q)));
    return ms.length ? `<div class="pick-h">${esc(t.title)}</div>` + ms.map((m) => `<button class="pick-row met${m.id === cur ? " on" : ""}" data-m="${m.id}">` +
      `<span class="mn">${esc(m.short)}${m.short === metaOf(m.id).title ? "" : `<small>${esc(metaOf(m.id).title)}</small>`}</span></button>`).join("") : "";
  }).join("") || `<div class="muted small pick-more">Ничего не найдено</div>`;
}
function openMetPick(open, mode, btn) {
  const pop = $("#anMetPop");
  pop.classList.toggle("hidden", !open);
  if (!open) return;
  metMode = mode;
  btn.closest(".picker").append(pop);
  openPick(false);
  $("#anMetH").textContent = mode === "main" ? "Показать на графике" : "Добавить вторым показателем, шкала справа";
  $("#anMetQ").value = "";
  renderMetPick();
  pop.style.left = "0px";
  const over = pop.getBoundingClientRect().right - (document.documentElement.clientWidth - 8);
  if (over > 0) pop.style.left = -over + "px";
  $("#anMetQ").focus();
}

function topKeys(n) {
  return AN.data.items.filter((i) => i.total != null).sort((a, b) => b.total - a.total).slice(0, n).map((i) => i.key);
}

// выбор товаров изменился пользователем: сохранить, сразу перерисовать график и таблицу, плитки — с сервера
let selTimer;
function changeSel() {
  AN.all = !AN.sel.length;
  localStorage.setItem(selKey(), JSON.stringify(AN.all ? "all" : AN.sel));
  renderSelection();
  clearTimeout(selTimer);
  selTimer = setTimeout(() => drawAnalytics(), 300);
}

function renderSelection() {
  AN.shown = curSel().slice(0, MAX_LINES);
  const n = AN.sel.length, ng = AN.sel.filter((k) => AN.byKey[k]?.is_group).length;
  $("#anPickBtn").innerHTML = `Товары: <b>${AN.all ? "все вместе" : (n - ng ? (n - ng) + " тов." : "") + (n - ng && ng ? " + " : "") + (ng ? ng + " гр." : "")}</b>`;
  renderTiles();
  renderHead();
  renderChart();
  renderAnTable();
  renderAnSum();
  if (!$("#anPop").classList.contains("hidden")) renderPick();
}

// все товары группы — отдельными линиями (повторное нажатие убирает их)
function toggleGroupItems(gkey) {
  if (AN.all) { AN.all = false; AN.sel = []; }   // из «Все товары» — к своему выбору
  const keys = groupItems(AN.byKey[gkey]).map((i) => i.key);
  if (keys.every((k) => AN.sel.includes(k))) { AN.sel = AN.sel.filter((k) => !keys.includes(k)); return changeSel(); }
  const add = keys.filter((k) => !AN.sel.includes(k));
  const room = MAX_SEL - AN.sel.length;
  if (add.length > room) toast(`Добавлено ${Math.max(room, 0)} из ${add.length}: всего можно выбрать ${MAX_SEL}`, true);
  AN.sel = AN.sel.concat(add.slice(0, Math.max(room, 0)));
  changeSel();
}

function toggleSel(key) {
  if (AN.all) { AN.all = false; AN.sel = []; }   // отметка товара при «Все товары» — дальше свой выбор
  if (AN.sel.includes(key)) AN.sel = AN.sel.filter((k) => k !== key);
  else {
    if (AN.sel.length >= MAX_SEL) return toast(`Не больше ${MAX_SEL} товаров — уберите какой-нибудь`, true);
    AN.sel.push(key);
  }
  changeSel();
}

// ---------------- всплывающее меню выбора товаров ----------------
function renderPick() {
  const q = $("#anPickQ").value.trim().toLowerCase();
  const sel = new Set(curSel());
  const match = (i) => !q || [i.name, i.offer_id, String(i.sku), shopName(i.shop)].some((v) => (v || "").toLowerCase().includes(q));
  const chosen = (AN.all ? [] : AN.sel).map((k) => AN.byKey[k]).filter((i) => i && !i.is_group && match(i));
  const rest = AN.data.items.filter((i) => !sel.has(i.key) && match(i))
    .sort((a, b) => (b.total ?? -Infinity) - (a.total ?? -Infinity));
  const list = chosen.concat(rest);
  const LIMIT = 200;
  const gq = (g) => !q || [g.group, shopName(g.shop), "группа"].some((v) => (v || "").toLowerCase().includes(q));
  const groups = (AN.data.groups || []).filter(gq);
  const gHtml = groups.length ? `<div class="pick-h">Группы</div>` + groups.map((g) => {
    const line = sel.has(g.key), keys = groupItems(g).map((i) => i.key);
    const allIn = keys.length && keys.every((k) => sel.has(k));
    const c = colorOf(g.key);
    return `<div class="pick-row grp${line || allIn ? " on" : ""}"><i style="background:${c || "transparent"}"></i>` +
      `<div class="pk"><b>${esc(g.group)}</b><span class="meta">${g.count} тов.${shopSel() ? "" : " · " + esc(shopName(g.shop))}</span></div>` +
      `<span class="v">${esc(fmtV(g.total, AN.unit))}</span>` +
      `<button class="gbtn${line ? " on" : ""}" data-line="${esc(g.key)}" title="Вся группа одной линией: как «Итого», но по товарам группы">${line ? "✓ " : ""}Линия группы</button>` +
      `<button class="gbtn${allIn ? " on" : ""}" data-items="${esc(g.key)}" title="Каждый товар группы — своей линией">${allIn ? "✓ " : "+ "}по товарам</button></div>`;
  }).join("") + `<div class="pick-h">Товары</div>` : "";
  $("#anPickN").textContent = (AN.all ? `все ${AN.data.items.length} тов. одной линией` : `выбрано ${AN.sel.length} из ${MAX_SEL}`) + (q ? ` · найдено ${list.length}` : "");
  $("#anPickList").innerHTML = gHtml + (list.length ? list.slice(0, LIMIT).map((i) => {
    const c = colorOf(i.key);
    return `<label class="pick-row${sel.has(i.key) ? " on" : ""}"><input type="checkbox" data-key="${esc(i.key)}" ${sel.has(i.key) ? "checked" : ""}>` +
      `<i style="background:${c || "transparent"}"></i>` +
      `<div class="pk"><b>${esc(i.offer_id || "—")}</b><span class="nm">${esc(i.name || "")}</span>` +
      `<span class="meta">SKU ${esc(i.sku)}${shopSel() ? "" : " · " + esc(shopName(i.shop))}${i.group ? " · " + esc(i.group) : ""}</span></div>` +
      `<span class="v">${esc(fmtV(i.total, AN.unit))}</span></label>`;
  }).join("") + (list.length > LIMIT ? `<div class="muted small pick-more">Показаны первые ${LIMIT} — уточните поиск</div>` : "")
    : `<div class="muted small pick-more">${groups.length ? "Товаров не найдено" : "Ничего не найдено"}</div>`);
  $$("#anPickList input").forEach((cb) => cb.addEventListener("change", () => toggleSel(cb.dataset.key)));
  $("#anPop [data-act=all]").classList.toggle("on", !!AN.all);
  $$("#anPickList button[data-line]").forEach((b) => b.addEventListener("click", () => toggleSel(b.dataset.line)));
  $$("#anPickList button[data-items]").forEach((b) => b.addEventListener("click", () => toggleGroupItems(b.dataset.items)));
}

function openPick(open) {
  const pop = $("#anPop");
  pop.classList.toggle("hidden", !open);
  if (open) {
    openMetPick(false);
    renderPick();
    // меню не должно вылезать за правый край окна
    pop.style.left = "0px";
    const over = pop.getBoundingClientRect().right - (document.documentElement.clientWidth - 8);
    if (over > 0) pop.style.left = -over + "px";
    $("#anPickQ").focus(); $("#anPickQ").select();
  }
}

function colorOf(key) {
  const i = AN.shown.indexOf(key);
  return i < 0 ? null : PALETTE[i % PALETTE.length];
}

function niceTicks(lo, hi, n = 5, minStep = 0) {
  if (lo === hi) { if (lo === 0) hi = 1; else { lo -= 1; hi += 1; } }
  const step0 = (hi - lo) / n, p = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = Math.max(minStep, [1, 2, 2.5, 5, 10].map((k) => k * p).find((s) => s >= step0));
  const t = [];
  for (let v = Math.floor(lo / step) * step; v <= hi + step * 1e-9; v += step) t.push(+v.toFixed(10));
  if (t[t.length - 1] < hi) t.push(t[t.length - 1] + step);
  return t;
}

// сегодняшний (неполный) день: дата или null
function partialDay() { return AN.data?.partial?.date || null; }
function partialNote() { const p = AN.data?.partial; return p ? "день не закончен" + (p.until ? ", данные до " + p.until : "") : ""; }

// Деления правой шкалы: столько же отрезков, сколько слева, чтобы линии сетки были общими
function ticksLike(lo, hi, n) {
  if (lo === hi) { if (lo === 0) hi = 1; else { lo -= Math.abs(lo) / 10; hi += Math.abs(hi) / 10; } }
  for (let p = Math.pow(10, Math.floor(Math.log10((hi - lo) / n))); ; p *= 10) {
    for (const k of [1, 2, 2.5, 5]) {
      const step = k * p, from = Math.floor(lo / step + 1e-9) * step;
      if (from + step * n >= hi - step * 1e-9) return Array.from({ length: n + 1 }, (_, i) => +(from + i * step).toFixed(10));
    }
  }
}

// Один график. Главный показатель — шкала слева: общая линия или линии выбранных товаров и групп.
// Второй показатель — одна линия по тем же товарам вместе, шкала справа.
// Наведите на товар в легенде (или нажмите) — его линия выделится, остальные побледнеют.
function renderChart() {
  const box = $("#anChart"), dates = AN.data.dates, m = metaOf(AN.main), d = AN.datas[AN.main], pd = partialDay();
  const W = Math.max(box.clientWidth, 300), narrow = W < 560, H = narrow ? 260 : 340;
  const series = AN.shown.map((k) => valOf(AN.main, k)).filter(Boolean);
  // при выбранных товарах общая линия нужна только у долей и средних (сумма затмила бы товары)
  const withTotal = AN.all || (AN.showTotal && !AN.cmp && !["sum", "level"].includes(m.agg));
  const total = withTotal && Object.keys(d.summary?.values || {}).length ? { key: "__total", values: d.summary.values } : null;
  const cmpVals = AN.cmp ? AN.ov.metrics[AN.cmp]?.values || {} : null;
  const cmp = cmpVals && Object.keys(cmpVals).length ? { key: "__cmp", values: cmpVals, m: metaOf(AN.cmp) } : null;
  const main = series.concat(total ? [total] : []);
  // неполный день не растягивает шкалу у ДРР и долей (там он завышен) — точка прижимается к краю
  const scaleVals = (list, agg) => {
    const all = list.flatMap((s) => Object.entries(s.values));
    const full = agg === "ratio" && pd ? all.filter(([dd]) => dd !== pd) : all;
    return (full.length ? full : all).map(([, v]) => v);
  };
  const vals = scaleVals(main, m.agg);
  if (!vals.length) {
    box.innerHTML = `<div class="empty">Нет данных за период. Выберите другой показатель, даты или товары.</div>`;
    $("#anLegend").innerHTML = "";
    return;
  }
  const bounds = (vs, unit) => { const lo = Math.min(...vs), hi = Math.max(...vs); return [["int", "rub"].includes(unit) && lo > 0 ? 0 : lo, hi]; };
  const ticks = m.unit === "color" ? [1, 2, 3, 4] : niceTicks(...bounds(vals, m.unit), 4, m.unit === "int" ? 1 : 0);
  const rTicks = !cmp ? null : cmp.m.unit === "color" && ticks.length === 4 ? [1, 2, 3, 4] : ticksLike(...bounds(scaleVals([cmp], cmp.m.agg), cmp.m.unit), ticks.length - 1);
  const side = (unit) => (unit === "color" ? (narrow ? 84 : 100) : narrow ? 66 : 72);
  const L = side(m.unit), R = cmp ? side(cmp.m.unit) : 16, T = 12, B = 28;
  const x = (i) => L + (dates.length === 1 ? (W - L - R) / 2 : (i * (W - L - R)) / (dates.length - 1));
  const yOf = (t) => (v) => Math.max(T, Math.min(H - B, T + (H - T - B) * (1 - (v - t[0]) / (t[t.length - 1] - t[0] || 1))));
  const y = yOf(ticks), yr = cmp && yOf(rTicks);
  const every = Math.ceil(dates.length / Math.max(2, Math.floor((W - L - R) / 56)));
  const dots = (W - L - R) / Math.max(1, dates.length - 1) >= 24;
  let g = ticks.map((t) => `<line x1="${L}" x2="${W - R}" y1="${y(t)}" y2="${y(t)}" class="gl"/><text x="${L - 10}" y="${y(t) + 4}" class="ax" text-anchor="end">${esc(fmtV(t, m.unit))}</text>`).join("");
  if (cmp) g += rTicks.map((t) => `<text x="${W - R + 10}" y="${yr(t) + 4}" class="ax" style="fill:${cmpInk()}">${esc(fmtV(t, cmp.m.unit))}</text>`).join("");
  const pi = pd ? dates.indexOf(pd) : -1;
  if (pi >= 0) {
    const half = dates.length > 1 ? (W - L - R) / (dates.length - 1) / 2 : 20;
    const x0 = Math.max(L, x(pi) - half), x1 = Math.min(W - R, x(pi) + half);
    g += `<rect x="${x0}" y="${T}" width="${x1 - x0}" height="${H - T - B}" class="part-band"><title>${esc(partialNote())}</title></rect>`;
  }
  g += dates.map((dd, i) => (i % every === 0 ? `<text x="${x(i)}" y="${H - 8}" class="ax" text-anchor="middle">${shortDay(dd)}</text>` : "")).join("");
  const line = (vs, yy) => {
    let path = "", pen = false;
    dates.forEach((dd, i) => { const v = vs[dd]; if (v == null || dd === pd) { pen = false; return; } path += (pen ? "L" : "M") + x(i).toFixed(1) + " " + yy(v).toFixed(1); pen = true; });
    return path;
  };
  // к неполному дню — пунктир от предыдущего дня и пустая точка
  const tail = (vs, c, w, yy) => {
    if (pi < 0 || vs[pd] == null) return "";
    const prev = pi > 0 && vs[dates[pi - 1]] != null ? `<path d="M${x(pi - 1).toFixed(1)} ${yy(vs[dates[pi - 1]]).toFixed(1)}L${x(pi).toFixed(1)} ${yy(vs[pd]).toFixed(1)}" fill="none" stroke="${c}" stroke-width="${w}" stroke-dasharray="3 4" stroke-linecap="round" opacity=".7"/>` : "";
    return prev + `<circle cx="${x(pi)}" cy="${yy(vs[pd])}" r="3.5" fill="#fff" stroke="${c}" stroke-width="2"/>`;
  };
  // точки: если дней мало — все, иначе только одиночные (день без соседей), их линией не видно
  const points = (vs, c, yy) => dates.map((dd, i) => {
    if (vs[dd] == null || dd === pd) return "";
    const lone = vs[dates[i - 1]] == null && vs[dates[i + 1]] == null;
    return dots || lone ? `<circle cx="${x(i)}" cy="${yy(vs[dd])}" r="3.5" fill="${c}" stroke="#fff" stroke-width="1.5"/>` : "";
  }).join("");
  const draw = (s, c, w, yy, dash = "") => `<g class="sr" data-k="${esc(s.key)}"><path d="${line(s.values, yy)}" fill="none" stroke="${c}" stroke-width="${w}" stroke-linejoin="round" stroke-linecap="round"${dash ? ` stroke-dasharray="${dash}"` : ""}/>${tail(s.values, c, w, yy)}${dash === "6 4" ? "" : points(s.values, c, yy)}</g>`;
  if (cmp) g += draw(cmp, cmpInk(), 2, yr);
  const seen = new Set();   // одинаковая линия (например, у двух товаров нули) — пунктиром, чтобы было видно обе
  for (const s of series) {
    const sig = JSON.stringify(dates.map((dd) => s.values[dd] ?? null));
    g += draw(s, colorOf(s.key), 2.5, y, seen.has(sig) ? "7 6" : "");
    seen.add(sig);
  }
  if (total) g += AN.all ? draw(total, MAIN_INK, 2.5, y) : draw(total, TOTAL_INK, 2, y, "6 4");
  g += `<line class="cross" y1="${T}" y2="${H - B}" x1="0" x2="0" visibility="hidden"/>`;
  box.innerHTML = `<svg width="${W}" height="${H}" role="img" aria-label="${esc(m.title + (cmp ? " и " + cmp.m.title : ""))}">${g}` +
    `<rect x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent" class="hit"/></svg><div class="tip hidden"></div>`;

  const cross = $("#anChart .cross"), tip = $("#anChart .tip"), hit = $("#anChart .hit");
  const show = (e) => {
    const r = hit.getBoundingClientRect(), cx = (e.touches ? e.touches[0].clientX : e.clientX) - r.left;
    const i = Math.max(0, Math.min(dates.length - 1, Math.round((cx / r.width) * (dates.length - 1)))), dd = dates[i];
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
    const row = (cls, mark, name, v, unit) => `<div class="${cls}">${mark}<span>${esc(name)}</span><b>${v == null ? "—" : esc(fmtV(v, unit))}</b></div>`;
    const dot = (c) => `<i style="background:${c}"></i>`;
    const rows = series.map((s) => [s, s.values[dd]]).sort((a, b) => (b[1] ?? -Infinity) - (a[1] ?? -Infinity));
    tip.innerHTML = `<b>${shortDay(dd)}.${dd.slice(0, 4)}</b>` + (dd === pd ? `<div class="part-note">${esc(partialNote())}</div>` : "") +
      (AN.all ? "" : `<div class="muted">${esc(shortOf(AN.main))}</div>`) +
      (total ? AN.all ? row("", dot(MAIN_INK), shortOf(AN.main), total.values[dd], m.unit) : row("tot", `<i class="dash"></i>`, "Итого по всем", total.values[dd], m.unit) : "") +
      rows.map(([s, v]) => row(AN.hl === s.key ? "hl" : "", dot(colorOf(s.key)), label(s), v, m.unit)).join("") +
      (cmp ? row(AN.all ? "" : "sec", dot(cmpInk()), shortOf(AN.cmp), cmp.values[dd], cmp.m.unit) : "");
    tip.classList.remove("hidden");
    const px = x(i) + 14;
    tip.style.left = (px + tip.offsetWidth > W ? Math.max(4, x(i) - tip.offsetWidth - 14) : px) + "px"; tip.style.top = "8px";
  };
  hit.addEventListener("mousemove", show);
  hit.addEventListener("touchstart", show, { passive: true });
  hit.addEventListener("touchmove", show, { passive: true });
  hit.addEventListener("mouseleave", () => { cross.setAttribute("visibility", "hidden"); tip.classList.add("hidden"); });

  const lg = (k, mark, text, hint = "") => `<span data-k="${esc(k)}" title="${esc(hint)}">${mark}${esc(text)}</span>`;
  $("#anLegend").innerHTML = (total ? AN.all ? !AN.cmp ? "" : lg("__total", `<i style="background:${MAIN_INK}"></i>`, shortOf(AN.main) + (cmp ? ", шкала слева" : "")) : lg("__total", `<i class="dash"></i>`, "Итого по всем товарам") : "") +
    series.map((s) => lg(s.key, `<i style="background:${colorOf(s.key)}"></i>`, label(s), (s.name ? s.name + " — " : "") + "наведите или нажмите, чтобы выделить")).join("") +
    (AN.cmp ? lg("__cmp", `<i style="background:${cmpInk()}"></i>`, shortOf(AN.cmp) + (cmp ? (AN.all ? "" : " по выбранным вместе") + ", шкала справа" : ": нет данных")) : "");
  applyHl();
}

// выделение одной линии
function applyHl() {
  const k = AN.hl;
  $$("#anChart .sr").forEach((g) => g.classList.toggle("dim", !!k && g.dataset.k !== k));
  $$("#anChart .sr").forEach((g) => g.classList.toggle("hi", !!k && g.dataset.k === k));
  $$("#anLegend span").forEach((s) => s.classList.toggle("on", s.dataset.k === k));
}

function renderAnTable() {
  const tm = AN.tableMetric, unit = metaOf(tm).unit;
  $("#anTblM").innerHTML = AN.metrics.length > 1 ? AN.metrics.map((m) => `<button data-m="${m}" class="${m === tm ? "on" : ""}">${esc(shortOf(m))}</button>`).join("") : "";
  $$("#anTblM button").forEach((b) => b.addEventListener("click", () => { AN.tableMetric = b.dataset.m; renderAnTable(); }));
  const dates = AN.data.dates;
  const items = selItems(tm);
  // у групп и товаров разный масштаб (сумма по группе больше), поэтому цветовая шкала — своя для каждых
  const pd = partialDay();
  const range = (grp) => { const a = items.filter((i) => !!i.is_group === grp).flatMap((i) => Object.entries(i.values || {}).filter(([d]) => d !== pd).map(([, v]) => v)); return [Math.min(...a), Math.max(...a)]; };
  const R = { true: range(true), false: range(false) };
  let lo, hi;
  const cell = (v, d) => {
    if (v == null) return `<td class="hm none"></td>`;
    if (d === pd) return `<td class="hm part" title="${esc(partialNote())}">${esc(fmtV(v, unit))}</td>`;
    if (lo < 0 && hi > 0) {
      if (v === 0) return `<td class="hm" style="background:#f4f5f8">${esc(fmtV(v, unit))}</td>`;
      const pal = v < 0 ? HEAT_NEG : HEAT_POS, k = Math.min(pal.length - 1, Math.round(Math.abs(v / (v < 0 ? lo : hi)) * (pal.length - 1)));
      return `<td class="hm" style="background:${pal[k]};color:${k >= 3 ? "#fff" : "var(--ink)"}">${esc(fmtV(v, unit))}</td>`;
    }
    const k = hi === lo ? 3 : Math.round(((v - lo) / (hi - lo)) * (HEAT.length - 1));
    return `<td class="hm" style="background:${HEAT[k]};color:${k >= 4 ? "#fff" : "var(--ink)"}">${esc(fmtV(v, unit))}</td>`;
  };
  if (!AN.data.items.length) { $("#anTable").innerHTML = `<div class="empty">Нет товаров с данными за период.</div>`; return; }
  const body = items.map((it) => {
    [lo, hi] = R[!!it.is_group];
    const c = colorOf(it.key);
    if (it.is_group) {
      return `<tr class="grp-row"><td><span class="sw"><i style="background:${c || "transparent"}"></i></span></td>` +
        `<td class="nm"><b>Группа ${esc(it.group)}</b><span>${it.count} тов.${shopSel() ? "" : " · " + esc(shopName(it.shop))} · одной линией</span></td>` +
        `<td class="r nw"><b>${esc(fmtV(it.total, unit))}</b></td>${dates.map((d) => cell(it.values[d], d)).join("")}` +
        `<td>${AN.all ? "" : `<button class="x" data-del="${esc(it.key)}" title="Убрать из выбора">×</button>`}</td></tr>`;
    }
    return `<tr><td><span class="sw"><i style="background:${c || "transparent"}" title="${c ? "на графике" : "на графике только первые " + MAX_LINES}"></i></span></td>` +
      `<td class="nm"><b>${esc(it.offer_id || it.sku)}</b><span>${esc(it.name || "")}${shopSel() ? "" : " · " + esc(shopName(it.shop))}</span></td>` +
      `<td class="r nw"><b>${esc(fmtV(it.total, unit))}</b></td>${dates.map((d) => cell(it.values[d], d)).join("")}` +
      `<td>${AN.all ? "" : `<button class="x" data-del="${esc(it.key)}" title="Убрать из выбора">×</button>`}</td></tr>`;
  }).join("");
  $("#anCards").innerHTML = anCards(items, dates, tm, unit);
  $$("#anCards button[data-del]").forEach((b) => b.addEventListener("click", (e) => { e.preventDefault(); toggleSel(b.dataset.del); }));
  $("#anTable").innerHTML = `<table class="grid heat"><thead><tr><th></th><th>Товар</th><th class="r">Итог</th>${dates.map((d) => d === pd ? `<th class="r part" title="${esc(partialNote())}">${shortDay(d)}*</th>` : `<th class="r">${shortDay(d)}</th>`).join("")}<th></th></tr></thead><tbody>${totalRow(dates, tm)}${body}</tbody></table>`;
  $("#anTotalCb")?.addEventListener("change", (e) => { AN.showTotal = e.target.checked; renderChart(); });
  $$("#anTable button[data-del]").forEach((b) => b.addEventListener("click", () => toggleSel(b.dataset.del)));
}

// ---------------- телефон: карточки товаров вместо таблицы ----------------
function sparkline(values, dates, color) {
  const pts = dates.map((d, i) => [i, values[d]]).filter(([, v]) => v != null);
  if (!pts.length) return `<svg class="spark" viewBox="0 0 100 30"></svg>`;
  const vs = pts.map(([, v]) => v), lo = Math.min(...vs), hi = Math.max(...vs);
  const x = (i) => (dates.length > 1 ? (i / (dates.length - 1)) * 100 : 50);
  const y = (v) => (hi === lo ? 15 : 27 - ((v - lo) / (hi - lo)) * 24);
  const path = pts.map(([i, v], n) => (n ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1)).join(" ");
  return `<svg class="spark" viewBox="0 0 100 30" preserveAspectRatio="none"><path d="${path}" stroke="${color}"/></svg>`;
}

function anCards(items, dates, tm, unit) {
  const days = (vals) => `<div class="pc-days">${dates.slice().reverse().map((d) => `<span>${shortDay(d)}${d === partialDay() ? "*" : ""}</span><b${d === partialDay() ? ' class="part"' : ""}>${esc(fmtV(vals[d], unit)) || "—"}</b>`).join("")}</div>`;
  const sm = AN.datas[tm].summary;
  const total = sm && AN.data.items.length ? `<details class="pc total"${AN.all ? " open" : ""}><summary><div class="pc-h"><b>Итого по всем ${AN.datas[tm].items.length} товарам</b>` +
    `<span class="pc-v">${esc(fmtV(sm.total, unit))}</span></div>${sparkline(sm.values, dates, TOTAL_INK)}</summary>${days(sm.values)}</details>` : "";
  const cards = items.map((it) => {
    const c = colorOf(it.key) || "#9aa0b0";
    const title = it.is_group ? "Группа " + it.group : it.offer_id || it.sku;
    const sub = it.is_group ? `${it.count} тов. · одной линией` : it.name || "";
    return `<details class="pc"><summary><div class="pc-h"><i style="background:${c}"></i><div class="pc-n"><b>${esc(title)}</b><span>${esc(sub)}${shopSel() ? "" : " · " + esc(shopName(it.shop))}</span></div>` +
      `<span class="pc-v">${esc(fmtV(it.total, unit)) || "—"}</span></div>${sparkline(it.values || {}, dates, c)}</summary>` +
      `${days(it.values || {})}${AN.all ? "" : `<button class="btn ghost small" data-del="${esc(it.key)}">Убрать из выбора</button>`}</details>`;
  }).join("");
  return total + cards;
}

function totalRow(dates, tm) {
  const sm = AN.datas[tm].summary, agg = metaOf(tm).agg, unit = metaOf(tm).unit;
  if (!sm || !AN.data.items.length) return "";
  const canLine = !AN.all && !AN.cmp && !["sum", "level"].includes(agg);
  const how = agg === "ratio" ? "сумма / сумма по всем товарам" : agg === "sum" ? "сумма по всем товарам"
    : agg === "level" ? "сумма по товарам за день, итог — в среднем за день" : "среднее по товарам";
  return `<tr class="total"><td>${canLine ? `<label class="sw" title="Линия «Итого» на графике"><input type="checkbox" id="anTotalCb" ${AN.showTotal ? "checked" : ""}><i class="dash"></i></label>` : ""}</td>` +
    `<td class="nm"><b>Итого по всем ${AN.datas[tm].items.length} товарам</b><span>${how}</span></td><td class="r nw"><b>${esc(fmtV(sm.total, unit))}</b></td>` +
    dates.map((d) => `<td class="r nw${d === partialDay() ? " part" : ""}">${esc(fmtV(sm.values[d], unit))}</td>`).join("") + `<td></td></tr>`;
}

function anCsv() {
  if (!AN.data) return;
  const dates = AN.data.dates;
  const num = (v) => (v == null ? "" : String(v).replace(".", ","));
  const lines = [["Магазин", "SKU", "Артикул", "Название", "Группа", "Итог", ...dates].join(";")];
  const tm = AN.tableMetric;
  const sm = AN.datas[tm].summary;
  if (sm) lines.push(["", "", "", "Итого", "", num(sm.total), ...dates.map((d) => num(sm.values[d]))].join(";"));
  for (const it of selItems(tm)) lines.push([shopName(it.shop), it.is_group ? "" : it.sku, it.is_group ? "" : it.offer_id || "", `"${(it.is_group ? "Группа " + it.group + " (" + it.count + " тов.)" : it.name || "").replace(/"/g, '""')}"`, it.group || "", num(it.total), ...dates.map((d) => num(it.values[d]))].join(";"));
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob(["﻿" + lines.join("\r\n")], { type: "text/csv" }));
  a.download = `${AN.tableMetric}_${$("#anFrom").value}_${$("#anTo").value}.csv`;
  a.click();
}

$$("#anRange button").forEach((b) => b.addEventListener("click", () => {
  $$("#anRange button").forEach((x) => x.classList.toggle("on", x === b));
  anRange(b.dataset.days === "y" ? "y" : +b.dataset.days); drawAnalytics();
}));
["#anFrom", "#anTo"].forEach((s) => $(s).addEventListener("change", () => { $$("#anRange button").forEach((x) => x.classList.remove("on")); drawAnalytics(); }));
$("#anThemes").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setMain(AN.meta.themes[+b.dataset.t] === themeOf(AN.main) ? AN.main : AN.meta.themes[+b.dataset.t].metrics[0].id); });
$("#anTiles").addEventListener("click", (e) => { const b = e.target.closest("button[data-m]"); if (b) setMain(b.dataset.m); });
$("#anMore").addEventListener("click", () => { AN.more = !AN.more; renderTiles(); });
for (const [id, mode] of [["#anMetBtn", "main"], ["#anCmpBtn", "cmp"]]) $(id).addEventListener("click", (e) => {
  e.stopPropagation();
  if (AN.meta && AN.ov) openMetPick($("#anMetPop").classList.contains("hidden") || metMode !== mode, mode, e.currentTarget);
});
$("#anCmpOff").addEventListener("click", () => setCmp(null));
$("#anMetPop").addEventListener("click", (e) => {
  e.stopPropagation();
  const b = e.target.closest("button[data-m]");
  if (!b) return;
  openMetPick(false);
  if (metMode === "main") setMain(b.dataset.m); else setCmp(b.dataset.m);
});
$("#anMetQ").addEventListener("input", renderMetPick);
$("#anMetQ").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#anMetList button")?.click(); });
$("#anLegend").addEventListener("mouseover", (e) => { const s = e.target.closest("span[data-k]"); if (s && !AN.hlPinned) { AN.hl = s.dataset.k; applyHl(); } });
$("#anLegend").addEventListener("mouseout", (e) => { if (!AN.hlPinned && e.target.closest("span[data-k]")) { AN.hl = null; applyHl(); } });
$("#anLegend").addEventListener("click", (e) => {
  const s = e.target.closest("span[data-k]"); if (!s) return;
  const same = AN.hlPinned && AN.hl === s.dataset.k;
  AN.hlPinned = !same; AN.hl = same ? null : s.dataset.k; applyHl();
});
$("#anPickBtn").addEventListener("click", (e) => { e.stopPropagation(); if (AN.data) openPick($("#anPop").classList.contains("hidden")); });
$("#anPickQ").addEventListener("input", renderPick);
$("#anPickQ").addEventListener("keydown", (e) => {
  if (e.key === "Escape") openPick(false);
  if (e.key === "Enter") { const cb = $("#anPickList input:not(:checked)"); if (cb) { toggleSel(cb.dataset.key); $("#anPickQ").select(); } }
});
$("#anPop").addEventListener("click", (e) => {
  e.stopPropagation();
  const act = e.target.dataset.act;
  if (act === "all") AN.sel = [];
  else if (act === "top") AN.sel = topKeys(MAX_LINES);
  else if (act === "groups") {
    const gs = (AN.data.groups || []).filter((g) => g.total != null).sort((a, b) => b.total - a.total).map((g) => g.key);
    if (!gs.length) return toast("Групп с данными за период нет", true);
    if (gs.length > MAX_SEL) toast(`Показаны первые ${MAX_SEL} групп из ${gs.length}`, true);
    AN.sel = gs.slice(0, MAX_SEL);
  } else return;
  changeSel();
});
document.addEventListener("click", () => { openPick(false); openMetPick(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { openPick(false); openMetPick(false); } });
$("#anCsv").addEventListener("click", anCsv);
window.addEventListener("resize", () => { if (AN.data && !$("#tab-analytics").classList.contains("hidden")) renderChart(); });
