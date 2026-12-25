"use strict";
// The settings page. Uses $, el, api, post, copyButton and STATES from app.js.

let config = null;
const SECTIONS = ["accounts", "outlook", "push", "ai", "sync", "display", "security"];

// --- building blocks ---

const field = (label, control, hint) => el("label", { className: "field" },
  el("span", { textContent: label }), control, ...(hint ? [el("small", { textContent: hint })] : []));
const input = (value = "", props = {}) => el("input", { value, autocomplete: "off", spellcheck: false, ...props });
const secret = (saved, what) => input("", {
  type: "password", autocomplete: "new-password", placeholder: saved ? `已保存，留空则不修改${what}` : "" });
const number = (value, min, max) => input(value, { type: "number", min, max, step: 1, required: true });
const check = (label, checked, hint, props = {}) => {
  const box = el("input", { type: "checkbox", checked, ...props });
  return { box, node: el("label", { className: "check" }, box,
    el("span", {}, label, ...(hint ? [el("small", { textContent: hint })] : []))) };
};
const button = (textContent, onclick, className = "") => el("button", { type: "button", textContent, onclick, className });
const result = () => el("p", { className: "result", role: "status" });

function show(node, text, kind = "") {
  node.textContent = text;
  node.className = "result " + kind;
}

// Runs an action with its buttons disabled and reports the outcome next to them.
async function run(node, busy, action, buttons = []) {
  buttons.forEach((b) => { b.disabled = true; });
  show(node, busy);
  try {
    show(node, (await action()) ?? "", "ok");
    return true;
  } catch (e) {
    if (!(e instanceof LoggedOut)) show(node, e.status ? e.message : "连接失败，请检查网络后重试", "bad");
    return e;
  } finally {
    buttons.forEach((b) => { b.disabled = false; });
  }
}

const whole = (control) => control.value.trim() === "" ? null : Number(control.value);
const closeDialog = () => $("dialog").close();

function openDialog(title, ...children) {
  $("dialog").replaceChildren(el("h2", { textContent: title }), ...children);
  if (!$("dialog").open) $("dialog").showModal();
  else cascade([...$("dialog").children], { step: 30 }); // the next step in the same dialog
}

// --- page ---

async function openSettings() {
  const page = $("settings");
  page.replaceChildren(el("p", { className: "dim", textContent: "正在加载…" }));
  try {
    config = await api("settings");
  } catch (e) {
    if (!(e instanceof LoggedOut)) page.replaceChildren(el("p", { className: "result bad", textContent: "加载失败，请刷新页面。" }));
    return;
  }
  page.replaceChildren(
    section("accounts", "邮箱管理", "要收信的邮箱。只读取邮件，不会标记已读、移动或删除。", el("div", { id: "boxes" })),
    section("outlook", "Outlook", "所有 Outlook / Hotmail 邮箱共用，只需填写一次。", microsoftForm()),
    section("push", "推送", "把新邮件发到手机或聊天软件。可以添加多个渠道，每个渠道单独选择推送什么。", el("div", { id: "channels" })),
    section("ai", "AI 接入 (MCP)", "让 AI 查询和监控邮件。AI 只能读邮件和给你发推送，不能修改这里的设置。", mcpPanel()),
    section("sync", "收信", "", generalForm()),
    section("display", "显示", "邮件里的图片放在发件人的服务器上。加载后，发件人能知道你看了邮件，所以默认不加载。", imagesPanel()),
    section("security", "安全", "", passwordForm(), passkeyPanel(), totpPanel()),
  );
  renderBoxes();
  renderChannels();
  showSection(settingsSection());
  cascade(page.querySelectorAll("section:not([hidden]) > *"), { step: 45 });
}

// One section at a time; the others keep what was typed into them.
function showSection(name) {
  for (const s of $("settings").querySelectorAll("section")) s.hidden = s.id !== "section-" + name;
  $("settings").scrollTop = 0;
}

const section = (id, title, intro, ...children) => el("section", { id: "section-" + id },
  el("h2", { textContent: title }), el("p", { className: "dim", textContent: intro }), ...children);

async function reloadBoxes() {
  const fresh = await api("settings");
  config.accounts = fresh.accounts;
  config.microsoft = fresh.microsoft;
  for (const key of ["status", "channels", "waiting", "push_errors"]) config[key] = fresh[key];
  renderBoxes();
  renderChannels();
}

setInterval(() => { // statuses change shortly after saving
  if (!document.hidden && !$("settings").hidden && config && !$("dialog").open) reloadBoxes().catch(() => {});
}, 5000);

// --- mailboxes ---

function renderBoxes() {
  const root = $("boxes");
  if (!root) return;
  const focused = document.activeElement?.dataset?.key;
  const groups = new Map();
  for (const a of config.accounts) groups.set(a.shown_group, [...(groups.get(a.shown_group) ?? []), a]);
  const row = (a) => {
    const states = config.status.filter((s) => s.account === a.name);
    const needsLogin = a.auth === "microsoft" && !a.signed_in;
    const bad = states.find((s) => s.status === "failing");
    const state = bad ?? states.find((s) => s.status !== "ok") ?? states[0];
    const text = needsLogin ? "需要登录微软账户" : bad ? `${STATES.failing}：${bad.error}` : STATES[state.status];
    const act = (key, label, fn, cls) => {
      const b = button(label, fn, cls);
      b.dataset.key = key + a.name;
      b.setAttribute("aria-label", `${label} ${a.name}`);
      return b;
    };
    return el("li", {}, badge(a.brand),
      el("div", { className: "who" },
        el("div", { textContent: a.name === a.email ? a.name : `${a.name} · ${a.email}` }),
        ...(a.note ? [el("div", { className: "dim", textContent: a.note })] : []),
        el("div", { className: "state " + (needsLogin ? "failing" : state.status), textContent: text })),
      ...(a.auth === "microsoft" ? [act("login", a.signed_in ? "重新登录" : "登录微软", () => microsoftLogin(a.name), needsLogin ? "primary" : "")] : []),
      act("edit", "编辑", () => editAccount(a)),
      act("delete", "删除", () => deleteAccount(a), "danger"));
  };
  root.replaceChildren(
    ...[...groups].flatMap(([name, boxes]) => [
      ...(groups.size > 1 ? [el("h3", { className: "boxes-group", textContent: name })] : []),
      el("ul", { className: "boxes" }, ...boxes.map(row))]),
    ...(groups.size ? [] : [el("p", { textContent: "还没有邮箱，先添加一个。" })]),
    Object.assign(button("添加邮箱", () => editAccount(null), groups.size ? "" : "primary"), { id: "add-box" }));
  if (focused) root.querySelector(`[data-key="${CSS.escape(focused)}"]`)?.focus();
}

// The part before the @ is typed and the rest chosen from the usual providers. A full address works too.
function addressField(value, onchange) {
  const domains = config.providers.flatMap((p) => p.domains);
  const local = input("", { required: true, inputMode: "email", autocapitalize: "off", ariaLabel: "邮箱地址", placeholder: "名称，或粘贴完整地址" });
  const suffix = el("select", { required: true, ariaLabel: "邮箱后缀" },
    el("option", { value: "", textContent: "选择后缀" }),
    ...domains.map((d) => el("option", { value: d, textContent: "@" + d })),
    el("option", { value: "other", textContent: "其他（填完整地址）" }));
  const address = () => {
    const text = local.value.trim();
    return text.includes("@") || suffix.value === "other" ? text : text && suffix.value ? `${text}@${suffix.value}` : "";
  };
  const split = () => { // me@gmail.com -> me, @gmail.com
    const [, name, domain] = local.value.trim().match(/^([^@]+)@([^@]+)$/) ?? [];
    if (!domains.includes(domain?.toLowerCase())) return;
    local.value = name;
    suffix.value = domain.toLowerCase();
  };
  local.addEventListener("input", () => { if (local.value.includes("@")) suffix.value = "other"; onchange(); });
  // Not while typing: "me@yahoo.com" may go on as "me@yahoo.com.hk".
  local.addEventListener("change", () => { split(); onchange(); });
  suffix.addEventListener("change", () => {
    if (suffix.value !== "other") local.value = local.value.trim().split("@")[0];
    onchange();
  });
  local.value = value;
  if (value) suffix.value = "other";
  split();
  return { local, address, node: el("div", { className: "field" }, el("span", { textContent: "邮箱地址" }), el("div", { className: "address" }, local, suffix)) };
}

function editAccount(old) {
  const a = old ?? { name: "", email: "", host: "", port: 993, ssl: true, username: "", auth: "password",
    folders: ["INBOX"], poll_seconds: 60, enabled: true, group: "", note: "" };
  const email = addressField(a.email, () => addressChanged());
  const name = input(a.name, { maxLength: 64, disabled: Boolean(old), placeholder: "默认用邮箱地址" });
  const auth = el("select", {}, el("option", { value: "password", textContent: "密码 / 授权码" }), el("option", { value: "microsoft", textContent: "微软账户登录" }));
  auth.value = a.auth;
  const password = secret(old?.has_password, "");
  const hint = el("p", { className: "dim result" });
  const host = input(a.host, { placeholder: "imap.example.com" });
  const port = number(a.port, 1, 65535);
  const ssl = check("使用 SSL/TLS 加密", a.ssl, "关闭后密码会明文传输，只应用于内网服务器");
  const username = input(a.username === a.email ? "" : a.username, { placeholder: "默认用邮箱地址" });
  const poll = number(a.poll_seconds, 15, 86400);
  const note = input(a.note, { maxLength: 100, placeholder: "例如：购物网站注册、公司报销" });
  const group = input(a.group, { maxLength: 30 });
  group.setAttribute("list", "groups");
  const groups = el("datalist", { id: "groups" }, ...[...new Set(config.accounts.map((x) => x.shown_group))].map((value) => el("option", { value })));
  const enabled = check("收取这个邮箱", a.enabled);

  const folders = el("fieldset", {});
  const listFolders = (names, chosen) => folders.replaceChildren(el("legend", { textContent: "文件夹" }),
    ...[...new Set([...chosen, ...names])].map((f) => check(f, chosen.includes(f), "", { value: f }).node));
  const chosenFolders = () => [...folders.querySelectorAll("input:checked")].map((b) => b.value);
  listFolders([], a.folders);

  const passwordField = field("密码 / 授权码", password);
  const server = el("div", { className: "form" },
    el("div", { className: "pair" }, field("IMAP 服务器", host), field("端口", port)), ssl.node);
  const userField = field("用户名", username);
  const pollField = field("检查间隔（秒）", poll, "最少 15 秒。支持实时推送的邮箱会立即收到，不受此影响");
  const noApp = el("p", { className: "result bad" }, "还没有填写 Outlook 的应用程序 ID。所有 Outlook 邮箱共用一个，只需填一次。 ",
    button("去填写", () => {
      closeDialog();
      location.hash = "#/settings/outlook";
      showSection("outlook");
      $("client-id").focus();
    }));
  const advanced = el("details", {}, el("summary", { textContent: "服务器和高级选项" }),
    el("div", { className: "form" }, field("登录方式", auth), server, userField, pollField));

  const provider = () => {
    const domain = email.address().toLowerCase().split("@")[1];
    return config.providers.find((p) => p.domains.includes(domain));
  };
  const update = () => {
    const ms = auth.value === "microsoft", p = provider();
    passwordField.hidden = server.hidden = pollField.hidden = ms;
    noApp.hidden = !ms || Boolean(config.microsoft.client_id);
    group.placeholder = `默认：${p?.name ?? (ms ? "Outlook" : "其他邮箱")}`;
    userField.firstChild.textContent = ms ? "微软登录名" : "用户名";
    readFolders.hidden = ms && !old?.signed_in;
    hint.replaceChildren(...(p?.hint && (p.auth === "microsoft") === ms ? [p.hint, ...(p.link ? [" ", el("a", { href: p.link, target: "_blank", rel: "noopener noreferrer", textContent: "去生成" })] : [])] : []));
  };
  let hostEdited = Boolean(old);
  host.addEventListener("input", () => { hostEdited = true; });
  auth.addEventListener("change", update);
  const addressChanged = () => {
    if (!old) {
      const p = provider();
      if (!hostEdited) host.value = p?.host ?? "";
      auth.value = p?.auth ?? "password";
      if (!p && !hostEdited && /@[^@\s]+\.[^@\s]{2,}$/.test(email.address())) advanced.open = true; // the server has to be typed in
    }
    update();
  };

  const outcome = result();
  const body = () => ({ original: old?.name ?? null, account: {
    name: name.value, email: email.address(), auth: auth.value, password: password.value, host: host.value,
    port: whole(port), ssl: ssl.box.checked, username: username.value, group: group.value, note: note.value,
    folders: chosenFolders(), poll_seconds: whole(poll), enabled: enabled.box.checked } });
  const save = el("button", { className: "primary" });
  const force = button("仍然保存", () => submit(true));
  force.hidden = true;
  const cancel = button("取消", closeDialog);
  const readFolders = button("从邮箱读取文件夹", () => run(outcome, "正在连接邮箱…", async () => {
    const { folders: found } = await post("accounts/test", body());
    listFolders(found, chosenFolders());
    return "连接成功，已读取文件夹";
  }, [save, force, readFolders]));
  save.textContent = "测试并保存";

  async function submit(forced) {
    const ms = auth.value === "microsoft";
    let saved;
    const ok = await run(outcome, forced ? "正在保存…" : "正在测试连接并保存…",
      async () => { saved = await post("accounts/save", { ...body(), force: forced }); }, [save, force, readFolders]);
    if (ok !== true) { force.hidden = !ok.data?.can_force; return; }
    await reloadBoxes().catch(() => {});
    const now = config.accounts.find((x) => x.name === saved.name);
    if (ms && now && !now.signed_in) return microsoftLogin(saved.name);
    closeDialog();
  }

  openDialog(old ? `编辑 ${old.name}` : "添加邮箱",
    el("form", { className: "form", onsubmit: (e) => { e.preventDefault(); submit(false); } },
      email.node, passwordField, hint, noApp,
      field("名称", name, old ? "创建后不能修改" : ""),
      field("备注", note, "写明这个邮箱的用处，会显示在邮箱列表里"),
      field("分组", group, "可以选已有的分组，或输入新名称"), groups, folders, el("div", {}, readFolders),
      enabled.node, advanced, outcome, el("div", { className: "row" }, save, force, cancel)));
  update();
  (old ? password : email.local).focus();
}

function deleteAccount(a) {
  const mail = check("同时删除已保存的邮件副本", true, "只删除 mailhub 里的副本，邮箱里的原件不受影响");
  const outcome = result();
  const yes = button("删除", async () => {
    const ok = await run(outcome, "正在删除…", () => post("accounts/delete", { name: a.name, delete_mail: mail.box.checked }).then(() => ""), [yes]);
    if (ok !== true) return;
    await reloadBoxes().catch(() => {});
    account = group = "";
    loadList();
    closeDialog();
  }, "danger");
  openDialog(`删除 ${a.name}？`, el("div", { className: "form" },
    el("p", { className: "result", textContent: "mailhub 会停止收取这个邮箱，并删除保存的登录信息。" }),
    mail.node, outcome, el("div", { className: "row" }, yes, button("取消", closeDialog))));
}

async function microsoftLogin(name) {
  const outcome = result();
  const steps = el("div", { className: "form" });
  openDialog(`登录 ${name}`, el("div", { className: "form" }, steps, outcome, el("div", { className: "row" }, button("关闭", closeDialog))));
  let start;
  const ok = await run(outcome, "正在联系微软…", async () => { start = await post("accounts/login", { name }); });
  if (ok !== true) return;
  const copyCode = copyButton("复制代码", start.code);
  copyCode.className = "primary";
  steps.replaceChildren(
    el("p", { className: "result" }, "1. 打开 ", ...(start.url.startsWith("https://") ? [el("a", { href: start.url, target: "_blank", rel: "noopener noreferrer", textContent: start.url })] : [start.url])),
    el("div", { className: "row" }, copyButton("复制链接", start.url),
      el("small", { className: "dim", textContent: "有多个微软账户时，请粘贴到无痕窗口打开" })),
    el("p", { className: "result", textContent: "2. 输入这个代码，再用微软账户登录：" }),
    el("div", { className: "row" },
      el("div", { className: "code", title: "点击复制", textContent: start.code, onclick: () => copyCode.click() }), copyCode));
  show(outcome, "等待你完成登录…");
  while ($("dialog").open && steps.isConnected) {
    await new Promise((r) => setTimeout(r, 2000));
    const s = await post("accounts/login-status", { name }).catch(() => null);
    if (!s || s.state === "waiting") continue;
    show(outcome, s.state === "done" ? "登录成功，开始收信" : s.error, s.state === "done" ? "ok" : "bad");
    reloadBoxes().catch(() => {});
    return;
  }
}

// --- outlook ---

function microsoftForm() {
  const m = config.microsoft;
  const clientId = input(m.client_id, { id: "client-id", required: true, placeholder: "00000000-0000-0000-0000-000000000000" });
  const poll = number(m.poll_seconds, 15, 86400);
  const tenant = input(m.tenant);
  const outcome = result();
  const save = el("button", { className: "primary", textContent: "保存" });
  const link = (href) => el("a", { href, target: "_blank", rel: "noopener noreferrer", textContent: href });
  const guide = el("details", {}, el("summary", { textContent: "怎么获取应用程序 ID" }), el("ol", {},
    el("li", {}, "注册 Azure 后打开 ", link("https://portal.azure.com"), "，在“应用注册”里新建应用，账户类型选包含个人账户的那一项。"),
    el("li", {}, "在“身份验证”里添加平台“移动和桌面应用程序”，勾选 https://login.microsoftonline.com/common/oauth2/nativeclient，再启用“允许公共客户端流”并保存。"),
    el("li", {}, "在“API 权限”里添加 Microsoft Graph 的委托权限 Mail.Read。"),
    el("li", {}, "把“概述”页的“应用程序(客户端) ID”填到上面。")));
  guide.open = !m.client_id;
  return el("form", { className: "form", onsubmit: (e) => {
    e.preventDefault();
    const changed = clientId.value.trim() !== m.client_id || tenant.value.trim() !== m.tenant;
    if (changed && config.accounts.some((a) => a.signed_in) && !confirm("更换应用后，所有 Outlook 邮箱都要重新登录。继续吗？")) return;
    run(outcome, "正在保存…", async () => {
      await post("microsoft", { client_id: clientId.value, tenant: tenant.value, poll_seconds: whole(poll) });
      await reloadBoxes();
      Object.assign(m, config.microsoft);
      return "已保存，立即生效";
    }, [save]);
  } }, field("应用程序 (客户端) ID", clientId), guide,
  field("检查间隔（秒）", poll, "最少 15 秒。Outlook 不支持实时推送，只能定时检查"),
  el("details", {}, el("summary", { textContent: "高级选项" }), field("租户", tenant, "个人账户保持 common")),
  outcome, el("div", {}, save));
}

// --- push channels ---

const MODES = [["all", "每封新邮件都推送", "带验证码的邮件，验证码会放在最前面"],
  ["codes", "只推送验证码", "认出验证码的邮件才推送，不带正文"], ["ai", "只推送 AI 发来的消息", "由连接到 MCP 的 AI 筛选后再发给你"]];

function renderChannels() {
  const root = $("channels");
  if (!root) return;
  const focused = document.activeElement?.dataset?.key;
  const row = (c) => {
    const error = config.push_errors[c.id], waiting = config.waiting[c.id] ?? 0, state = !c.enabled ? "paused" : error ? "failing" : "ok";
    const act = (key, label, fn, cls) => {
      const b = button(label, fn, cls);
      b.dataset.key = key + c.id;
      b.setAttribute("aria-label", `${label} ${c.shown_name}`);
      return b;
    };
    return el("li", {}, badge(c.type), el("div", { className: "who" },
      el("div", { textContent: c.shown_name }),
      el("div", { className: "dim", textContent: (c.name ? config.kinds[c.type].name + " · " : "") + MODES.find(([m]) => m === c.mode)[1] }),
      el("div", { className: "state " + state, textContent: !c.enabled ? "已停用" : error ? `推送失败：${error}` + (waiting ? `（${waiting} 条等待重试）` : "") : "已启用" })),
      act("edit", "编辑", () => editChannel(c.type, c)), act("delete", "删除", () => deleteChannel(c), "danger"));
  };
  root.replaceChildren(
    ...(config.channels.length ? [el("ul", { className: "boxes" }, ...config.channels.map(row))] : [el("p", { textContent: "还没有推送渠道，先添加一个。" })]),
    button("添加推送渠道", chooseKind, config.channels.length ? "" : "primary"));
  if (focused) root.querySelector(`[data-key="${CSS.escape(focused)}"]`)?.focus();
}

function chooseKind() {
  openDialog("添加推送渠道", el("div", { className: "kinds" }, ...Object.entries(config.kinds).map(([kind, k]) =>
    el("button", { type: "button", onclick: () => editChannel(kind, null) }, badge(kind), k.name))),
  el("div", { className: "row" }, button("取消", closeDialog)));
}

function editChannel(kind, old) {
  const k = config.kinds[kind], c = old ?? { name: "", enabled: true, mode: "all", preview_chars: 600, mute: [], options: {}, saved: [] };
  const controls = {}, clears = {};
  const fields = k.fields.map((f) => {
    const saved = c.saved.includes(f.key);
    const control = controls[f.key] = input(c.options[f.key] ?? "", {
      maxLength: 1000, required: !f.optional && !saved, placeholder: saved ? "已保存，留空则不修改" : f.placeholder,
      ...(f.secret ? { type: "password", autocomplete: "new-password" } : {}) });
    if (f.key === "chat_id") return chatField(f, control);
    const node = field(f.label + (f.optional ? "（可选）" : ""), control, f.hint);
    if (!saved || !f.optional) return node;
    clears[f.key] = check(`清除已保存的${f.label}`, false);
    return el("div", { className: "field" }, node, clears[f.key].node);
  });
  const name = input(c.name, { maxLength: 40, placeholder: k.name });
  const enabled = check("启用", c.enabled);
  const mode = el("fieldset", {}, el("legend", { textContent: "推送什么" }),
    ...MODES.map(([value, label, hint]) => check(label, c.mode === value, hint, { type: "radio", name: "mode", value }).node));
  const preview = number(c.preview_chars, 0, 3000);
  const mute = el("textarea", { rows: 3, value: c.mute.join("\n") });
  const outcome = result();
  const body = () => ({ id: old?.id ?? null, clear: Object.keys(clears).filter((key) => clears[key].box.checked), channel: {
    type: kind, name: name.value, enabled: enabled.box.checked, mode: mode.querySelector(":checked").value,
    preview_chars: whole(preview), mute: mute.value.split("\n"), options: Object.fromEntries(Object.entries(controls).map(([key, x]) => [key, x.value])) } });

  function chatField(f, control) {
    const found = el("div", { className: "row" });
    control.ariaLabel = f.label;
    const detect = button("自动获取", () => run(outcome, "正在查询…", async () => {
      const { chats } = await post("channels/telegram-chats", { id: old?.id ?? null, bot_token: controls.bot_token.value.trim() });
      if (chats.length === 1) { control.value = chats[0].id; found.replaceChildren(); return `已填入 ${chats[0].name || chats[0].id}`; }
      found.replaceChildren(...chats.map((x) => button(`${x.name} (${x.id})`, () => { control.value = x.id; found.replaceChildren(); })));
      return chats.length ? "选择要接收推送的聊天" : "没有找到聊天。请先在 Telegram 给你的 bot 发一条消息，再点一次";
    }, [save, test, detect]));
    return el("div", { className: "field" }, el("span", { textContent: f.label }), el("div", { className: "row" }, control, detect), found);
  }

  const save = el("button", { className: "primary", textContent: "保存" });
  const form = el("form", { className: "form", onsubmit: async (e) => {
    e.preventDefault();
    const done = await run(outcome, "正在保存…", async () => { await post("channels/save", body()); await reloadBoxes(); }, [save, test]);
    if (done === true) closeDialog();
  } });
  const test = button("发送测试消息", () => form.reportValidity() && run(outcome, "正在发送…", async () => {
    await post("channels/test", body());
    return `已发送，请在${k.name === "自定义 Webhook" ? "你的程序里" : ` ${k.name} `}查看`;
  }, [save, test]));
  form.append(el("p", { className: "dim result", textContent: k.about }), ...fields, mode,
    el("details", {}, el("summary", { textContent: "更多选项" }), el("div", { className: "form" },
      field("名称", name, "有多个同类渠道时用来区分"),
      field("正文预览字数", preview, "0 表示不带正文。推送内容会经过对方的服务器"),
      field("屏蔽词", mute, "每行一个。发件人或主题包含这些词就不推送"))),
    enabled.node, outcome, el("div", { className: "row" }, save, test, button("取消", closeDialog)));
  openDialog(old ? `编辑 ${c.shown_name}` : `添加 ${k.name}`, form);
}

function deleteChannel(c) {
  const outcome = result();
  const yes = button("删除", async () => {
    const done = await run(outcome, "正在删除…", async () => { await post("channels/delete", { id: c.id }); await reloadBoxes(); }, [yes]);
    if (done === true) closeDialog();
  }, "danger");
  openDialog(`删除 ${c.shown_name}`, el("p", { textContent: "以后不再推送到这个渠道，填写的密钥也会一并删除。" }), outcome,
    el("div", { className: "row" }, yes, button("取消", closeDialog)));
}

// --- mcp ---

function mcpPanel() {
  const url = new URL("mcp", location.origin + location.pathname).href;
  const outcome = result();
  const box = el("div", { className: "form", hidden: true });
  const reveal = (renew) => run(outcome, "", async () => {
    const { token } = await post("mcp-token", { renew });
    const command = `claude mcp add --transport http mailhub ${url} --header "Authorization: Bearer ${token}"`;
    box.replaceChildren(
      el("div", { className: "field" }, el("span", { textContent: "密钥" }), el("pre", { textContent: token }), el("div", {}, copyButton("复制", token))),
      el("div", { className: "field" }, el("span", { textContent: "Claude Code 接入命令" }), el("pre", { textContent: command }), el("div", {}, copyButton("复制", command))),
      el("div", {}, button("更换密钥", () => { if (confirm("更换后，已接入的 AI 都要改用新密钥。继续吗？")) reveal(true); }, "danger")));
    box.hidden = false;
    showButton.hidden = true;
    return renew ? "已更换，旧密钥立即失效" : "";
  });
  const showButton = button("显示密钥和接入命令", () => reveal(false));
  return el("div", { className: "form" },
    el("div", { className: "field" }, el("span", { textContent: "地址" }), el("pre", { textContent: url })),
    el("div", { className: "field" }, el("span", { textContent: "ChatGPT 等支持 OAuth 的应用" }),
      el("small", { textContent: "只填上面的地址，认证方式选 OAuth，客户端 ID 和密钥都留空。随后会打开 mailhub 的确认页，登录并同意即可。" })),
    connectionList(),
    el("div", { className: "field" }, el("span", { textContent: "Claude Code 等用密钥的应用" }), box, el("div", {}, showButton)), outcome);
}

function connectionList() {
  const node = el("div", { className: "field" }), outcome = result();
  const render = () => node.replaceChildren(el("span", { textContent: "已连接的应用" }),
    ...(config.connections.length ? [el("ul", { className: "boxes" }, ...config.connections.map((c) => el("li", {},
      el("div", { className: "who" }, el("div", { textContent: `${c.client} · ${c.host}` }),
        el("div", { className: "state", textContent: `最近使用：${new Date(c.used_at * 1000).toLocaleString("zh-CN")}` })),
      button("断开", () => {
        if (!confirm(`断开后，${c.client} 不能再读取邮件。继续吗？`)) return;
        run(outcome, "正在断开…", async () => {
          await post("connections/revoke", { id: c.id });
          config.connections = config.connections.filter((x) => x.id !== c.id);
          render();
          return "已断开";
        });
      }, "danger"))))] : [el("small", { textContent: "还没有应用通过 OAuth 连接" })]), outcome);
  render();
  return node;
}

// --- general and password ---

function generalForm() {
  const g = config.general;
  const sync = number(g.initial_sync, 0, 1000), days = number(g.retention_days, 0, 36500), size = number(g.max_message_mb, 1, 100);
  const proxy = input(g.proxy, { placeholder: "http://127.0.0.1:7890" });
  const outcome = result();
  const save = el("button", { className: "primary", textContent: "保存" });
  return el("form", { className: "form", onsubmit: (e) => {
    e.preventDefault();
    if (whole(days) > 0 && (whole(days) < g.retention_days || !g.retention_days) &&
        !confirm(`超过 ${whole(days)} 天的邮件副本会被永久删除（邮箱里的原件不受影响）。继续吗？`)) return;
    run(outcome, "正在保存…", async () => {
      await post("general", { initial_sync: whole(sync), retention_days: whole(days), max_message_mb: whole(size), proxy: proxy.value });
      g.retention_days = whole(days);
      return "已保存，立即生效";
    }, [save]);
  } }, field("邮件副本保留天数", days, "0 表示永久保留。不影响邮箱里的原件"),
  el("div", { className: "pair" },
    field("新邮箱导入最近多少封", sync, "每个文件夹，导入的旧邮件不会推送"),
    field("单封邮件上限 (MB)", size, "超出的部分不保存")),
  field("HTTP 代理", proxy, "服务器连不上 Telegram 或 Discord 时填写。只用于 Telegram、Discord 和 Outlook，不用于其他邮箱和推送渠道"),
  outcome, el("div", {}, save));
}

// Whose pictures load without asking. Senders are added from their mails.
function imagesPanel() {
  const node = el("div", { className: "form" }), outcome = result(), list = el("div", { className: "field" });
  const save = async (change) => {
    const now = await post("images", change);
    config.images_always = now.always;
    config.image_senders = now.senders;
    render();
  };
  const all = check("总是显示所有邮件里的图片", config.images_always, "对所有发件人生效，包括广告和垃圾邮件", { onchange: async () => {
    const on = all.box.checked;
    const done = await run(outcome, "正在保存…", async () => { await save({ always: on }); return "已保存"; }, [all.box]);
    if (done !== true) all.box.checked = !on;
  } });
  const render = () => list.replaceChildren(el("span", { textContent: "总是显示图片的发件人" }),
    ...(config.image_senders.length ? [el("ul", { className: "boxes" }, ...config.image_senders.map((sender) => el("li", {},
      el("div", { className: "who", textContent: sender }),
      button("移除", () => run(outcome, "正在移除…", async () => { await save({ sender, show: false }); return "已移除"; }), "danger"))))]
      : [el("small", { textContent: "还没有。打开一封带图片的邮件，点“总是显示此发件人的图片”即可添加" })]));
  render();
  node.replaceChildren(all.node, list, outcome);
  return node;
}

function passwordForm() {
  const props = { type: "password", required: true };
  const current = input("", { ...props, autocomplete: "current-password" });
  const fresh = input("", { ...props, autocomplete: "new-password", minLength: config.min_password });
  const again = input("", { ...props, autocomplete: "new-password" });
  const outcome = result();
  const save = el("button", { className: "primary", textContent: "修改密码" });
  return el("form", { className: "form", onsubmit: (e) => {
    e.preventDefault();
    if (fresh.value !== again.value) return show(outcome, "两次输入的新密码不一样", "bad");
    run(outcome, "正在修改…", async () => {
      await post("password", { current: current.value, new: fresh.value });
      current.value = fresh.value = again.value = "";
      return "已修改，其他设备需要重新登录";
    }, [save]);
  } }, field("当前密码", current),
  el("div", { className: "pair" }, field("新密码", fresh, `至少 ${config.min_password} 位`), field("再输入一次", again)),
  outcome, el("div", {}, save));
}

let askForCode = () => {}; // the passkey form wants a second step only while there is one

function passkeyPanel() {
  const node = el("div", { className: "form part" }), outcome = result(), list = el("div");
  const render = () => list.replaceChildren(...(config.passkeys.length ? [el("ul", { className: "boxes" }, ...config.passkeys.map((k) => el("li", {},
    el("div", { className: "who" }, el("div", { textContent: k.name }),
      el("div", { className: "state", textContent: `${k.host} · ${k.used_at ? "最近使用：" + new Date(k.used_at * 1000).toLocaleString("zh-CN") : "还没有用过"}` })),
    button("移除", () => {
      if (!confirm(`移除后，“${k.name}”不能再登录。继续吗？`)) return;
      run(outcome, "正在移除…", async () => {
        config.passkeys = (await post("passkeys/delete", { id: k.id })).passkeys;
        render();
        return "已移除。设备里保存的那一份可以自行删除";
      });
    }, "danger"))))] : []));

  function form() {
    const name = input("", { maxLength: 40, placeholder: "例如 我的 iPhone" });
    const current = input("", { type: "password", required: true, autocomplete: "current-password" });
    const code = input("", { autocomplete: "one-time-code", maxLength: 20 });
    const codeField = field("6 位数字或恢复码", code);
    askForCode = () => { codeField.hidden = !config.totp; };
    askForCode();
    const add = el("button", { className: "primary", textContent: "添加通行密钥" });
    return el("form", { className: "form", onsubmit: (e) => {
      e.preventDefault();
      run(outcome, "请按设备上的提示操作…", async () => {
        const { options } = await post("passkeys/begin", { current: current.value, code: code.value });
        let credential;
        try { credential = await passkey.create(options); } catch (err) {
          throw Object.assign(new Error(passkey.why(err) || "这台设备没能创建通行密钥"), { status: 400 });
        }
        config.passkeys = (await post("passkeys/add", { credential, name: name.value })).passkeys;
        name.value = current.value = code.value = "";
        render();
        return "已添加，下次登录可以直接用它";
      }, [add]);
    } }, el("div", { className: "pair" }, field("名称", name), field("当前密码", current)),
    codeField, el("div", {}, add));
  }

  render();
  node.replaceChildren(el("h3", { textContent: "通行密钥" }),
    el("small", { textContent: "可选。用指纹、面容或设备 PIN 登录，不用输密码，也不用再输两步验证的数字。密码仍然可以登录。" }), list,
    passkey.supported && isSecureContext ? form() : el("small", { textContent: "这个浏览器或地址不支持添加，请用 HTTPS 域名打开。" }), outcome);
  return node;
}

function totpPanel() {
  const node = el("div", { className: "form part" }), outcome = result();
  const title = () => el("h3", { textContent: "两步验证" });
  const password = () => input("", { type: "password", required: true, autocomplete: "current-password" });
  const codeInput = (props = {}) => input("", { required: true, autocomplete: "one-time-code", maxLength: 20, ...props });

  function off() {
    const current = password(), start = el("button", { className: "primary", textContent: "开启两步验证" });
    node.replaceChildren(title(),
      el("small", { textContent: "可选。开启后，登录时除了密码，还要输入手机验证器 App 里的 6 位数字，别人只知道密码也登录不了。常用的 App 有 Google Authenticator、Microsoft Authenticator、1Password。" }),
      el("form", { className: "form", onsubmit: (e) => {
        e.preventDefault();
        run(outcome, "", async () => { confirmApp(await post("totp/begin", { current: current.value })); }, [start]);
      } }, field("当前密码", current), el("div", {}, start)), outcome);
  }

  function confirmApp({ secret, uri, picture }) {
    const code = codeInput({ inputMode: "numeric" }), ok = el("button", { className: "primary", textContent: "确认开启" });
    node.replaceChildren(title(),
      el("small", { textContent: "1. 用验证器 App 扫描二维码。正在用手机看这个页面的话，点下面的链接，或手动填入密钥。" }),
      el("img", { className: "qr", src: picture, alt: "两步验证二维码" }),
      el("div", {}, el("a", { href: uri, textContent: "在验证器 App 中打开" })),
      el("div", { className: "field" }, el("span", { textContent: "密钥" }), el("pre", { textContent: secret.match(/.{1,4}/g).join(" ") }), el("div", {}, copyButton("复制", secret))),
      el("form", { className: "form", onsubmit: (e) => {
        e.preventDefault();
        run(outcome, "正在确认…", async () => { showRecovery((await post("totp/enable", { code: code.value })).recovery); }, [ok]);
      } }, field("2. 输入 App 里显示的 6 位数字", code), el("div", { className: "row" }, ok, button("取消", () => { show(outcome, ""); off(); }))), outcome);
    code.focus();
  }

  function showRecovery(codes) {
    config.totp = true;
    askForCode();
    config.recovery_left = codes.length;
    node.replaceChildren(title(),
      el("p", { className: "result ok", textContent: "已开启，其他设备需要重新登录。" }),
      el("small", { textContent: "请把这些恢复码存到安全的地方，只显示这一次。手机丢了或换手机时，用其中一个代替 6 位数字登录，每个只能用一次。" }),
      el("pre", { textContent: codes.join("\n") }),
      el("div", { className: "row" }, copyButton("复制全部", codes.join("\n")), button("我已保存", on, "primary")));
  }

  function on() {
    const current = password(), code = codeInput(), stop = el("button", { className: "danger", textContent: "关闭两步验证" });
    node.replaceChildren(title(),
      el("small", { textContent: `已开启，还有 ${config.recovery_left} 个恢复码可用。换手机或需要新的恢复码时，关闭后重新开启。` }),
      el("form", { className: "form", onsubmit: (e) => {
        e.preventDefault();
        run(outcome, "正在关闭…", async () => {
          await post("totp/disable", { current: current.value, code: code.value });
          config.totp = false;
          askForCode();
          off();
          return "已关闭，以后只用密码登录";
        }, [stop]);
      } }, el("div", { className: "pair" }, field("当前密码", current), field("6 位数字或恢复码", code)), el("div", {}, stop)), outcome);
  }

  (config.totp ? on : off)();
  return node;
}
