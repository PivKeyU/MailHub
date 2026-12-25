"use strict";
// Mail is untrusted: everything goes into the page through textContent, never innerHTML.

const $ = (id) => document.getElementById(id);
const el = (tag, props = {}, ...children) => {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
};

let account = ""; // the list shows this mailbox, or this group, or everything
let group = "";
let view = ""; // "codes": only mail with a one-time code, "files": only mail with attachments
let messages = [];
let accounts = [];
let unread = {}; // mailbox -> number of mails not opened yet
let newest = 0; // id of the newest mail the page knows of
let onlyUnread = false;
let listRequest = 0; // answers to outdated list requests are ignored
let openId = null;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

class LoggedOut extends Error {}

async function api(path, options) {
  const r = await fetch("api/" + path, options);
  if (r.status === 401) {
    showLogin();
    throw new LoggedOut();
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(data.error || "服务器出错 (" + r.status + ")"), { status: r.status, data });
  return data;
}

const post = (path, data = {}) =>
  api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });

function copyButton(label, text) {
  const b = el("button", { type: "button", textContent: label, onclick: async () => {
    try {
      await navigator.clipboard.writeText(text);
      b.textContent = "✓ 已复制";
      b.classList.add("copied");
      bump(b);
    } catch { b.textContent = "复制失败，请手动选择"; }
    setTimeout(() => { b.textContent = label; b.classList.remove("copied"); }, 2000);
  } });
  return b;
}

function showLogin() {
  listRequest++;
  $("boot").hidden = true;
  messages = [];
  accounts = [];
  openId = null;
  $("messages").replaceChildren();
  $("reader").replaceChildren();
  $("settings").replaceChildren();
  $("settings").hidden = true;
  document.body.classList.remove("configuring"); // so that the settings are loaded again when next opened
  $("dialog").close();
  toggleMenu(false);
  $("app").hidden = true;
  openLogin();
  $("login").hidden = false;
  $("password").focus();
}

const SVG = "http://www.w3.org/2000/svg";
function badge(brand) {
  const svg = document.createElementNS(SVG, "svg"), use = document.createElementNS(SVG, "use");
  svg.setAttribute("class", "badge");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#logo-" + brand);
  svg.append(use);
  return svg;
}

const boxOf = (name) => accounts.find((a) => a.account === name);
const brandOf = (name) => boxOf(name)?.brand ?? "other"; // mail of a deleted mailbox may still be here

async function showApp() {
  const first = await api("accounts");
  ({ accounts, unread, newest } = first);
  await morph("enter", () => {
    $("boot").hidden = true;
    $("login").hidden = true;
    $("app").hidden = false;
    renderAccounts();
  });
  if (!accounts.length) location.hash = "#/settings"; // nothing to read yet
  await Promise.all([loadList(), route()]);
  watch();
}

// Only a 401 means signed out. After any other failure the session is still good, so keep trying.
async function start() {
  for (;;) {
    try {
      await showApp();
      return true;
    } catch (e) {
      if (e instanceof LoggedOut) return false;
      $("login").hidden = true;
      $("boot").hidden = false;
      await sleep(3000);
    }
  }
}

// --- accounts ---

const STATES = { ok: "收信正常", failing: "收信失败", starting: "正在连接", paused: "已暂停" };

const HOME = [
  ["", "全部邮件", "M3 6h18v12H3zM3 7l9 7 9-7"],
  ["unread", "未读", "M20 11v7H4V8h9M4 9l8 6 4.500-3.400M19 7.500a2 2 0 1 0 0-4 2 2 0 0 0 0 4z"],
  ["codes", "验证码", "M8 15.500a3.500 3.500 0 1 0 0-7 3.500 3.500 0 0 0 0 7zM11.500 12H21v3.500M17 12v2.500"],
  ["files", "附件", "m19.500 11.500-7.700 7.700a4.600 4.600 0 0 1-6.500-6.500l8-8a3.100 3.100 0 0 1 4.400 4.400l-8 8a1.500 1.500 0 0 1-2.200-2.200l7.300-7.300"],
];
const FOLDER = "M3 6h6l2 2.500h10V19H3z", TWIST = "m9 6 6 6-6 6";

function icon(d, className = "") {
  const svg = document.createElementNS(SVG, "svg"), path = document.createElementNS(SVG, "path");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", className);
  svg.setAttribute("aria-hidden", "true");
  path.setAttribute("d", d);
  svg.append(path);
  return svg;
}

// What is folded away on the left stays so in this browser. The settings start folded.
const folded = new Set(JSON.parse(localStorage.getItem("mailhub-folded") ?? '["nav-settings"]'));
function fold(id, away) {
  if (away) folded.add(id); else folded.delete(id);
  localStorage.setItem("mailhub-folded", JSON.stringify([...folded]));
}

function renderParts() {
  for (const b of document.querySelectorAll("#nav .trunk")) {
    const id = b.getAttribute("aria-controls");
    b.ariaExpanded = String(!folded.has(id));
    $(id).hidden = folded.has(id);
  }
  glide($("places"));
}

const isShown = (now) => account === now.account && group === now.group && view === now.view && onlyUnread === now.onlyUnread;

// Shows other mail in the list: a mailbox, a group, or one of the entries under "主页".
function choose({ account: a = "", group: g = "", view: v = "", onlyUnread: u = false }) {
  const same = isShown({ account: a, group: g, view: v, onlyUnread: u });
  [account, group, view, onlyUnread] = [a, g, v, u];
  toggleMenu(false);
  if (settingsSection() !== null || narrow.matches) location.hash = ""; // on a phone the open mail covers the list
  renderAccounts();
  if (!same) loadList();
}

function renderAccounts() {
  const groups = new Map(); // group -> mailbox -> states of its folders
  for (const a of accounts) {
    if (!groups.has(a.group)) groups.set(a.group, new Map());
    const boxes = groups.get(a.group);
    boxes.set(a.account, [...(boxes.get(a.account) ?? []), a.status]);
  }
  const sum = (names) => names.reduce((n, name) => n + (unread[name] ?? 0), 0);
  const total = sum(Object.keys(unread)), reading = settingsSection() === null;
  const entries = () => [...$("places").querySelectorAll(".entry")];
  const before = new Map(entries().map((b) => [b.dataset.key, Number(b.dataset.count)]));
  const focused = document.activeElement?.dataset?.key;
  // target: what choose() gets. The entry stays marked when the list is narrowed to unread mail.
  const entry = (target, pressed, sign, name, count, ...details) => {
    const b = el("button", { className: "entry", ariaPressed: String(reading && pressed), onclick: () => choose(target) }, sign,
      el("span", { className: "text" }, el("span", { className: "name", textContent: name, title: name }), ...details),
      ...(count ? [el("span", { className: "count", textContent: count > 999 ? "999+" : count, title: `${count} 封未读` })] : []));
    b.dataset.key = JSON.stringify(target);
    b.dataset.count = count;
    return b;
  };
  const worst = (states) => ["failing", "starting", "ok", "paused"].find((s) => states.includes(s));
  const box = ([name, states]) => {
    const note = boxOf(name).note, state = worst(states);
    const b = entry({ account: name }, account === name, badge(brandOf(name)), name, unread[name] ?? 0,
      ...(note ? [el("span", { className: "note", textContent: note, title: note })] : []),
      ...(state === "ok" ? [] : [el("span", { className: "state " + state, textContent: STATES[state] })]));
    b.classList.add("brand-" + brandOf(name));
    return b;
  };

  $("nav-home").replaceChildren(...HOME.map(([key, name, d]) => {
    const target = key === "unread" ? { onlyUnread: true } : { view: key };
    const pressed = !account && !group && (key === "unread" ? !view && onlyUnread : view === key && (key || !onlyUnread));
    return entry(target, Boolean(pressed), icon(d), name, key === "unread" ? total : 0);
  }));
  $("nav-boxes").replaceChildren(...(groups.size > 1 ? [...groups].flatMap(([name, boxes]) => { // a single group needs no heading
    const id = "group:" + name, inside = el("div", { className: "entries", hidden: folded.has(id) }, ...[...boxes].map(box));
    const twist = el("button", { className: "twist", ariaLabel: `展开 ${name}`, ariaExpanded: String(!folded.has(id)), onclick: () => {
      fold(id, !folded.has(id));
      renderAccounts();
      if (!folded.has(id)) cascade($("nav-boxes").querySelector(`[data-group="${CSS.escape(name)}"]`).children, { y: -6 });
    } }, icon(TWIST));
    twist.dataset.key = id;
    inside.dataset.group = name;
    return [el("div", { className: "branch" }, twist, entry({ group: name }, group === name, icon(FOLDER), name, sum([...boxes.keys()]))), inside];
  }) : [...(groups.values().next().value ?? [])].map(box)),
  ...(groups.size ? [] : [el("a", { className: "entry", href: "#/settings/accounts" }, icon("M12 5v14M5 12h14"), el("span", { className: "text", textContent: "添加邮箱" }))]));
  for (const b of $("places").querySelectorAll(".entry, .twist")) {
    if (focused && b.dataset.key === focused) b.focus();
    if (before.has(b.dataset.key) && Number(b.dataset.count) > before.get(b.dataset.key)) bump(b.querySelector(".count"));
  }
  renderParts();

  const shown = account ? unread[account] ?? 0 : group ? sum([...(groups.get(group)?.keys() ?? [])]) : total;
  $("list-title").textContent = account || group || HOME.find(([key]) => key === view)[1];
  $("list-title").title = $("list-title").textContent;
  $("show-all").ariaPressed = String(!onlyUnread);
  $("show-unread").ariaPressed = String(onlyUnread);
  $("show-unread").textContent = shown && !view ? `未读 ${shown}` : "未读";
  $("read-all").hidden = !shown || Boolean(view); // it would also mark mail that this view leaves out
  document.title = total ? `(${total}) mailhub` : "mailhub";
  renderNotice();
}

// The navigation on a phone, where it slides in over the page.
function toggleMenu(open) {
  document.body.classList.toggle("menu", open);
  $("menu").ariaExpanded = String(open);
  if (open) { glide($("places"), true); ($("nav").querySelector("[aria-pressed=true], [aria-current=page]") ?? $("nav").querySelector("button")).focus(); }
}

function renderNotice(error) {
  const failing = accounts.filter((a) => a.status === "failing" && (!account || a.account === account) && (!group || a.group === group));
  let text = "";
  if (error) text = error;
  else if (failing.length) text = failing.map((a) => `${a.account}/${a.folder} 收信失败，仍在重试：${a.error}`).join("\n");
  $("notice").textContent = text;
  $("empty").textContent = error || messages.length ? "" : $("search").value.trim() ? "没有匹配的邮件" : onlyUnread ? "没有未读邮件" : view === "codes" ? "没有带验证码的邮件" : view === "files" ? "没有带附件的邮件" : "还没有邮件";
  $("notice").className = error || failing.length ? "bad" : "";
}

// --- list ---

function shortTime(iso) {
  const d = new Date(iso), now = new Date();
  if (d.toDateString() === now.toDateString()) return d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  return d.toLocaleDateString("zh-CN", d.getFullYear() === now.getFullYear()
    ? { month: "long", day: "numeric" } : { year: "numeric", month: "numeric", day: "numeric" });
}

const fullTime = (iso) => new Date(iso).toLocaleString("zh-CN",
  { year: "numeric", month: "long", day: "numeric", weekday: "short", hour: "2-digit", minute: "2-digit" });

const senderName = (from) => from.replace(/\s*<[^<>]*>$/, "") || from || "(未知发件人)";

function row(m) {
  const li = el("li", { className: "brand-" + brandOf(m.account) }, el("a", { href: "#/m/" + m.id, ariaCurrent: String(m.id === openId) },
    badge(brandOf(m.account)), el("span", { className: "new", textContent: "未读" }),
    el("span", { className: "from", textContent: senderName(m.from) }),
    el("time", { dateTime: m.received_at, textContent: shortTime(m.received_at) }),
    el("span", { className: "subject", textContent: m.subject }),
    el("span", { className: "preview", textContent: (m.attachments.length ? "📎 " : "") + m.preview.replace(/\(?https?:\/\/\S+|\(?\[链接\]\)?|[-=_*—─]{4,}/g, " ").replace(/\s+/g, " ").trim() }),
    el("span", { className: "account", textContent: m.account })));
  if (m.code) li.append(codeButton(m.code));
  li.dataset.id = m.id;
  li.classList.toggle("unread", m.unread);
  return li;
}

function codeButton(code) {
  const b = copyButton(`复制验证码 ${code}`, code);
  b.className = "copy-code";
  return b;
}

// Brings the list in line with `messages`, touching only what differs so that scroll position and focus stay.
function renderList() {
  const list = $("messages"), rows = new Map([...list.children].filter((li) => !li.leaving).map((li) => [Number(li.dataset.id), li]));
  const wanted = new Set(messages.map((m) => m.id)), known = Math.max(0, ...rows.keys()), fresh = [];
  for (const [id, li] of rows) if (!wanted.has(id)) depart(li);
  const staying = (li) => { while (li?.leaving) li = li.nextSibling; return li; };
  let at = staying(list.firstChild);
  for (const m of messages) {
    const old = rows.get(m.id);
    old?.classList.toggle("unread", m.unread);
    if (at && Number(at.dataset.id) === m.id) { at = staying(at.nextSibling); continue; }
    const li = old ?? row(m);
    list.insertBefore(li, at);
    if (!old && m.id > known) fresh.push(li);
  }
  if (fresh.length > 6) cascade(fresh);
  else fresh.forEach(arrive);
}

const listQuery = (before) => "messages?" + new URLSearchParams({ q: $("search").value.trim(), account, group, view, before,
  ...(onlyUnread ? { unread: 1, keep: openId ?? "" } : {}) }); // the open mail stays listed although it is read now

// typed: the result of typing in the search field, which should not dance with every letter.
async function loadList(before = "", typed = false) {
  const request = ++listRequest;
  $("more").disabled = true;
  if (!before) $("messages").classList.add("stale");
  try {
    const page = await api(listQuery(before));
    if (request !== listRequest) return;
    messages = before ? messages.concat(page.messages) : page.messages;
    if (!before) { $("messages").replaceChildren(); $("list").scrollTop = 0; }
    const rows = page.messages.map(row);
    $("messages").append(...rows);
    if (!typed) cascade(rows);
    $("more").hidden = !page.has_more;
    renderNotice();
  } catch (e) {
    if (request === listRequest && !(e instanceof LoggedOut)) renderNotice("加载失败，请检查服务是否在运行。");
  } finally {
    if (request === listRequest) {
      $("more").disabled = false;
      $("messages").classList.remove("stale");
    }
  }
}

let refreshRequest = 0;

// Fetches the newest page again and keeps the older pages already loaded below it.
// Returns false if another request took over, e.g. a search.
async function refresh() {
  const request = listRequest, own = ++refreshRequest;
  const [status, page] = await Promise.all([api("accounts"), api(listQuery(""))]);
  if (request !== listRequest || own !== refreshRequest) return false;
  const last = page.messages.at(-1)?.id;
  const older = page.has_more ? messages.slice(messages.findIndex((m) => m.id === last) + 1 || messages.length) : [];
  const nearTop = $("list").scrollTop < 40;
  messages = page.messages.concat(older);
  renderList();
  if (nearTop) $("list").scrollTop = 0; // otherwise the browser keeps the old first mail in place
  if (!older.length) $("more").hidden = !page.has_more;
  ({ accounts, unread, newest } = status);
  if ((account && !accounts.some((a) => a.account === account)) || (group && new Set(accounts.map((a) => a.group === group)).size < 2)) {
    account = group = ""; // what was selected is gone, e.g. a renamed group, or is no longer listed
    loadList();
  }
  renderAccounts();
  return true;
}

let watcher = null;

// The server answers "changes" as soon as something is new, so mail shows up without reloading the page.
async function watch() {
  watcher?.abort();
  const mine = watcher = new AbortController();
  let seen = "";
  while (!mine.signal.aborted && !document.hidden && !$("app").hidden) {
    const stuck = setTimeout(() => mine.abort(), 45000); // the network went away without an error
    try {
      const { state } = await api("changes?" + new URLSearchParams({ seen }), { signal: mine.signal });
      if (state !== seen) {
        if (state && !await refresh()) { await sleep(300); continue; }
        seen = state;
      }
    } catch (e) {
      if (e instanceof LoggedOut || watcher !== mine) return;
      if (mine.signal.aborted) return document.hidden ? undefined : watch();
      renderNotice("连接中断，正在自动重试。");
      seen = "";
      await sleep(3000);
    } finally {
      clearTimeout(stuck);
    }
  }
}

// --- read and unread ---

// Only mailhub's own mark; the mailbox itself is never changed.
async function setRead(m, read) {
  if (m.unread === !read) return;
  const apply = (value) => {
    for (const x of [m, ...messages.filter((x) => x.id === m.id && x !== m)]) x.unread = value;
    unread[m.account] = Math.max(0, (unread[m.account] ?? 0) + (value ? 1 : -1));
    renderList();
    renderAccounts();
  };
  apply(!read);
  try { await post("messages/read", { id: m.id, read }); } catch (e) { if (!(e instanceof LoggedOut)) apply(read); }
}

function showOnly(value) {
  if (onlyUnread === value) return;
  onlyUnread = value;
  renderAccounts();
  loadList();
}
$("show-all").addEventListener("click", () => showOnly(false));
$("show-unread").addEventListener("click", () => showOnly(true));
$("read-all").addEventListener("click", async () => {
  try {
    await post("messages/read-all", { account, group, up_to: newest });
    await refresh();
  } catch (e) { if (!(e instanceof LoggedOut)) renderNotice("没有标记成功，请重试。"); }
});

// --- reader ---

// A long address is cut after the host, so that where it really leads always stays visible.
function shortUrl(url) {
  if (url.length <= 48) return url;
  const host = url.match(/^https?:\/\/[^/?#]*/)[0];
  return host.length > 44 ? url : url.slice(0, Math.max(host.length + 1, 45)) + "…";
}

function linkify(text) {
  const out = [];
  let last = 0;
  for (const m of text.matchAll(/https?:\/\/[^\s<>"'）】」，。；]+/g)) {
    const url = m[0].replace(/[).,;:!?\]]+$/, "");
    out.push(text.slice(last, m.index),
      el("a", { href: url, title: url, target: "_blank", rel: "noopener noreferrer", textContent: shortUrl(url) }));
    last = m.index + url.length;
  }
  out.push(text.slice(last));
  return out;
}

// Plain text with its usual conventions: "> " for quotes and a row of dashes for a line.
function textView(m) {
  const node = el("div", { className: "body plain", dir: "auto" });
  if (!m.body) { node.append("(没有文字内容)"); return node; }
  let lines = [], quoted = false;
  const flush = () => {
    const text = lines.join("\n").replace(/^\n+|\n+$/g, "");
    if (text) node.append(el(quoted ? "blockquote" : "p", {}, ...linkify(text)));
    lines = [];
  };
  for (const line of m.body.split("\n")) {
    const quote = /^>/.test(line), rule = /^\s*([-=_*—─])\1{4,}\s*$/.test(line);
    if (quote !== quoted || rule || !line.trim()) flush();
    quoted = quote;
    if (rule) node.append(el("hr"));
    else lines.push(quote ? line.replace(/^(?:>\s?)+/, "") : line);
  }
  flush();
  return node;
}

// The mail as designed by its sender, in a frame that runs no scripts and sends nothing (see html.py).
function originalView(m, images) {
  const frame = el("iframe", { className: "original", title: "邮件正文", src: `api/messages/${m.id}/html` + (images ? "?images=1" : "") });
  frame.sandbox = "allow-same-origin allow-popups allow-popups-to-escape-sandbox"; // same origin only to measure its height
  const box = el("div", { className: "body framed loading" }, frame);
  let width = 0, rounds = 0;
  const fit = () => {
    const page = frame.contentDocument;
    if (!page?.body || !frame.isConnected) return;
    if (frame.clientWidth !== width) { // a mail wider than the space is made smaller as a whole
      width = frame.clientWidth;
      rounds = 0;
      page.body.style.zoom = "";
      const needed = page.documentElement.scrollWidth;
      if (needed > width + 1) page.body.style.zoom = Math.max(.45, width / needed);
    }
    const height = Math.ceil(page.documentElement.getBoundingClientRect().height);
    if (Math.abs(height - frame.offsetHeight) > 1 && ++rounds < 80) frame.style.height = height + "px"; // a height may depend on itself
  };
  const ready = () => {
    if (!box.classList.contains("loading")) return;
    box.classList.remove("loading");
    fit();
    const sizes = new ResizeObserver(fit);
    sizes.observe(frame.contentDocument.documentElement);
    sizes.observe(box);
    move(frame, [{ opacity: 0 }, { opacity: 1 }]);
  };
  frame.addEventListener("load", () => { if (frame.contentDocument?.body) { ready(); width = 0; fit(); } }); // pictures have their size now
  (async () => { // slow pictures should not hold up the text
    for (let i = 0; i < 200 && box.classList.contains("loading"); i++) {
      await sleep(40);
      const page = frame.contentDocument;
      if (page?.URL.includes("/html") && page.readyState !== "loading" && page.body) ready();
    }
  })();
  return box;
}

localStorage.removeItem("mailhub-images"); // an older version kept one choice for all senders here

function content(m) {
  if (!m.html) return [textView(m)];
  let images = Boolean(m.images), original = true, view;
  const tabs = [["原格式", true], ["纯文字", false]].map(([label, value]) =>
    el("button", { type: "button", className: "tab", textContent: label, onclick: () => { if (original !== value) { original = value; show(); } } }));
  const hint = el("span", { textContent: "图片没有加载：加载后，发件人能知道你看了这封邮件。" });
  const always = async (on, failed) => { // for this sender; the choice for all mail is in the settings
    try {
      await post("images", { sender: m.sender, show: on });
    } catch (e) {
      if (!(e instanceof LoggedOut)) failed(e.status ? e.message : "保存失败，请重试");
      return;
    }
    m.images = on ? "sender" : "";
    images = on;
    show();
  };
  const notice = el("div", { className: "images" },
    hint, el("button", { type: "button", className: "quiet", textContent: "显示图片", onclick: () => { images = true; show(); } }),
    ...(m.sender ? [el("button", { type: "button", className: "quiet", textContent: "总是显示此发件人的图片", title: m.sender,
      onclick: () => always(true, (why) => { hint.textContent = why; }) })] : []));
  const stop = el("button", { type: "button", className: "quiet", textContent: "不再自动显示此发件人的图片", title: m.sender,
    onclick: () => always(false, (why) => { stop.textContent = why; }) });
  const bar = el("div", { className: "views" }, ...tabs, stop);
  const show = () => {
    tabs.forEach((t, i) => { t.ariaPressed = String(original === (i === 0)); });
    notice.hidden = !original || images || !m.remote_images;
    stop.hidden = !original || !m.remote_images || m.images !== "sender";
    const next = original ? originalView(m, images) : textView(m);
    if (view) { view.replaceWith(next); if (!original) cascade([next], { y: 6 }); }
    view = next;
  };
  show();
  return [bar, notice, view];
}

const fileSize = (n) => n < 1024 ? n + " B" : n < 1048576 ? Math.round(n / 1024) + " KB" : (n / 1048576).toFixed(1) + " MB";

// Name of the settings section in the address, or null outside the settings.
function settingsSection() {
  let [, name] = location.hash.match(/^#\/settings(?:\/(\w+))?$/) ?? [null, null];
  if (name === "telegram") name = "push"; // its address in older versions
  return name === null ? null : SECTIONS.includes(name) ? name : SECTIONS[0];
}

let shownSection = null;

async function route() {
  const section = settingsSection(), settings = section !== null;
  const here = settings ? "#/settings/" + section : "#";
  for (const a of $("nav-settings").children) a.ariaCurrent = a.getAttribute("href") === here ? "page" : "false";
  if (section !== shownSection) fold("nav-settings", !settings); // back at the mail, the mailboxes need the room
  renderParts();
  if (settings) $("nav-settings").querySelector("[aria-current=page]").scrollIntoView({ block: "nearest" });
  toggleMenu(false);
  const id = Number(location.hash.match(/^#\/m\/(\d+)$/)?.[1]) || null;
  openId = id;
  for (const a of $("messages").querySelectorAll("a")) a.ariaCurrent = String(a.hash === location.hash);

  const reader = $("reader"), now = document.body.classList;
  const turned = settings !== now.contains("configuring"), opened = (id !== null) !== now.contains("reading");
  const change = () => {
    if (turned) {
      now.toggle("configuring", settings);
      $("settings").hidden = !settings;
      if (settings) openSettings();
      else watch(); // reloads the list right away
      renderAccounts();
    }
    if (settings) showSection(section);
    now.toggle("reading", id !== null);
    if (opened && id !== null && narrow.matches) reader.replaceChildren(back); // not the mail read before
  };
  const kind = turned ? (settings ? "down" : "up")
    : settings ? (section !== shownSection ? (SECTIONS.indexOf(section) > SECTIONS.indexOf(shownSection) ? "down" : "up") : "")
    : opened && narrow.matches ? (id !== null ? "forward" : "back") : "";
  const back = el("button", { id: "back", className: "quiet", textContent: "‹ 返回列表", onclick: () => { location.hash = ""; } });
  const say = (text) => reader.replaceChildren(back, el("p", { className: "empty", textContent: text }));
  shownSection = section;
  if (kind) await morph(kind, change);
  else change();
  if (openId !== id) return;
  if (id !== null) reader.classList.add("stale");
  if (id === null) return say("选择一封邮件查看");
  let m;
  try {
    m = await api("messages/" + id);
  } catch (e) {
    if (openId === id) reader.classList.remove("stale");
    if (openId === id && !(e instanceof LoggedOut)) say(e.status === 404 ? "这封邮件不存在，或已过保留期被清理。" : "加载失败，请重试。");
    return;
  }
  if (openId !== id) return;
  reader.classList.remove("stale");
  const toggle = el("button", { className: "quiet", textContent: "标为未读", onclick: () => {
    setRead(m, m.unread);
    toggle.textContent = m.unread ? "标为已读" : "标为未读";
  } });
  const [, name, address] = m.from.match(/^(.*?)\s*<([^<>]*)>$/) ?? [null, m.from || "(未知发件人)", ""];
  const note = boxOf(m.account)?.note;
  reader.replaceChildren(back,
    el("div", { className: "title" }, el("h1", { textContent: m.subject }), toggle),
    el("div", { className: "sender brand-" + brandOf(m.account) }, badge(brandOf(m.account)),
      el("div", { className: "who" }, el("strong", { textContent: name || address }), ...(name && address ? [" ", el("span", { textContent: address })] : [])),
      el("time", { dateTime: m.received_at, textContent: fullTime(m.received_at) }),
      el("div", { className: "to" }, ...(m.to ? [el("span", { textContent: "发给 " + m.to })] : []),
        el("span", { textContent: "收于 " + m.account + (m.folder === "INBOX" ? "" : " / " + m.folder) + (note ? `（${note}）` : "") }))),
    ...(m.code ? [codeButton(m.code)] : []),
    ...(m.attachments.length ? [el("ul", { className: "files", ariaLabel: "附件" }, ...m.attachments.map((a) =>
      el("li", { title: a.name }, el("span", { textContent: "📎 " + a.name }), el("small", { textContent: fileSize(a.size) }))))] : []),
    ...content(m));
  if (m.truncated) reader.append(el("p", { className: "empty", textContent: "邮件太大，只保存了前面一部分。" }));
  reader.scrollTop = 0;
  reader.focus({ preventScroll: true });
  cascade([...reader.children].slice(1), { step: 40, y: 12 });
  setRead(m, true);
}

// --- events ---

const openLogin = signInForm($("login"), (text, failed) => {
  $("login-error").textContent = text;
  if (failed) shake($("login"));
}, async () => {
  account = group = view = "";
  onlyUnread = false;
  history.replaceState(null, "", location.pathname); // signing in always leads to the mail list
  if (!await start()) $("login-error").textContent = "浏览器没有保存登录状态，请检查是否禁用了 Cookie";
});

$("logout").addEventListener("click", async () => {
  try { await post("logout"); } catch { return renderNotice("退出失败，请重试。"); }
  showLogin();
});

let typing;
$("search").addEventListener("input", () => { clearTimeout(typing); typing = setTimeout(() => loadList("", true), 250); });
$("more").addEventListener("click", () => loadList(messages.at(-1).id));
addEventListener("hashchange", () => { if (!$("app").hidden) route(); });
document.addEventListener("visibilitychange", () => {
  if (document.hidden) watcher?.abort();
  else if (!$("app").hidden) watch();
});

new ResizeObserver(() => glide($("places"), true)).observe($("places"));
for (const b of document.querySelectorAll("#nav .trunk")) b.addEventListener("click", () => {
  const id = b.getAttribute("aria-controls");
  fold(id, !folded.has(id));
  renderParts();
  cascade($(id).children, { y: -6 });
  if (!folded.has(id)) b.parentElement.scrollIntoView({ block: "nearest", behavior: calm.matches ? "auto" : "smooth" });
});
$("menu").addEventListener("click", () => toggleMenu(!document.body.classList.contains("menu")));
$("shade").addEventListener("click", () => toggleMenu(false));
addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || !document.body.classList.contains("menu")) return;
  toggleMenu(false);
  $("menu").focus();
});
addEventListener("DOMContentLoaded", start); // by then settings.js is loaded too
