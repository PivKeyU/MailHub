"use strict";
// Signing in, for the mail page (app.js) and the approval page (connect.js).
// say(text, failed) shows a message; done() runs once signed in. Returns a function to call whenever the form is shown.

// Passkeys: JSON carries bytes as base64url, the browser wants buffers.
const passkey = {
  supported: Boolean(window.PublicKeyCredential && navigator.credentials),
  bytes: (text) => Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0)),
  text: (buffer) => btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""),

  async create(options) {
    const ids = (options.excludeCredentials ?? []).map((c) => ({ ...c, id: passkey.bytes(c.id) }));
    const made = await navigator.credentials.create({ publicKey: { ...options, challenge: passkey.bytes(options.challenge),
      user: { ...options.user, id: passkey.bytes(options.user.id) }, excludeCredentials: ids } });
    return { id: made.id, rawId: made.id, type: made.type, response: {
      clientDataJSON: passkey.text(made.response.clientDataJSON), attestationObject: passkey.text(made.response.attestationObject) } };
  },
  async get(options) {
    const { allowCredentials, ...rest } = options; // the device lists its own
    const got = await navigator.credentials.get({ publicKey: { ...rest, challenge: passkey.bytes(options.challenge) } });
    const r = got.response;
    return { id: got.id, rawId: got.id, type: got.type, response: { clientDataJSON: passkey.text(r.clientDataJSON),
      authenticatorData: passkey.text(r.authenticatorData), signature: passkey.text(r.signature) } };
  },
  // Browsers do not tell a cancelled request from a device without a matching passkey.
  why: (e) => e.name === "NotAllowedError" ? "已取消，或没有找到可用的通行密钥" : e.name === "InvalidStateError" ? "这台设备上已经有 mailhub 的通行密钥了" : "",
};

function signInForm(form, say, done) {
  const password = form.querySelector("input[type=password]"), submit = form.querySelector("button");
  const make = (tag, props) => Object.assign(document.createElement(tag), props);
  const label = make("label", { htmlFor: "second-code" });
  const code = make("input", { id: "second-code", autocomplete: "one-time-code", maxLength: 20, spellcheck: false, autocapitalize: "off" });
  const other = make("button", { type: "button", className: "quiet" });
  const second = make("div", { className: "second", hidden: true });
  second.append(label, code, other);
  submit.before(second);
  const quick = make("button", { type: "button", textContent: "用通行密钥登录", className: "passkey", hidden: true });
  submit.after(quick);
  let recovery = false, busy = false;

  const send = async (path, data) => {
    const r = await fetch("api/login" + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
    return [r, await r.json().catch(() => ({}))];
  };
  const refused = (r, reply) => say(reply.error || (r.status === 429 ? "尝试太频繁，请稍后再试" : `服务器出错 (${r.status})`), true);

  // Offered only if there is one for this address.
  async function offer() {
    if (!passkey.supported) return;
    try { quick.hidden = !(await send("/passkey-options", {}))[1].options; } catch { /* the password still works */ }
  }
  quick.addEventListener("click", async () => {
    if (busy) return;
    busy = quick.disabled = submit.disabled = true;
    say("");
    try {
      const { options } = (await send("/passkey-options", {}))[1];
      if (!options) throw new Error();
      const [r, reply] = await send("/passkey", { credential: await passkey.get(options) });
      if (!r.ok) return refused(r, reply);
      reset();
      await done();
    } catch (e) {
      say(passkey.why(e) || "通行密钥登录失败，请重试或用密码登录", true);
    } finally {
      busy = quick.disabled = submit.disabled = false;
    }
  });

  function use(next) {
    recovery = next;
    label.textContent = recovery ? "恢复码" : "验证器 App 里的 6 位验证码";
    code.inputMode = recovery ? "text" : "numeric";
    code.placeholder = recovery ? "xxxxx-xxxxx" : "";
    other.textContent = recovery ? "改用验证器 App" : "手机不在身边？用恢复码";
    code.value = "";
  }
  function reset() {
    password.value = "";
    second.hidden = true;
    code.required = false;
    use(false);
  }
  function open() {
    reset();
    offer();
  }
  other.addEventListener("click", () => { use(!recovery); code.focus(); });
  code.addEventListener("input", () => { if (!recovery && /^\d{6}$/.test(code.value)) form.requestSubmit(); });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (busy) return;
    busy = submit.disabled = true;
    say("");
    try {
      const [r, reply] = await send("", { password: password.value, code: second.hidden ? "" : code.value.trim() });
      if (r.ok) {
        reset();
        await done();
      } else if (reply.need_code && second.hidden) {
        second.hidden = false;
        code.required = true;
        code.focus();
      } else {
        code.value = "";
        if (reply.need_code) code.focus();
        else second.hidden = true, code.required = false;
        refused(r, reply);
      }
    } catch {
      say("连接失败，请重试", true);
    } finally {
      busy = submit.disabled = false;
    }
  });
  reset();
  return open;
}
