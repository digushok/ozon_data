"use strict";
// Статистика Ozon — интерфейс (одна страница, без библиотек).

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
let S = null;            // последнее состояние с сервера
let TABLES = [];
let editing = null;      // код магазина в форме

// ---------------- готовые ответы ----------------
// Расчёты, посчитанные заранее, лежат в памяти страницы: вкладка открывается без ожидания. Сбрасываются, когда
// что-то сохранили, в базе появились новые данные или прошло 5 минут.
const CACHED = /^\/api\/(analytics(\/meta|\/overview)?|finance(\/costs)?|events|discount|groups|tables|competitors)$/;
const PASSIVE = /^\/api\/(state|progress|slots|log|runs|run|probe\/results|alerts(\/dismiss)?|backup\/info|backup\/status|coverage|exports|export\/fresh\/status|preview|yesterday)$/;
const READY = new Map();

async function api(path, body, signal) {
  if (CACHED.test(path)) return cachedApi(path, body, signal);
  if (PASSIVE.test(path)) return send(path, body, signal);
  READY.clear();                                  // сохранение или запуск: старые расчёты не годятся
  try { return await send(path, body, signal); } finally { READY.clear(); }
}

async function cachedApi(path, body, signal) {
  const key = path + JSON.stringify(body || {});
  let hit = READY.get(key);
  if (!hit || Date.now() - hit.at > 300e3) {
    // общий запрос без signal: отмена одним получателем не должна отменять расчёт для другого
    hit = { at: Date.now(), res: sendAgain(path, body) };
    READY.set(key, hit);
    if (READY.size > 60) READY.delete(READY.keys().next().value);
    const mine = hit, forget = () => { if (READY.get(key) === mine) READY.delete(key); };
    hit.res.then((d) => { if (d.waiting || d.updating) forget(); }, forget);
  }
  const d = await hit.res;
  signal?.throwIfAborted();
  return structuredClone(d);
}

// тот же ответ под вторым запросом: вкладка после первой загрузки спрашивает уже с выбранными фильтрами
function alsoReady(path, body, same) {
  const hit = READY.get(path + JSON.stringify(body));
  if (hit) READY.set(path + JSON.stringify(same), hit);
}

async function send(path, body, signal) {
  const r = await fetch(path, { signal, method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  const d = await r.json().catch(() => { throw lost("Сервер не ответил"); });
  if (!r.ok || d.error) throw new Error(d.error || ("Ошибка " + r.status));
  return d;
}

const lost = (text) => Object.assign(new Error(text), { lost: true });

// Связь оборвалась (телефон заснул, сменилась сеть, сервер перезапускается): расчёт только читает данные,
// поэтому запрос можно повторить. Ошибка, которую прислал сам сервер, не повторяется.
async function sendAgain(path, body) {
  for (const pause of [1000, 3000, 6000]) {
    try { return await send(path, body); } catch (err) {
      if (!(err instanceof TypeError || err.lost)) throw err;
      await new Promise((r) => setTimeout(r, pause));
    }
  }
  try { return await send(path, body); } catch (err) {
    throw err instanceof TypeError ? new Error("Нет связи с сервером. Проверьте интернет и Tailscale.") : err;
  }
}

// ===== Единая шкала прогресса — одинаковая во всех программах Ozon (стили .pg в style.css) =====
// pgHtml({title, text, pct, elapsed, left, note, state, flat, stop}): pct — 0…100 или null (неизвестно: бегущая полоса);
// elapsed/left — секунды; state — "ok" | "err"; note — строка под полосой вместо «прошло…»; stop — HTML ссылки «Остановить».
const pgClock = (s) => { s = Math.max(0, Math.round(s || 0)); const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = s % 60; return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0"); };
const pgEsc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
function pgHtml(o) {
  const known = o.pct != null && o.pct > 0 || o.state === "ok";
  const pct = o.state === "ok" ? 100 : Math.max(0, Math.min(100, o.pct || 0));
  const t = o.note != null ? o.note : o.elapsed == null ? "" : o.state === "ok" ? "заняло " + pgClock(o.elapsed)
    : "прошло " + pgClock(o.elapsed) + (o.state === "err" ? "" : o.left != null && known ? " · осталось ~" + pgClock(o.left) : known && o.elapsed > 3 && pct >= 3 ? " · осталось ~" + pgClock(o.elapsed * (100 - pct) / pct) : "");   // ошибка — без «осталось»
  return `<div class="pg${o.flat ? " flat" : ""}${o.state ? " " + o.state : ""}" role="progressbar" aria-valuemin="0" aria-valuemax="100"${known ? ` aria-valuenow="${Math.floor(pct)}"` : ""}>
    <div class="pg-h"><b>${pgEsc(o.title || "Работаю")}</b><span>${pgEsc(o.text || "")}</span>${known ? `<b class="pg-pct">${Math.floor(pct)}%</b>` : ""}${o.stop || ""}</div>
    <div class="pg-bar${known ? "" : " indet"}"><i style="width:${known ? Math.max(1.5, pct).toFixed(1) : 34}%"></i></div>${t ? `<div class="pg-t">${pgEsc(t)}</div>` : ""}</div>`;
}
// pgWait(el, title, promise, text): ожидание одного ответа без счёта. Шкала появляется через 0,4 с (быстрый ответ — без мигания),
// «прошло» идёт каждую секунду. Возвращает результат promise; содержимое el после — забота вызывающего.
async function pgWait(el, title, promise, text) {
  const el0 = typeof el === "string" ? document.querySelector(el) : el;
  const t0 = Date.now();
  const draw = () => {
    if (!el0) return;
    const h = pgHtml({ title, text, pct: null, elapsed: (Date.now() - t0) / 1000, flat: true });
    el0.innerHTML = el0.tagName === "TABLE" ? `<tbody><tr><td>${h}</td></tr></tbody>` : h;      // в таблице — строкой
  };
  const show = setTimeout(draw, 400), tick = setInterval(() => { if (Date.now() - t0 > 400) draw(); }, 1000);
  try { return await promise; } finally { clearTimeout(show); clearInterval(tick); }
}
// ===== конец единой шкалы =====
// Строка загрузки раздела (Финансы, Скидка, Аналитика): reportStatus(id, «Что · подробности», сделано, всего).
// Без всего — бегущая полоса и «прошло»; с ним — проценты и «осталось ~». Пустой текст — убрать.
const RS = {};
function reportStatus(id, message, done, total) {
  const box = $(id);
  if (!box) return;
  clearInterval((RS[id] || {}).tick);
  if (!message) { box.hidden = true; box.replaceChildren(); delete RS[id]; return; }
  const st = RS[id] && RS[id].message.split(" · ")[0] === message.split(" · ")[0] ? RS[id] : { t0: Date.now() };
  Object.assign(st, { message, done, total });
  RS[id] = st;
  const draw = () => {
    const [title, ...rest] = st.message.split(" · ");
    box.innerHTML = pgHtml({ flat: true, title, text: rest.join(" · "), pct: st.total > 0 ? 100 * st.done / st.total : null,
      elapsed: (Date.now() - st.t0) / 1000 });
  };
  box.hidden = false;
  draw();
  // текст ошибки, записанный поверх шкалы, не затирается: шкалы в блоке нет — часы останавливаются
  st.tick = setInterval(() => (box.isConnected && !box.hidden && box.querySelector(".pg") ? draw() : clearInterval(st.tick)), 1000);
}

function toast(msg, err) {
  const t = document.createElement("div");
  t.className = "toast" + (err ? " err" : "");
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), err ? 6000 : 3000);
}

const shopSel = () => $("#shopSel").value;
// магазин везде показываем по названию; код (M1, M2…) — только внутренний ключ в базе
const shopName = (code) => ((S && S.shops.find((s) => s.code === code)) || {}).name || (S && S.shop_names && S.shop_names[code]) || "удалённый магазин";
const shopNames = (codes) => String(codes || "").split(",").filter(Boolean).map((c) => shopName(c.trim())).join(", ");
const fmtTime = (iso) => {
  if (!iso) return "—";
  const d = new Date(iso);
  return isNaN(d) ? iso : d.toLocaleString("ru-RU", { timeZone: "Europe/Moscow", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
};
const STATUS = {
  ok: ["ok", "собрано"], partial: ["warn", "частично"], error: ["err", "ошибка"], failed: ["err", "ошибка"],
  running: ["run", "идёт"], interrupted: ["warn", "прерван"], stopped: ["warn", "остановлен"], missed: ["err", "пропуск"], skipped: ["plain", "пропущено"],
  no_access: ["warn", "нет доступа"], not_configured: ["plain", "не настроено"],
};
const chip = (st) => { const [c, t] = STATUS[st] || ["plain", st || "—"]; return `<span class="chip ${c}">${esc(t)}</span>`; };
const CAPS = [
  ["seller", "Seller API"], ["premium", "Premium"], ["premium_plus", "Premium Plus"], ["premium_pro", "Premium Pro"],
  ["analytics_full", "Полная аналитика"], ["reviews", "Отзывы"], ["questions", "Вопросы"], ["ads", "Реклама"], ["ads_cpc", "Оплата за клик"],
  ["ads_cpo", "Оплата за заказ"], ["ads_banner", "Баннеры"], ["wb_public", "Карточки WB"], ["ozon_public", "Карточки Ozon"],
];
const COLLECTOR_TITLES = { price_details: "Цена покупателя", postings: "Заказы", ads_campaigns: "Реклама: кампании", ads_cpc_sku: "Реклама: оплата за клик", ads_cpo: "Реклама: оплата за заказ", stocks_cluster: "Остатки по кластерам", local_sale: "Локальность продаж", ozon_actions: "Акции Озона", seller_rating: "Рейтинг продавца", content_rating: "Контент-рейтинг", competitors_ozon: "Цены конкурентов Ozon", competitors_wb: "Цены конкурентов WB", reviews: "Отзывы на товары", questions: "Вопросы покупателей", pricing_strategy: "Стратегии цен Озона" };
const GROUP_TITLES = { all: "Всё", products: "Товары и SKU", prices: "Цены и индекс цен", analytics: "Аналитика продаж", ads: "Реклама", orders: "Заказы", finance: "Финансы (начисления)", stocks: "Остатки и локальность", actions: "Акции Озона", rating: "Рейтинг продавца и карточек", competitors: "Конкуренты WB и Ozon", reviews: "Отзывы и вопросы покупателей (подписка «Управление отзывами» / Premium Pro / Premium Plus)" };

// ---------------- вкладки ----------------
$$(".tabs button[data-tab], .mnav button").forEach((b) => b.addEventListener("click", () => { openMenu(false); moreMenu(false); showTab(b.dataset.tab); }));
// редкие разделы — в меню «Ещё» (на компьютере)
function moreMenu(open) {
  $("#tabMoreMenu").classList.toggle("hidden", !open);
  $("#tabMoreBtn").setAttribute("aria-expanded", open ? "true" : "false");
}
$("#tabMoreBtn").addEventListener("click", (e) => { e.stopPropagation(); moreMenu($("#tabMoreMenu").classList.contains("hidden")); });
document.addEventListener("click", (e) => { if (!e.target.closest("#tabMore")) moreMenu(false); });
// телефон: разделы — в меню под кнопкой ☰
function openMenu(open) {
  $("#mnav").classList.toggle("hidden", !open);
  $("#burger").classList.toggle("on", open);
  $("#burger").setAttribute("aria-expanded", open ? "true" : "false");
}
$("#burger").addEventListener("click", (e) => { e.stopPropagation(); openMenu($("#mnav").classList.contains("hidden")); });
document.addEventListener("click", (e) => { if (!e.target.closest("#mnav")) openMenu(false); });
function showTab(name) {
  $$(".tabs button[data-tab], .mnav button").forEach((b) => b.classList.toggle("on", b.dataset.tab === name));
  const extra = $(`#tabMoreMenu button[data-tab="${name}"]`);
  $("#tabMoreBtn").classList.toggle("on", !!extra);
  $("#tabMoreBtn").textContent = (extra ? extra.textContent : "Ещё") + " ▾";
  $("#curTab").textContent = ($(`.tabs button[data-tab="${name}"]`) || {}).textContent || "";
  window.scrollTo(0, 0);
  let yesterday = null;
  if (name === "overview" && S) {
    yesterday = loadYesterday();
    if (slotData) renderSlots(slotData);
    loadSlots();
  }
  $$(".tab").forEach((t) => t.classList.toggle("hidden", t.id !== "tab-" + name));
  localStorage.setItem("tab", name);
  const tab = loadTab(name);
  return yesterday || tab;
}

// Загрузка вкладки. Если сервер ещё запускается или был занят и вкладка не загрузилась, она
// перезагружается сама при следующем опросе (раньше оставалась пустой, пока не переключишь вкладку).
const LOADERS = { analytics: () => loadAnalytics(), data: () => loadData(), groups: () => loadGroups(),
                  journal: () => loadJournal(), settings: () => loadProbe(),
                  events: () => loadEvents(), discount: () => loadDiscount(), finance: () => loadFinance() };
const TAB = { run: 0, name: null, failed: false, busy: false };
async function loadTab(name) {
  const run = ++TAB.run;
  TAB.name = name; TAB.failed = false; TAB.busy = false;
  const fn = LOADERS[name];
  if (!fn) return;
  if (!S) { TAB.failed = true; return; }       // состояния сервера ещё нет — загрузим, как только появится
  TAB.busy = true;
  try { await fn(); }
  catch (e) {
    if (TAB.run === run) TAB.failed = true;
    console.warn("Вкладка", name, "не загрузилась:", e.message);
  } finally { if (TAB.run === run) TAB.busy = false; }
}

// ---------------- расчёт заранее ----------------
// Открытая вкладка считается первой, затем по очереди остальные: сначала «Аналитика», потом «Финансы».
// По очереди, а не разом: сервер считает в одном процессе, и одновременные расчёты задерживали бы первый.
const AHEAD = ["analytics", "finance", "overview", "events", "discount", "groups", "data"];
let aheadRun = 0;
async function loadAhead(first) {
  const run = ++aheadRun;
  try { await first; } catch (e) { /* ошибка уже показана на самой вкладке */ }
  for (const name of AHEAD) {
    if (run !== aheadRun || !S || !S.shops.length) return;
    if (name === TAB.name) continue;              // открытая вкладка грузится сама
    try { await (name === "overview" ? loadYesterday() : LOADERS[name]()); }
    catch (e) { console.warn("Заранее не посчиталась вкладка", name, e.message); }
  }
}

// в базе появились новые данные — старые расчёты выбрасываем и, когда запись закончилась, считаем снова
const STAMP = { last: null, stale: false };
function checkStamp() {
  const changed = STAMP.last !== null && S.data_stamp !== STAMP.last;
  STAMP.last = S.data_stamp;
  if (changed) { READY.clear(); STAMP.stale = true; }
  else if (STAMP.stale && !S.busy) { STAMP.stale = false; loadAhead(); }
}

// ---------------- состояние ----------------
async function refresh() {
  try {
    S = await api("/api/state", null, AbortSignal.timeout?.(30000));   // зависший запрос не останавливает обновление страницы
  } catch (e) { return; }
  const sel = $("#shopSel");
  const cur = sel.options.length ? sel.value : localStorage.getItem("shop") || "";
  sel.innerHTML = `<option value="">Все магазины</option>` + S.shops.map((s) => `<option value="${esc(s.code)}">${esc(s.name)}</option>`).join("");
  sel.value = S.shops.some((s) => s.code === cur) ? cur : "";
  $("#noShops").classList.toggle("hidden", S.shops.length > 0);
  const cw = $("#collectWhat");
  if (!cw.options.length) cw.innerHTML = ["all", ...S.groups].map((g) => `<option value="${g}">${esc(GROUP_TITLES[g] || g)}</option>`).join("");
  const wasBusy = refresh.busy;
  refresh.busy = S.busy;
  if (wasBusy && !S.busy) { READY.clear(); STAMP.stale = true; loadYesterday(true); } else renderYesterday();
  renderOverview();
  renderFoot();
  renderShops();
  renderSettings();
}

// ---------------- шкала сбора и проверки доступа ----------------
// Проценты считает сервер: шаги — по времени прошлых сборов магазина, внутри долгого шага — по дням и окнам,
// которые уже загружены. Страница спрашивает раз в 1,5 с, пока идёт сбор или проверка.
const PROG = { data: null, timer: null };
const clock = (s) => { s = Math.max(0, Math.round(s || 0)); const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = s % 60; return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0"); };
function pbar(pct) { return `<div class="pg-bar"><i style="width:${Math.max(1.5, Math.min(100, pct)).toFixed(1)}%"></i></div>`; }
function pollProgress() {
  if (PROG.timer) return;
  const tick = async () => {
    if (PROG.loading || document.hidden) return;
    PROG.loading = true;
    try { PROG.data = await api("/api/progress"); } catch (e) { return; }
    finally { PROG.loading = false; }
    renderProgress();
    const d = PROG.data;
    if (!Object.keys(d.collect || {}).length && !Object.keys(d.probe || {}).length && !(d.busy_shops || []).length) {
      clearInterval(PROG.timer); PROG.timer = null; PROG.data = null;
      refresh();
    }
  };
  PROG.timer = setInterval(tick, 1500);
  tick();
}
function renderProgress() {
  const d = PROG.data || {};
  const col = Object.entries(d.collect || {});
  if (col.length) {
    const many = {};          // у магазина может идти несколько сборов сразу — тогда в заголовке «что собирается»
    col.forEach(([, p]) => { many[p.shop] = (many[p.shop] || 0) + 1; });
    $("#runNow").innerHTML = col.map(([key, p]) => {
      const code = p.shop || key.split("#")[0];
      const what = p.what && (p.what !== "all" || many[code] > 1) ? ` <span class="muted">· ${esc(GROUP_TITLES[p.what] || p.what.split(",").map((w) => COLLECTOR_TITLES[w] || w).join(", "))}</span>` : "";
      const step = p.phase === "finish" ? esc(p.step) : `<span title="${esc((p.running || []).join(", "))}">${esc(p.step)}</span>${p.n ? ` <span class="muted">(блоков готово ${p.i} из ${p.n})</span>` : ""}`;
      const left = p.left != null ? ` · осталось ~${clock(p.left)}${p.known ? "" : " (оценка: этот шаг ещё не собирался)"}` : "";
      const stopping = (d.stopping || []).includes(p.run_id);
      const stop = p.run_id == null ? "" : stopping ? `<span class="pg-x">останавливаю…</span>` : `<span class="pg-x prog-stop" data-run="${p.run_id}" title="Прервать этот сбор. Записанные данные сохранятся. Пересчёт продолжится при следующем сборе">Остановить</span>`;
      return `<div class="pg"><div class="pg-h"><b>${esc(shopName(code))}${what}</b><span>${stopping ? "Останавливаю сбор…" : step}</span><b class="pg-pct" title="Доля общего времени сбора с учётом оставшихся расчётов">${Math.floor(p.pct)}%</b>${stop}</div>
        ${pbar(p.pct)}
        <div class="pg-t">${p.detail ? esc(p.detail) + " · " : ""}прошло ${clock(p.elapsed)}${left}${p.requests != null ? ` · запросов за весь сбор ${p.requests.toLocaleString("ru-RU")}` : ""}${p.slow ? " · шаг идёт дольше обычного" : ""}</div></div>`;
    }).join("");
  } else if (!S.busy) $("#runNow").innerHTML = "";
  const pr = Object.entries(d.probe || {});
  const pb = $("#probeProg");
  if (pb) pb.innerHTML = pr.map(([code, p]) => { const pct = 100 * p.done / Math.max(p.total, 1); return `<div class="pg"><div class="pg-h"><b>Проверка доступа: ${esc(shopName(code))}</b><span>${esc(p.text || "")}</span><b class="pg-pct">${Math.floor(pct)}%</b></div>${pbar(pct)}<div class="pg-t">проверено методов: ${p.done} из ${p.total} · прошло ${clock(p.elapsed)}</div></div>`; }).join("");
}

// ---------------- обзор: вчера против того же дня неделей раньше ----------------
let YD = null, YD_AT = 0;
async function loadYesterday(force) {
  if (!force && YD && Date.now() - YD_AT < 300e3) return renderYesterday();
  try { YD = await api("/api/yesterday", {}); YD_AT = Date.now(); } catch (e) { return; }
  renderYesterday();
}
function renderYesterday() {
  if (!YD || !S) return;
  const code = shopSel();
  const list = S.shops.filter((s) => !code || s.code === code);
  const d = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("ru-RU", { weekday: "short", day: "numeric", month: "long" });
  $("#ydTitle").textContent = "Вчера, " + d(YD.date);
  $("#ydSub").textContent = "Стрелка — к тому же дню неделей раньше (" + d(YD.prev_date) + ")";
  const rub = (v) => v == null ? "—" : Math.round(v).toLocaleString("ru-RU") + " ₽";
  const int = (v) => v == null ? "—" : Math.round(v).toLocaleString("ru-RU");
  const pct = (v) => v == null ? "—" : v.toLocaleString("ru-RU", { maximumFractionDigits: 1 }) + " %";
  // good: в какую сторону изменение хорошее (+1 — рост, -1 — снижение, 0 — нейтрально)
  const delta = (a, b, good, pp) => {
    if (a == null || b == null) return "";
    const diff = pp ? a - b : b ? (a - b) / Math.abs(b) * 100 : null;
    if (diff == null) return "";
    if (Math.abs(diff) < 0.05) return `<em class="dl">= неделю назад</em>`;
    const cls = good === 0 ? "" : (diff > 0) === (good > 0) ? "up" : "down";
    return `<em class="dl ${cls}">${diff > 0 ? "▲" : "▼"} ${Math.abs(diff).toLocaleString("ru-RU", { maximumFractionDigits: 1 })}${pp ? " п.п." : " %"}</em>`;
  };
  const html = list.map((s) => {
    const a = YD.cur[s.code], b = YD.prev[s.code] || {};
    if (!a) return `<div class="yd-shop"><b class="yd-n">${esc(s.name)}</b><span class="muted small">За этот день данных пока нет — появятся после ежедневного сбора.</span></div>`;
    const bs = (x) => x.buyer_share == null ? null : x.buyer_share * 100;
    const k = (t, v, dl, hint) => `<div class="yd-k" title="${esc(hint || "")}"><span>${t}</span><b>${v}</b>${dl}</div>`;
    return `<div class="yd-shop"><b class="yd-n">${esc(s.name)}</b><div class="yd-ks">` +
      k("Заказы", int(a.orders_qty) + " шт", delta(a.orders_qty, b.orders_qty, 1), a.orders_src === "analytics" ? "по аналитике продаж" : "по отправлениям выбранных схем, без отмен") +
      k("Выручка", rub(a.orders_sum), delta(a.orders_sum, b.orders_sum, 1), "Заказано на сумму по ценам продавца") +
      k("ДРР", pct(a.drr), delta(a.drr, b.drr, -1, true), "Реклама " + rub(a.ads_expense) + " / выручка") +
      k("Покупатель платит", pct(bs(a)), delta(bs(a), bs(b), 0, true), "Сколько заплатили покупатели от цены продавца (по заказам; если Озон не указал — по снимкам цены Premium Pro). Меньше — больше скидка за счёт Озона") +
      `</div></div>`;
  }).join("");
  $("#ydBox").innerHTML = html || `<span class="muted small">Магазинов нет.</span>`;
}

function renderOverview() {
  const sc = S.scheduler || {};
  const st = S.settings;
  $("#schedSub").textContent = st.paused ? "Расписание на паузе — собирается только кнопкой" :
    `Цены — каждые ${st.price_every_hours} ч, ${st.refresh_every_hours ? `остальное — каждые ${st.refresh_every_hours} ч, полный сбор` : "остальное"} — ежедневно в ${st.daily_at} (МСК). Следующие: цены ${(sc.next || {}).prices?.slice(11) || "—"}, ${st.refresh_every_hours ? `остальное ${(sc.next || {}).refresh?.slice(11) || "—"}, ` : ""}ежедневный ${(sc.next || {}).daily?.replace("T", " ") || "—"}`;
  const cur = S.current || {};
  const act = Object.entries(cur.active || {});
  const what = act.length ? act.map(([s, cs]) => esc(shopName(s.split("#")[0])) + " / " + [].concat(cs).map((c) => esc(COLLECTOR_TITLES[c] || GROUP_TITLES[c] || c)).join(", ")).join(" · ")
    : cur.shop ? esc(shopName(cur.shop)) + " / " + esc(cur.collector || "") : "";
  if (S.busy && PROG.data && Object.keys(PROG.data.collect || {}).length) renderProgress();
  else $("#runNow").innerHTML = S.busy ? `${chip("running")} Идёт сбор${what ? ": " + what : ""}` : (S.probe_running.length ? `${chip("running")} Проверка доступа: ${esc(shopNames(S.probe_running.join(",")))}` : "");
  if (S.busy || S.probe_running.length) pollProgress();
  // сборы идут параллельно, и у того же магазина тоже (с 1.17.0): кнопка не блокируется
  const busy = S.busy_shops || [];
  $("#collectBtn").disabled = false;
  $("#collectBtn").title = busy.length ? "Сейчас идёт сбор (" + shopNames(busy.join(",")) + "). Новый сбор пойдёт параллельно; шаг, который уже собирается, он не повторит" : "";
  const code = shopSel();
  const list = S.shops.filter((s) => !code || s.code === code);
  $("#shopTiles").innerHTML = list.map((s) => {
    const o = (S.overview || {})[s.code] || { last: {}, missed: {}, counts: {} };
    const caps = s.caps || {};
    const capChips = CAPS.filter(([k]) => caps[k]).map(([, t]) => `<span class="chip ok plain">${t}</span>`).join("") || `<span class="muted small">не проверено — «Настройки → Проверка доступа»</span>`;
    const lp = o.last.prices, ld = o.last.daily;
    const miss = (o.missed.prices || 0) + (o.missed.daily || 0);
    const exp = caps.key_expires_at ? new Date(caps.key_expires_at) : null;
    const days = exp ? Math.round((exp - Date.now()) / 864e5) : null;
    return `<div class="stile">
      <div class="h"><b>${esc(s.name)}</b>${s.enabled ? "" : '<span class="chip plain">выключен</span>'}${miss ? `<span class="chip err">${miss} пропуск. за 7 дн</span>` : ""}</div>
      <div class="caps">${capChips}</div>
      <div class="kv">
        <span>Цены</span><div>${lp ? fmtSlot(lp.slot) + " " + chip(lp.status) : "ещё не собирались"}</div>
        <span>Ежедневный</span><div>${ld ? fmtSlot(ld.slot) + " " + chip(ld.status) : "ещё не было"}</div>
        <span>Ключ Seller API</span><div>${exp ? `до ${exp.toLocaleDateString("ru-RU")}` + (days !== null && days < 14 ? ` <span class="chip warn">осталось ${days} дн</span>` : "") : "—"}</div>
      </div>
      <div class="nums">
        <div class="k"><b>${o.counts.dim_product ?? 0}</b><span>товаров</span></div>
        <div class="k"><b>${o.counts.snap_price ?? 0}</b><span>строк цен</span></div>
        <div class="k"><b>${o.counts.snap_price_details ?? 0}</b><span>цен покупателя</span></div>
      </div>
      ${o.counts.rfbs_only ? `<div class="muted small">Ещё ${o.counts.rfbs_only} товаров продаются только по rFBS — программа их не учитывает</div>` : ""}
    </div>`;
  }).join("");
}
const fmtSlot = (s) => s ? s.slice(8, 10) + "." + s.slice(5, 7) + " " + s.slice(11) : "—";

let slotData;
async function loadSlots() {
  try {
    slotData = await api("/api/slots", { days: 2 });
    renderSlots(slotData);
  } catch (err) {
    $("#slotGrid").textContent = "Не удалось обновить снимки. Повторим автоматически.";
  }
}
function renderSlots(d) {
  const code = shopSel();
  const by = {};
  d.slots.filter((x) => !code || x.shop === code).forEach((x) => { (by[shopName(x.shop) + " · " + ({ prices: "цены", refresh: "повтор" }[x.kind] || "ежедневный")] ||= []).push(x); });
  const keys = Object.keys(by).sort();
  $("#slotGrid").innerHTML = keys.length ? keys.map((k) => `<div class="row tight"><span class="small" style="width:150px">${esc(k)}</span><div class="slotbar">${by[k].map((x) => `<i class="${x.status}" title="${esc(fmtSlot(x.slot) + " — " + (STATUS[x.status] || [0, x.status])[1])}"></i>`).join("")}</div></div>`).join("") : `<div class="muted small">Пока нет снимков.</div>`;
}

$("#runNow").addEventListener("click", async (e) => {
  const b = e.target.closest(".prog-stop");
  if (!b) return;
  b.outerHTML = `<span class="muted small">останавливаю…</span>`;
  try {
    const r = await api("/api/collect/stop", { run_id: +b.dataset.run });
    toast(r.stopped.length ? "Остановка запрошена. Записанные данные сохранятся" : "Этот сбор уже закончился");
  } catch (err) { toast(err.message, true); }
});
$("#collectBtn").addEventListener("click", async () => {
  try {
    const r = await api("/api/collect", { shop: shopSel() || "all", what: $("#collectWhat").value });
    toast((r.parallel || []).length ? "Сбор запущен параллельно с идущим" : "Сбор запущен");
    setTimeout(tick, 800);
  } catch (e) { toast(e.message, true); }
});
$("#shopSel").addEventListener("change", () => {
  localStorage.setItem("shop", shopSel());
  renderOverview();
  renderYesterday();
  if (TAB.name === "overview" && slotData) renderSlots(slotData);
  if (TAB.name === "data") loadPreview();
  const first = ["groups", "analytics", "finance", "discount", "events"].includes(TAB.name) ? loadTab(TAB.name) : null;
  loadAhead(first);
});

// ---------------- данные ----------------
async function loadData() {
  const d = await pgWait(TABLES && TABLES.length ? null : "#tblList", "Загружаем список таблиц", api("/api/tables"));
  TABLES = d.tables;
  const KIND = { service: "служебная", dim: "справочник", snapshot: "снимок", history: "история", mart: "витрина" };
  const checked = new Set(JSON.parse(localStorage.getItem("exTables") || "[]"));
  $("#tblList").innerHTML = TABLES.map((t) => `<label class="tbl"><input type="checkbox" value="${t.name}" ${checked.has(t.name) ? "checked" : ""}><div><b>${t.name}</b><span>${esc(t.title)} · ${KIND[t.kind] || t.kind}</span><span class="col hidden"></span></div><span class="n">${t.rows.toLocaleString("ru-RU")}</span></label>`).join("");
  $$("#tblList input").forEach((i) => i.addEventListener("change", () => { saveChecked(); filterTables(); }));
  filterTables();
  const pv = $("#pvTable");
  const keep = pv.value || "snap_price";
  pv.innerHTML = TABLES.map((t) => `<option value="${t.name}">${t.name} — ${esc(t.title)}</option>`).join("");
  pv.value = keep;
  loadPreview();
  loadExports();
}
// Поиск в выгрузке: по имени и названию таблицы, по именам и описаниям столбцов. Все слова запроса должны найтись.
// Русское слово ищется по началу без окончания: «остаток» находит и «остатки».
const findNorm = (s) => String(s ?? "").toLowerCase().replace(/ё/g, "е");
function findWord(word) {
  if (!/^[а-я]+$/.test(word)) return (text) => findNorm(text).includes(word);
  const stem = word.slice(0, word.length >= 6 ? -2 : word.length >= 4 ? -1 : word.length);
  const re = new RegExp("(^|[^а-я])" + stem);
  return (text) => re.test(findNorm(text));
}
function filterTables() {
  const words = findNorm($("#exQ").value).split(/\s+/).filter(Boolean).map(findWord);
  const has = (text) => words.every((w) => w(text));
  let shown = 0, hidden = 0;
  $$("#tblList .tbl").forEach((el, n) => {
    const t = TABLES[n];
    const head = `${t.name} ${t.title}`;
    const byHead = has(head);
    const ok = byHead || has(`${head} ${t.columns.map((c) => `${c.name} ${c.desc}`).join(" ")}`);
    el.classList.toggle("hidden", !ok);
    el.style.order = byHead ? "" : "1";   // нашлось по названию — выше
    // нашлось не по названию — показать, в каком столбце
    const col = ok && !byHead ? t.columns.find((c) => words.some((w) => !w(head) && w(`${c.name} ${c.desc}`))) : null;
    const note = el.querySelector(".col");
    note.textContent = col ? `столбец ${col.name}: ${col.desc}` : "";
    note.classList.toggle("hidden", !col);
    if (ok) shown++; else if (el.querySelector("input").checked) hidden++;
  });
  $("#exFound").textContent = !words.length ? "" : (shown ? `найдено: ${shown}` : "ничего не найдено") + (hidden ? ` · ещё отмечено вне поиска: ${hidden}` : "");
}
$("#exQ").addEventListener("input", () => { if (TABLES) filterTables(); });
function saveChecked() { localStorage.setItem("exTables", JSON.stringify($$("#tblList input:checked").map((i) => i.value))); }
$("#exAll").addEventListener("click", () => { const all = $$("#tblList .tbl:not(.hidden) input"); const on = all.some((i) => !i.checked); all.forEach((i) => (i.checked = on)); saveChecked(); filterTables(); });
$$("#exFmt input").forEach((i) => i.addEventListener("change", () => $("#decWrap").classList.toggle("hidden", i.value !== "csv" || !i.checked)));
// Перед выгрузкой: данные старше 30 минут сначала собираются (ozondata/freshen.py), потом скачивается файл.
// Возвращает пояснения: что не обновилось. «Не ждать» — скачать то, что уже есть; сбор продолжится сам.
async function freshFirst(box, body) {
  const el = $(box);
  const r = await pgWait(el, "Проверяю, свежие ли данные", api("/api/export/fresh", body));
  if (!r.job) { el.innerHTML = ""; return r.notes; }
  setTimeout(tick, 800);                 // общая шкала сбора сверху
  let skip = false, lost = 0, st = { state: "run", pct: 0, elapsed: 0, notes: r.notes };
  while (st.state === "run" && !skip) {
    el.innerHTML = pgHtml({ title: "Сначала собираю свежие данные", text: st.text || r.titles.join(", "), pct: st.pct, elapsed: st.elapsed, left: st.left, flat: true,
      stop: `<span class="pg-x" data-skip>Не ждать</span>` });
    el.querySelector("[data-skip]").onclick = () => { skip = true; };
    for (let i = 0; i < 6 && !skip; i++) await new Promise((ok) => setTimeout(ok, 250));
    try { st = await api("/api/export/fresh/status", { job: r.job }); lost = 0; } catch (e) { if (++lost > 20) throw e; }
  }
  el.innerHTML = "";
  return st.state === "run" ? [...st.notes, "Скачано без ожидания: в файле данные прошлого сбора."] : st.notes;
}
const notesHtml = (list) => list.map((n) => `<br><span class="small">${esc(n)}</span>`).join("");
$("#exBtn").addEventListener("click", async () => {
  const tables = $$("#tblList input:checked").map((i) => i.value);
  if (!tables.length) return toast("Отметьте таблицы", true);
  const fmt = $("#exFmt input:checked").value;
  $("#exBtn").disabled = true;
  $("#exResult").innerHTML = "";
  try {
    const body = { tables, format: fmt, from: $("#exFrom").value, to: $("#exTo").value, shops: shopSel() ? [shopSel()] : null, decimal: $("#exDec").value };
    const notes = await freshFirst("#exResult", { kind: "tables", ...body });
    const r = await pgWait("#exResult", "Готовлю файлы", api("/api/export", body), tables.length > 1 ? `таблиц: ${tables.length}` : tables[0]);
    $("#exResult").innerHTML = `<div class="banner"><b>Готово.</b> ${r.files.map((f) => `${esc(f.table)}: ${f.rows.toLocaleString("ru-RU")}`).join(" · ")} — <a class="link" href="${r.download}">скачать архив</a>${notesHtml(notes)}</div>`;
    loadExports();
  } catch (e) { $("#exResult").innerHTML = ""; toast(e.message, true); }
  $("#exBtn").disabled = false;
});
// «По часам и минутам»: от и до с минутами, шаг, показатели → файл (ozondata/bytime.py)
const BT_KEEP = ["btStep", "btBy", "btGoods"];
function btRange(days) {      // 0 — сегодня, 1 — вчера, N — последние N дней вместе с сегодня; время московское
  const at = (shift) => new Date(Date.now() + 3 * 36e5 - shift * 864e5).toISOString();
  $("#btFrom").value = at(days > 1 ? days - 1 : days).slice(0, 10) + "T00:00";
  $("#btTo").value = days === 1 ? at(0).slice(0, 10) + "T00:00" : at(0).slice(0, 16);
}
function btSync() {
  const step = $("#btStep").value, by = $("#btBy").value;
  $$("#tab-data .bt-sum").forEach((el) => el.classList.toggle("hidden", step === "orders"));
  const why = {
    prices: by === "sku" ? "" : "только по товарам",
    ads: +step < 60 ? "шаг от часа" : by === "sku" ? "не делится по товарам" : by === "shop" && $("#btGoods").value.trim() ? "магазин целиком или по группам" : "",
  };
  Object.entries(why).forEach(([k, text]) => {
    const i = $(`#btBlocks input[value=${k}]`);
    i.disabled = !!text;
    i.parentElement.querySelector("span").textContent = text && `(${text})`;
  });
  localStorage.setItem("bytime", JSON.stringify({ v: BT_KEEP.map((id) => $("#" + id).value), b: $$("#btBlocks input:checked").map((i) => i.value) }));
}
try {
  const s = JSON.parse(localStorage.getItem("bytime") || "null");
  if (s) { BT_KEEP.forEach((id, n) => ($("#" + id).value = s.v[n])); $$("#btBlocks input").forEach((i) => (i.checked = s.b.includes(i.value))); }
} catch (e) { /* испорченная запись — значения по умолчанию */ }
btRange(0);
btSync();
["btStep", "btBy", "btGoods", "btBlocks"].forEach((id) => $("#" + id).addEventListener("input", btSync));
$$("[data-bt]").forEach((b) => b.addEventListener("click", () => btRange(+b.dataset.bt)));
$("#btBtn").addEventListener("click", async () => {
  $("#btBtn").disabled = true;
  $("#btResult").innerHTML = "";
  try {
    const body = {
      from: $("#btFrom").value, to: $("#btTo").value, step: $("#btStep").value, by: $("#btBy").value, goods: $("#btGoods").value,
      blocks: $$("#btBlocks input:checked:not(:disabled)").map((i) => i.value), empty: $("#btEmpty").checked,
      format: $("#btFmt input:checked").value, shops: shopSel() ? [shopSel()] : null };
    const notes = await freshFirst("#btResult", { kind: "bytime", ...body });
    const r = await pgWait("#btResult", "Готовлю файл", api("/api/bytime", body));
    $("#btResult").innerHTML = `<div class="banner"><b>Готово.</b> Строк: ${r.rows.toLocaleString("ru-RU")} — <a class="link" href="${r.download}">скачать ещё раз</a>${notesHtml([...notes, ...r.notes])}</div>`;
    location.href = r.download;
    loadExports();
  } catch (e) { $("#btResult").innerHTML = ""; toast(e.message, true); }
  $("#btBtn").disabled = false;
});
$("#sfBtn").addEventListener("click", async () => {
  const group = $("#sfGroup").value.trim();
  if (!group) return toast("Впишите имя группы", true);
  $("#sfBtn").disabled = true;
  try {
    const notes = await freshFirst("#sfResult", { kind: "stockflow", group, shop: shopSel() || null });
    if (notes.length) $("#sfResult").innerHTML = `<div class="banner">${notesHtml(notes).slice(4)}</div>`;
    const r = await fetch(`/download/stockflow?group=${encodeURIComponent(group)}&shop=${encodeURIComponent(shopSel() || "")}`);
    if (!r.ok) throw new Error(new DOMParser().parseFromString(await r.text(), "text/html").body.textContent || "Ошибка");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(await r.blob()); a.download = "stock_flow.xlsx"; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 60000);
  } catch (e) { toast(e.message, true); }
  $("#sfBtn").disabled = false;
});
async function loadExports() {
  const d = await api("/api/exports");
  $("#exList").innerHTML = d.exports.length ? d.exports.map((x) => `<div><a class="link" href="/exports/${encodeURIComponent(x.name)}">${esc(x.name)}</a> <span class="muted">${(x.size / 1024).toFixed(0)} КБ</span></div>`).join("") : "Выгрузок пока нет.";
}
// «Скачать всю базу»: выбор, что взять в резервную копию
const fmtSize = (b) => b >= 1073741824 ? (b / 1073741824).toFixed(1).replace(".", ",") + " ГБ" : b >= 1048576 ? (b / 1048576).toFixed(b >= 104857600 ? 0 : 1).replace(".", ",") + " МБ" : Math.max(1, Math.round(b / 1024)) + " КБ";
const BK_NOTE = {
  db: "согласованная копия, даже во время сбора",
  settings: "settings.json: расписание, пороги, ручные даты старта партий",
  shops: "код, название, включён — без Client-Id и ключей",
  keys: "полный shops.json",
  raw: "папка raw/ — можно пересчитать таблицы без запросов к Озону",
  logs: "папка logs/",
};
function bkShow(on) { $("#bkModal").classList.toggle("hidden", !on); }
$("#bkOpen").addEventListener("click", async () => {
  bkShow(true);
  $("#bkList").innerHTML = "";
  try {
    const d = await pgWait("#bkList", "Считаю размеры", api("/api/backup/info"));
    $("#bkList").innerHTML = d.parts.map((p) => {
      const sz = p.key === "shops" ? `${d.shops} шт.` : (p.size ? "≈ " + fmtSize(p.size) + (p.files ? `, файлов: ${p.files.toLocaleString("ru-RU")}` : "") : "нет");
      const warn = p.key === "keys" ? `<span class="warn-text bk-warn">⚠ Файл даёт доступ к кабинетам Озона. Храните архив в закрытом месте и никому не пересылайте.</span>` : "";
      return `<label class="chk"><input type="checkbox" value="${esc(p.key)}"${p.default ? " checked" : ""}><span><b>${esc(p.title)}</b><span class="bk-sz">${esc(sz)}</span><br><span class="muted small">${esc(BK_NOTE[p.key] || "")}</span>${warn}</span></label>`;
    }).join("");
  } catch (e) { $("#bkList").innerHTML = ""; toast(e.message, true); }
});
$("#bkCancel").addEventListener("click", () => bkShow(false));
$("#bkModal").addEventListener("click", (e) => { if (e.target.id === "bkModal") bkShow(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") bkShow(false); });
// копия собирается в фоне со шкалой (база в сотни МБ — минуты), готовая — скачивается сама
async function bkRun(parts) {
  bkShow(false);
  const box = $("#bkProg");
  box.classList.remove("hidden");
  box.innerHTML = `<div class="pg"><div class="pg-h"><b>Резервная копия</b><span>начинаю</span></div>${pbar(0)}</div>`;
  let job;
  try { job = (await api("/api/backup/start", { parts: parts.join(",") })).job; } catch (e) { box.classList.add("hidden"); return toast(e.message, true); }
  const t = setInterval(async () => {
    let st;
    try { st = await api("/api/backup/status", { job }); } catch (e) { return; }
    const pct = st.state === "done" ? 100 : 100 * st.done / Math.max(st.total, 1);
    const left = st.done > 0 && st.elapsed > 2 && st.state === "run" ? ` · осталось ~${clock(st.elapsed * (st.total - st.done) / st.done)}` : "";
    box.innerHTML = `<div class="pg"><div class="pg-h"><b>Резервная копия</b><span>${esc(st.state === "done" ? "готово — скачивание началось" : st.text || "")}</span><b class="pg-pct">${Math.floor(pct)}%</b></div>${pbar(pct)}<div class="pg-t">${fmtSize(st.done)} из ≈ ${fmtSize(st.total)} · прошло ${clock(st.elapsed)}${left}</div></div>`;
    if (st.state === "run") return;
    clearInterval(t);
    if (st.state === "done") location.href = "/download/backup?job=" + encodeURIComponent(job);
    else toast(st.error || "Копия не собралась", true);
    setTimeout(() => box.classList.add("hidden"), 6000);
  }, 1000);
}
$("#bkDb").addEventListener("click", (e) => { e.preventDefault(); bkRun(["db"]); });
$("#bkGo").addEventListener("click", () => {
  const parts = $$("#bkList input:checked").map((i) => i.value);
  if (!parts.length) return toast("Отметьте, что скачать", true);
  bkRun(parts);
});
$("#pvTable").addEventListener("change", loadPreview);
async function loadPreview() {
  const name = $("#pvTable").value;
  if (!name) return;
  const t = TABLES.find((x) => x.name === name);
  $("#pvDesc").innerHTML = t ? `Источник: <span class="mono">${esc(t.source)}</span> · ключ: <span class="mono">${esc(t.key.join(" + "))}</span>` : "";
  const d = await api("/api/preview", { table: name, shop: shopSel() });
  const desc = Object.fromEntries((t?.columns || []).map((c) => [c.name, c.desc]));
  $("#pvBox").innerHTML = d.rows.length ? `<table><thead><tr>${d.columns.map((c) => `<th title="${esc(desc[c])}">${esc(c)}</th>`).join("")}</tr></thead><tbody>${d.rows.map((r) => `<tr>${d.columns.map((c) => `<td>${esc(r[c] ?? "")}</td>`).join("")}</tr>`).join("")}</tbody></table>` : `<div class="muted small" style="padding:14px">Пусто.</div>`;
}

// ---------------- группы ----------------
// Слева — группы, справа — товары выбранной группы. Отмечаете товары → «Перенести» в другую или новую группу
// (или перетаскиваете на группу слева). Поиск ищет по всем группам.
const GR = { shop: null, data: null, cur: localStorage.getItem("grpCur") ?? "", sel: new Set(), last: null };
const fmtDate = (iso) => (iso ? iso.slice(8, 10) + "." + iso.slice(5, 7) + "." + iso.slice(0, 4) : "");

async function loadGroups() {
  const all = S ? S.shops : [];
  if (!all.length) { $("#grpList").innerHTML = ""; $("#grpItems").innerHTML = `<div class="muted small pad">Нет магазинов</div>`; return; }
  const gs = $("#grpShop");
  gs.classList.toggle("hidden", !!shopSel() || all.length < 2);
  if (!gs.options.length || gs.options.length !== all.length) gs.innerHTML = all.map((s) => `<option value="${esc(s.code)}">${esc(s.name)}</option>`).join("");
  const code = shopSel() || gs.value || all[0].code;
  gs.value = code;
  if (GR.shop !== code) { GR.sel.clear(); GR.shop = code; }
  const d = await pgWait(GR.loaded === code ? null : "#grpItems", "Загружаем группы SKU", api("/api/groups", { shop: code }), shopName(code));
  GR.loaded = code;
  GR.data = d;
  const gm = $("#grpMode");
  gm.innerHTML = Object.entries(d.modes).map(([k, t]) => `<option value="${k}">${esc(t)}</option>`).join("");
  gm.value = d.mode;
  const known = d.groups.some((g) => g.sold != null);
  $("#grpSoldL").classList.toggle("hidden", !known);
  $("#grpSoldT").textContent = `Только продававшиеся по ${(d.schemes || ["FBO"]).join(" + ")}`;
  const skus = new Set(d.groups.map((g) => g.sku));
  GR.sel.forEach((s) => { if (!skus.has(s)) GR.sel.delete(s); });
  renderGroups();
}

function grItems() {
  const soldOnly = !$("#grpSoldL").classList.contains("hidden") && $("#grpSold").checked;
  return GR.data.groups.filter((g) => !soldOnly || g.sold !== 0);
}

function renderGroups() {
  if (!GR.data) return;
  const q = $("#grpQ").value.trim().toLowerCase();
  const items = grItems();
  const hit = (g) => [g.name, g.offer_id, String(g.sku), g.group_key, g.group_name].some((v) => (v || "").toLowerCase().includes(q));
  // группы
  const by = new Map();
  for (const g of items) {
    if (!by.has(g.group_key)) by.set(g.group_key, { key: g.group_key, name: g.group_name || g.group_key, n: 0, manual: 0, hits: 0, first: "" });
    const x = by.get(g.group_key); x.n++; if (g.source === "manual") x.manual++; if (q && hit(g)) x.hits++;
    if (g.created_date && (!x.first || g.created_date < x.first)) x.first = g.created_date;
  }
  // сверху — группы, заданные вручную (по названию), под ними автоматические — по дате создания карточек
  let groups = [...by.values()].sort((a, b) => (!!b.manual - !!a.manual) ||
    (a.manual ? a.key.localeCompare(b.key, "ru") : (a.first || "9").localeCompare(b.first || "9") || a.key.localeCompare(b.key, "ru")));
  if (q) groups = groups.filter((x) => x.hits || x.key.toLowerCase().includes(q) || x.name.toLowerCase().includes(q));
  if (GR.cur && !by.has(GR.cur)) GR.cur = "";
  const gRow = (key, title, n, extra) => `<div class="gb-g${GR.cur === key ? " on" : ""}" data-g="${esc(key)}"><span class="t">${esc(title)}</span>${extra || ""}<span class="n">${n}</span></div>`;
  $("#grpList").innerHTML = gRow("", "Все товары", items.length) +
    (groups.length ? groups.map((x, i) => {
      const head = groups.some((y) => y.manual) && (i === 0 || !x.manual !== !groups[i - 1].manual)
        ? `<div class="gb-h">${x.manual ? "Заданы вручную" : "Автоматические"}</div>` : "";
      return head + gRow(x.key, x.name, q && x.hits ? x.hits + " из " + x.n : x.n,
        x.manual ? `<span class="m" title="${x.manual} тов. задано вручную">вручную</span>` : "");
    }).join("") : `<div class="muted small pad">Групп не найдено</div>`);
  // товары
  let list = items.filter((g) => !GR.cur || g.group_key === GR.cur);
  if (q) list = list.filter(hit);
  GR.visible = list.map((g) => g.sku);
  $("#grpTitle").textContent = GR.cur ? "Группа " + (by.get(GR.cur)?.name || GR.cur) : q ? "Найдено" : "Все товары";
  $("#grpSub").textContent = `${list.length} тов.` + (GR.cur && q ? " по запросу" : "");
  $("#grpRename").classList.toggle("hidden", !GR.cur);
  const sch = (GR.data.schemes || ["FBO"]).join(" + ");
  $("#grpItems").innerHTML = list.length ? list.map((g) => `<div class="gb-it${GR.sel.has(g.sku) ? " on" : ""}${g.sold === 0 ? " dim" : ""}" draggable="true" data-sku="${g.sku}">
      <input type="checkbox" ${GR.sel.has(g.sku) ? "checked" : ""} tabindex="-1">
      <div class="pk"><b>${esc(g.offer_id || g.sku)}</b><span class="nm" title="${esc(g.name)}">${esc(g.name || "")}</span>
        <span class="meta">SKU ${g.sku}${g.created_date ? " · создана " + fmtDate(g.created_date) : ""}${g.sold === 0 ? " · не продавался по " + esc(sch) : ""}</span></div>
      ${!GR.cur || q ? `<span class="gtag" title="Группа${g.group_name && g.group_name !== g.group_key ? " (ключ " + esc(g.group_key) + ")" : ""}">${esc(g.group_name || g.group_key)}</span>` : ""}
      <span class="src ${g.source === "manual" ? "src-manual" : ""}">${g.source === "manual" ? "вручную" : "авто"}</span>
    </div>`).join("") : `<div class="muted small pad">${GR.data.groups.length ? "Ничего не найдено" : "Товаров пока нет — они появятся после первого сбора"}</div>`;
  renderGrpBar();
  loadComp();
}

// ---------------- конкуренты группы ----------------
// Конкуренты по площадкам
const CMP = { key: null, data: null };
const fmtRub = (v) => (v == null ? "—" : Math.round(v).toLocaleString("ru-RU") + " ₽");
const CMP_ST = { ok: ["ok", "ok"], not_found: ["warn", "нет карточки"], error: ["err", "ошибка запроса"], blocked: ["warn", "доступ ограничен"], limited: ["warn", "лимит запросов"], no_price: ["warn", "цена недоступна"], wrong_sku: ["warn", "другая карточка"], out_of_stock: ["warn", "нет в наличии"] };

async function loadComp(force) {
  const box = $("#grpComp");
  if (!GR.cur) { box.classList.add("hidden"); CMP.key = null; return; }
  const key = GR.shop + "|" + GR.cur;
  box.classList.remove("hidden");
  if (CMP.key === key && !force) return;
  CMP.key = key;
  try {
    const d = await api("/api/competitors", { shop: GR.shop, group: GR.cur });
    if (CMP.key !== key) return;
    CMP.data = d;
    renderComp();
  } catch (e) { box.innerHTML = `<div class="muted small pad">${esc(e.message)}</div>`; }
}

function renderComp() {
  const items = (CMP.data && CMP.data.items) || [];
  const row = (c) => {
    const l = c.last, w = c.week_ago;
    const st = !l ? `<span class="chip plain">ещё не собиралось</span>`
      : (([k, t]) => `<span class="chip ${k}">${esc(t)}</span>`)(CMP_ST[l.status] || ["plain", l.status]);
    const name = (l && l.name) || c.note || "";
    const link = c.url || (c.marketplace === "wb" ? `https://www.wildberries.ru/catalog/${c.article}/detail.aspx` : `https://www.ozon.ru/product/${c.article}/`);
    const ch = l && l.price && w && w.price ? (l.price / w.price - 1) * 100 : null;
    return `<tr class="${c.active ? "" : "dim"}" data-mp="${esc(c.marketplace)}" data-art="${esc(c.article)}">
      <td><a class="cmp-a" href="${esc(link)}" target="_blank" rel="noopener">${c.marketplace === "wb" ? "WB" : "Ozon"} ${esc(c.article)}</a>
        <div class="small nm" title="${esc(name)}">${esc(name)}${l && l.brand ? ` <span class="muted">· ${esc(l.brand)}</span>` : ""}</div>
        <input class="cmp-note" value="${esc(c.note || "")}" placeholder="пометка"></td>
      <td class="r"><b>${l && l.status === "ok" ? fmtRub(l.price) : "—"}</b>${l && l.price_basic && l.status === "ok" ? `<div class="muted small"><s>${fmtRub(l.price_basic)}</s></div>` : ""}</td>
      <td class="small">${l ? fmtDate(l.date_msk) : "—"}${l && l.status === "ok" && l.in_stock != null ? `<div class="muted">${l.in_stock > 0 ? "в наличии " + l.in_stock + " шт" : "нет в наличии"}</div>` : ""}</td>
      <td>${st}</td>
      <td class="r small">${w ? fmtRub(w.price) + `<div class="muted">${fmtDate(w.date_msk)}${ch != null ? ` · ${ch > 0 ? "+" : ""}${ch.toFixed(1)}%` : ""}</div>` : "—"}</td>
      <td class="r nowrap"><span class="link small cmp-pause">${c.active ? "Пауза" : "Включить"}</span><br><span class="link small muted cmp-del" title="Удалить вместе с историей цен">Удалить</span></td>
    </tr>`;
  };
  function summary(mp, label) {
    const prices = items.filter(c => c.marketplace === mp && c.active && c.last?.status === "ok" && c.last.price > 0)
      .map(c => c.last.price).sort((a,b) => a-b);
    if (!prices.length) return label + " — нет цен";
    const mid = Math.floor(prices.length / 2);
    const median = prices.length % 2 ? prices[mid] : (prices[mid - 1] + prices[mid]) / 2;
    return label + " · с ценой " + prices.length + " · медиана " + fmtRub(median) + " · минимум " + fmtRub(prices[0]);
  }
  $("#grpComp").innerHTML = `<div class="gb-comp-h"><h3>Конкуренты</h3>
      <span class="muted small">${summary("ozon", "Ozon")}<br>${summary("wb", "WB")}</span></div>
    <div class="cmp-add"><select id="cmpMarket" aria-label="Площадка для номера товара"><option value="wb">WB</option><option value="ozon">Ozon</option></select><input id="cmpIn" placeholder="Ссылка Ozon или WB, SKU Ozon или артикул WB" autocomplete="off">
      <input id="cmpNote" placeholder="Пометка (необязательно)" autocomplete="off">
      <button class="btn primary small" id="cmpAdd">Добавить</button></div>
    ${items.length ? `<div style="overflow-x:auto"><table class="grid cmp"><thead><tr><th>Товар</th><th class="r">Цена</th><th>Дата</th><th>Статус</th><th class="r">7 дней назад</th><th></th></tr></thead><tbody>${items.map(row).join("")}</tbody></table></div>`
      : `<div class="muted small pad">Конкурентов пока нет — добавьте 5–15 похожих товаров на Ozon или WB: по их ценам считаются медиана и минимум группы.</div>`}`;
}

$("#grpComp").addEventListener("click", async (e) => {
  if (e.target.id === "cmpAdd") {
    const input = $("#cmpIn").value.trim(); if (!input) return;
    try {
      const r = await api("/api/competitor/save", { shop: GR.shop, group: GR.cur, input, marketplace: $("#cmpMarket").value, note: $("#cmpNote").value });
      toast(r.existed ? `Уже был в списке: ${r.article}` : r.marketplace === "wb" ? `Добавлен WB ${r.article} — цена появится после ежедневного сбора` : `Добавлен Ozon ${r.article} — цена после ежедневного сбора, если доступна публично`);
      loadComp(true);
    } catch (err) { toast(err.message, true); }
    return;
  }
  const tr = e.target.closest("tr[data-art]"); if (!tr) return;
  const c = CMP.data.items.find((x) => x.article === tr.dataset.art && x.marketplace === tr.dataset.mp);
  const k = { shop: GR.shop, group: GR.cur, marketplace: tr.dataset.mp, article: tr.dataset.art };
  try {
    if (e.target.classList.contains("cmp-pause")) { await api("/api/competitor/active", { ...k, active: !c.active }); loadComp(true); }
    if (e.target.classList.contains("cmp-del")) {
      if (!confirm(`Удалить конкурента ${k.article}? История его цен тоже удалится. Чтобы просто перестать собирать — «Пауза».`)) return;
      await api("/api/competitor/delete", k); loadComp(true);
    }
  } catch (err) { toast(err.message, true); }
});
$("#grpComp").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.target.id === "cmpIn" || e.target.id === "cmpNote")) $("#cmpAdd").click(); });
$("#grpComp").addEventListener("change", async (e) => {
  if (!e.target.classList.contains("cmp-note")) return;
  const tr = e.target.closest("tr[data-art]");
  try { await api("/api/competitor/note", { shop: GR.shop, group: GR.cur, marketplace: tr.dataset.mp, article: tr.dataset.art, note: e.target.value }); toast("Пометка сохранена"); }
  catch (err) { toast(err.message, true); }
});

function renderGrpBar() {
  const n = GR.sel.size;
  $("#grpBar").classList.toggle("hidden", !n);
  $("#grpN").textContent = `Выбрано ${n} тов.`;
  const keys = [...new Set(GR.data.groups.map((g) => g.group_key))].sort();
  const to = $("#grpTo"), keep = to.value;
  to.innerHTML = `<option value="__new">Новая группа…</option>` + keys.map((k) => `<option value="${esc(k)}">${esc(k)}</option>`).join("");
  to.value = keys.includes(keep) ? keep : GR.cur && keys.includes(GR.cur) && keep !== "__new" ? GR.cur : "__new";
  $("#grpAll").textContent = GR.visible && GR.visible.length && GR.visible.every((s) => GR.sel.has(s)) ? "Снять отметки" : "Отметить все";
}

async function moveTo(group, skus) {
  skus = skus || [...GR.sel];
  if (!skus.length) return;
  if (group === "__new") {
    group = prompt("Название новой группы:", "");
    if (group == null) return;
    if (!group.trim()) return toast("Пустое название", true);
  }
  try {
    await api("/api/group/set", { shop: GR.shop, skus, group });
    toast(group ? `Перенесено в «${group}»: ${skus.length} тов.` : `Группы определены автоматически: ${skus.length} тов.`);
    skus.forEach((s) => GR.sel.delete(s));
    await loadGroups();
  } catch (e) { toast(e.message, true); }
}

$("#grpList").addEventListener("click", (e) => {
  const g = e.target.closest(".gb-g"); if (!g) return;
  GR.cur = g.dataset.g; localStorage.setItem("grpCur", GR.cur); renderGroups();
  // телефон: группы и товары — два шага, как экраны
  const gb = $(".gb"); gb.classList.add("m-items");
  if (getComputedStyle($("#grpBack")).display !== "none") gb.scrollIntoView();
});
$("#grpBack").addEventListener("click", () => { $(".gb").classList.remove("m-items"); $(".gb").scrollIntoView(); });
$("#grpItems").addEventListener("click", (e) => {
  const row = e.target.closest(".gb-it"); if (!row) return;
  const sku = +row.dataset.sku;
  if (e.shiftKey && GR.last != null && GR.visible) {      // Shift — отметить диапазон
    const a = GR.visible.indexOf(GR.last), b = GR.visible.indexOf(sku);
    if (a >= 0 && b >= 0) GR.visible.slice(Math.min(a, b), Math.max(a, b) + 1).forEach((s) => GR.sel.add(s));
  } else if (GR.sel.has(sku)) GR.sel.delete(sku); else GR.sel.add(sku);
  GR.last = sku;
  renderGroups();
});
// перетаскивание на группу слева
$("#grpItems").addEventListener("dragstart", (e) => {
  const row = e.target.closest(".gb-it"); if (!row) return;
  const sku = +row.dataset.sku;
  const skus = GR.sel.has(sku) ? [...GR.sel] : [sku];
  e.dataTransfer.setData("text/plain", JSON.stringify(skus));
  e.dataTransfer.effectAllowed = "move";
  $("#grpList").classList.add("dropping");
});
$("#grpItems").addEventListener("dragend", () => $("#grpList").classList.remove("dropping"));
$("#grpList").addEventListener("dragover", (e) => { const g = e.target.closest(".gb-g"); if (g && g.dataset.g) { e.preventDefault(); $$(".gb-g.over").forEach((x) => x.classList.remove("over")); g.classList.add("over"); } });
$("#grpList").addEventListener("dragleave", (e) => { const g = e.target.closest(".gb-g"); if (g) g.classList.remove("over"); });
$("#grpList").addEventListener("drop", (e) => {
  const g = e.target.closest(".gb-g"); if (!g || !g.dataset.g) return;
  e.preventDefault(); g.classList.remove("over"); $("#grpList").classList.remove("dropping");
  try { moveTo(g.dataset.g, JSON.parse(e.dataTransfer.getData("text/plain"))); } catch (_) {}
});
$("#grpQ").addEventListener("input", renderGroups);
$("#grpSold").addEventListener("change", renderGroups);
$("#grpShop").addEventListener("change", loadGroups);
$("#grpMove").addEventListener("click", () => moveTo($("#grpTo").value));
$("#grpAuto").addEventListener("click", () => moveTo(""));
$("#grpClear").addEventListener("click", () => { GR.sel.clear(); renderGroups(); });
$("#grpAll").addEventListener("click", () => {
  const all = GR.visible.every((s) => GR.sel.has(s));
  GR.visible.forEach((s) => (all ? GR.sel.delete(s) : GR.sel.add(s)));
  renderGroups();
});
// выбор в «Аналитике» (линия группы, фильтр по группе) переезжает на новое название
function renameInAnalytics(shop, from, to) {
  const oldKey = `g:${shop}:${from}`, newKey = `g:${shop}:${to}`;
  for (const k of Object.keys(localStorage).filter((k) => k.startsWith("anSel:"))) {
    let sel; try { sel = JSON.parse(localStorage.getItem(k)); } catch (_) { continue; }
    if (Array.isArray(sel)) localStorage.setItem(k, JSON.stringify(sel.map((x) => (x === oldKey ? newKey : x))));
    const parts = k.split(":");     // anSel:магазин:группа
    if (parts.length >= 3 && parts.slice(2).join(":") === from && (parts[1] === shop || parts[1] === "*")) {
      localStorage.setItem(parts[0] + ":" + parts[1] + ":" + to, localStorage.getItem(k));
      localStorage.removeItem(k);
    }
  }
}

$("#grpRename").addEventListener("click", async () => {
  const to = prompt(`Новое название группы «${GR.cur}»:`, GR.cur);
  if (to == null || to.trim() === GR.cur) return;
  try { await api("/api/group/rename", { shop: GR.shop, from: GR.cur, to }); renameInAnalytics(GR.shop, GR.cur, to.trim()); GR.cur = to.trim(); localStorage.setItem("grpCur", GR.cur); toast("Группа переименована"); loadGroups(); }
  catch (e) { toast(e.message, true); }
});

$("#grpMode").addEventListener("change", async (e) => {
  if (!confirm("Все автоматические группы будут определены заново по новому правилу. Ручные группы не изменятся. Продолжить?")) {
    e.target.value = GR.data.mode; return;
  }
  try { await api("/api/groups/mode", { mode: e.target.value }); toast("Автогруппы пересчитаны"); loadGroups(); }
  catch (err) { toast(err.message, true); }
});

// ---------------- журнал ----------------
async function loadJournal() {
  const d = await pgWait($("#runTable").rows.length ? null : "#runTable", "Загружаем журнал сборов", api("/api/runs", { limit: 50 }));
  const TR = { schedule: "по расписанию", manual: "вручную", backfill: "история", fresh: "по просьбе «Поставок»", export: "перед выгрузкой", export_mart: "перед выгрузкой" };
  $("#runTable").innerHTML = `<thead><tr><th>№</th><th>Начало</th><th>Как</th><th>Что</th><th>Магазины</th><th>Статус</th></tr></thead><tbody>` +
    (d.runs.length ? d.runs.map((r) => `<tr class="clickable" data-id="${r.run_id}"><td>${r.run_id}</td><td>${fmtTime(r.started_at)}</td><td>${TR[r.trigger] || esc(r.trigger)}</td><td>${esc(r.what)}</td><td>${esc(shopNames(r.shops))}</td><td class="status">${chip(r.status)}</td></tr>`).join("") : `<tr class="empty"><td colspan="6">Запусков пока не было</td></tr>`) + "</tbody>";
  $$("#runTable tr.clickable").forEach((tr) => tr.addEventListener("click", () => showRun(+tr.dataset.id)));
  const cov = await pgWait($("#covTable").rows.length ? null : "#covTable", "Считаю полноту данных", api("/api/coverage", {}));
  const n = (v) => (v ? v.toLocaleString("ru-RU") : "");
  $("#covTable").innerHTML = `<thead><tr><th>Магазин</th><th>Источник</th><th>С даты</th><th class="r">Дней</th><th class="r">Есть</th><th class="r">Успешно, пусто</th><th class="r">Пропуск</th><th class="r">Нет доступа</th><th>Последний день</th></tr></thead><tbody>` +
    (cov.items.length ? cov.items.map((c) => `<tr><td>${esc(shopName(c.shop))}</td><td>${esc(c.collector)}</td><td>${esc(c.first_date)}</td><td class="r">${c.days}</td><td class="r">${n(c.days_data)}</td><td class="r">${n(c.days_empty)}</td><td class="r">${n(c.days_missing)}</td><td class="r">${n(c.days_no_access)}</td><td class="status">${(([k, t]) => `<span class="chip ${k}">${t}</span>`)({ data: ["ok", "есть"], empty: ["plain", "успешно, пусто"], missing: ["err", "пропуск"], no_access: ["warn", "нет доступа"], not_configured: ["plain", "не настроено"] }[c.last_status] || ["plain", esc(c.last_status)])}</td></tr>`).join("") : `<tr class="empty"><td colspan="9">Наблюдения записываются с версии 1.8.0 — появятся после первого сбора</td></tr>`) + "</tbody>";
  const l = await api("/api/log", { lines: 300 });
  $("#logBox").innerHTML = l.lines.map((x) => `<div class="${/ ERROR /.test(x) ? "error" : / WARNING /.test(x) ? "warn" : ""}">${esc(x)}</div>`).join("");
}
async function showRun(id) {
  const d = await api("/api/run", { run_id: id });
  $("#runDetail").innerHTML = `<h3 style="margin:18px 0 8px">Запуск ${id}</h3><table class="grid"><thead><tr><th>Магазин</th><th>Сборщик</th><th>Статус</th><th class="r">Строк</th><th class="r">Запросов</th><th class="r">Секунд</th><th>Ошибка</th></tr></thead><tbody>${d.items.map((x) => `<tr><td>${esc(shopName(x.shop))}</td><td>${esc(x.collector)}</td><td class="status">${chip(x.outcome === "no_access" ? "no_access" : x.status)}</td><td class="r">${x.rows == null ? "—" : x.rows === 0 && x.status === "ok" ? "0 (пусто)" : x.rows}</td><td class="r">${x.requests ?? ""}</td><td class="r">${x.seconds ?? ""}</td><td class="err-text">${esc(x.error || "")}</td></tr>`).join("")}</tbody></table><pre class="summary-pre">${esc(d.run?.summary || "")}</pre>`;
}

// ---------------- настройки ----------------
function renderShops() {
  $("#shopList").innerHTML = S.shops.length ? S.shops.map((s) => `<div class="shop-row"><b>${esc(s.name)}</b><span class="muted">Client-Id ${esc(s.client_id || "—")}${s.has_api_key ? " · ключ …" + esc(s.api_key_tail) : " · нет ключа"}${s.perf_client_id ? " · реклама подключена" : ""}</span>${s.enabled ? "" : '<span class="chip plain">выключен</span>'}<div class="acts"><span class="link" data-edit="${esc(s.code)}">Изменить</span></div></div>`).join("") : `<div class="muted small">Магазинов пока нет.</div>`;
  $$("[data-edit]").forEach((a) => a.addEventListener("click", () => openShop(a.dataset.edit)));
}
function openShop(code) {
  editing = code;
  const s = S.shops.find((x) => x.code === code) || {};
  $("#sfTitle").textContent = code ? "Магазин " + (s.name || "") : "Новый магазин";
  $("#sfName").value = s.name || "";
  $("#sfCode").value = s.code || "";
  $("#sfCode").disabled = !!code;
  $("#sfClient").value = s.client_id || "";
  $("#sfKey").value = "";
  $("#sfPerfId").value = s.perf_client_id || "";
  $("#sfPerfSecret").value = "";
  $("#keyHelp").open = !code;   // новый магазин — подсказка о ключах сразу открыта
  $("#sfEnabled").checked = code ? !!s.enabled : true;
  $("#sfDelete").classList.toggle("hidden", !code);
  $("#shopForm").classList.remove("hidden");
  $("#shopForm").scrollIntoView({ behavior: "smooth" });
}
$("#shopAdd").addEventListener("click", () => openShop(null));
$("#sfCancel").addEventListener("click", () => $("#shopForm").classList.add("hidden"));
$("#sfSave").addEventListener("click", async () => {
  try {
    const r = await api("/api/shop/save", { code: editing || $("#sfCode").value, name: $("#sfName").value, client_id: $("#sfClient").value, api_key: $("#sfKey").value, perf_client_id: $("#sfPerfId").value, perf_client_secret: $("#sfPerfSecret").value, enabled: $("#sfEnabled").checked });
    $("#shopForm").classList.add("hidden");
    toast("Сохранено — проверяю доступ");
    await api("/api/probe", { shop: r.shop.code });
    await refresh();
    pollProbe();
  } catch (e) { toast(e.message, true); }
});
$("#sfDelete").addEventListener("click", async () => {
  if (!confirm("Удалить магазин " + editing + " из настроек? Собранные данные останутся в базе.")) return;
  await api("/api/shop/delete", { code: editing });
  $("#shopForm").classList.add("hidden");
  refresh();
});
$("#probeBtn").addEventListener("click", async () => {
  try { await api("/api/probe", { shop: shopSel() || "all" }); toast("Проверка запущена"); pollProbe(); pollProgress(); } catch (e) { toast(e.message, true); }
});
function pollProbe() {
  const t = setInterval(async () => {
    await refresh();
    await loadProbe();
    if (!S.probe_running.length) clearInterval(t);
  }, 2000);
}
async function loadProbe() {
  const d = await api("/api/probe/results", { shop: shopSel() });
  if (!d.results.length) { $("#probeBox").innerHTML = S.probe_running.length ? `<div id="probeProg"></div>` : `<div class="muted small">Проверки ещё не было.</div>`; renderProgress(); return; }
  const by = {};
  d.results.forEach((r) => (by[r.shop] ||= []).push(r));
  $("#probeBox").innerHTML = (S.probe_running.length ? `<div id="probeProg"></div>` : "") + Object.entries(by).map(([code, rows]) => {
    const s = S.shops.find((x) => x.code === code) || {};
    const caps = s.caps || {};
    return `<h3 style="margin:16px 0 6px">${esc(shopName(code))} <span class="muted small">проверено ${fmtTime(caps.checked_at)}</span></h3>
      <div class="caps" style="margin-bottom:8px">${CAPS.map(([k, t]) => `<span class="chip ${caps[k] ? "ok" : "plain"}">${t}${caps[k] ? "" : ": нет"}</span>`).join("")}</div>
      <div class="scroll"><table class="grid"><thead><tr><th>Блок</th><th>Метод</th><th>Результат</th><th>Пояснение</th></tr></thead><tbody>${rows.map((r) => `<tr><td>${esc(r.block)}</td><td class="mono">${esc(r.method)}</td><td class="status">${r.status === "ok" ? '<span class="chip ok">доступно</span>' : chip(r.status)}</td><td class="small">${esc(r.message || "")}</td></tr>`).join("")}</tbody></table></div>`;
  }).join("");
  renderProgress();
}
function renderSettings() {
  const st = S.settings;
  if (document.activeElement && document.activeElement.closest("#tab-settings .form2")) return;
  $("#stEvery").value = st.price_every_hours;
  $("#stRefresh").value = st.refresh_every_hours;
  $("#stDaily").value = st.daily_at;
  $("#stHist").value = st.history_days;
  $("#stPaused").checked = !!st.paused;
  renderTaxes();
  $("#stEvH").value = (st.event_windows_hours || [12, 24]).join(", ");
  $("#stEvP").value = st.event_price_pct;
  $("#stEvB").value = st.event_buyer_pct;
  $("#stEvS").value = st.stock_low_days;
  $("#stEvD").value = st.promo_drop_pct;
  $("#stEvR").value = st.start_rule || "action";
  $("#stEvC").value = st.event_competitor_pct;
  $("#stAdOn").checked = st.ads_alert_on !== false;
  $("#stAdF").value = st.ads_alert_factor;
  $("#stAdM").value = st.ads_alert_min_rub;
  $("#stAdD").value = st.ads_alert_days;
  if (!document.activeElement?.closest(".schemes")) $$("input[name=scheme]").forEach((c) => { c.checked = (st.schemes || ["FBO"]).includes(c.value); });
  $("#about").innerHTML = `<div class="upd ${S.latest ? "new" : ""}">Версия <b>${esc(S.version)}</b> от ${esc(S.release_date)}${S.latest ? ` — доступна <b>${esc(S.latest)}</b>: OMV → Compose → Files → ozon_data → Pull, затем Up` : ""}</div>
    <p class="muted small">Папка данных: <span class="mono">${esc(S.data_dir)}</span></p>
    <details class="changes"><summary>Что нового</summary>${S.changes.map(([v, d, items]) => `<div class="ver"><b>${esc(v)}</b><span>${esc(d)}</span><ul>${items.map((i) => `<li>${esc(i)}</li>`).join("")}</ul></div>`).join("")}</details>`;
}
$("#stSave").addEventListener("click", async () => {
  try {
    await api("/api/settings", { price_every_hours: +$("#stEvery").value, refresh_every_hours: +$("#stRefresh").value, daily_at: $("#stDaily").value, history_days: +$("#stHist").value, paused: $("#stPaused").checked });
    toast("Сохранено");
    refresh();
  } catch (e) { toast(e.message, true); }
});

$("#stEvSave").addEventListener("click", async () => {
  try {
    await api("/api/settings", { event_windows_hours: $("#stEvH").value, event_price_pct: +$("#stEvP").value,
      event_buyer_pct: +$("#stEvB").value, stock_low_days: +$("#stEvS").value, promo_drop_pct: +$("#stEvD").value, start_rule: $("#stEvR").value,
      event_competitor_pct: +$("#stEvC").value, ads_alert_on: $("#stAdOn").checked, ads_alert_factor: +$("#stAdF").value,
      ads_alert_min_rub: +$("#stAdM").value, ads_alert_days: +$("#stAdD").value });
    toast("Сохранено — журнал событий и скидка пересчитываются");
    refresh();
  } catch (e) { toast(e.message, true); }
});

$("#schSave").addEventListener("click", async () => {
  const schemes = $$("input[name=scheme]:checked").map((c) => c.value);
  if (!schemes.length) return toast("Выберите хотя бы одну схему", true);
  try {
    await api("/api/settings", { schemes });
    $("#schNote").textContent = "Сохранено. Заказы по новым схемам загрузятся при следующем сборе — кнопка «Собрать сейчас» → «Заказы».";
    refresh();
  } catch (e) { toast(e.message, true); }
});

function renderFoot() {
  $("#footBar").innerHTML = `Статистика Ozon ${esc(S.version)} · ${esc(S.now_msk)} МСК` + (S.latest ? ` · <span class="link" onclick="showTab('settings')">доступна ${esc(S.latest)}</span>` : "");
  $("#demoNote").classList.toggle("hidden", !S.demo);
}

async function tick() {
  if (tick.pending || document.hidden) return;
  tick.pending = true;
  try {
    await refresh();
    if (S) checkStamp();
    if (TAB.name === "overview") { await loadSlots(); await loadYesterday(); }
    else if (TAB.failed && S && !TAB.busy) await loadTab(TAB.name);
  } finally { tick.pending = false; }
}

(async function init() {
  // сервер может ещё запускаться (обновление, открытие базы): пробуем, пока не ответит
  for (let i = 0; !S && i < 30; i++) {
    await refresh();
    if (!S) { $("#footBar").textContent = "Подключаюсь к серверу…"; await new Promise((r) => setTimeout(r, 2000)); }
  }
  const first = showTab(localStorage.getItem("tab") || "overview");
  if (S) { checkStamp(); loadAhead(first); }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(); });
  setInterval(tick, 10000);
})();


// ---------- плашка: резкий рост расхода на рекламу (общая для всех программ, «Понятно» скрывает везде) ----------
async function loadAdAlerts() {
  try {
    const r = await api("/api/alerts", { ui_url: location.origin + location.pathname.replace(/\/[^/]*$/, "") });
    renderAdAlerts(r.alerts || []);
  } catch (e) { /* не мешаем работе */ }
}
function renderAdAlerts(list) {
  const box = $("#adAlerts");
  if (!box) return;
  box.innerHTML = list.length ? `<div class="banner err adal"><div class="adal-h"><b>Резкий рост расхода на рекламу</b>
    <button class="btn small" data-adall="1">Понятно, скрыть все</button></div>
    ${list.map((a) => `<div class="adal-row"><span>${esc(a.text)}</span><button class="btn small" data-adid="${esc(a.id)}">Понятно</button></div>`).join("")}</div>` : "";
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-adid],[data-adall]");
  if (!b) return;
  try {
    const r = await api("/api/alerts/dismiss", b.dataset.adall ? { all: true } : { ids: [b.dataset.adid] });
    renderAdAlerts(r.alerts || []);
  } catch (err) { toast(err.message, true); }
});
loadAdAlerts();
setInterval(() => { if (!document.hidden) loadAdAlerts(); }, 120000);

/* ── Удобства интерфейса (общие для программ Ozon) ──
   1) шапка длинной таблицы остаётся на экране при прокрутке страницы;
   2) длинное пояснение под заголовком карточки — первая фраза и «?» (по нажатию — весь текст). */
(function () {
  const topH = () => {
    let h = 0;
    for (const el of document.querySelectorAll(window.UIX_BARS || ".top, header.top, .topbar")) {
      const cs = getComputedStyle(el), r = el.getBoundingClientRect();
      // закреплённая полоса считается, только когда она и правда прижата к верху экрана
      if ((cs.position === "sticky" || cs.position === "fixed") && r.height && r.top <= (parseFloat(cs.top) || 0) + 1) h = Math.max(h, r.bottom);
    }
    return Math.max(0, h);
  };
  let queued = false;
  function stick() {
    queued = false;
    const off = topH();
    for (const t of document.querySelectorAll(window.UIX_TABLES || "table.grid")) {
      const head = t.tHead;
      if (!head || !t.offsetParent) continue;
      const box = t.parentElement;      // таблица в своей прокрутке по высоте — там шапка уже своя
      if (box && box.clientHeight + 2 < t.offsetHeight && getComputedStyle(box).overflowY !== "visible") continue;
      const r = t.getBoundingClientRect(), hh = head.getBoundingClientRect().height;
      const tall = r.height > hh * 6 && r.height > 320;
      const y = tall ? Math.min(Math.max(0, off - r.top), r.height - hh * 3) : 0;
      if (y > 0) {
        head.classList.add("stuck");
        head.style.transform = "translateY(" + y + "px)";
      } else if (head.classList.contains("stuck")) {
        head.classList.remove("stuck");
        head.style.transform = "";
      }
    }
  }
  const later = () => { if (!queued) { queued = true; requestAnimationFrame(stick); } };
  addEventListener("scroll", later, { passive: true });
  addEventListener("resize", later);
  document.addEventListener("click", () => setTimeout(later, 50), true);

  const LIMIT = 120;
  function firstSentence(s) {
    const m = s.match(/^(.{20,}?[.!?])\s+(?=[А-ЯЁA-Z«(])/);
    return m && m[1].length < s.length - 15 ? m[1] : null;
  }
  function fold(p) {
    if (p.dataset.fold || p.id || p.children.length) return;
    const full = p.textContent.trim();
    if (full.length <= LIMIT) return;
    const first = firstSentence(full);
    if (!first) return;
    p.dataset.fold = "1";
    p.textContent = "";
    const short = document.createElement("span");
    short.textContent = first;
    const rest = document.createElement("span");
    rest.className = "fold-rest";
    rest.textContent = " " + full.slice(first.length).trim();
    rest.hidden = true;
    const q = document.createElement("button");
    q.type = "button";
    q.className = "fold-q";
    q.textContent = "?";
    q.title = "Подробнее";
    q.setAttribute("aria-expanded", "false");
    q.onclick = (e) => {
      e.preventDefault(); e.stopPropagation();
      rest.hidden = !rest.hidden;
      q.textContent = rest.hidden ? "?" : "×";
      q.title = rest.hidden ? "Подробнее" : "Свернуть";
      q.setAttribute("aria-expanded", String(!rest.hidden));
    };
    p.append(short, rest, " ", q);
  }
  function foldAll() { document.querySelectorAll(window.UIX_FOLD || "p.sub, .card-h p").forEach(fold); }
  let foldQueued = false;
  const foldLater = () => { if (!foldQueued) { foldQueued = true; setTimeout(() => { foldQueued = false; foldAll(); later(); }, 60); } };
  function start() { foldAll(); new MutationObserver(foldLater).observe(document.body, { childList: true, subtree: true }); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
  window.uixFold = foldAll;
  window.uixStick = later;
})();
