"use strict";
// Вкладка «Аналитика»: линейный график по дням + таблица товар × день с тепловой шкалой.
// Цвета серий — фиксированный порядок, цвет закреплён за товаром (не за местом в рейтинге).

const PALETTE = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const HEAT = ["#cce3fd", "#a6cdfa", "#7cb3f4", "#5097ea", "#2f7bd6", "#1b5eaf", "#0e3d7e"];
// есть и минус, и плюс (прибыль, изменения) — минус красным, плюс зелёным, ноль — светлый
const HEAT_NEG = ["#fde4e1", "#f9c3bc", "#f09a90", "#e06a5e", "#c8443a", "#a3261f"];
const HEAT_POS = ["#ddf3e4", "#b5e4c4", "#84cf9e", "#4fb477", "#2a9358", "#16703f"];
const AN = { meta: null, data: null, datas: {}, metrics: [], tableMetric: null, sel: [], shown: [], showTotal: true, hl: null };
const MAX_METRICS = 4;   // панелей на графике — до 4 показателей, у каждого своя шкала
// разделы в меню показателей (порядок важен: первое совпадение)
const METRIC_CATS = [
  ["Реклама и ДРР", /^(drr|ads)/], ["Продажи и воронка", /^(revenue|ordered|hits|session|conv|position)/],
  ["Заказы и покупатели", /^(orders|order_|ozon_bank|premium_share|cancel)/],
  ["Акции, контент, рейтинг", /^(ozon_actions|action_|content|shop_)/],
  ["Цены и скидка", /(price|buyer|discount|idx|color_index)/], ["Остатки и логистика", /^(stock|local)/],
];
const metaOf = (id) => AN.meta.metrics.find((m) => m.id === id);
const catOf = (id) => (METRIC_CATS.find(([, re]) => re.test(id)) || ["Другое"])[0];
// значения товара/группы по конкретному показателю
const valOf = (mid, key) => AN.vals?.[mid]?.[key];
const MAX_SEL = 20;      // в таблице — до 20 товаров (кроме «Все товары»)
// «Все товары» — выбор по умолчанию: все товары вместе, одной линией «Итого» (без линий по товарам).
// С этой версии прежний сохранённый выбор сбрасывается один раз, чтобы у всех открылись все товары.
if (localStorage.getItem("anSelV") !== "all") {
  Object.keys(localStorage).filter((k) => k.startsWith("anSel:")).forEach((k) => localStorage.removeItem(k));
  localStorage.setItem("anSelV", "all");
}
// выбранные товары и группы; при «Все товары» отдельных нет — только общее «Итого»
const curSel = () => (AN.all ? [] : AN.sel);
const selItems = (tm) => curSel().map((k) => AN.byKey[k] && Object.assign({}, AN.byKey[k], valOf(tm, k) || { values: {}, total: null })).filter(Boolean);
const MAX_LINES = 8;     // на графике — первые 8 (по числу цветов)
const TOTAL_INK = "#3d4150";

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
const selKey = () => "anSel:" + (shopSel() || "*") + ":" + ($("#anGroup").value || "*");

function anRange(days) {
  const to = new Date(Date.now() + 3 * 3600e3);
  const from = new Date(to - (days - 1) * 86400e3);
  $("#anFrom").value = isoDay(from);
  $("#anTo").value = isoDay(to);
}

function loadAnalytics() { return drawAnalytics(true); }

function setAnalyticsMeta(meta) {
  AN.meta = meta;
  const ids = AN.meta.metrics.map((m) => m.id);
  let saved = JSON.parse(localStorage.getItem("anMetrics") || "null");
  if (!Array.isArray(saved)) saved = [localStorage.getItem("anMetric") || ids[0]];
  AN.metrics = (AN.metrics.length ? AN.metrics : saved).filter((m) => ids.includes(m)).slice(0, MAX_METRICS);
  if (!AN.metrics.length) AN.metrics = [ids[0]];
  const gs = $("#anGroup");
  const g0 = gs.value;
  const groups = [...new Set(AN.meta.skus.map((s) => s.group_key).filter(Boolean))].sort();
  gs.innerHTML = `<option value="">Все товары</option>` + groups.map((g) => `<option value="${esc(g)}">${esc(g)}</option>`).join("");
  gs.value = "";   // отдельный фильтр группы убран: группы выбираются в «Товарах» («Линия группы»)
  if (!$("#anFrom").value) anRange(14);
}

let analyticsRequest;
async function drawAnalytics(refreshMeta = false) {
  analyticsRequest?.abort();
  const request = new AbortController();
  analyticsRequest = request;
  const shop = shopSel();
  const tab = $("#tab-analytics");
  tab.classList.add("loading");
  $("#anPop").classList.add("hidden");
  $("#anMetPop").classList.add("hidden");
  $("#anPickBtn").disabled = true;
  reportStatus("#anStatus", "Загружаем аналитику · " + (shop ? shopName(shop) : "Все магазины"));
  try {
    if (refreshMeta || AN.metaShop !== shop) {
      $("#anGroup").disabled = $("#anMetBtn").disabled = true;
      const meta = await api("/api/analytics/meta", { shop }, request.signal);
      if (request.signal.aborted) return;
      if (AN.metaShop !== shop) AN.sel = [];
      setAnalyticsMeta(meta);
      AN.metaShop = shop;
      $("#anGroup").disabled = $("#anMetBtn").disabled = false;
    }
    localStorage.setItem("anMetrics", JSON.stringify(AN.metrics));
    const q = { shop, from: $("#anFrom").value, to: $("#anTo").value, group: $("#anGroup").value };
    if (!q.from || !q.to || q.from > q.to) throw new Error("Проверьте даты периода");
    const res = await Promise.all(AN.metrics.map(metric => api("/api/analytics", { metric, ...q }, request.signal)));
    if (request.signal.aborted) return;
    renderAnalyticsData(res);
    tab.classList.remove("loading");
    $("#anPickBtn").disabled = false;
    reportStatus("#anStatus");
  } catch (err) {
    if (request.signal.aborted) return;
    $("#anStatus").textContent = err.message + ". Выберите период или откройте вкладку повторно.";
    if (refreshMeta) throw err;
  }
}

function renderAnalyticsData(res) {
  AN.datas = Object.fromEntries(AN.metrics.map((m, i) => [m, res[i]]));
  AN.vals = Object.fromEntries(AN.metrics.map((m) => [m, Object.fromEntries(AN.datas[m].items.concat(AN.datas[m].groups || []).map((i) => [i.key, i]))]));
  // список товаров и групп — объединение по всем показателям; итог и сортировка — по первому
  const prim = AN.datas[AN.metrics[0]];
  const merge = (field) => {
    const map = new Map();
    for (const m of AN.metrics) for (const it of AN.datas[m][field] || []) if (!map.has(it.key)) map.set(it.key, Object.assign({}, it, m === AN.metrics[0] ? {} : { total: null, values: {} }));
    return [...map.values()];
  };
  AN.data = Object.assign({}, prim, { items: merge("items"), groups: merge("groups") });
  const m0 = metaOf(AN.metrics[0]);
  AN.unit = m0.unit;
  AN.agg = m0.agg;
  if (!AN.metrics.includes(AN.tableMetric)) AN.tableMetric = AN.metrics[0];
  const items = AN.data.items;
  AN.byKey = Object.fromEntries(items.concat(AN.data.groups || []).map((i) => [i.key, i]));
  const saved = JSON.parse(localStorage.getItem(selKey()) || "null");
  AN.all = saved == null || saved === "all";
  AN.sel = AN.all ? [] : (Array.isArray(saved) ? saved : []).filter((k) => AN.byKey[k]);
  const sch = (AN.data.schemes || []).join(" + ");
  const unk = (AN.data.schemes_unknown || []).map(shopName);
  $("#anScheme").innerHTML = sch ? `Схема: <b>${esc(sch)}</b> — только товары, которые хоть раз продавались по ней` +
    (unk.length ? ` · <span class="warn-text">по ${esc(unk.join(", "))} заказы ещё не собраны — показаны все товары</span>` : "") +
    ` · <span class="link" onclick="showTab('settings')">изменить</span>` : "";
  $("#anTitle").textContent = AN.metrics.length === 1 ? m0.title : `${AN.metrics.length} показателя — у каждого своя шкала`;
  $("#anSub").textContent = `${items.length} товаров · ${AN.data.dates.length} дн · ${shopSel() ? shopName(shopSel()) : "все магазины"}`;
  const pt = AN.data.partial;
  $("#anPartial").innerHTML = pt ? `Сегодня (${shortDay(pt.date)}) день ещё не закончен${pt.until ? `, заказы собраны до ${esc(pt.until)}` : ""}: ` +
    `реклама тратится и ночью, а заказов ночью мало — ДРР и доли за сегодня выше, чем будут к концу дня. ` +
    "В «итого за период» у ДРР и долей сегодня не входит." : "";
  $("#anPartial").classList.toggle("hidden", !pt);
  renderMetricBtn();
  renderSelection();
}

// ---------------- телефон: строка-сводка фильтров и шторка ----------------
function renderAnSum() {
  if (!AN.data) return;
  const n = AN.metrics.length, k = curSel().length;
  const plural = (x, a, b, c) => (x % 10 === 1 && x % 100 !== 11 ? a : x % 10 >= 2 && x % 10 <= 4 && (x % 100 < 10 || x % 100 >= 20) ? b : c);
  const g = $("#anGroup").value;
  $("#anSumT").textContent = [`${AN.data.dates.length} дн`, n === 1 ? metaOf(AN.metrics[0]).title : `${n} ${plural(n, "показатель", "показателя", "показателей")}`,
    g ? "группа " + g : null, AN.all ? "все товары вместе" : `${k} ${plural(k, "товар", "товара", "товаров")}`].filter(Boolean).join(" · ");
}
function openSheet(open) {
  $("#tab-analytics").classList.toggle("sheet-open", open);
  document.body.classList.toggle("noscroll", open);
  if (!open) { openPick(false); openMetPick(false); }
}
$("#anSum").addEventListener("click", () => openSheet(true));
$("#anSheetBg").addEventListener("click", () => openSheet(false));
$("#anSheetDone").addEventListener("click", () => openSheet(false));

// ---------------- меню показателей ----------------
function renderMetricBtn() {
  const t = metaOf(AN.metrics[0])?.title || "—";
  $("#anMetBtn").innerHTML = `Показатели: <b>${esc(t)}${AN.metrics.length > 1 ? " +" + (AN.metrics.length - 1) : ""}</b>`;
}

function renderMetPick() {
  const q = $("#anMetQ").value.trim().toLowerCase();
  const by = new Map();
  for (const m of AN.meta.metrics) {
    if (q && !m.title.toLowerCase().includes(q)) continue;
    const c = catOf(m.id);
    if (!by.has(c)) by.set(c, []);
    by.get(c).push(m);
  }
  const order = METRIC_CATS.map((c) => c[0]).concat(["Другое"]);
  $("#anMetN").textContent = `выбрано ${AN.metrics.length} из ${MAX_METRICS}`;
  $("#anMetList").innerHTML = order.filter((c) => by.has(c)).map((c) => `<div class="pick-h">${esc(c)}</div>` + by.get(c).map((m) => {
    const i = AN.metrics.indexOf(m.id);
    return `<label class="pick-row met${i >= 0 ? " on" : ""}"><input type="checkbox" data-m="${m.id}" ${i >= 0 ? "checked" : ""}>` +
      `<span class="mn">${i >= 0 ? `<em>${i + 1}</em>` : ""}${esc(m.title)}</span></label>`;
  }).join("")).join("") || `<div class="muted small pick-more">Ничего не найдено</div>`;
  $$("#anMetList input").forEach((cb) => cb.addEventListener("change", () => toggleMetric(cb.dataset.m)));
}

function toggleMetric(id) {
  if (AN.metrics.includes(id)) {
    if (AN.metrics.length === 1) { toast("Нужен хотя бы один показатель", true); return renderMetPick(); }
    AN.metrics = AN.metrics.filter((m) => m !== id);
  } else {
    if (AN.metrics.length >= MAX_METRICS) { toast(`Не больше ${MAX_METRICS} показателей — уберите какой-нибудь`, true); return renderMetPick(); }
    AN.metrics.push(id);
  }
  renderMetPick();
  drawAnalytics();
}

function openMetPick(open) {
  const pop = $("#anMetPop");
  pop.classList.toggle("hidden", !open);
  if (open) {
    openPick(false);
    renderMetPick();
    pop.style.left = "0px";
    const over = pop.getBoundingClientRect().right - (document.documentElement.clientWidth - 8);
    if (over > 0) pop.style.left = -over + "px";
    $("#anMetQ").focus(); $("#anMetQ").select();
  }
}

function topKeys(n) {
  return AN.data.items.filter((i) => i.total != null).sort((a, b) => b.total - a.total).slice(0, n).map((i) => i.key);
}

// выбор товаров изменился — сохранить и перерисовать график, таблицу и кнопку
function renderSelection() {
  AN.shown = curSel().slice(0, MAX_LINES);
  localStorage.setItem(selKey(), JSON.stringify(AN.all ? "all" : AN.sel));
  const n = AN.sel.length;
  const ng = AN.sel.filter((k) => AN.byKey[k]?.is_group).length;
  $("#anPickBtn").innerHTML = `Товары: <b>${AN.all ? "все вместе" : n ? (n - ng ? (n - ng) + " тов." : "") + (n - ng && ng ? " + " : "") + (ng ? ng + " гр." : "") : "не выбраны"}</b>`;
  renderChart();
  renderAnTable();
  renderAnSum();
  if (!$("#anPop").classList.contains("hidden")) renderPick();
}

// все товары группы — отдельными линиями (повторное нажатие убирает их)
function toggleGroupItems(gkey) {
  if (AN.all) { AN.all = false; AN.sel = []; }   // из «Все товары» — к своему выбору
  const keys = groupItems(AN.byKey[gkey]).map((i) => i.key);
  if (keys.every((k) => AN.sel.includes(k))) { AN.sel = AN.sel.filter((k) => !keys.includes(k)); return renderSelection(); }
  const add = keys.filter((k) => !AN.sel.includes(k));
  const room = MAX_SEL - AN.sel.length;
  if (add.length > room) toast(`Добавлено ${Math.max(room, 0)} из ${add.length}: всего можно выбрать ${MAX_SEL}`, true);
  AN.sel = AN.sel.concat(add.slice(0, Math.max(room, 0)));
  renderSelection();
}

function toggleSel(key) {
  if (AN.all) { AN.all = false; AN.sel = []; }   // отметка товара при «Все товары» — дальше свой выбор
  if (AN.sel.includes(key)) AN.sel = AN.sel.filter((k) => k !== key);
  else {
    if (AN.sel.length >= MAX_SEL) return toast(`Не больше ${MAX_SEL} товаров — уберите какой-нибудь`, true);
    AN.sel.push(key);
  }
  renderSelection();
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
  if (lo === hi) { lo -= 1; hi += 1; }
  const step0 = (hi - lo) / n, p = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = Math.max(minStep, [1, 2, 2.5, 5, 10].map((k) => k * p).find((s) => s >= step0));
  const t = [];
  for (let v = Math.floor(lo / step) * step; v <= hi + step * 1e-9; v += step) t.push(+v.toFixed(10));
  if (t[t.length - 1] < hi) t.push(t[t.length - 1] + step);
  return t;
}

// Небольшие графики друг под другом: у каждого показателя своя шкала, ось дат общая, перекрестие — во всех сразу.
// Наведите на товар в легенде (или нажмите) — его линия выделится во всех панелях, остальные побледнеют.
// сегодняшний (неполный) день: дата или null
function partialDay() { return AN.data?.partial?.date || null; }
function partialNote() { const p = AN.data?.partial; return p ? "день не закончен" + (p.until ? ", данные до " + p.until : "") : ""; }

function renderChart() {
  const box = $("#anChart");
  const dates = AN.data.dates;
  const keys = AN.shown.filter((k) => AN.byKey[k]);
  const n = AN.metrics.length;
  const W = Math.max(box.clientWidth, 300), narrow = W < 560;
  const H = n === 1 ? (narrow ? 260 : 340) : n === 2 ? (narrow ? 210 : 250) : (narrow ? 180 : 210);
  const wide = AN.metrics.some((k) => metaOf(k).unit === "color");   // подписи «супервыгодная» длиннее чисел
  const L = narrow ? (wide ? 84 : 52) : (wide ? 100 : 68), R = 14, T = 10, B = 26;
  const x = (i) => L + (dates.length === 1 ? (W - L - R) / 2 : (i * (W - L - R)) / (dates.length - 1));
  const every = Math.ceil(dates.length / Math.max(2, Math.floor((W - L - R) / 56)));
  const dots = (W - L - R) / Math.max(1, dates.length - 1) >= 24;
  const panels = [];
  let html = "";
  AN.metrics.forEach((mid, pi) => {
    const m = metaOf(mid), d = AN.datas[mid];
    const series = keys.map((k) => valOf(mid, k)).filter(Boolean);
    // «Все товары» — линия «Итого» у любого показателя; иначе по галочке и не у сумм (затмит товары)
    const total = (AN.all || AN.showTotal && !["sum", "level"].includes(m.agg)) && Object.keys(d.summary?.values || {}).length
      ? { key: "__total", values: d.summary.values } : null;
    const pd = partialDay();
    const allVals = series.concat(total ? [total] : []).flatMap((s) => Object.values(s.values));
    // неполный день не растягивает шкалу у ДРР и долей (там он завышен) — точка прижимается к краю
    const full = m.agg === "ratio" && pd ? series.concat(total ? [total] : []).flatMap((s) => Object.entries(s.values).filter(([dd]) => dd !== pd).map(([, v]) => v)) : allVals;
    const vals = full.length ? full : allVals;
    const head = `<div class="ph"><b>${n > 1 ? `<em>${pi + 1}</em>` : ""}${esc(m.title)}</b>` +
      (d.summary?.total != null ? `<span>итого за период: ${esc(fmtV(d.summary.total, m.unit))}</span>` : "") + `</div>`;
    if (!vals.length) {
      html += `<div class="panel">${n > 1 ? head : ""}<div class="empty sm">${curSel().length ? "Нет данных за период по выбранным товарам." : "Выберите товары кнопкой «Товары» вверху."}</div></div>`;
      return;
    }
    let lo = Math.min(...vals), hi = Math.max(...vals);
    if (["int", "rub"].includes(m.unit) && lo > 0) lo = 0;     // штуки и рубли — от нуля, чтобы не преувеличивать колебания
    const ticks = m.unit === "color" ? [1, 2, 3, 4] : niceTicks(lo, hi, n > 2 ? 3 : 4, m.unit === "int" ? 1 : 0);
    lo = ticks[0]; hi = ticks[ticks.length - 1];
    const y = (v) => Math.max(T, Math.min(H - B, T + (H - T - B) * (1 - (v - lo) / (hi - lo || 1))));
    let g = ticks.map((t) => `<line x1="${L}" x2="${W - R}" y1="${y(t)}" y2="${y(t)}" class="gl"/><text x="${L - 8}" y="${y(t) + 4}" class="ax" text-anchor="end">${esc(fmtV(t, m.unit))}</text>`).join("");
    const pi_ = pd ? dates.indexOf(pd) : -1;
    if (pi_ >= 0) {
      const half = dates.length > 1 ? (W - L - R) / (dates.length - 1) / 2 : 20;
      const x0 = Math.max(L, x(pi_) - half), x1 = Math.min(W - R, x(pi_) + half);
      g += `<rect x="${x0}" y="${T}" width="${x1 - x0}" height="${H - T - B}" class="part-band"><title>${esc(partialNote())}</title></rect>`;
    }
    g += dates.map((dd, i) => (i % every === 0 ? `<text x="${x(i)}" y="${H - 7}" class="ax" text-anchor="middle">${shortDay(dd)}</text>` : "")).join("");
    const line = (vs) => {
      let path = "", pen = false;
      dates.forEach((dd, i) => { const v = vs[dd]; if (v == null || dd === pd) { pen = false; return; } path += (pen ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1); pen = true; });
      return path;
    };
    // к неполному дню — пунктир от предыдущего дня и пустая точка
    const tail = (vs, c, w) => {
      const i = pd ? dates.indexOf(pd) : -1;
      if (i < 0 || vs[pd] == null) return "";
      const prev = i > 0 && vs[dates[i - 1]] != null ? `<path d="M${x(i - 1).toFixed(1)} ${y(vs[dates[i - 1]]).toFixed(1)}L${x(i).toFixed(1)} ${y(vs[pd]).toFixed(1)}" fill="none" stroke="${c}" stroke-width="${w}" stroke-dasharray="3 4" stroke-linecap="round" opacity=".7"/>` : "";
      return prev + `<circle cx="${x(i)}" cy="${y(vs[pd])}" r="3.5" fill="#fff" stroke="${c}" stroke-width="2"/>`;
    };
    const seen = new Set();   // одинаковая линия (например, у двух товаров нули) — пунктиром, чтобы было видно обе
    for (const s of series) {
      const c = colorOf(s.key), sig = JSON.stringify(dates.map((dd) => s.values[dd] ?? null));
      const dash = seen.has(sig) ? ` stroke-dasharray="7 6"` : "";
      seen.add(sig);
      g += `<g class="sr" data-k="${esc(s.key)}"><path d="${line(s.values)}" fill="none" stroke="${c}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"${dash}/>`;
      // одиночные точки (день без соседей) видны всегда, остальные — если дней мало
      g += tail(s.values, c, 2.5);
      dates.forEach((dd, i) => {
        const v = s.values[dd];
        if (v == null || dd === pd) return;
        const lone = s.values[dates[i - 1]] == null && s.values[dates[i + 1]] == null;
        if (dots || lone) g += `<circle cx="${x(i)}" cy="${y(v)}" r="${dots ? 3.5 : 3}" fill="${c}" stroke="#fff" stroke-width="1.5"/>`;
      });
      g += `</g>`;
    }
    if (total) g += `<g class="sr" data-k="__total"><path d="${line(total.values)}" fill="none" stroke="${TOTAL_INK}" stroke-width="${AN.all ? 2.5 : 2}"${AN.all ? "" : ` stroke-dasharray="6 4"`} stroke-linejoin="round"/>${tail(total.values, TOTAL_INK, 2)}</g>`;
    g += `<line class="cross" y1="${T}" y2="${H - B}" x1="0" x2="0" visibility="hidden"/>`;
    html += `<div class="panel" data-p="${pi}">${n > 1 ? head : ""}<svg width="${W}" height="${H}" role="img" aria-label="${esc(m.title)}">${g}` +
      `<rect x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent" class="hit"/></svg><div class="tip hidden"></div></div>`;
    panels.push({ pi, m, series, total, y });
  });
  box.innerHTML = html;
  // общее перекрестие и подсказка в той панели, над которой курсор
  const crosses = $$("#anChart .cross");
  const hideAll = () => { crosses.forEach((c) => c.setAttribute("visibility", "hidden")); $$("#anChart .tip").forEach((t) => t.classList.add("hidden")); };
  const show = (P, e, hit) => {
    const r = hit.getBoundingClientRect();
    const cx = (e.touches ? e.touches[0].clientX : e.clientX) - r.left;
    const i = Math.max(0, Math.min(dates.length - 1, Math.round((cx / r.width) * (dates.length - 1))));
    const dd = dates[i];
    crosses.forEach((c) => { c.setAttribute("x1", x(i)); c.setAttribute("x2", x(i)); c.setAttribute("visibility", "visible"); });
    $$("#anChart .tip").forEach((t) => t.classList.add("hidden"));
    const tip = $(`#anChart .panel[data-p="${P.pi}"] .tip`);
    const rows = P.series.map((s) => [s, s.values[dd]]).sort((a, b) => (b[1] ?? -Infinity) - (a[1] ?? -Infinity));
    const head = P.total ? `<div class="tot"><i class="dash"></i><span>Итого</span><b>${P.total.values[dd] == null ? "—" : esc(fmtV(P.total.values[dd], P.m.unit))}</b></div>` : "";
    tip.innerHTML = `<b>${shortDay(dd)}.${dd.slice(0, 4)} · ${esc(P.m.title)}</b>` + (dd === partialDay() ? `<div class="part-note">${esc(partialNote())}</div>` : "") + head + rows.map(([s, v]) => `<div class="${AN.hl === s.key ? "hl" : ""}"><i style="background:${colorOf(s.key)}"></i><span>${esc(label(s))}</span><b>${v == null ? "—" : esc(fmtV(v, P.m.unit))}</b></div>`).join("");
    tip.classList.remove("hidden");
    const px = x(i) + 14, left = px + tip.offsetWidth > W ? Math.max(4, x(i) - tip.offsetWidth - 14) : px;
    tip.style.left = left + "px"; tip.style.top = (AN.metrics.length > 1 ? 30 : 8) + "px";
  };
  for (const P of panels) {
    const hit = $(`#anChart .panel[data-p="${P.pi}"] .hit`);
    hit.addEventListener("mousemove", (e) => show(P, e, hit));
    hit.addEventListener("touchstart", (e) => show(P, e, hit), { passive: true });
    hit.addEventListener("touchmove", (e) => show(P, e, hit), { passive: true });
    hit.addEventListener("mouseleave", hideAll);
  }
  const anyTotal = panels.some((P) => P.total);
  const series = keys.map((k) => AN.byKey[k]);
  $("#anLegend").innerHTML = (anyTotal ? `<span data-k="__total"><i class="dash"></i>Итого</span>` : "") +
    series.map((s) => `<span data-k="${esc(s.key)}" title="${esc(s.name || "")} — наведите или нажмите, чтобы выделить"><i style="background:${colorOf(s.key)}"></i>${esc(label(s))}</span>`).join("");
  applyHl();
}

// выделение одной линии во всех панелях
function applyHl() {
  const k = AN.hl;
  $$("#anChart .sr").forEach((g) => g.classList.toggle("dim", !!k && g.dataset.k !== k));
  $$("#anChart .sr").forEach((g) => g.classList.toggle("hi", !!k && g.dataset.k === k));
  $$("#anLegend span").forEach((s) => s.classList.toggle("on", s.dataset.k === k));
}

function renderAnTable() {
  const tm = AN.tableMetric, unit = metaOf(tm).unit;
  $("#anTblM").innerHTML = AN.metrics.length > 1 ? AN.metrics.map((m, i) => `<button data-m="${m}" class="${m === tm ? "on" : ""}"><em>${i + 1}</em>${esc(metaOf(m).title)}</button>`).join("") : "";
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
  const empty = items.length || AN.all ? "" : `<tr><td></td><td colspan="${dates.length + 3}" class="muted small" style="padding:18px 8px">Товары не выбраны — нажмите «Товары» вверху и найдите нужные по названию, артикулу или SKU.</td></tr>`;
  $("#anCards").innerHTML = anCards(items, dates, tm, unit);
  $$("#anCards button[data-del]").forEach((b) => b.addEventListener("click", (e) => { e.preventDefault(); toggleSel(b.dataset.del); }));
  $("#anTable").innerHTML = `<table class="grid heat"><thead><tr><th></th><th>Товар</th><th class="r">Итог</th>${dates.map((d) => d === pd ? `<th class="r part" title="${esc(partialNote())}">${shortDay(d)}*</th>` : `<th class="r">${shortDay(d)}</th>`).join("")}<th></th></tr></thead><tbody>${totalRow(dates, tm)}${body}${empty}</tbody></table>`;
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
  return total + (cards || AN.all ? cards : `<p class="muted small">Товары не выбраны — откройте фильтры вверху и выберите «Товары».</p>`);
}

function totalRow(dates, tm) {
  const sm = AN.datas[tm].summary, agg = metaOf(tm).agg, unit = metaOf(tm).unit;
  if (!sm || !AN.data.items.length) return "";
  const canLine = !AN.all && !["sum", "level"].includes(agg);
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
  anRange(+b.dataset.days); drawAnalytics();
}));
["#anFrom", "#anTo"].forEach((s) => $(s).addEventListener("change", () => { $$("#anRange button").forEach((x) => x.classList.remove("on")); drawAnalytics(); }));
$("#anMetBtn").addEventListener("click", (e) => { e.stopPropagation(); openMetPick($("#anMetPop").classList.contains("hidden")); });
$("#anMetPop").addEventListener("click", (e) => {
  e.stopPropagation();
  if (e.target.dataset.act === "one") { AN.metrics = AN.metrics.slice(0, 1); renderMetPick(); drawAnalytics(); }
});
$("#anMetQ").addEventListener("input", renderMetPick);
$("#anLegend").addEventListener("mouseover", (e) => { const s = e.target.closest("span[data-k]"); if (s && !AN.hlPinned) { AN.hl = s.dataset.k; applyHl(); } });
$("#anLegend").addEventListener("mouseout", (e) => { if (!AN.hlPinned && e.target.closest("span[data-k]")) { AN.hl = null; applyHl(); } });
$("#anLegend").addEventListener("click", (e) => {
  const s = e.target.closest("span[data-k]"); if (!s) return;
  const same = AN.hlPinned && AN.hl === s.dataset.k;
  AN.hlPinned = !same; AN.hl = same ? null : s.dataset.k; applyHl();
});
$("#anGroup").addEventListener("change", () => { AN.sel = []; drawAnalytics(); });
$("#anPickBtn").addEventListener("click", (e) => { e.stopPropagation(); openPick($("#anPop").classList.contains("hidden")); });
$("#anPickQ").addEventListener("input", renderPick);
$("#anMetQ").addEventListener("keydown", (e) => { if (e.key === "Escape") openMetPick(false); });
$("#anPickQ").addEventListener("keydown", (e) => {
  if (e.key === "Escape") openPick(false);
  if (e.key === "Enter") { const cb = $("#anPickList input:not(:checked)"); if (cb) { toggleSel(cb.dataset.key); $("#anPickQ").select(); } }
});
$("#anPop").addEventListener("click", (e) => {
  e.stopPropagation();
  const act = e.target.dataset.act;
  if (act === "all") { AN.all = true; AN.sel = []; renderSelection(); }
  if (act === "top") { AN.all = false; AN.sel = topKeys(MAX_LINES); renderSelection(); }
  if (act === "clear") { AN.all = false; AN.sel = []; renderSelection(); }
  if (act === "groups") {
    const gs = (AN.data.groups || []).filter((g) => g.total != null).map((g) => g.key);
    if (!gs.length) return toast("Групп с данными за период нет", true);
    if (gs.length > MAX_SEL) toast(`Показаны первые ${MAX_SEL} групп из ${gs.length}`, true);
    AN.all = false; AN.sel = gs.slice(0, MAX_SEL); renderSelection();
  }
});
document.addEventListener("click", () => { openPick(false); openMetPick(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { openPick(false); openMetPick(false); } });
$("#anCsv").addEventListener("click", anCsv);
window.addEventListener("resize", () => { if (AN.data && !$("#tab-analytics").classList.contains("hidden")) renderChart(); });
