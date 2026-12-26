"use strict";
// Вкладки «События» (журнал событий) и «Скидка» (скидка Озона по дням жизни партии).

const EV = { data: null, shop: null, groups: null };
const fmtN = (v, d = 0) => (v == null ? "—" : Number(v).toLocaleString("ru-RU", { minimumFractionDigits: d, maximumFractionDigits: d }));
const PREC = { order: "по первому заказу", snapshot: "между снимками (не позже)", day: "известен только день", exact: "точно" };

function shopPicker(sel) {
  const all = S ? S.shops : [];
  const el = $(sel);
  el.classList.toggle("hidden", !!shopSel() || all.length < 2);
  const options = all.map(s => `<option value="${esc(s.code)}">${esc(s.name)}</option>`).join("");
  if (el.dataset.options !== options) {
    const selected = el.value;
    el.innerHTML = options;
    el.dataset.options = options;
    if (all.some(s => s.code === selected)) el.value = selected;
  }
  const code = shopSel() || el.value || (all[0] || {}).code;
  el.value = code;
  return code;
}

// ---------------- события ----------------
async function loadEvents() {
  const code = shopPicker("#evShop");
  if (!code) { $("#evTable").innerHTML = `<tbody><tr class="empty"><td>Нет магазинов</td></tr></tbody>`; return; }
  if (!$("#evFrom").value) $("#evFrom").value = isoDay(new Date(Date.now() - 60 * 864e5));
  const hours = +$("#evHours").value || undefined;
  const types = $("#evType").value ? [$("#evType").value] : undefined;
  const body = { shop: code, q: $("#evQ").value, source: $("#evSrc").value || undefined, types,
    from: $("#evFrom").value || undefined, to: $("#evTo").value || undefined, hours };
  const d = await pgWait(EV.shop === code ? null : "#evTable", "Загружаем события", api("/api/events", body), shopName(code));
  alsoReady("/api/events", body, { ...body, hours: d.hours_selected });   // в следующий раз окно уже выбрано
  EV.data = d; EV.shop = code;
  const ts = $("#evType");
  if (ts.options.length !== Object.keys(d.types).length + 1) {
    const cur = ts.value;
    ts.innerHTML = `<option value="">Все события</option>` + Object.entries(d.types).map(([k, t]) => `<option value="${k}">${esc(t)}</option>`).join("");
    ts.value = cur;
    $("#efType").innerHTML = Object.entries(d.manual_types).map(([k, t]) => `<option value="${k}">${esc(t)}</option>`).join("");
  }
  const hs = $("#evHours");
  const hk = d.hours.join(",");
  if (hs.dataset.k !== hk) { hs.dataset.k = hk; hs.innerHTML = d.hours.map((h) => `<option value="${h}">${h} ч</option>`).join(""); }
  hs.value = d.hours_selected;
  renderEvents();
}

function delta(a, b, unit, d = 0, noCh = false) {
  if (a == null && b == null) return `<span class="muted">—</span>`;
  const ch = a != null && b != null ? b - a : null;
  const cls = ch == null || Math.abs(ch) < 1e-9 ? "" : ch > 0 ? "up" : "down";
  return `<span class="nowrap">${fmtN(a, d)} → <b>${fmtN(b, d)}</b>${unit}</span>` + (ch != null && unit === "%" && !noCh ? ` <span class="dl ${cls}">${ch > 0 ? "+" : ""}${fmtN(ch, 1)}</span>` : "");
}

function renderEvents() {
  const d = EV.data;
  const rows = d.events;
  $("#evN").textContent = rows.length ? `${rows.length} событий${rows.length >= 1000 ? " (показаны последние 1000 — сузьте фильтр)" : ""}` : "";
  const head = `<thead><tr><th>Когда, МСК</th><th>Товар / группа</th><th>Событие</th><th class="r">Заказы, шт</th><th class="r">Цена продавца, ₽</th><th class="r">Платит покупатель, ₽</th><th class="r">Скидка Озона</th><th class="r">Доля в группе</th></tr></thead>`;
  if (!rows.length) {
    $("#evTable").innerHTML = head + `<tbody><tr class="empty"><td colspan="8">Событий нет. Они появятся после сбора: программа сравнивает снимки цен, акций, остатков и рекламы и заказы.</td></tr></tbody>`;
    return;
  }
  $("#evTable").innerHTML = head + `<tbody>${rows.map((e) => {
    const who = e.scope === "shop" ? `<span class="muted">весь магазин</span>` : e.scope === "group" ? `Группа ${esc(e.group_key)}` :
      `<b>${esc(e.offer_id || e.sku)}</b><div class="muted small">${esc(e.sku)}${e.group_key ? " · " + esc(e.group_key) : ""}</div>`;
    const part = e.complete === 0 ? ` <span class="chip warn" title="Окно «после» ещё не закончилось">идёт</span>` : "";
    return `<tr data-k="${esc(e.event_key)}">
      <td class="nowrap" title="${esc(PREC[e.precision] || "")}">${esc(e.at_msk)}${e.precision === "day" ? " <span class=\"muted small\">≈</span>" : ""}</td>
      <td>${who}</td>
      <td><span class="chip ${e.source === "manual" ? "run" : "plain"}">${esc(d.types[e.type] || e.type)}</span><div class="small">${esc(e.title || "")}${e.cluster && !String(e.title || "").includes(e.cluster) ? " · " + esc(e.cluster) : ""}</div>${e.detail ? `<div class="muted small">${esc(e.detail)}</div>` : ""}${e.exp_change ? `<div class="small">Менялось: <b>${esc(e.exp_change.split(",").map((x) => (d.exp_changes || {})[x] || x).join(", "))}</b></div>` : ""}<div class="evcr"><input class="evc" value="${esc(e.comment || "")}" placeholder="комментарий">${e.source === "manual" ? `<button class="x" title="Удалить событие">×</button>` : ""}</div></td>
      <td class="r">${delta(e.orders_before, e.orders_after, "")}${part}</td>
      <td class="r">${delta(e.seller_price_before, e.seller_price_after, "")}</td>
      <td class="r">${delta(e.buyer_price_before, e.buyer_price_after, "")}</td>
      <td class="r">${delta(e.ozon_disc_before, e.ozon_disc_after, "%", 1)}</td>
      <td class="r">${e.group_share_before == null && e.group_share_after == null ? `<span class="muted">—</span>` : delta(e.group_share_before, e.group_share_after, "%", 0, true)}</td></tr>`;
  }).join("")}</tbody>`;
}

let evTimer = null;
const evReload = () => { clearTimeout(evTimer); evTimer = setTimeout(() => loadEvents().catch((e) => toast(e.message, true)), 250); };
["#evQ"].forEach((s) => $(s).addEventListener("input", evReload));
["#evType", "#evSrc", "#evFrom", "#evTo", "#evHours", "#evShop"].forEach((s) => $(s).addEventListener("change", evReload));
$("#evTable").addEventListener("change", async (e) => {
  if (!e.target.classList.contains("evc")) return;
  const k = e.target.closest("tr").dataset.k;
  try { await api("/api/event/save", { shop: EV.shop, event_key: k, comment: e.target.value }); toast("Комментарий сохранён"); }
  catch (err) { toast(err.message, true); }
});
$("#evTable").addEventListener("click", async (e) => {
  if (!e.target.classList.contains("x")) return;
  const k = e.target.closest("tr").dataset.k;
  if (!confirm("Удалить это событие?")) return;
  try { await api("/api/event/delete", { shop: EV.shop, event_key: k }); loadEvents(); } catch (err) { toast(err.message, true); }
});

async function openEvForm(open) {
  $("#evForm").classList.toggle("hidden", !open);
  if (!open) return;
  const now = new Date(Date.now() + 3 * 3600e3);
  $("#efAt").value = now.toISOString().slice(0, 16);
  ["#efSku", "#efCluster", "#efOld", "#efNew", "#efComment", "#efExpGoal", "#efExpCtl"].forEach((s) => { $(s).value = ""; });
  $$("#efExpCh input").forEach((c) => { c.checked = false; });
  efType();
  try {
    const g = await api("/api/groups", { shop: EV.shop });
    EV.groups = g.groups;
    $("#efSkuList").innerHTML = g.groups.map((x) => `<option value="${x.sku}">${esc(x.offer_id || "")} ${esc(x.name || "")}</option>`).join("");
    $("#efGroup").innerHTML = [...new Set(g.groups.map((x) => x.group_key).filter(Boolean))].sort((a, b) => a.localeCompare(b, "ru")).map((k) => `<option>${esc(k)}</option>`).join("");
  } catch (e) { toast(e.message, true); }
  efScope();
}
function efScope() {
  const s = $("#efScope").value;
  $("#efSkuL").classList.toggle("hidden", s !== "sku");
  $("#efGroupL").classList.toggle("hidden", s !== "group");
}
$("#efScope").addEventListener("change", efScope);
function efType() { $("#efExp").classList.toggle("hidden", $("#efType").value !== "experiment"); }
$("#efType").addEventListener("change", efType);
$("#evAdd").addEventListener("click", () => openEvForm($("#evForm").classList.contains("hidden")));
$("#efCancel").addEventListener("click", () => openEvForm(false));
$("#efSave").addEventListener("click", async () => {
  const scope = $("#efScope").value;
  try {
    await api("/api/event/save", { shop: EV.shop, at_msk: $("#efAt").value, type: $("#efType").value, scope,
      sku: scope === "sku" ? $("#efSku").value.trim() : undefined, group_key: scope === "group" ? $("#efGroup").value : undefined,
      cluster: $("#efCluster").value.trim(), old_value: $("#efOld").value.trim(), new_value: $("#efNew").value.trim(),
      comment: $("#efComment").value.trim(),
      ...($("#efType").value === "experiment" ? { exp_change: $$("#efExpCh input:checked").map((c) => c.value),
        exp_goal: $("#efExpGoal").value.trim(), control_sku: $("#efExpCtl").value.trim() } : {}) });
    toast("Событие сохранено");
    openEvForm(false);
    loadEvents();
  } catch (e) { toast(e.message, true); }
});

// ---------------- скидка Озона ----------------
const DS = { data: null, shop: null };
const DS_CUR = "#257de0", DS_SHOP = "#3d4150", DS_PAST = ["#f47230", "#00b894", "#6a4ce2", "#ee7fac", "#f2a600"];

$("#dsHelpBtn").onclick = () => {
  const help = $("#dsHelp");
  help.hidden = !help.hidden;
  $("#dsHelpBtn").setAttribute("aria-expanded", String(!help.hidden));
  $("#dsHelpBtn").textContent = help.hidden ? "?" : "×";
};
$("#dsCompare").onchange = () => { if (DS.data?.group) drawDiscount(); };

let discountRequest;
async function loadDiscount() {
  discountRequest?.abort();
  const request = new AbortController();
  discountRequest = request;
  const code = shopPicker("#dsShop");
  const group = $("#dsGroup");
  if (DS.shop !== code) group.replaceChildren();
  const want = group.value || localStorage.getItem("dsGroup:" + code);
  DS.data = null;
  $("#tab-discount").classList.add("loading");
  for (const id of ["#dsInfo", "#dsSummary", "#dsChart", "#dsLegend", "#dsTable", "#dsRecent", "#dsEff"]) $(id).replaceChildren();
  $("#dsCompareLabel").hidden = true;
  group.disabled = !group.options.length;
  if (!code) {
    reportStatus("#dsStatus");
    $("#dsChart").textContent = "Нет магазинов";
    return;
  }
  reportStatus("#dsStatus", "Загружаем скидки · " + shopName(code));
  try {
    const body = { shop: code, group: want || undefined, compact: true };
    const d = await api("/api/discount", body, request.signal);
    alsoReady("/api/discount", body, { ...body, group: d.group || undefined });   // в следующий раз группа уже выбрана
    if (request.signal.aborted) return;
    DS.data = d;
    DS.shop = code;
    $("#dsDrop").textContent = d.settings.promo_drop_pct;
    group.innerHTML = d.batches.map(b => `<option value="${esc(b.group_key)}">${esc(b.group_key)}</option>`).join("");
    group.disabled = !d.batches.length;
    if (d.group) group.value = d.group;
    $("#dsCompareLabel").hidden = !d.group;
    renderDiscount();
    $("#tab-discount").classList.remove("loading");
    reportStatus("#dsStatus");
  } catch (err) {
    if (request.signal.aborted) return;
    $("#dsStatus").textContent = "Не удалось загрузить скидки. " + err.message;
    throw err;
  }
}

const RULE = { action: "половина штук с акцией Озона", drop: "цена ниже первой продажи", manual: "задан вручную", first_sale: "ни акции, ни снижения — по первой продаже" };

function renderDiscount() {
  const d = DS.data;
  const b = d.batches.find((x) => x.group_key === d.group);
  if (!b) {
    $("#dsInfo").innerHTML = "";
    $("#dsChart").innerHTML = `<div class="empty">Нет данных: нужны заказы FBO с ценой покупателя (отчёт «Заказы со склада Озона») и группы SKU.</div>`;
    $("#dsLegend").innerHTML = ""; $("#dsTable").innerHTML = "";
  } else {
    const sales = d.curve.filter(p => p.units > 0 && p.ozon_disc_mean != null);
    const day = sales.at(-1);
    const last = sales.filter(p => p.day_n >= 0).slice(-7);
    const units = last.reduce((sum, p) => sum + p.units, 0);
    const average = units && last.reduce((sum, p) => sum + p.ozon_disc_mean * p.units, 0) / units;
    if (day) {
      $("#dsSummary").innerHTML = `<b>${esc(shopName(DS.shop))} · ${esc(d.group)}</b> · последний день с данными ${fmtDate(day.date_msk)} · ${fmtN(day.units)} шт.
        <div class="kpis">
          <div class="kpi"><span>Цена продавца в среднем</span><b>${fmtN(day.seller_price_avg, 2)} ₽</b></div>
          <div class="kpi"><span>Покупатель платит в среднем</span><b>${fmtN(day.buyer_price_avg, 2)} ₽</b></div>
          <div class="kpi"><span>Скидка Озона по сумме</span><b>${fmtN(day.ozon_disc_mean, 1)}%</b></div>
        </div>`;
    }
    $("#dsInfo").innerHTML = `<span>Тип: <b>${esc(b.category || "—")}</b></span><span>SKU: <b>${b.skus}</b></span>
      <span>Первая продажа: <b>${fmtDate(b.first_sale_date)}</b>${b.first_price ? ` по ${fmtN(b.first_price)} ₽` : ""}</span>
      <span>День 0: <b>${fmtDate(b.start_date)}</b> <span class="muted">(${esc(RULE[b.start_rule] || b.start_rule)}${b.start_price ? `, ${fmtN(b.start_price)} ₽` : ""})</span></span>
      ${b.action_start_date ? `<span>Старт по акции: <b>${fmtDate(b.action_start_date)}</b>${b.presale_days != null ? ` <span class="muted">(до него ${b.presale_days} дн. продаж)</span>` : ""}</span>` : ""}
      <span class="inl">Задать дату старта <input type="date" id="dsStart" value="${esc(b.start_rule === "manual" ? b.start_date : "")}"> ${b.start_rule === "manual" ? `<span class="link small" id="dsStartClr">по правилу</span>` : ""}</span>
      ${units ? `<span>Скидка за последние дни продаж (${last.length} из 7), с учётом количества: <b>${fmtN(average, 1)}%</b></span>` : ""}`;
    drawDiscount();
    $("#dsTable").innerHTML = `<thead><tr><th class="r">День</th><th>Дата</th><th class="r">Штук</th><th class="r">Скидка Озона, медиана</th><th class="r">25–75-й перцентиль</th><th class="r">По сумме</th><th class="r">Цена продавца</th><th class="r">Платит покупатель</th></tr></thead><tbody>` +
      d.curve.map((p) => `<tr><td class="r">${p.day_n}</td><td>${fmtDate(p.date_msk)}</td><td class="r">${fmtN(p.units)}</td><td class="r"><b>${fmtN(p.ozon_disc_median, 1)}%</b></td><td class="r">${fmtN(100 - p.paid_share_p75, 1)}–${fmtN(100 - p.paid_share_p25, 1)}%</td><td class="r">${fmtN(p.ozon_disc_mean, 1)}%</td><td class="r">${fmtN(p.seller_price_avg)} ₽</td><td class="r">${fmtN(p.buyer_price_avg)} ₽</td></tr>`).join("") + `</tbody>`;
  }
  $("#dsRecent").innerHTML = d.recent.length ? `<div class="kpis">${d.recent.map((r) => `<div class="kpi"><span>${r.days} дней · ${fmtDate(r.date_from)}–${fmtDate(r.date_to)}</span><b>${fmtN(r.ozon_disc_median, 1)}%</b><small>медиана; по сумме ${fmtN(r.ozon_disc_mean, 1)}%; разброс ${fmtN(100 - r.paid_share_p75, 1)}–${fmtN(100 - r.paid_share_p25, 1)}%; ${fmtN(r.units)} шт</small></div>`).join("")}</div>`
    : `<div class="muted small">Нет заказов с ценой покупателя за последние 4 недели.</div>`;
  const types = d.types || {};
  $("#dsEff").innerHTML = d.effects.length ? `<thead><tr><th>Событие</th><th class="r">Окно</th><th class="r">Событий</th><th class="r">Скидка Озона, медиана изменения</th><th class="r">Разброс (25–75%)</th><th class="r">Заказы, медиана изменения</th></tr></thead><tbody>` +
    d.effects.map((x) => `<tr><td>${esc(types[x.type] || x.type)}</td><td class="r">${x.hours} ч</td><td class="r">${x.events}</td><td class="r"><b>${x.disc_change_median > 0 ? "+" : ""}${fmtN(x.disc_change_median, 1)} п.п.</b></td><td class="r">${fmtN(x.disc_change_p25, 1)} … ${fmtN(x.disc_change_p75, 1)}</td><td class="r">${x.orders_change_median == null ? "—" : (x.orders_change_median > 0 ? "+" : "") + fmtN(x.orders_change_median, 0) + "%"}</td></tr>`).join("") + `</tbody>`
    : `<tbody><tr class="empty"><td>Пока нет событий с заказами до и после.</td></tr></tbody>`;
}

function drawDiscount() {
  const d = DS.data, box = $("#dsChart");
  const cur = d.curve.filter((p) => p.day_n <= 120 && p.day_n >= -30);   // до старта — не больше месяца
  const series = [{ key: "cur", name: "Медиана скидки · " + d.group, color: DS_CUR, pts: cur.map((p) => [p.day_n, p.ozon_disc_median, p]) }];
  if ($("#dsCompare").checked) d.past.forEach((x, i) => series.push({ key: "p" + i, name: x.group_key, color: DS_PAST[i % DS_PAST.length], thin: true,
    pts: x.curve.filter((p) => p.day_n <= 120 && p.day_n >= -30).map((p) => [p.day_n, p.ozon_disc_median, p]) }));
  if ($("#dsCompare").checked) series.push({ key: "shop", name: "Медиана по магазину", color: DS_SHOP, dash: true,
    pts: d.shop_curve.filter((p) => p.day_n <= 120).map((p) => [p.day_n, p.ozon_disc_median, p]) });
  const all = series.flatMap((s) => s.pts).concat(cur.flatMap((p) => [[p.day_n, 100 - p.paid_share_p75], [p.day_n, 100 - p.paid_share_p25]]));
  if (!cur.length) { box.innerHTML = `<div class="empty">У этой группы нет заказов с ценой покупателя</div>`; $("#dsLegend").innerHTML = ""; return; }
  const W = box.clientWidth || 800, H = 320, L = 46, R = 14, T = 12, Bm = 28;
  const x0 = Math.min(...all.map((p) => p[0])), x1 = Math.max(...all.map((p) => p[0]), x0 + 1);
  let y0 = Math.min(0, ...all.map((p) => p[1])), y1 = Math.max(...all.map((p) => p[1]), 5);
  y1 = Math.ceil(y1 / 5) * 5; y0 = Math.floor(y0 / 5) * 5;
  const X = (v) => L + (v - x0) / (x1 - x0) * (W - L - R), Y = (v) => T + (y1 - v) / (y1 - y0) * (H - T - Bm);
  let g = "";
  for (let v = y0; v <= y1; v += Math.max(5, Math.round((y1 - y0) / 6 / 5) * 5)) g += `<line class="gl" x1="${L}" x2="${W - R}" y1="${Y(v)}" y2="${Y(v)}"/><text class="ax" x="${L - 6}" y="${Y(v) + 4}" text-anchor="end">${v}%</text>`;
  const step = Math.max(1, Math.ceil((x1 - x0) / 12 / 5) * 5);
  for (let v = Math.ceil(x0 / step) * step; v <= x1; v += step) g += `<text class="ax" x="${X(v)}" y="${H - 8}" text-anchor="middle">${v}</text>`;
  if (x0 < 0) g += `<line x1="${X(0)}" x2="${X(0)}" y1="${T}" y2="${H - Bm}" stroke="#9aa0b0" stroke-dasharray="2 3"/><text class="ax" x="${X(0) + 4}" y="${T + 10}">старт</text>`;
  // полоса 25–75% для этой партии
  const band = cur.filter((p) => p.paid_share_p25 != null);
  if (band.length > 1) g += `<path d="M${band.map((p) => `${X(p.day_n)},${Y(100 - p.paid_share_p75)}`).join("L")}L${band.slice().reverse().map((p) => `${X(p.day_n)},${Y(100 - p.paid_share_p25)}`).join("L")}Z" fill="${DS_CUR}" opacity=".12"/>`;
  for (const s of series.slice().reverse()) {
    if (!s.pts.length) continue;
    if (s.pts.length === 1) g += `<circle cx="${X(s.pts[0][0])}" cy="${Y(s.pts[0][1])}" r="4" fill="${s.color}"/>`;
    g += `<path d="M${s.pts.map((p) => `${X(p[0])},${Y(p[1])}`).join("L")}" fill="none" stroke="${s.color}" stroke-width="${s.thin ? 1.5 : 2}" ${s.dash ? 'stroke-dasharray="5 4"' : ""} stroke-linejoin="round" opacity="${s.thin ? .75 : 1}"/>`;
  }
  g += `<line class="cross" id="dsCross" y1="${T}" y2="${H - Bm}" visibility="hidden"/>`;
  box.innerHTML = `<svg width="${W}" height="${H}" role="img" aria-label="Скидка Озона по дням жизни партии">${g}<rect x="${L}" y="${T}" width="${W - L - R}" height="${H - T - Bm}" fill="transparent" class="hit"/></svg><div class="tip hidden"></div>`;
  $("#dsLegend").innerHTML = series.filter((s) => s.pts.length).map((s) => `<span><i class="${s.dash ? "dash" : ""}" style="${s.dash ? "" : "background:" + s.color}"></i>${esc(s.name)}</span>`).join("") + `<span><i style="background:${DS_CUR};opacity:.25"></i>Средние 50% продаж · по горизонтали дни от старта</span>`;
  const svg = $("svg", box), tip = $(".tip", box), cross = $("#dsCross");
  svg.addEventListener("mousemove", (e) => {
    const r = svg.getBoundingClientRect();
    const dn = Math.round(x0 + (e.clientX - r.left - L) / (W - L - R) * (x1 - x0));
    if (dn < x0 || dn > x1) return;
    cross.setAttribute("x1", X(dn)); cross.setAttribute("x2", X(dn)); cross.setAttribute("visibility", "visible");
    const rows = series.map((s) => [s, (s.pts.find((p) => p[0] === dn) || [])[2]]).filter(([, p]) => p);
    const c = (cur.find((p) => p.day_n === dn));
    tip.innerHTML = `<b>День ${dn}${c && c.date_msk ? " · " + fmtDate(c.date_msk) : ""}</b>` + (rows.length ? rows.map(([s, p]) => `<div><i class="${s.dash ? "dash" : ""}" style="${s.dash ? "" : "background:" + s.color}"></i><span>${esc(s.name)}</span><b>${fmtN(p.ozon_disc_median, 1)}%</b></div>`).join("") : `<div class="muted">нет заказов</div>`) +
      (c ? `<div class="muted small">${fmtN(c.units)} шт · разброс ${fmtN(100 - c.paid_share_p75, 1)}–${fmtN(100 - c.paid_share_p25, 1)}%</div>` : "");
    tip.classList.remove("hidden");
    const px = X(dn) + 14;
    tip.style.left = (px + tip.offsetWidth > W ? Math.max(4, X(dn) - tip.offsetWidth - 14) : px) + "px";
    tip.style.top = "8px";
  });
  svg.addEventListener("mouseleave", () => { tip.classList.add("hidden"); cross.setAttribute("visibility", "hidden"); });
}

$("#dsGroup").addEventListener("change", () => { localStorage.setItem("dsGroup:" + DS.shop, $("#dsGroup").value); loadDiscount().catch((e) => toast(e.message, true)); });
$("#dsShop").addEventListener("change", () => loadDiscount().catch((e) => toast(e.message, true)));
$("#dsInfo").addEventListener("change", async (e) => {
  if (e.target.id !== "dsStart") return;
  try { await api("/api/discount/launch", { shop: DS.shop, group: DS.data.group, date: e.target.value }); toast("День 0 задан"); loadDiscount(); }
  catch (err) { toast(err.message, true); }
});
$("#dsInfo").addEventListener("click", async (e) => {
  if (e.target.id !== "dsStartClr") return;
  try { await api("/api/discount/launch", { shop: DS.shop, group: DS.data.group, date: "" }); loadDiscount(); }
  catch (err) { toast(err.message, true); }
});
window.addEventListener("resize", () => { if (DS.data?.group && !$("#tab-discount").classList.contains("hidden")) drawDiscount(); });
