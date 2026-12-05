"use strict";
// Вкладка «Аналитика»: линейный график по дням + таблица товар × день с тепловой шкалой.
// Цвета серий — фиксированный порядок, цвет закреплён за товаром (не за местом в рейтинге).

const PALETTE = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const HEAT = ["#cce3fd", "#a6cdfa", "#7cb3f4", "#5097ea", "#2f7bd6", "#1b5eaf", "#0e3d7e"];
const AN = { meta: null, data: null, sel: [], shown: [], showTotal: true };
const MAX_SEL = 20;      // в таблице — до 20 товаров
const MAX_LINES = 8;     // на графике — первые 8 (по числу цветов)
const TOTAL_INK = "#3d4150";

const UNITS = {
  rub: (v) => v.toLocaleString("ru-RU", { maximumFractionDigits: 0 }) + " ₽",
  pct: (v) => v.toLocaleString("ru-RU", { maximumFractionDigits: 1 }) + " %",
  ratio: (v) => (v * 100).toLocaleString("ru-RU", { maximumFractionDigits: 1 }) + " %",
  num: (v) => v.toLocaleString("ru-RU", { maximumFractionDigits: 2 }),
  int: (v) => v.toLocaleString("ru-RU", { maximumFractionDigits: 0 }),
};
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

async function loadAnalytics() {
  AN.meta = await api("/api/analytics/meta", { shop: shopSel() });
  const ms = $("#anMetric");
  const cur = ms.value || localStorage.getItem("anMetric") || AN.meta.metrics[0].id;
  ms.innerHTML = AN.meta.metrics.map((m) => `<option value="${m.id}">${esc(m.title)}</option>`).join("");
  ms.value = AN.meta.metrics.some((m) => m.id === cur) ? cur : AN.meta.metrics[0].id;
  const gs = $("#anGroup");
  const g0 = gs.value;
  const groups = [...new Set(AN.meta.skus.map((s) => s.group_key).filter(Boolean))].sort();
  gs.innerHTML = `<option value="">Все товары</option>` + groups.map((g) => `<option value="${esc(g)}">${esc(g)}</option>`).join("");
  gs.value = groups.includes(g0) ? g0 : "";
  if (!$("#anFrom").value) anRange(14);
  await drawAnalytics();
}

async function drawAnalytics() {
  const metric = $("#anMetric").value;
  const m = AN.meta.metrics.find((x) => x.id === metric);
  localStorage.setItem("anMetric", metric);
  AN.data = await api("/api/analytics", { shop: shopSel(), metric, from: $("#anFrom").value, to: $("#anTo").value, group: $("#anGroup").value });
  AN.unit = m.unit;
  AN.agg = m.agg;
  $("#anTitle").textContent = m.title;
  const items = AN.data.items;
  AN.byKey = Object.fromEntries(items.concat(AN.data.groups || []).map((i) => [i.key, i]));
  const saved = JSON.parse(localStorage.getItem(selKey()) || "null");
  AN.sel = (saved || AN.sel).filter((k) => AN.byKey[k]);
  if (!AN.sel.length && !saved) AN.sel = topKeys(MAX_LINES);
  const tot = AN.data.summary?.total;
  const sch = (AN.data.schemes || []).join(" + ");
  const unk = (AN.data.schemes_unknown || []).map(shopName);
  $("#anScheme").innerHTML = sch ? `Схема: <b>${esc(sch)}</b> — только товары, которые хоть раз продавались по ней` +
    (unk.length ? ` · <span class="warn-text">по ${esc(unk.join(", "))} заказы ещё не собраны — показаны все товары</span>` : "") +
    ` · <span class="link" onclick="showTab('settings')">изменить</span>` : "";
  $("#anSub").textContent = `${items.length} товаров · ${AN.data.dates.length} дн · ${shopSel() ? shopName(shopSel()) : "все магазины"}` +
    (tot != null ? ` · итого по всем товарам за период: ${fmtV(tot, AN.unit)}` : "");
  renderSelection();
}

function topKeys(n) {
  return AN.data.items.filter((i) => i.total != null).sort((a, b) => b.total - a.total).slice(0, n).map((i) => i.key);
}

// выбор товаров изменился — сохранить и перерисовать график, таблицу и кнопку
function renderSelection() {
  AN.shown = AN.sel.slice(0, MAX_LINES);
  localStorage.setItem(selKey(), JSON.stringify(AN.sel));
  const n = AN.sel.length;
  const ng = AN.sel.filter((k) => AN.byKey[k]?.is_group).length;
  $("#anPickBtn").innerHTML = `Товары: <b>${n ? (n - ng ? (n - ng) + " тов." : "") + (n - ng && ng ? " + " : "") + (ng ? ng + " гр." : "") : "не выбраны"}</b>`;
  renderChart();
  renderAnTable();
  if (!$("#anPop").classList.contains("hidden")) renderPick();
}

// все товары группы — отдельными линиями (повторное нажатие убирает их)
function toggleGroupItems(gkey) {
  const keys = groupItems(AN.byKey[gkey]).map((i) => i.key);
  if (keys.every((k) => AN.sel.includes(k))) { AN.sel = AN.sel.filter((k) => !keys.includes(k)); return renderSelection(); }
  const add = keys.filter((k) => !AN.sel.includes(k));
  const room = MAX_SEL - AN.sel.length;
  if (add.length > room) toast(`Добавлено ${Math.max(room, 0)} из ${add.length}: всего можно выбрать ${MAX_SEL}`, true);
  AN.sel = AN.sel.concat(add.slice(0, Math.max(room, 0)));
  renderSelection();
}

function toggleSel(key) {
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
  const sel = new Set(AN.sel);
  const match = (i) => !q || [i.name, i.offer_id, String(i.sku), shopName(i.shop)].some((v) => (v || "").toLowerCase().includes(q));
  const chosen = AN.sel.map((k) => AN.byKey[k]).filter((i) => i && !i.is_group && match(i));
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
  $("#anPickN").textContent = `выбрано ${AN.sel.length} из ${MAX_SEL}` + (q ? ` · найдено ${list.length}` : "");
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
  $$("#anPickList button[data-line]").forEach((b) => b.addEventListener("click", () => toggleSel(b.dataset.line)));
  $$("#anPickList button[data-items]").forEach((b) => b.addEventListener("click", () => toggleGroupItems(b.dataset.items)));
}

function openPick(open) {
  const pop = $("#anPop");
  pop.classList.toggle("hidden", !open);
  if (open) {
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

function niceTicks(lo, hi, n = 5) {
  if (lo === hi) { lo -= 1; hi += 1; }
  const step0 = (hi - lo) / n, p = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = [1, 2, 2.5, 5, 10].map((k) => k * p).find((s) => s >= step0);
  const t = [];
  for (let v = Math.floor(lo / step) * step; v <= hi + step * 1e-9; v += step) t.push(+v.toFixed(10));
  if (t[t.length - 1] < hi) t.push(t[t.length - 1] + step);
  return t;
}

function renderChart() {
  const box = $("#anChart");
  const dates = AN.data.dates;
  const series = AN.shown.map((k) => AN.byKey[k]).filter(Boolean);
  // линия «Итого» — только для долей и средних: сумма по всем товарам на одной оси раздавила бы остальные линии
  const total = AN.showTotal && !["sum", "level"].includes(AN.agg) && Object.keys(AN.data.summary?.values || {}).length
    ? { key: "__total", values: AN.data.summary.values } : null;
  const vals = series.concat(total ? [total] : []).flatMap((s) => Object.values(s.values));
  if (!vals.length) {
    box.innerHTML = `<div class="empty">${AN.sel.length ? "Нет данных за период по выбранным товарам." : "Выберите товары кнопкой «Товары» вверху."}</div>`;
    $("#anLegend").innerHTML = "";
    return;
  }
  const W = Math.max(box.clientWidth, 320), H = 300, L = 64, R = 16, T = 12, B = 30;
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const ticks = niceTicks(lo, hi);
  lo = ticks[0]; hi = ticks[ticks.length - 1];
  const x = (i) => L + (dates.length === 1 ? (W - L - R) / 2 : (i * (W - L - R)) / (dates.length - 1));
  const y = (v) => T + (H - T - B) * (1 - (v - lo) / (hi - lo || 1));
  const every = Math.ceil(dates.length / Math.max(2, Math.floor((W - L - R) / 56)));
  let g = ticks.map((t) => `<line x1="${L}" x2="${W - R}" y1="${y(t)}" y2="${y(t)}" class="gl"/><text x="${L - 8}" y="${y(t) + 4}" class="ax" text-anchor="end">${esc(fmtV(t, AN.unit))}</text>`).join("");
  g += dates.map((d, i) => (i % every === 0 ? `<text x="${x(i)}" y="${H - 8}" class="ax" text-anchor="middle">${shortDay(d)}</text>` : "")).join("");
  for (const s of series) {
    const c = colorOf(s.key);
    let path = "", pen = false;
    dates.forEach((d, i) => {
      const v = s.values[d];
      if (v == null) { pen = false; return; }
      path += (pen ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1);
      pen = true;
    });
    g += `<path d="${path}" fill="none" stroke="${c}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
    // точки показываем, только если дней мало — иначе только линия
    if ((W - L - R) / Math.max(1, dates.length - 1) >= 24) dates.forEach((d, i) => { const v = s.values[d]; if (v != null) g += `<circle cx="${x(i)}" cy="${y(v)}" r="4" fill="${c}" stroke="#fff" stroke-width="2"/>`; });
  }
  if (total) {
    let path = "", pen = false;
    dates.forEach((d, i) => {
      const v = total.values[d];
      if (v == null) { pen = false; return; }
      path += (pen ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1);
      pen = true;
    });
    g += `<path d="${path}" fill="none" stroke="${TOTAL_INK}" stroke-width="2" stroke-dasharray="6 4" stroke-linejoin="round"/>`;
  }
  g += `<line id="anCross" class="cross" y1="${T}" y2="${H - B}" x1="0" x2="0" visibility="hidden"/>`;
  box.innerHTML = `<svg width="${W}" height="${H}" role="img" aria-label="${esc($("#anTitle").textContent)}">${g}<rect x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent" id="anHit"/></svg><div class="tip hidden" id="anTip"></div>`;
  const hit = $("#anHit"), tip = $("#anTip"), cross = $("#anCross");
  hit.addEventListener("mousemove", (e) => {
    const r = hit.getBoundingClientRect();
    const i = Math.max(0, Math.min(dates.length - 1, Math.round(((e.clientX - r.left) / (W - L - R)) * (dates.length - 1))));
    const d = dates[i];
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
    const rows = series.map((s) => [s, s.values[d]]).sort((a, b) => (b[1] ?? -Infinity) - (a[1] ?? -Infinity));
    const head = total ? `<div class="tot"><i class="dash"></i><span>Итого</span><b>${total.values[d] == null ? "—" : esc(fmtV(total.values[d], AN.unit))}</b></div>` : "";
    tip.innerHTML = `<b>${shortDay(d)}.${d.slice(0, 4)}</b>` + head + rows.map(([s, v]) => `<div><i style="background:${colorOf(s.key)}"></i><span>${esc(label(s))}</span><b>${v == null ? "—" : esc(fmtV(v, AN.unit))}</b></div>`).join("");
    tip.classList.remove("hidden");
    const px = x(i) + 14, left = px + tip.offsetWidth > W ? x(i) - tip.offsetWidth - 14 : px;
    tip.style.left = left + "px"; tip.style.top = "8px";
  });
  hit.addEventListener("mouseleave", () => { tip.classList.add("hidden"); cross.setAttribute("visibility", "hidden"); });
  $("#anLegend").innerHTML = (total ? `<span><i class="dash"></i>Итого</span>` : "") + series.map((s) => `<span title="${esc(s.name || "")}"><i style="background:${colorOf(s.key)}"></i>${esc(label(s))}</span>`).join("");
}

function renderAnTable() {
  const dates = AN.data.dates;
  const items = AN.sel.map((k) => AN.byKey[k]).filter(Boolean);
  // у групп и товаров разный масштаб (сумма по группе больше), поэтому цветовая шкала — своя для каждых
  const range = (grp) => { const a = items.filter((i) => !!i.is_group === grp).flatMap((i) => Object.values(i.values)); return [Math.min(...a), Math.max(...a)]; };
  const R = { true: range(true), false: range(false) };
  let lo, hi;
  const cell = (v) => {
    if (v == null) return `<td class="hm none"></td>`;
    const k = hi === lo ? 3 : Math.round(((v - lo) / (hi - lo)) * (HEAT.length - 1));
    return `<td class="hm" style="background:${HEAT[k]};color:${k >= 4 ? "#fff" : "var(--ink)"}">${esc(fmtV(v, AN.unit))}</td>`;
  };
  if (!AN.data.items.length) { $("#anTable").innerHTML = `<div class="empty">Нет товаров с данными за период.</div>`; return; }
  const body = items.map((it) => {
    [lo, hi] = R[!!it.is_group];
    const c = colorOf(it.key);
    if (it.is_group) {
      return `<tr class="grp-row"><td><span class="sw"><i style="background:${c || "transparent"}"></i></span></td>` +
        `<td class="nm"><b>Группа ${esc(it.group)}</b><span>${it.count} тов.${shopSel() ? "" : " · " + esc(shopName(it.shop))} · одной линией</span></td>` +
        `<td class="r nw"><b>${esc(fmtV(it.total, AN.unit))}</b></td>${dates.map((d) => cell(it.values[d])).join("")}` +
        `<td><button class="x" data-del="${esc(it.key)}" title="Убрать из выбора">×</button></td></tr>`;
    }
    return `<tr><td><span class="sw"><i style="background:${c || "transparent"}" title="${c ? "на графике" : "на графике только первые " + MAX_LINES}"></i></span></td>` +
      `<td class="nm"><b>${esc(it.offer_id || it.sku)}</b><span>${esc(it.name || "")}${shopSel() ? "" : " · " + esc(shopName(it.shop))}</span></td>` +
      `<td class="r nw"><b>${esc(fmtV(it.total, AN.unit))}</b></td>${dates.map((d) => cell(it.values[d])).join("")}` +
      `<td><button class="x" data-del="${esc(it.key)}" title="Убрать из выбора">×</button></td></tr>`;
  }).join("");
  const empty = items.length ? "" : `<tr><td></td><td colspan="${dates.length + 3}" class="muted small" style="padding:18px 8px">Товары не выбраны — нажмите «Товары» вверху и найдите нужные по названию, артикулу или SKU.</td></tr>`;
  $("#anTable").innerHTML = `<table class="grid heat"><thead><tr><th></th><th>Товар</th><th class="r">Итог</th>${dates.map((d) => `<th class="r">${shortDay(d)}</th>`).join("")}<th></th></tr></thead><tbody>${totalRow(dates)}${body}${empty}</tbody></table>`;
  $("#anTotalCb")?.addEventListener("change", (e) => { AN.showTotal = e.target.checked; renderChart(); });
  $$("#anTable button[data-del]").forEach((b) => b.addEventListener("click", () => toggleSel(b.dataset.del)));
}

function totalRow(dates) {
  const sm = AN.data.summary;
  if (!sm || !AN.data.items.length) return "";
  const canLine = !["sum", "level"].includes(AN.agg);
  const how = AN.agg === "ratio" ? "сумма / сумма по всем товарам" : AN.agg === "sum" ? "сумма по всем товарам"
    : AN.agg === "level" ? "сумма по товарам за день, итог — в среднем за день" : "среднее по товарам";
  return `<tr class="total"><td>${canLine ? `<label class="sw" title="Линия «Итого» на графике"><input type="checkbox" id="anTotalCb" ${AN.showTotal ? "checked" : ""}><i class="dash"></i></label>` : ""}</td>` +
    `<td class="nm"><b>Итого по всем ${AN.data.items.length} товарам</b><span>${how}</span></td><td class="r nw"><b>${esc(fmtV(sm.total, AN.unit))}</b></td>` +
    dates.map((d) => `<td class="r nw">${esc(fmtV(sm.values[d], AN.unit))}</td>`).join("") + `<td></td></tr>`;
}

function anCsv() {
  if (!AN.data) return;
  const dates = AN.data.dates;
  const num = (v) => (v == null ? "" : String(v).replace(".", ","));
  const lines = [["Магазин", "SKU", "Артикул", "Название", "Группа", "Итог", ...dates].join(";")];
  const sm = AN.data.summary;
  if (sm) lines.push(["", "", "", "Итого", "", num(sm.total), ...dates.map((d) => num(sm.values[d]))].join(";"));
  for (const it of AN.sel.map((k) => AN.byKey[k]).filter(Boolean)) lines.push([shopName(it.shop), it.is_group ? "" : it.sku, it.is_group ? "" : it.offer_id || "", `"${(it.is_group ? "Группа " + it.group + " (" + it.count + " тов.)" : it.name || "").replace(/"/g, '""')}"`, it.group || "", num(it.total), ...dates.map((d) => num(it.values[d]))].join(";"));
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob(["﻿" + lines.join("\r\n")], { type: "text/csv" }));
  a.download = `${$("#anMetric").value}_${$("#anFrom").value}_${$("#anTo").value}.csv`;
  a.click();
}

$$("#anRange button").forEach((b) => b.addEventListener("click", () => {
  $$("#anRange button").forEach((x) => x.classList.toggle("on", x === b));
  anRange(+b.dataset.days); drawAnalytics();
}));
["#anFrom", "#anTo"].forEach((s) => $(s).addEventListener("change", () => { $$("#anRange button").forEach((x) => x.classList.remove("on")); drawAnalytics(); }));
$("#anMetric").addEventListener("change", drawAnalytics);
$("#anGroup").addEventListener("change", () => { AN.sel = []; drawAnalytics(); });
$("#anPickBtn").addEventListener("click", (e) => { e.stopPropagation(); openPick($("#anPop").classList.contains("hidden")); });
$("#anPickQ").addEventListener("input", renderPick);
$("#anPickQ").addEventListener("keydown", (e) => {
  if (e.key === "Escape") openPick(false);
  if (e.key === "Enter") { const cb = $("#anPickList input:not(:checked)"); if (cb) { toggleSel(cb.dataset.key); $("#anPickQ").select(); } }
});
$("#anPop").addEventListener("click", (e) => {
  e.stopPropagation();
  const act = e.target.dataset.act;
  if (act === "top") { AN.sel = topKeys(MAX_LINES); renderSelection(); }
  if (act === "clear") { AN.sel = []; renderSelection(); }
  if (act === "groups") {
    const gs = (AN.data.groups || []).filter((g) => g.total != null).map((g) => g.key);
    if (!gs.length) return toast("Групп с данными за период нет", true);
    if (gs.length > MAX_SEL) toast(`Показаны первые ${MAX_SEL} групп из ${gs.length}`, true);
    AN.sel = gs.slice(0, MAX_SEL); renderSelection();
  }
});
document.addEventListener("click", () => openPick(false));
document.addEventListener("keydown", (e) => { if (e.key === "Escape") openPick(false); });
$("#anCsv").addEventListener("click", anCsv);
window.addEventListener("resize", () => { if (AN.data && !$("#tab-analytics").classList.contains("hidden")) renderChart(); });
