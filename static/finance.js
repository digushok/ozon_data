"use strict";
// Вкладка «Финансы» (прибыль, по группам и товарам, себестоимость) и «Настройки → Налоги».

const FN = { shop: null, data: null, costs: null, edited: new Map() };
const rub = (v) => (v == null ? "—" : Math.round(v).toLocaleString("ru-RU") + " ₽");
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
async function loadFinance() {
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
  FN.data = null;
  for (const id of ["#fnLoaded", "#fnKpi", "#fnItems", "#fnPL"]) $(id).textContent = "";
  reportStatus("#fnStatus");
  if (!code) { $("#fnPL").textContent = "Нет магазинов"; return; }
  if (!$("#fnFrom").value && !$("#fnTo").value) {
    [$("#fnFrom").value, $("#fnTo").value] = fnRange(localStorage.getItem("fnP") || "30");
  }
  const from = $("#fnFrom").value, to = $("#fnTo").value;
  fnMonthOptions(FN.loadedFrom?.[code]);
  $$("#fnPeriod [data-p]").forEach(b => b.classList.toggle("on", fnRange(b.dataset.p).join() === [from, to].join()));
  if (!FN.costs && FN.costShop !== code) loadCosts();
  if (!from || !to || from > to) {
    $("#fnPL").textContent = "Укажите период, в котором начало не позже конца.";
    return;
  }
  const caption = shopName(code) + " · " + fmtDate(from) + " – " + fmtDate(to);
  reportStatus("#fnStatus", "Загружаем финансы · " + caption);
  await new Promise(resolve => setTimeout(resolve, 75));
  if (seq !== financeSeq) return;
  financeRequest = new AbortController();
  let d;
  try {
    d = await api("/api/finance", { shop: code, from, to, level: $("#fnLevel").value }, financeRequest.signal);
  } catch (err) {
    if (seq !== financeSeq) return;
    reportStatus("#fnStatus");
    $("#fnPL").textContent = "Не удалось загрузить отчёт. " + err.message;
    throw err;
  }
  if (seq !== financeSeq) return;
  reportStatus("#fnStatus");
  if (d.waiting || d.notice) {
    if (d.waiting) reportStatus("#fnStatus", caption + " · " + d.waiting, d.done, d.total);
    else $("#fnPL").textContent = d.notice;
    if (d.waiting) {
      const retry = () => {
        if (seq !== financeSeq) return;
        if (document.hidden) { setTimeout(retry, 4000); return; }
        if ($("#fnFrom").getClientRects().length) loadFinance().catch(err => toast(err.message, true));
      };
      setTimeout(retry, 4000);
    }
    return;
  }
  FN.loadedFrom ??= {};
  FN.loadedFrom[code] = d.summary.loaded_from;
  FN.data = d;
  renderFinance();
}

function renderFinance() {
  const s = FN.data.summary, t = s.tax_settings;
  fnMonthOptions(s.loaded_from);
  $("#fnLoaded").textContent = s.loaded_from ? `начисления загружены с ${fmtDate(s.loaded_from)} по ${fmtDate(s.loaded_to)}` : "";
  if (FN.data.missing) $("#fnLoaded").textContent += " · Дней без загрузки за период — " + FN.data.missing;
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
    ["Чистая прибыль", rub(s.net), s.margin == null ? "" : `рентабельность ${fmtN(s.margin, 1)}%`],
  ].map(([a, b, c]) => `<div class="kpi"><span>${a}</span><b class="${sgn(b === rub(s.net) ? s.net : 0)}">${b}</b><small>${c}</small></div>`).join("");
  const taxName = t.mode === "income" ? `Налог ${fmtN(t.rate, 1)}% от выручки` : t.mode === "profit" ? `Налог ${fmtN(t.rate, 1)}% от прибыли (не меньше ${fmtN(t.min_rate, 1)}% от выручки)` : "Налог — не задан (Настройки → Налоги)";
  const row = (title, v, cls = "", note = "") => `<tr class="${cls}"><td>${title}${note ? `<div class="muted small">${note}</div>` : ""}</td><td class="r ${sgn(v)}">${rub(v)}</td><td class="r muted small">${rev && v != null ? fmtN(v / rev * 100, 1) + "%" : ""}</td></tr>`;
  let h = s.lines.map((l) => row(l.title, l.amount, l.key === "revenue" ? "b" : "")).join("");
  h += row("Перечислил Озон итого", s.payout, "sum");
  if (!s.ads_in_accruals) h += row("Реклама из рекламного кабинета", -s.perf_ads, "", "Озон не списывал рекламу с баланса продавца — берём расход из рекламного кабинета");
  h += row("Себестоимость", -s.cogs, "", s.cogs_missing_qty ? `<span class="warn-t">не задана у ${fmtN(s.cogs_missing_qty)} шт — заполните таблицу ниже</span>` : "");
  if (s.vat) h += row(`НДС ${fmtN(t.vat, 0)}%`, -s.vat);
  h += row(taxName, -s.tax);
  h += row("Чистая прибыль", s.net, "sum big");
  $("#fnPL").innerHTML = `<table class="grid pl-t"><tbody>${h}</tbody></table>` +
    (Math.abs(s.no_sku) >= 1 ? `<p class="muted small">Из них без привязки к товару (подписки, реклама и услуги по магазину): ${rub(s.no_sku)}.</p>` : "");
  renderFnItems();
}

function renderFnItems() {
  const items = FN.data.items, lvl = $("#fnLevel").value;
  if (!items.length) { $("#fnItems").innerHTML = `<tbody><tr class="empty"><td>Нет начислений по товарам за период</td></tr></tbody>`; return; }
  $("#fnItems").innerHTML = `<thead><tr><th>${lvl === "group" ? "Группа" : "Товар"}</th><th class="r">Продано, шт</th><th class="r">Продажи</th><th class="r">Комиссия</th><th class="r">Логистика</th><th class="r">Услуги</th><th class="r">Реклама</th><th class="r">Себестоимость</th><th class="r">НДС и налог</th><th class="r">Прибыль</th><th class="r">Рентаб.</th></tr></thead><tbody>` +
    items.map((r) => `<tr><td>${lvl === "group" ? esc(r.item) + ` <span class="muted small">${r.skus} SKU</span>` : `<b>${esc(r.offer_id || r.item)}</b><div class="muted small">${esc(r.item)} · ${esc(r.name || "")}</div>`}</td>
      <td class="r">${fmtN(r.qty)}</td><td class="r">${rub(r.revenue)}</td><td class="r">${rub(r.commission)}</td><td class="r">${rub(r.logistics)}</td><td class="r">${rub(r.services)}</td>
      <td class="r">${rub(-(r.ads || 0))}</td><td class="r">${r.miss ? `<span class="warn-t" title="Не задана себестоимость у ${fmtN(r.miss)} шт">${rub(-r.cogs)} ⚠</span>` : rub(-r.cogs)}</td>
      <td class="r">${rub(-(r.vat + r.tax))}</td><td class="r ${sgn(r.profit)}"><b>${rub(r.profit)}</b></td><td class="r ${sgn(r.margin)}">${r.margin == null ? "—" : fmtN(r.margin, 1) + "%"}</td></tr>`).join("") + `</tbody>`;
}

// ---------------- себестоимость ----------------
async function loadCosts() {
  const shop = FN.shop;
  FN.costRequest?.abort();
  const request = new AbortController();
  FN.costRequest = request;
  FN.costShop = shop;
  $("#fnCosts").innerHTML = "<tbody><tr><td>Загружаем себестоимость…</td></tr></tbody>";
  try {
    const d = await api("/api/finance/costs", { shop }, request.signal);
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
  const list = FN.costs.filter((c) => !q || [c.offer_id, c.name, String(c.sku), c.group_key].some((v) => (v || "").toLowerCase().includes(q)));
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
const TAX_MODES = { none: "Не считать", income: "УСН «доходы» — % от выручки", profit: "УСН «доходы минус расходы» — % от прибыли" };
function renderTaxes() {
  if (!S || document.activeElement?.closest("#taxTable")) return;
  if (!S.shops.length) { $("#taxTable").innerHTML = `<tbody><tr class="empty"><td>Нет магазинов</td></tr></tbody>`; return; }
  $("#taxTable").innerHTML = `<thead><tr><th>Магазин</th><th>Налог</th><th class="r">Ставка, %</th><th class="r">Мин. налог, % выручки</th><th class="r">НДС, %</th><th></th></tr></thead><tbody>` +
    S.shops.map((s) => {
      const t = s.tax || {};
      return `<tr data-code="${esc(s.code)}"><td><b>${esc(s.name)}</b></td>
        <td><select class="tm">${Object.entries(TAX_MODES).map(([k, v]) => `<option value="${k}"${t.mode === k ? " selected" : ""}>${v}</option>`).join("")}</select></td>
        <td><input class="tr" inputmode="decimal" value="${esc(t.rate ?? 6)}"></td>
        <td><input class="tn" inputmode="decimal" value="${esc(t.min_rate ?? 1)}" ${t.mode === "profit" ? "" : "disabled"}></td>
        <td><input class="tv" inputmode="decimal" value="${esc(t.vat ?? 0)}" placeholder="0"></td>
        <td><button class="btn primary sm ts">Сохранить</button></td></tr>`;
    }).join("") + `</tbody>`;
}
$("#taxTable").addEventListener("change", (e) => {
  if (e.target.classList.contains("tm")) e.target.closest("tr").querySelector(".tn").disabled = e.target.value !== "profit";
});
$("#taxTable").addEventListener("click", async (e) => {
  if (!e.target.classList.contains("ts")) return;
  const tr = e.target.closest("tr");
  const num = (c) => tr.querySelector(c).value.replace(",", ".").trim();
  try {
    await api("/api/shop/tax", { code: tr.dataset.code, tax: { mode: tr.querySelector(".tm").value, rate: num(".tr"), min_rate: num(".tn"), vat: num(".tv") } });
    e.target.blur();
    toast("Налог сохранён — прибыль пересчитывается");
    refresh();
  } catch (err) { toast(err.message, true); }
});
