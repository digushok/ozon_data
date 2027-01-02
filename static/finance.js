"use strict";
// Вкладка «Финансы» (прибыль, по группам и товарам, себестоимость) и «Настройки → Налоги».

const FN = { shop: null, data: null, costs: null, edited: new Map() };
const rub = (v) => (v == null ? "—" : (Math.round(v) || 0).toLocaleString("ru-RU") + " ₽");
const sgn = (v) => (v == null ? "" : v < 0 ? "neg" : "");

function fnRange(p) {
  const now = new Date(Date.now() + 3 * 3600e3);            // по Москве
  const y = new Date(now - 864e5), d = (x) => x.toISOString().slice(0, 10);
  if (p === "month") return [d(now).slice(0, 8) + "01", d(y)];
  if (p.startsWith("m:")) {                                   // выбранный месяц «m:2026-10», текущий — по вчера
    const [yy, mm] = p.slice(2).split("-").map(Number);
    const a = new Date(Date.UTC(yy, mm - 1, 1)), b = new Date(Date.UTC(yy, mm, 0));
    return [d(a), d(b < y ? b : y)];
  }
  if (p === "prev") {
    const a = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 1, 1));
    const b = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 0));
    return [d(a), d(b)];
  }
  const n = p === "year" ? 365 : +p;
  return [d(new Date(y - (n - 1) * 864e5)), d(y)];
}

const FN_MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"];

function fnMonthOptions(from) {   // месяцы с начала загруженных начислений (не больше 24) до текущего
  const sel = $("#fnMonth"), now = new Date(Date.now() + 3 * 3600e3);
  const first = from ? from.slice(0, 7) : "";
  let y = now.getUTCFullYear(), m = now.getUTCMonth() + 1, h = `<option value="">Месяц…</option>`;
  for (let k = 0; k < 24; k++) {
    const key = `${y}-${String(m).padStart(2, "0")}`;
    if (first && key < first) break;
    h += `<option value="m:${key}">${FN_MONTHS[m - 1]} ${y}</option>`;
    if (--m === 0) { m = 12; y--; }
  }
  if (sel.dataset.h !== h) { sel.innerHTML = h; sel.dataset.h = h; }
  const v = [...sel.options].find((o) => o.value && fnRange(o.value).join() === [$("#fnFrom").value, $("#fnTo").value].join());
  sel.value = v ? v.value : "";
}

let financeSeq = 0, financeRequest;
// again — страница сама спрашивает ещё раз (ждём расчёт или конец сбора): шкала, часы и прошлый отчёт остаются на месте
async function loadFinance(again) {
  const seq = ++financeSeq;
  financeRequest?.abort();
  const code = shopPicker("#fnShop");
  if (FN.shop !== code) {
    FN.shop = code;
    FN.edited.clear();
    FN.costs = null;
    $("#fnCosts").textContent = "";
    $("#fnPaste").classList.add("hidden");
    $("#fnPasteText").value = $("#fnCostQ").value = $("#fnPasteNote").textContent = "";
    $("#fnCostSave").disabled = $("#fnPasteApply").disabled = true;
    $("#fnCostSave").textContent = "Сохранить";
  }
  if (!again) {
    FN.data = null;
    for (const id of ["#fnLoaded", "#fnUpd", "#fnKpi", "#fnItems", "#fnPL"]) $(id).textContent = "";
    reportStatus("#fnStatus");
  }
  if (!code) { $("#fnPL").textContent = "Нет магазинов"; return; }
  if (!$("#fnFrom").value && !$("#fnTo").value) {
    [$("#fnFrom").value, $("#fnTo").value] = fnRange(localStorage.getItem("fnP") || "30");
  }
  const from = $("#fnFrom").value, to = $("#fnTo").value;
  fnMonthOptions(FN.loadedFrom?.[code]);
  $$("#fnPeriod [data-p]").forEach(b => b.classList.toggle("on", fnRange(b.dataset.p).join() === [from, to].join()));
  if (!FN.costs && FN.costShop !== code) loadCosts();
  if (!again && (FS.shop !== code || !FS.orders)) loadSupplies();
  if (!from || !to || from > to) {
    $("#fnPL").textContent = "Укажите период, в котором начало не позже конца.";
    return;
  }
  const caption = shopName(code) + " · " + fmtDate(from) + " – " + fmtDate(to);
  if (!again) reportStatus("#fnStatus", caption + " · Загружаем финансы…");
  await new Promise(resolve => setTimeout(resolve, 75));
  if (seq !== financeSeq) return;
  financeRequest = new AbortController();
  let d;
  try {
    d = await api("/api/finance", { shop: code, from, to, level: $("#fnLevel").value }, financeRequest.signal);
  } catch (err) {
    if (seq !== financeSeq) return;
    if (again && FN.data) { financeAgain(seq, 20000); return; }      // прошлый отчёт на экране — не заменять ошибкой
    reportStatus("#fnStatus");
    $("#fnPL").innerHTML = `<div>Не удалось загрузить отчёт. ${esc(err.message)}</div><button class="btn" type="button" id="fnRetry">Повторить</button>`;
    $("#fnRetry").onclick = () => loadFinance().catch((e) => toast(e.message, true));
    throw err;
  }
  if (seq !== financeSeq) return;
  if (!d.waiting) reportStatus("#fnStatus");
  if (d.waiting && again && FN.data) { financeAgain(seq, 4000); return; }
  if (d.waiting || d.notice) {
    if (d.waiting) reportStatus("#fnStatus", caption + " · " + d.waiting, d.done, d.total);
    else $("#fnPL").textContent = d.notice;
    if (d.waiting) financeAgain(seq, 4000);
    return;
  }
  FN.loadedFrom ??= {};
  FN.loadedFrom[code] = d.summary.loaded_from;
  FN.data = d;
  renderFinance();
  if (d.updating) financeAgain(seq, d.updating.busy ? 20000 : 5000);
}

function financeAgain(seq, pause) {
  const retry = () => {
    if (seq !== financeSeq) return;
    if (document.hidden) { setTimeout(retry, 4000); return; }
    if ($("#fnFrom").getClientRects().length) loadFinance(true).catch(err => toast(err.message, true));
  };
  setTimeout(retry, pause);
}

function fnUpdating(u) {
  if (!u) return "";
  const days = u.skipped ? ` Ещё не вошли новые дни: ${u.skipped}.` : "";
  return u.busy ? "Идёт сбор: показаны данные прошлого сбора, обновится само." + days
    : u.skipped ? "Сбор прервался." + days + " Они появятся после следующего сбора." : "Обновляем последние дни…";
}

function renderFinance() {
  const s = FN.data.summary, t = s.tax_settings;
  fnMonthOptions(s.loaded_from);
  $("#fnLoaded").textContent = s.loaded_from ? `начисления загружены с ${fmtDate(s.loaded_from)} по ${fmtDate(s.loaded_to)}` : "";
  if (FN.data.missing) $("#fnLoaded").textContent += " · Дней без загрузки за период — " + FN.data.missing;
  $("#fnUpd").textContent = fnUpdating(FN.data.updating);
  if (!s.loaded_from) {
    $("#fnKpi").innerHTML = "";
    $("#fnPL").innerHTML = `<div class="empty-note">Начислений ещё нет. «Обзор → Собрать сейчас → Финансы (начисления)»: первый раз загружается год, по одному запросу на день.</div>`;
    $("#fnItems").innerHTML = "";
    return;
  }
  const rev = (s.lines.find((l) => l.key === "revenue") || {}).amount || 0;
  $("#fnKpi").innerHTML = [
    ["Продажи минус возвраты", rub(rev), `${fmtN(s.qty)} шт`],
    ["Перечислил Озон", rub(s.payout), rev ? `${fmtN(s.payout / rev * 100, 1)}% от продаж` : ""],
    ...(t.vat || s.vat ? [["Налоги за период", rub(s.vat + s.tax), `НДС ${rub(s.vat)} · УСН ${rub(s.tax)}`]] : []),
    ["Чистая прибыль", rub(s.net), s.margin == null ? "" : `рентабельность ${fmtN(s.margin, 1)}%`],
  ].map(([a, b, c]) => `<div class="kpi"><span>${a}</span><b class="${sgn(b === rub(s.net) ? s.net : 0)}">${b}</b><small>${c}</small></div>`).join("");
  const many = (s.taxes || []).length > 1;      // ставки менялись внутри периода
  const taxName = many ? "УСН (ставки менялись внутри периода)" : t.mode === "income" ? `УСН ${fmtN(t.rate, 1)}% от выручки без НДС` : t.mode === "profit" ? `УСН ${fmtN(t.rate, 1)}% от прибыли (не меньше ${fmtN(t.min_rate, 1)}% от выручки без НДС)` : "УСН не учитывается";
  const row = (title, v, cls = "", note = "") => `<tr class="${cls}"><td>${title}${note ? `<div class="muted small">${note}</div>` : ""}</td><td class="r ${sgn(v)}">${rub(v)}</td><td class="r muted small">${rev && v != null ? fmtN(v / rev * 100, 1) + "%" : ""}</td></tr>`;
  const lineNote = (l) => l.key === "ads" && s.ads_in_accruals && s.cabinet_ads ? `Списано с баланса продавца. По рекламному кабинету — ${rub(s.cabinet_ads)}` : "";
  let h = s.lines.filter((l) => l.key !== "disposal" || l.amount).map((l) => row(l.title, l.amount, l.key === "revenue" ? "b" : "", lineNote(l))).join("");
  h += row("Перечислил Озон итого", s.payout, "sum");
  if (!s.ads_in_accruals) h += row("Реклама из рекламного кабинета", -s.perf_ads, "", "Озон не списывал рекламу с баланса продавца — берём расход из рекламного кабинета");
  const missN = (s.cogs_missing_skus || []).length;
  const lost = [s.cogs_returns ? `возвраты карт и флешек ${rub(s.cogs_returns)}` : "", s.disposed_qty ? `списано Озоном ${fmtN(s.disposed_qty)} шт (утилизация, брак, потери) ${rub(s.cogs_disposed)}` : ""].filter(Boolean).join(", ");
  h += row("Себестоимость", -s.cogs, "", (lost ? `В том числе ${lost}${missN ? "<br>" : ""}` : "") + (missN ? `<span class="warn-t">не задана у ${fmtN(missN)} ${missN % 10 === 1 && missN % 100 !== 11 ? "товара" : "товаров"} (за период ими продано ${fmtN(s.cogs_missing_qty)} шт, без себестоимости прибыль завышена)</span> <span class="link small" id="fnMissShow">показать их</span>` : ""));
  const baseNote = t.base === "paid" && s.points && (t.vat || t.mode !== "none") ? `Для налога из продаж вычтены баллы Озона ${rub(s.points)}` : "";
  if (t.vat || s.vat) h += row(many ? "НДС" : `НДС ${fmtN(t.vat, 1)}%`, -s.vat, "", `${baseNote ? baseNote + ". " : ""}Выручка без НДС — ${rub(s.tax_base - s.vat)}`);
  h += row(taxName, -s.tax, "", t.vat || s.vat ? "" : baseNote);
  h += row("Чистая прибыль", s.net, "sum big");
  $("#fnPL").innerHTML = `<table class="grid pl-t"><tbody>${h}</tbody></table>` +
    (Math.abs(s.no_sku) >= 1 ? `<p class="muted small">Из них без привязки к товару (подписки, реклама и услуги по магазину): ${rub(s.no_sku)}.</p>` : "");
  const ms = $("#fnMissShow");
  if (ms) ms.onclick = () => { $("#fnCostMiss").checked = true; renderCosts(); $("#fnCosts").scrollIntoView({ behavior: "smooth", block: "start" }); };
  if (!missN && $("#fnCostMiss").checked) { $("#fnCostMiss").checked = false; renderCosts(); }
  renderFnItems();
}

function lostTip(r) {     // из чего себестоимость, кроме проданного
  const p = [r.cogs_returns ? `возвраты карт и флешек ${rub(r.cogs_returns)}` : "", r.disposed ? `списано ${fmtN(r.disposed)} шт ${rub(r.cogs_disposed)}` : ""].filter(Boolean);
  return p.length ? `В том числе ${p.join(", ")}` : "";
}

// Столбцы таблицы товаров: на компьютере все, в узком окне списания Озона вместе, на телефоне — восемь
// чисел парами в четырёх столбцах, название — строкой над ними (выбор владельца 30.12.2026).
const FN_PHONE = matchMedia("(max-width: 700px)"), FN_NARROW = matchMedia("(max-width: 1240px)");
const fnTax = (r) => (r.vat || 0) + (r.tax || 0);
// ключ: заголовок, значение, подсказка заголовка, подсказка ячейки, число для цвета
const FN_COL = {
  qty: { t: "Продано, шт", v: (r) => fmtN(r.qty) },
  revenue: { t: "Продажи", v: (r) => rub(r.revenue) },
  commission: { t: "Комиссия", v: (r) => rub(r.commission) },
  logistics: { t: "Логистика", v: (r) => rub(r.logistics) },
  services: { t: "Услуги", v: (r) => rub(r.services) },
  ozon: { t: "Озон списал", hint: "Комиссия, логистика и услуги", v: (r) => rub(r.commission + r.logistics + r.services),
    tip: (r) => `Комиссия ${rub(r.commission)} · логистика ${rub(r.logistics)} · услуги ${rub(r.services)}` },
  ads: { t: "Реклама", v: (r) => rub(-(r.ads || 0)) },
  cogs: { t: "Себестоимость", tip: lostTip,
    v: (r) => (r.miss ? `<span class="warn-t" title="Не задана себестоимость у ${fmtN(r.miss)} шт">${rub(-r.cogs)} ⚠</span>` : rub(-r.cogs)) },
  tax: { t: "НДС и УСН", v: (r) => rub(-fnTax(r)), tip: (r) => `НДС ${rub(r.vat)} · УСН ${rub(r.tax)}` },
  profit: { t: "Прибыль", v: (r) => `<b>${rub(r.profit)}</b>`, sign: (r) => r.profit },
  unit: { t: "Прибыль за 1 шт", hint: "Прибыль ÷ продано, шт (возвраты вычтены)", v: (r) => rub(r.unit_profit), sign: (r) => r.unit_profit },
  margin: { t: "Рентаб.", v: (r) => (r.margin == null ? "—" : fmtN(r.margin, 1) + "%"), sign: (r) => r.margin },
};
const FN_FULL = ["qty", "revenue", "commission", "logistics", "services", "ads", "cogs", "tax", "profit", "unit", "margin"];
const FN_SHORT = ["qty", "revenue", "ozon", "ads", "cogs", "tax", "profit", "unit", "margin"];
const FN_PAIRS = [["qty", "revenue"], ["ozon", "ads"], ["cogs", "tax"], ["profit", "unit"]];
const FN_SMALL = { qty: "Продано, шт", ozon: "Озон", cogs: "Себест.", tax: "Налог", unit: "За 1 шт" };       // заголовки покороче

function renderFnItems() {
  const items = FN.data.items, lvl = $("#fnLevel").value, phone = FN_PHONE.matches;
  if (!items.length) { $("#fnItems").innerHTML = `<tbody><tr class="empty"><td>Нет начислений по товарам за период</td></tr></tbody>`; return; }
  const cols = FN_NARROW.matches ? FN_SHORT : FN_FULL;
  const before = phone ? 2 : cols.indexOf("profit") + 1, after = phone ? 0 : cols.length - before;
  const out = FN.data.outside || {}, net = FN.data.summary.net;
  const why = [["услуги и подписки магазина", out.fees], ["разница рекламы с кабинетом", out.ads], ["налог", out.tax]].filter(([, v]) => Math.abs(v || 0) >= 1).map(([n, v]) => `${n} ${rub(v)}`).join(", ");
  const total = (title, note, v) => `<tr class="sum"><td colspan="${before}"><b>${title}</b>${note ? ` <span class="muted small">${note}</span>` : ""}</td><td class="r ${sgn(v)}"${phone ? ' colspan="2"' : ""}><b>${rub(v)}</b></td>${"<td></td>".repeat(after)}</tr>`;
  const foot = (Math.abs(out.profit || 0) >= 1 ? total("Вне товаров", why, out.profit) : "") + total("Чистая прибыль", "", net);
  const cell = (k, r) => {
    const c = FN_COL[k], tip = c.tip ? c.tip(r) : "";
    return `<td class="r ${c.sign ? sgn(c.sign(r)) : ""}"${tip ? ` title="${tip}"` : ""}>${c.v(r)}</td>`;
  };
  const name = (r) => (lvl === "group" ? `${esc(r.item)} <span class="muted small">${r.skus} SKU</span>`
    : `<b>${esc(r.offer_id || r.item)}</b><div class="muted small fn-name">${esc(r.item)} · ${esc(r.name || "")}</div>`);
  if (phone) {
    const pair = (r) => ([a, b]) => `<td class="r">${[a, b].map((k) => `<div class="${FN_COL[k].sign ? sgn(FN_COL[k].sign(r)) : ""}">${FN_COL[k].v(r).replace(/ ₽( ⚠)?/, "")}</div>`).join("")}</td>`;      // без ₽ — иначе миллионы не помещаются
    $("#fnItems").innerHTML = `<thead><tr>${FN_PAIRS.map((p) => `<th class="r">${p.map((k) => `<div>${FN_SMALL[k] || FN_COL[k].t}</div>`).join("")}</th>`).join("")}</tr></thead><tbody>` +
      items.map((r) => `<tr class="fn-h"><td colspan="4">${name(r)}</td></tr><tr class="fn-v">${FN_PAIRS.map(pair(r)).join("")}</tr>`).join("") + foot + `</tbody>`;
    return;
  }
  const head = cols.map((k) => `<th class="r"${FN_COL[k].hint ? ` title="${FN_COL[k].hint}"` : ""}>${FN_COL[k].t}</th>`).join("");
  $("#fnItems").innerHTML = `<thead><tr><th>${lvl === "group" ? "Группа" : "Товар"}</th>${head}</tr></thead><tbody>` +
    items.map((r) => `<tr><td>${name(r)}</td>${cols.map((k) => cell(k, r)).join("")}</tr>`).join("") + foot + `</tbody>`;
}
[FN_PHONE, FN_NARROW].forEach((m) => m.addEventListener("change", () => { if (FN.data?.items) renderFnItems(); }));

// ---------------- себестоимость ----------------
async function loadCosts() {
  const shop = FN.shop;
  FN.costRequest?.abort();
  const request = new AbortController();
  FN.costRequest = request;
  FN.costShop = shop;
  $("#fnCosts").innerHTML = '<tbody><tr><td id="fnCostWait"></td></tr></tbody>';
  try {
    const d = await pgWait("#fnCostWait", "Загружаем себестоимость", api("/api/finance/costs", { shop }, request.signal), shopName(shop));
    if (FN.shop !== shop || request.signal.aborted) return;
    FN.costs = d.items;
    $("#fnPasteApply").disabled = false;
    renderCosts();
  } catch (err) {
    if (request.signal.aborted || FN.shop !== shop) return;
    $("#fnCosts").innerHTML = '<tbody><tr><td>Себестоимость не загрузилась. <button class="btn soft">Повторить</button></td></tr></tbody>';
    $("#fnCosts button").onclick = loadCosts;
  } finally {
    if (FN.costRequest === request) FN.costShop = null;
  }
}
function renderCosts() {
  if (!FN.costs) return;
  const q = $("#fnCostQ").value.trim().toLowerCase();
  const miss = $("#fnCostMiss").checked ? new Set(FN.data?.summary?.cogs_missing_skus || []) : null;
  const list = FN.costs.filter((c) => (!miss || miss.has(c.sku)) && (!q || [c.offer_id, c.name, String(c.sku), c.group_key].some((v) => (v || "").toLowerCase().includes(q))));
  if (!list.length) { $("#fnCosts").innerHTML = `<tbody><tr class="empty"><td>${miss ? "У всех проданных за период товаров себестоимость есть" : "Ничего не найдено"}</td></tr></tbody>`; return; }
  const by = new Map();
  list.forEach((c) => { const g = c.group_key || "без группы"; if (!by.has(g)) by.set(g, []); by.get(g).push(c); });
  const val = (c) => (FN.edited.has(c.sku) ? FN.edited.get(c.sku) : c.cost ?? "");
  $("#fnCosts").innerHTML = `<thead><tr><th>Товар</th><th class="r">Продано всего, шт</th><th class="r">Себестоимость, ₽ за шт</th><th class="r" title="Как указана в личном кабинете Озона (цены товара). Берётся, если не вписана вручную">Из ЛК Озона</th></tr></thead><tbody>` +
    [...by.entries()].map(([g, cs]) => `<tr class="gh"><td colspan="2"><b>${esc(g)}</b> <span class="muted small">${cs.length} SKU</span></td><td class="r"><input class="cg" data-g="${esc(g)}" inputmode="decimal" placeholder="всем в группе"></td><td></td></tr>` +
      cs.map((c) => `<tr><td><b>${esc(c.offer_id || c.sku)}</b> <span class="muted small">${esc(c.sku)} · ${esc(c.name || "")}</span></td><td class="r">${c.sold ? fmtN(c.sold) : "—"}</td>
        <td class="r"><input class="cc${FN.edited.has(c.sku) ? " ed" : ""}${!c.cost && !c.cabinet_cost && c.sold > 0 && !FN.edited.has(c.sku) ? " miss" : ""}" data-sku="${c.sku}" inputmode="decimal" value="${esc(val(c))}"${c.cabinet_cost ? ` placeholder="${fmtN(c.cabinet_cost)} из ЛК"` : ""}></td><td class="r">${c.cabinet_cost ? `${rub(c.cabinet_cost)}${c.cost != null ? ` <span class="muted small" title="Вписана вручную — она главнее">не берётся</span>` : ""}` : "—"}</td></tr>`).join("")).join("") + `</tbody>`;
  $("#fnCostSave").disabled = !FN.edited.size;
  $("#fnCostSave").textContent = FN.edited.size ? `Сохранить (${FN.edited.size})` : "Сохранить";
}
$("#fnCosts").addEventListener("input", (e) => {
  if (e.target.classList.contains("cc")) {
    FN.edited.set(+e.target.dataset.sku, e.target.value.trim());
    e.target.classList.add("ed");
    $("#fnCostSave").disabled = false;
    $("#fnCostSave").textContent = `Сохранить (${FN.edited.size})`;
  }
});
$("#fnCosts").addEventListener("change", (e) => {
  if (!e.target.classList.contains("cg") || !e.target.value.trim()) return;
  const g = e.target.dataset.g;
  FN.costs.filter((c) => (c.group_key || "без группы") === g).forEach((c) => FN.edited.set(c.sku, e.target.value.trim()));
  renderCosts();
});
$("#fnCostQ").addEventListener("input", renderCosts);
$("#fnCostMiss").addEventListener("change", renderCosts);
$("#fnCostSave").addEventListener("click", async () => {
  try {
    const items = [...FN.edited.entries()].map(([sku, cost]) => ({ sku, cost }));
    const shop = FN.shop, request = FN.costRequest;
    await api("/api/finance/costs/save", { shop, items });
    if (FN.shop !== shop || request !== FN.costRequest) return;
    FN.edited.clear(); FN.costs = null;
    toast("Себестоимость сохранена — прибыль пересчитывается");
    await loadFinance();
    setTimeout(() => { if (!$("#tab-finance").classList.contains("hidden")) loadFinance(); }, 4000);
  } catch (e) { toast(e.message, true); }
});
$("#fnPasteBtn").addEventListener("click", () => $("#fnPaste").classList.toggle("hidden"));
$("#fnPasteApply").addEventListener("click", () => {
  const by = new Map();
  FN.costs.forEach((c) => { by.set(String(c.offer_id || "").toLowerCase(), c); by.set(String(c.sku), c); });
  let ok = 0; const bad = [];
  $("#fnPasteText").value.split(/\r?\n/).forEach((line) => {
    if (!line.trim()) return;
    const m = line.split(/[;\t]/);
    const c = by.get(String(m[0] || "").trim().toLowerCase());
    const v = String(m[1] || "").trim().replace(/\s/g, "").replace(",", ".");
    if (c && v && !isNaN(+v)) { FN.edited.set(c.sku, v); ok++; } else bad.push(m[0]);
  });
  $("#fnPasteNote").textContent = `подставлено ${ok}` + (bad.length ? `; не найдено: ${bad.slice(0, 5).join(", ")}${bad.length > 5 ? "…" : ""}` : "") + " — проверьте и нажмите «Сохранить»";
  renderCosts();
});

// ---------------- себестоимость по поставкам ----------------
const FS = { shop: null, orders: null, edited: new Map(), limit: 15 };

async function loadSupplies() {
  const shop = FN.shop;
  if (FS.shop !== shop) Object.assign(FS, { shop, orders: null, limit: 15 }), FS.edited.clear();
  FS.request?.abort();
  const request = new AbortController();
  FS.request = request;
  try {
    const d = await pgWait(FS.orders ? null : "#fnSup", "Загружаем поставки", api("/api/finance/supplies", { shop }, request.signal), shopName(shop));
    if (FN.shop !== shop || request.signal.aborted) return;
    FS.orders = d.orders;
    renderSupplies();
  } catch (err) {
    if (request.signal.aborted || FN.shop !== shop) return;
    $("#fnSup").innerHTML = '<tbody><tr><td>Поставки не загрузились. <button class="btn soft">Повторить</button></td></tr></tbody>';
    $("#fnSup button").onclick = loadSupplies;
  }
}

function renderSupplies() {
  if (!FS.orders) return;
  const q = $("#fnSupQ").value.trim().toLowerCase();
  const list = FS.orders.map((o) => {
    const all = !q || String(o.number || o.order_id).toLowerCase().includes(q);
    return { ...o, items: all ? o.items : o.items.filter((i) => [i.offer_id, i.name, String(i.sku)].some((v) => (v || "").toLowerCase().includes(q))) };
  }).filter((o) => o.items.length);
  $("#fnSupMore").classList.toggle("hidden", list.length <= FS.limit);
  const key = (o, i) => `${o.order_id}:${i.sku}`;
  const row = (o, i) => {
    const k = key(o, i), v = FS.edited.has(k) ? FS.edited.get(k) : i.cost ?? "";
    return `<tr><td><b>${esc(i.offer_id || i.sku)}</b> <span class="muted small">${esc(i.name || "")}</span></td><td class="r">${fmtN(i.qty)}</td>
      <td class="r"><input class="cc sc${FS.edited.has(k) ? " ed" : ""}" data-k="${k}" inputmode="decimal" value="${esc(v)}" placeholder="${i.used != null ? fmtN(i.used) : "нет"}"></td></tr>`;
  };
  $("#fnSup").innerHTML = !list.length
    ? `<tbody><tr class="empty"><td>${q ? "Ничего не найдено" : "Поставок ещё нет: «Обзор → Собрать сейчас → Заявки на поставку»"}</td></tr></tbody>`
    : `<thead><tr><th>Товар</th><th class="r">Штук</th><th class="r">₽ за шт</th></tr></thead><tbody>` +
      list.slice(0, FS.limit).map((o) => `<tr class="gh"><td colspan="2"><b>${o.date ? fmtDate(o.date) : "без даты"}</b> <span class="muted small">№ ${esc(o.number || o.order_id)}${o.arrived ? "" : " · ещё в пути"}</span></td>
        <td class="r">${o.items.length > 1 ? `<input class="cg sg" data-o="${o.order_id}" inputmode="decimal" placeholder="всем">` : ""}</td></tr>` + o.items.map((i) => row(o, i)).join("")).join("") + "</tbody>";
  suppliesButton();
}

function suppliesButton() {
  $("#fnSupSave").disabled = !FS.edited.size;
  $("#fnSupSave").textContent = FS.edited.size ? `Сохранить (${FS.edited.size})` : "Сохранить";
}

$("#fnSup").addEventListener("input", (e) => {
  if (!e.target.classList.contains("sc")) return;
  FS.edited.set(e.target.dataset.k, e.target.value.trim());
  e.target.classList.add("ed");
  suppliesButton();
});
$("#fnSup").addEventListener("change", (e) => {
  if (!e.target.classList.contains("sg") || !e.target.value.trim()) return;
  const o = FS.orders.find((x) => String(x.order_id) === e.target.dataset.o);
  o.items.forEach((i) => FS.edited.set(`${o.order_id}:${i.sku}`, e.target.value.trim()));
  renderSupplies();
});
$("#fnSupQ").addEventListener("input", renderSupplies);
$("#fnSupMore").addEventListener("click", () => { FS.limit += 30; renderSupplies(); });
$("#fnSupSave").addEventListener("click", async () => {
  try {
    const items = [...FS.edited.entries()].map(([k, cost]) => { const [order_id, sku] = k.split(":"); return { order_id, sku, cost }; });
    const shop = FS.shop;
    await api("/api/finance/supplies/save", { shop, items });
    if (FN.shop !== shop) return;
    FS.edited.clear();
    toast("Цены поставок сохранены — прибыль пересчитывается");
    await Promise.all([loadSupplies(), loadFinance()]);
    setTimeout(() => { if (!$("#tab-finance").classList.contains("hidden")) loadFinance(); }, 4000);
  } catch (e) { toast(e.message, true); }
});

// ---------------- период, уровень ----------------
$("#fnPeriod").addEventListener("click", (e) => {
  const p = e.target.dataset.p;
  if (!p) return;
  const [a, b] = fnRange(p);
  $("#fnFrom").value = a; $("#fnTo").value = b;
  localStorage.setItem("fnP", p);
  loadFinance().catch((err) => toast(err.message, true));
});
$("#fnMonth").addEventListener("change", (e) => {
  const p = e.target.value;
  if (!p) return;
  const [a, b] = fnRange(p);
  $("#fnFrom").value = a; $("#fnTo").value = b;
  loadFinance().catch((err) => toast(err.message, true));
});
["#fnFrom", "#fnTo", "#fnLevel"].forEach((s) => $(s).addEventListener("change", () => loadFinance().catch((err) => toast(err.message, true))));
$("#fnShop").addEventListener("change", () => loadFinance().catch((err) => toast(err.message, true)));

// ---------------- настройки: налоги ----------------
// В базе сохраняем прежнюю пару mode + vat, включая старые настройки только с НДС.
const TAX_MODES = {
  none: "Не считать",
  income: "УСН «Доходы»",
  income_vat: "УСН «Доходы» + НДС",
  profit: "УСН «Доходы минус расходы»",
  profit_vat: "УСН «Доходы минус расходы» + НДС",
  none_vat: "Только НДС",
};

function taxMode(t) {
  return (t.mode || "none") + (t.vat > 0 ? "_vat" : "");
}

function taxValues(tr) {
  const key = $(".tm", tr).value;
  const mode = key.split("_")[0];
  function number(selector, max) {
    const value = $(selector, tr).value.trim().replace(",", ".");
    if (!/^(?:[0-9]+(?:[.][0-9]+)?|[.][0-9]+)$/.test(value) || Number(value) > max)
      throw new Error("Укажите ставку от 0 до " + max + "%");
    return Number(value);
  }
  const vat = key.endsWith("_vat") ? number(".tv", 50) : 0;
  if (key.endsWith("_vat") && !vat) throw new Error("Укажите ставку НДС больше нуля");
  return { mode, vat, base: $(".tb", tr).value, rate: mode === "none" ? 6 : number(".tr", 100),
    min_rate: mode === "profit" ? number(".tn", 100) : 1 };
}

function previewTax(tr) {
  const key = $(".tm", tr).value;
  $(".tv", tr).disabled = !key.endsWith("_vat");
  if ($(".tv", tr).disabled) $(".tv", tr).value = "";
  $(".tr", tr).disabled = key.startsWith("none");
  $(".tn", tr).disabled = !key.startsWith("profit");
  $(".tb", tr).hidden = key === "none";
  const note = $(".tax-note", tr);
  const save = $(".ts", tr);
  try {
    const t = taxValues(tr);
    const vat = 10500 * t.vat / (100 + t.vat);
    const income = 10500 - vat;
    let usn = 0;
    if (t.mode === "income") usn = income * t.rate / 100;
    if (t.mode === "profit") usn = Math.max((income - 7000) * t.rate, income * t.min_rate) / 100;
    note.textContent = key === "none" ? "" :
      `Пример с 10 500 ₽${t.mode === "profit" ? " при расходах 7 000 ₽" : ""} · НДС ${rub(vat)} · УСН ${rub(usn)} · всего ${rub(vat + usn)}`;
    save.disabled = false;
  } catch (err) {
    note.textContent = err.message;
    save.disabled = true;
  }
}

function taxRow(s, t, from, isNew) {
  const key = taxMode(t);
  const options = Object.entries(TAX_MODES).map(([k, label]) =>
    `<option value="${k}"${key === k ? " selected" : ""}>${label}</option>`).join("");
  const first = from === "" && !isNew;
  return `<tr data-code="${esc(s.code)}" data-from="${esc(from)}"${isNew ? ' data-new="1" data-dirty="1"' : ""}><td><b>${esc(s.name)}</b>
    ${first ? ((s.tax || {}).periods ? '<div class="muted small">с начала</div>' : "") : `<div class="muted small">с <input type="date" class="td" aria-label="Действует с" value="${esc(from)}"></div>`}</td>
    <td><select class="tm" aria-label="Режим">${options}</select>
      <select class="tb" aria-label="Выручка для налога"><option value="all">выручка с баллами Озона</option><option value="paid"${t.base === "paid" ? " selected" : ""}>выручка без баллов Озона</option></select><div class="tax-note muted small" aria-live="polite"></div></td>
    <td><input class="tr" aria-label="УСН, %" inputmode="decimal" value="${esc(t.rate ?? 6)}"></td>
    <td><input class="tn" aria-label="Минимальный налог, %" inputmode="decimal" value="${esc(t.min_rate ?? 1)}"></td>
    <td><input class="tv" aria-label="НДС, %" inputmode="decimal" list="taxVatRates" value="${esc(t.vat || "")}" placeholder="—"></td>
    <td><button class="btn primary sm ts">Сохранить</button>
      ${first ? '<div><span class="link small ta">+ ставки с новой даты</span></div>' : '<div><span class="link small tx">убрать</span></div>'}</td></tr>`;
}

function renderTaxes() {
  const table = $("#taxTable");
  if (!S || table.contains(document.activeElement) || table.querySelector("[data-dirty]")) return;
  const state = JSON.stringify(S.shops.map(s => [s.code, s.name, s.tax]));
  if (table.dataset.state === state) return;
  table.dataset.state = state;
  if (!S.shops.length) { table.innerHTML = '<tbody><tr><td>Нет магазинов</td></tr></tbody>'; return; }
  table.innerHTML = `<thead><tr><th>Магазин</th><th>Система налогообложения</th><th>УСН, %</th><th>Мин. налог, %</th><th>НДС, %</th><th></th></tr></thead><tbody>` +
    S.shops.map(s => taxRow(s, s.tax || {}, "") + ((s.tax || {}).periods || []).map(p => taxRow(s, p, p.from)).join("")).join("") + "</tbody>";
  $$("tr[data-code]", table).forEach(previewTax);
}

async function saveTax(code, tax, message) {
  await api("/api/shop/tax", { code, tax });
  toast(message);
  await refresh();
  $$("#taxTable tr").forEach(r => { delete r.dataset.dirty; });
  delete $("#taxTable").dataset.state;
  document.activeElement?.blur();
  renderTaxes();
}

$("#taxTable").addEventListener("input", e => {
  const tr = e.target.closest("tr");
  tr.dataset.dirty = "1";
  if (e.target.matches(".tm") && !tr.dataset.rateEdited) {
    const shopTax = S.shops.find(s => s.code === tr.dataset.code)?.tax || {};
    const saved = (shopTax.periods || []).find(p => p.from === tr.dataset.from) || shopTax;
    const mode = e.target.value.split("_")[0];
    $(".tr", tr).value = saved?.mode === mode ? saved.rate : mode === "profit" ? 15 : 6;
  }
  if (e.target.matches(".tr")) tr.dataset.rateEdited = "1";
  previewTax(tr);
});
$("#taxTable").addEventListener("click", async e => {
  const tr = e.target.closest("tr");
  if (e.target.matches(".ta")) {                 // новая строка — копия последних ставок этого магазина
    const shop = S.shops.find(s => s.code === tr.dataset.code), periods = shop.tax?.periods || [];
    const rows = $$(`#taxTable tr[data-code="${CSS.escape(shop.code)}"]`);
    if (rows.some(r => r.dataset.new)) return;
    rows.at(-1).insertAdjacentHTML("afterend", taxRow(shop, periods.at(-1) || shop.tax || {}, "", true));
    previewTax(rows.at(-1).nextElementSibling);
    return;
  }
  if (e.target.matches(".tx")) {
    if (tr.dataset.new) { tr.remove(); return; }
    try { await saveTax(tr.dataset.code, { delete: tr.dataset.from }, "Ставки убраны — прибыль пересчитывается"); }
    catch (err) { toast(err.message, true); }
    return;
  }
  if (!e.target.matches(".ts")) return;
  try {
    const tax = taxValues(tr);
    const date = $(".td", tr);
    if (date) {
      if (!date.value) throw new Error("Укажите, с какого дня действуют ставки");
      tax.from = date.value;
      tax.was = tr.dataset.from;
    }
    $$("input, select, button", tr).forEach(el => { el.disabled = true; });
    await saveTax(tr.dataset.code, tax, "Налог сохранён — прибыль пересчитывается");
  } catch (err) {
    toast(err.message, true);
    $$("input, select, button", tr).forEach(el => { el.disabled = false; });
    previewTax(tr);
  }
});
