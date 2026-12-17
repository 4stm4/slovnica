"use strict";
const $ = (id) => document.getElementById(id);
const esc = (x) =>
  String(x ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
const icons = {
  books: "M3 4h4v16H3zM10 4v16M14 5l4-1 4 15-4 1z",
  find: "M19 11V5a2 2 0 0 0-2-2H5v17h6M8 7h7M8 11h3M20 16a4 4 0 1 1-8 0 4 4 0 0 1 8 0M19 19l3 3",
  tray: "M3 15v4q0 2 2 2h14q2 0 2-2v-4M12 16V3m-5 5 5-5 5 5",
  upload: "M7 16H6A4.5 4.5 0 0 1 6 7a6.2 6.2 0 0 1 12 1 4 4 0 0 1-1 8M12 21V11m-4 4 4-4 4 4",
  plus: "M5 12h14M12 5v14",
  search: "M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0M16 16l5 5",
  x: "M6 6l12 12M6 18 18 6",
  down: "M6 9l6 6 6-6",
  left: "M15 6l-6 6 6 6",
  right: "M9 6l6 6-6 6",
  filters: "M4 7h5m4 0h7M4 17h9m4 0h3M9 4v6m6 4v6",
  refresh: "M20.5 10A8.5 8.5 0 0 0 6 6L3 9m0-6v6h6m-5.5 5A8.5 8.5 0 0 0 18 18l3-3m0 6v-6h-6",
  desc: "M12 3v18m-6-6 6 6 6-6",
  asc: "M12 21V3m-6 6 6-6 6 6",
  download: "M3 15v4q0 2 2 2h14q2 0 2-2v-4M12 3v13m-5-5 5 5 5-5",
  sort: "M7 20V4L3 8m14-4v16l4-4",
};
function icon(k, size = 18) {
  return (
    '<svg width="' +
    size +
    '" height="' +
    size +
    '" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="' +
    icons[k] +
    '"/></svg>'
  );
}
document
  .querySelectorAll("[data-icon]")
  .forEach((el) => (el.innerHTML = icon(el.dataset.icon, el.dataset.icon === "upload" ? 25 : 18)));
const number = (n) => Number(n).toLocaleString("ru");
const pretty = (d) =>
  d
    ? new Date(d)
        .toLocaleDateString("ru", { day: "numeric", month: "short", year: "numeric" })
        .replace(/ г\.$/, "")
    : "";
const sources = {
  _upload: "Мои файлы",
  _local: "С диска",
  _model: "Поиск модели",
  archive: "Internet Archive",
  wikisource: "Викитека",
  wikibooks: "Викиучебник",
  wikiversity: "Викиверситет",
  wikinews: "Викиновости",
  wikiquote: "Викицитатник",
  wikipedia: "Википедия",
  wikivoyage: "Викигид",
  pilot: "Викитека · пилот",
  wayback: "Wayback Machine",
  torrents: "BitTorrent",
};
const types = {
  educational: "Учебный текст",
  news: "Новости",
  encyclopedia: "Энциклопедия",
  travel: "Путеводитель",
  quotations: "Цитаты",
  subtitles: "Субтитры",
  story: "Рассказ",
};
const states = { ready: "Готов", review: "На проверке", duplicate: "Повтор", excluded: "Исключён" };
const reasons = {
  failed: "Ошибка загрузки",
  no_text: "Нет текста",
  invalid: "Ошибка описания",
  retry: "Ожидает повтора",
  no_candidates: "Ничего не найдено",
  no_match: "Нет подходящего текста",
  search_error: "Ошибка поиска",
  empty: "Ничего не найдено",
};
const headings = { catalog: "Каталог текстов", missing: "Не найдено", uploads: "Загрузки" };
const names = (dict, key) => (Object.hasOwn(dict, key) ? dict[key] : key);
const prettySource = (k) => names(sources, k);
const prettyType = (k) => names(types, k);
const fmt = (k) => ({ wiki: "WIKI", segments: "JSON" })[k] || String(k).toUpperCase();
const status = (cls, label) => '<span class="status ' + esc(cls) + '">' + esc(label) + "</span>";
const option = (value, name) => '<option value="' + esc(value) + '">' + esc(name) + "</option>";
const params = (data) => new URLSearchParams(data).toString();
const pageSize = 20;
let meta,
  tab,
  offset = 0,
  filters = {},
  rows = [],
  generation = 0,
  waitSearch,
  toastTimer,
  poll,
  selectedGap,
  mode,
  files = [],
  sending = false,
  readToken = 0,
  pickTimer,
  pickToken = 0;
async function api(path, method = "GET", opts = {}) {
  const r = await fetch("/api/" + path, { method, headers: { "X-Slovnica": "1" }, ...opts });
  const data = await r.json().catch(() => ({ error: "Сервер не ответил" }));
  if (!r.ok || data.error) throw new Error(data.error || "Ошибка сервера");
  return data;
}
function toast(text) {
  $("toast").textContent = text;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("toast").hidden = true), 4500);
}
function notice(message) {
  $("notice").hidden = !message;
  $("notice").textContent = message;
}
function customSelect(key, label, items) {
  const choices = option("", label) + items.map(([v, name]) => option(v, name)).join("");
  return (
    '<label class="select"><select aria-label="' +
    label +
    '" data-filter="' +
    key +
    '">' +
    choices +
    "</select>" +
    icon("down", 16) +
    "</label>"
  );
}
function buildFilters() {
  const arr = (keys, format) => keys.map((k) => [k, format(k)]);
  let controls = "";
  if (tab === "catalog") {
    controls =
      customSelect("source", "Все источники", arr(meta.sources, prettySource)) +
      customSelect("kind", "Вид текста", arr(meta.kinds, prettyType)) +
      customSelect("fmt", "Формат", arr(meta.formats, fmt)) +
      customSelect("state", "Статус", Object.entries(states));
  } else if (tab === "missing") {
    controls = customSelect("resolved", "Открытые", [["1", "Заполненные"]]);
  } else
    controls = customSelect("state", "Все статусы", [
      ["pending", "В работе"],
      ["done", "Завершены"],
      ["failed", "С ошибкой"],
    ]);
  const area = $("options");
  if (area.dataset.last !== controls) {
    area.innerHTML = controls;
    area.dataset.last = controls;
  }
  area.querySelectorAll("select").forEach((el) => (el.value = filters[el.dataset.filter] || ""));
  $("reset").hidden = !(Object.values(filters).some(Boolean) || $("query").value);
}
function updateMeta(data) {
  const finished = meta?.pending > 0 && data.pending === 0;
  meta = data;
  Object.assign(types, meta.types);
  for (const [key, id] of [
    ["missing", "gapBadge"],
    ["pending", "loadBadge"],
  ]) {
    $(id).textContent = number(meta[key]);
    $(id).hidden = !meta[key];
  }
  if (finished && tab !== "uploads") toast("Обработка завершена. Результат в разделе «Загрузки».");
  buildFilters();
  clearTimeout(poll);
  if (meta.pending) poll = setTimeout(refresh, 1600);
}
function head() {
  if (tab === "catalog") {
    const byTitle = filters.order === "title";
    return (
      '<div class="grid head catalog"><div><button data-sort="title">Название ' +
      icon(byTitle ? "asc" : "sort", 14) +
      '</button></div><div>Источник</div><div class="filetype">Формат</div><div>Статус</div><div class="date"><button data-sort="date">Добавлено ' +
      icon(byTitle ? "sort" : filters.order === "oldest" ? "asc" : "desc", 14) +
      "</button></div><div></div></div>"
    );
  }
  const titles =
    tab === "missing"
      ? ["Запрос или название", filters.resolved ? "Связанный текст" : "Причина", "Дата"]
      : ["Файл", "Результат", "Загружен"];
  return (
    '<div class="grid head ' +
    tab +
    '"><div>' +
    titles[0] +
    "</div><div>" +
    titles[1] +
    '</div><div class="date">' +
    titles[2] +
    '</div><div class="rowActions"></div></div>'
  );
}
function entry(r, n) {
  const o = r.origin;
  const author = [o.author || prettyType(o.kind), o.year].filter(Boolean).join(" · ");
  return (
    '<div class="grid entry catalog" role="button" tabindex="0" data-read="' +
    r.id +
    '">' +
    '<div class="person"><span class="book b' +
    (parseInt(r.id.slice(0, 6), 16) % 6) +
    '" aria-hidden="true"><i></i></span><div>' +
    '<div class="title clip" title="' +
    esc(r.title) +
    '">' +
    esc(r.title) +
    "</div>" +
    '<small class="subtitle clip">' +
    esc(author) +
    '</small><div class="mobileMeta clip">' +
    esc(prettySource(o.source)) +
    " · " +
    esc(fmt(o.format)) +
    "</div></div></div>" +
    '<div class="source clip">' +
    esc(prettySource(o.source)) +
    (r.origin_count > 1 ? ' <span class="muted">+' + number(r.origin_count - 1) + "</span>" : "") +
    "</div>" +
    '<div class="filetype"><span class="format">' +
    esc(fmt(o.format)) +
    "</span></div><div>" +
    status(r.state, states[r.state]) +
    "</div>" +
    '<div class="date">' +
    pretty(r.created) +
    '</div><div class="arrow">' +
    icon("right", 16) +
    "</div></div>"
  );
}
function missing(r, n) {
  const detail = r.detail ? '<div class="explain">' + esc(r.detail) + "</div>" : "";
  const reason = r.doc
    ? '<button class="quiet" data-read="' + r.doc + '">' + esc(r.linked_title) + "</button>"
    : esc(reasons[r.reason] || r.reason);
  return (
    '<div class="grid entry missing"><div class="first"><div class="title clip">' +
    esc(r.title) +
    '</div><small class="subtitle">' +
    esc(prettySource(r.source)) +
    "</small>" +
    detail +
    '</div><div class="reason">' +
    reason +
    '</div><div class="date">' +
    pretty(r.created) +
    '</div><div class="rowActions">' +
    (r.doc
      ? '<button class="quiet" data-unlink="' + n + '">Убрать связь</button>'
      : '<button class="secondary" data-fill="' +
        n +
        '">' +
        icon("plus", 16) +
        "Добавить текст</button>") +
    "</div></div>"
  );
}
function uploadRow(r) {
  const out = r.outcome || {},
    done = r.finished && r.status === "done";
  const label = !r.finished
    ? r.status === "retry"
      ? "Повтор позже"
      : r.status === "queued"
        ? "В очереди"
        : "Обработка"
    : !done
      ? "Ошибка"
      : out.new === 0
        ? "Уже в каталоге"
        : out.total === 1
          ? "Добавлен"
          : "Новых · " + number(out.new);
  const details = [
    r.filename !== r.title ? r.filename : "",
    r.summary
      ? number(r.summary.saved) +
        " принято · " +
        number(r.summary.duplicates) +
        " повторов · " +
        number(r.summary.rejected) +
        " ошибок"
      : "",
    "",
    out.linked ? "Пропуск заполнен" : "",
    out.notice,
    r.error,
  ].filter(Boolean);
  return (
    '<div class="grid entry uploads"><div class="first"><div class="title clip">' +
    esc(r.title) +
    '</div><div class="explain">' +
    details.map(esc).join("<br>") +
    "</div></div><div>" +
    status(!r.finished ? "running" : !done ? "failed" : out.new ? "ready" : "duplicate", label) +
    '</div><div class="date">' +
    pretty(r.submitted) +
    '</div><div class="rowActions">' +
    (r.bundled ? '<button class="quiet" data-bundle="' + r.task + '">Состав</button>' : "") +
    (out.doc ? '<button class="secondary" data-read="' + out.doc + '">Читать</button>' : "") +
    "</div></div>"
  );
}
function empty() {
  const art =
    '<svg width="138" height="94" viewBox="0 0 138 94" fill="none" aria-hidden="true"><ellipse cx="67" cy="84" rx="64" ry="6" fill="#edf1ed"/><g stroke="#315b4c" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M113 64H23c-13 0-13 18 0 18h90z" fill="#497666"/><path d="M113 67H25c-8 0-8 12 0 12h88" fill="#fff8ec"/><path d="M34 46h83c12 0 12 18 0 18H34z" fill="#d8a65a"/><path d="M34 49h80c8 0 8 12 0 12H34" fill="#fff8ec"/><path d="M44 54v18l6-4 6 4V54" fill="#d8a65a"/><g transform="rotate(-10 102 42)"><path d="M104 21H28c-15 0-15 22 0 22h76Z" fill="#bbcec3"/><path d="M104 25H29a7 7 0 0 0 0 14h75" fill="#fff8ec"/><path d="M39 32h57" stroke="#dbceb6"/></g><path d="m14 17 4 4m8-13 2 7m93-4-3 9m13 1-7 4" stroke="#d8a65a"/></g></svg>';
  const filtered = Boolean(
    $("query").value || Object.entries(filters).some(([k, v]) => k !== "order" && v),
  );
  const text = filtered
    ? ["Ничего не найдено", "Измените запрос или сбросьте фильтры."]
    : tab === "catalog"
      ? ["Каталог пока пуст", "Добавьте книгу, папку или архив. Словница проверит тексты на повторы."]
      : tab === "missing"
        ? [
            "Открытых пропусков нет",
            "Здесь появятся неудачные поиски и публикации, которые не удалось загрузить.",
          ]
        : ["Загрузок пока нет", "Здесь будут видны результаты ручного добавления файлов и текстов."];
  return (
    '<div class="empty">' +
    art +
    "<h2>" +
    text[0] +
    "</h2><p>" +
    text[1] +
    "</p>" +
    (filtered
      ? '<button class="secondary" data-reset>Сбросить фильтры</button>'
      : tab !== "missing"
        ? '<button class="secondary" data-add>Добавить текст</button>'
        : "") +
    "</div>"
  );
}
function pagination(total) {
  $("pager").hidden = !total;
  $("pager").innerHTML =
    "<span>" +
    number(offset + 1) +
    "–" +
    number(offset + rows.length) +
    " из " +
    number(total) +
    '</span><div class="align"><button class="iconBtn" data-page="-1" aria-label="Назад" ' +
    (!offset ? "disabled" : "") +
    ">" +
    icon("left", 15) +
    "</button><span>" +
    number(offset / pageSize + 1) +
    " / " +
    number(Math.ceil(total / pageSize)) +
    '</span><button class="iconBtn" aria-label="Дальше" data-page="1" ' +
    (offset + rows.length >= total ? "disabled" : "") +
    ">" +
    icon("right", 15) +
    "</button></div>";
}
async function refresh() {
  const mine = ++generation;
  $("area").setAttribute("aria-busy", "true");
  try {
    const [data, result] = await Promise.all([
      api("summary"),
      api(tab + "?" + params({ q: $("query").value.trim(), limit: pageSize, offset, ...filters })),
    ]);
    if (mine !== generation) return;
    if (offset && offset >= result.total) {
      offset = Math.max(0, Math.ceil(result.total / pageSize) - 1) * pageSize;
      return refresh();
    }
    notice("");
    updateMeta(data);
    rows = result.items;
    $("total").textContent = number(result.total);
    const draw = tab === "catalog" ? entry : tab === "missing" ? missing : uploadRow;
    const html = rows.length ? head() + rows.map(draw).join("") : empty();
    if ($("rows").dataset.tab !== tab || $("rows").innerHTML !== html) $("rows").innerHTML = html;
    $("rows").dataset.tab = tab;
    pagination(result.total);
  } catch (err) {
    if (mine === generation) {
      notice(err.message);
      $("rows").textContent = "";
      $("pager").hidden = true;
      $("total").textContent = "";
      if (meta?.pending) poll = setTimeout(refresh, 5000);
    }
  } finally {
    if (mine === generation) $("area").setAttribute("aria-busy", "false");
  }
}
function reset() {
  filters = {};
  offset = 0;
  $("query").value = "";
  $("options").classList.remove("show");
  $("mobileToggle").setAttribute("aria-expanded", "false");
  refresh();
}
function placeholder() {
  $("query").placeholder =
    tab === "catalog"
      ? innerWidth <= 740
        ? "Поиск по каталогу"
        : "Название, автор или фрагмент текста"
      : tab === "missing"
        ? "Поиск по запросу или названию"
        : "Название или имя файла";
}
window.addEventListener("resize", placeholder);
function go() {
  tab = Object.hasOwn(headings, location.hash.slice(1)) ? location.hash.slice(1) : "catalog";
  document.querySelectorAll("nav a").forEach((el) => {
    if (el.hash === "#" + tab) el.setAttribute("aria-current", "page");
    else el.removeAttribute("aria-current");
  });
  $("heading").textContent = headings[tab];
  document.title = headings[tab] + " · Словница";
  placeholder();
  for (const d of document.querySelectorAll("dialog[open]")) if (!sending) d.close();
  reset();
}
$("query").oninput = () => {
  clearTimeout(waitSearch);
  offset = 0;
  waitSearch = setTimeout(refresh, 220);
};
$("options").onchange = (e) => {
  if (e.target.value) filters[e.target.dataset.filter] = e.target.value;
  else delete filters[e.target.dataset.filter];
  offset = 0;
  refresh();
};
$("mobileToggle").onclick = () => {
  $("mobileToggle").setAttribute("aria-expanded", String($("options").classList.toggle("show")));
};
$("refresh").onclick = refresh;
$("reset").onclick = reset;
$("area").addEventListener("keydown", (e) => {
  if (e.target.matches(".entry[data-read]") && ["Enter", " "].includes(e.key)) {
    e.preventDefault();
    e.target.click();
  }
});
$("area").onclick = async (e) => {
  const el = e.target.closest("button,[data-read]");
  if (!el) return;
  const d = el.dataset;
  if (d.read) return read(d.read);
  if (d.bundle) return showBundle(d.bundle);
  if (d.page) {
    offset += Number(d.page) * pageSize;
    scrollTo(0, 0);
    return refresh();
  }
  if ("add" in d) return openAdd();
  if ("reset" in d) return reset();
  if (d.sort) {
    filters.order =
      d.sort === "title"
        ? filters.order === "title"
          ? "recent"
          : "title"
        : filters.order === "oldest"
          ? "recent"
          : "oldest";
    offset = 0;
    return refresh();
  }
  if (d.fill !== undefined) return openAdd(rows[Number(d.fill)]);
  if (d.unlink !== undefined) {
    try {
      await api("missing/" + rows[Number(d.unlink)].key + "/link", "DELETE");
      toast("Связь снята. Текст остался в каталоге.");
      refresh();
    } catch (err) {
      notice(err.message);
    }
  }
};
window.addEventListener("hashchange", go);

function readerStart(name) {
  $("readMode").textContent = name;
  $("content").textContent = "Загружаем…";
  $("readFoot").replaceChildren();
  if (!$("reader").open) $("reader").showModal();
  $("reader").scrollTop = 0;
  return ++readToken;
}
function arrows(prev, next) {
  return (
    '<button class="secondary" id="prev" aria-label="Предыдущая страница" ' +
    (!prev ? "disabled" : "") +
    ">" +
    icon("left") +
    '</button><button class="secondary" id="next" aria-label="Следующая страница" ' +
    (!next ? "disabled" : "") +
    ">" +
    icon("right") +
    "</button>"
  );
}
function sourceDetail(o) {
  const path =
    [o.meta.relative_path, Array.isArray(o.meta.member_path) ? o.meta.member_path.join(" → ") : ""]
      .filter(Boolean)
      .join(" → ") ||
    o.meta.filename ||
    "";
  const url = /^https:\/\//.test(o.url)
    ? '<a href="' + esc(o.url) + '" target="_blank" rel="noopener noreferrer">Открыть источник ↗</a>'
    : "";
  return (
    "<p><b>" +
    esc(prettySource(o.source)) +
    "</b> · " +
    esc(o.title) +
    " · " +
    esc(fmt(o.format)) +
    (path ? "<br>" + esc(path) : "") +
    (o.license && o.license !== "unknown" ? "<br>" + esc(o.license) : "") +
    " " +
    url +
    "</p>"
  );
}
async function read(id, start = 0, back = null) {
  const mine = readerStart("Просмотр текста");
  try {
    const doc = await api("text/" + id + "?offset=" + start);
    if (mine !== readToken) return;
    const origin = doc.origins[0];
    const metaLine = [
      origin?.meta?.author,
      origin?.meta?.year,
      prettyType(doc.kind),
      number(doc.characters) + " зн.",
    ].filter(Boolean);
    $("content").innerHTML =
      '<h2 id="readTitle">' +
      esc(doc.title) +
      '</h2><p class="muted">' +
      metaLine.map(esc).join(" · ") +
      "</p>" +
      status(doc.state, states[doc.state]) +
      (doc.related ? ' <button class="quiet" id="compare">Открыть похожий текст</button>' : "") +
      "<details><summary>Источники · " +
      number(doc.origin_count) +
      "</summary>" +
      doc.origins.map(sourceDetail).join("") +
      (doc.origin_count > doc.origins.length ? "<small>Показаны первые 25 источников.</small>" : "") +
      "</details><article></article>";
    $("content").querySelector("article").textContent = doc.text;
    $("readFoot").innerHTML =
      (back ? '<button id="back" class="quiet">' + icon("left", 14) + "Назад</button>" : "") +
      '<a class="secondary btn" href="/api/text/' +
      doc.id +
      '/download" download>' +
      icon("download", 16) +
      "Скачать TXT</a>" +
      (doc.characters > 8000
        ? '<span class="muted">' +
          (start / 8000 + 1) +
          " / " +
          Math.ceil(doc.characters / 8000) +
          "</span>" +
          arrows(start, doc.next_offset)
        : "");
    if ($("prev")) {
      $("prev").onclick = () => read(id, start - 8000, back);
      $("next").onclick = () => read(id, doc.next_offset, back);
    }
    if ($("compare")) $("compare").onclick = () => read(doc.related, 0, () => read(id, start, back));
    if (back) $("back").onclick = back;
  } catch (e) {
    if (mine === readToken) $("content").textContent = e.message;
  }
}
async function showBundle(task, start = 0) {
  const mine = readerStart("Состав загрузки");
  try {
    const r = await api("bundle/" + task + "?offset=" + start);
    if (mine !== readToken) return;
    $("content").innerHTML =
      '<h2 id="readTitle">Файлы в загрузке</h2>' +
      r.entries
        .map(
          (x) =>
            '<div class="member"><div>' +
            esc(x.path.join(" → ")) +
            '<div class="explain">' +
            esc(x.error || (x.fresh ? "Новый текст" : "Уже в каталоге")) +
            "</div></div>" +
            (x.doc ? '<button class="secondary" data-inside="' + x.doc + '">Читать</button>' : "") +
            "</div>",
        )
        .join("") +
      (!r.entries.length ? "<p>Нет записей на этой странице.</p>" : "");
    $("content")
      .querySelectorAll("[data-inside]")
      .forEach(
        (btn) => (btn.onclick = () => read(btn.dataset.inside, 0, () => showBundle(task, start))),
      );
    $("readFoot").innerHTML = arrows(start, r.entries.length === 30);
    $("prev").onclick = () => showBundle(task, start - 30);
    $("next").onclick = () => showBundle(task, start + 30);
  } catch (e) {
    if (mine === readToken) $("content").textContent = e.message;
  }
}
for (const d of document.querySelectorAll("dialog")) {
  d.querySelectorAll("[data-close]").forEach(
    (b) =>
      (b.onclick = () => {
        if (!sending) d.close();
      }),
  );
  d.addEventListener("cancel", (e) => {
    if (sending) e.preventDefault();
  });
}
function error(msg) {
  $("error").textContent = msg;
  $("error").hidden = !msg;
}
function openAdd(gap = null) {
  if (!meta) {
    notice("Нет связи с каталогом. Нажмите «Обновить».");
    return;
  }
  selectedGap = gap;
  $("uploadForm").reset();
  files = [];
  $("addTitle").textContent = gap ? "Заполнить пропуск" : "Добавить текст";
  $("target").hidden = !gap;
  $("target").textContent = gap ? "Искали «" + gap.title + "»" : "";
  $("kind").innerHTML =
    option("", "По формату файла") +
    Object.entries(meta.types)
      .map(([v, n]) => option(v, n))
      .join("");
  $("files").accept = meta.extensions.join(",");
  $("pickQuery").value = "";
  $("pickResults").replaceChildren();
  $("tabs").querySelector('[data-mode="pick"]').hidden = !gap;
  $("uploadProgress").hidden = true;
  $("name").value = gap?.title.slice(0, 300) || "";
  setMode("files");
  $("addDialog").showModal();
  $("addDialog").scrollTop = 0;
}
function setMode(value) {
  mode = value;
  error("");
  for (const b of $("tabs").children) b.setAttribute("aria-pressed", String(b.dataset.mode === mode));
  for (const m of ["files", "paste", "pick"]) $(m + "Pane").hidden = m !== mode;
  $("metadata").hidden = mode === "pick";
  $("send").hidden = mode === "pick";
  $("charsetField").hidden = mode !== "files";
  $("name").placeholder = mode === "paste" ? "Введите название" : "По имени файла";
  if (mode === "pick") pickList();
  updateFiles();
}
function updateFiles() {
  $("drop").hidden = files.length > 0;
  $("chosen").hidden = !files.length;
  $("titleField").hidden = mode === "files" && files.length > 1;
  $("send").textContent =
    mode === "paste" ? "Добавить" : files.length > 1 ? "Загрузить (" + files.length + ")" : "Загрузить";
  $("hint").textContent = selectedGap
    ? "Пропуск закроется, если получен один готовый текст без ошибок."
    : "Одинаковые тексты хранятся в одном экземпляре.";
  if (files.length) {
    const size = files.reduce((sum, f) => sum + f.size, 0);
    $("chosen").innerHTML =
      '<div class="align"><strong>' +
      esc(files.length === 1 ? files[0].name : "Файлов выбрано · " + number(files.length)) +
      '</strong><button type="button" class="iconBtn" id="remove" aria-label="Очистить выбор">' +
      icon("x", 16) +
      "</button></div><small>" +
      esc(
        size > 1048576 ? (size / 1048576).toFixed(1) + " МиБ" : number(Math.ceil(size / 1024)) + " КиБ",
      ) +
      (files.length > 1
        ? " · " +
          files
            .slice(0, 3)
            .map((f) => esc(f.name))
            .join(", ") +
          (files.length > 3 ? "…" : "")
        : "") +
      "</small>";
    $("remove").onclick = () => {
      files = [];
      error("");
      updateFiles();
    };
  }
}
function onFiles(batch) {
  const allowed = batch.filter((f) => meta.extensions.some((x) => f.name.toLowerCase().endsWith(x)));
  if (selectedGap && allowed.length > 1) {
    error("Для этого пропуска выберите один файл или архив.");
    return;
  }
  files = allowed;
  updateFiles();
  error(
    allowed.length !== batch.length
      ? "Пропущено файлов неподдерживаемого формата: " + (batch.length - allowed.length) + "."
      : "",
  );
}
$("add").onclick = () => openAdd();
$("tabs").onclick = (e) => {
  if (e.target.dataset.mode && !sending) setMode(e.target.dataset.mode);
};
$("choose").onclick = () => $("files").click();
$("chooseFolder").onclick = () => $("folder").click();
for (const k of ["files", "folder"])
  $(k).onchange = (e) => {
    onFiles([...e.target.files]);
    e.target.value = "";
  };
$("drop").ondragover = (e) => {
  e.preventDefault();
  $("drop").classList.add("hover");
};
$("drop").ondragleave = () => $("drop").classList.remove("hover");
$("drop").ondrop = (e) => {
  e.preventDefault();
  $("drop").classList.remove("hover");
  if (!sending) onFiles([...e.dataTransfer.files]);
};
async function pickList(start = 0) {
  const token = ++pickToken;
  try {
    const data = await api(
      "catalog?" + params({ q: $("pickQuery").value.trim(), limit: 8, offset: start, state: "ready" }),
    );
    if (token !== pickToken) return;
    $("pickResults").innerHTML =
      data.items
        .map(
          (r) =>
            '<button type="button" class="pick" data-pick="' +
            r.id +
            '"><span>' +
            esc(r.title) +
            "<br><small>" +
            esc([r.origin.author, prettySource(r.origin.source)].filter(Boolean).join(" · ")) +
            '</small></span><span class="asLink">Связать</span></button>',
        )
        .join("") +
      (data.total > 8
        ? '<div class="pager"><button type="button" class="quiet" id="pickPrev" ' +
          (!start ? "disabled" : "") +
          '>Назад</button><button type="button" class="quiet" id="pickNext" ' +
          (start + 8 >= data.total ? "disabled" : "") +
          ">Дальше</button></div>"
        : "") +
      (data.total === 0 ? '<p class="explain">Готовых текстов по этому запросу нет.</p>' : "");
    if ($("pickNext")) {
      $("pickNext").onclick = () => pickList(start + 8);
      $("pickPrev").onclick = () => pickList(start - 8);
    }
    $("pickResults").scrollTop = 0;
  } catch (e) {
    error(e.message);
  }
}
$("pickQuery").oninput = () => {
  clearTimeout(pickTimer);
  pickTimer = setTimeout(() => pickList(), 200);
};
$("pickResults").onclick = async (e) => {
  const btn = e.target.closest("[data-pick]");
  if (!btn || sending) return;
  try {
    sending = true;
    await api("missing/" + selectedGap.key + "/link/" + btn.dataset.pick, "POST");
    $("addDialog").close();
    toast("Пропуск заполнен текстом из каталога.");
    refresh();
  } catch (err) {
    error(err.message);
  } finally {
    sending = false;
  }
};
function sendFile(file, info, index, total) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/upload");
    xhr.setRequestHeader("X-Slovnica", "1");
    xhr.setRequestHeader("X-Upload-Meta", encodeURIComponent(JSON.stringify(info)));
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) $("progress").value = (100 * (index + e.loaded / e.total)) / total;
    };
    xhr.onerror = () => reject(new Error("Нет соединения с сервером"));
    xhr.onload = () => {
      let r;
      try {
        r = JSON.parse(xhr.responseText);
      } catch {}
      if (xhr.status === 202 && r?.id) resolve(r);
      else reject(new Error(r?.error || "Ошибка при отправке файла"));
    };
    xhr.send(file);
  });
}
$("uploadForm").onsubmit = async (e) => {
  e.preventDefault();
  if (sending || mode === "pick") return;
  error("");
  const batch =
    mode === "paste"
      ? [new File([$("body").value], "Вставленный текст.txt", { type: "text/plain" })]
      : files;
  const title = $("name").value.trim();
  if (mode === "paste" && (!title || !$("body").value.trim()))
    return error("Введите название и текст.");
  if (!batch.length) return error("Выберите файл.");
  if ($("year").value && !/^\d{1,4}$/.test($("year").value)) return error("Укажите год цифрами.");
  const base = {
    gap: selectedGap?.key || "",
    title: batch.length === 1 ? title : "",
    author: $("author").value.trim(),
    kind: $("kind").value,
    year: $("year").value,
    charset: mode === "paste" ? "" : $("charset").value,
  };
  const controls = $("addDialog").querySelectorAll("button,input,textarea,select");
  controls.forEach((b) => (b.disabled = true));
  sending = true;
  $("progress").value = 0;
  $("uploadProgress").hidden = false;
  const failed = [],
    messages = [];
  try {
    for (let i = 0; i < batch.length; i++) {
      const f = batch[i];
      $("progressLabel").textContent = i + 1 + " из " + batch.length + " · " + f.name;
      try {
        await sendFile(f, { ...base, name: f.name, path: f.webkitRelativePath || "" }, i, batch.length);
      } catch (err) {
        failed.push(f);
        messages.push(f.name + " — " + err.message);
      }
    }
  } finally {
    sending = false;
    controls.forEach((b) => (b.disabled = false));
    $("uploadProgress").hidden = true;
  }
  if (failed.length) {
    if (mode === "files") {
      files = failed;
      updateFiles();
    }
    error(
      "Принято файлов: " + (batch.length - failed.length) + ".\n" + messages.slice(0, 4).join("\n"),
    );
    refresh();
    return;
  }
  $("addDialog").close();
  toast("Отправлено на проверку · " + number(batch.length));
  if (location.hash === "#uploads") reset();
  else location.hash = "uploads";
};
go();
