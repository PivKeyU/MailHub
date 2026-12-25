"use strict";
// Asks the user to approve an app that wants to read mail over MCP. The app's name is its own claim, so it is only ever shown as text.

const $ = (id) => document.getElementById(id);
const request = new URLSearchParams(location.search).get("request") ?? "";
const say = (text) => { $("message").textContent = text; };

async function post(path, data) {
  const r = await fetch("api/" + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
  const reply = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(reply.error || `服务器出错 (${r.status})`), { status: r.status });
  return reply;
}

const openSignIn = signInForm($("sign-in"), say, load);

async function load() {
  try {
    const { client, host } = await post("connect/info", { request });
    $("client").textContent = client;
    $("host").textContent = host;
    $("sign-in").hidden = true;
    $("consent").hidden = false;
    say("");
  } catch (e) {
    $("consent").hidden = true;
    $("sign-in").hidden = e.status !== 401;
    if (e.status === 401) { openSignIn(); $("password").focus(); }
    else say(e.status ? e.message : "连接失败，请刷新页面重试");
  }
}

async function decide(allow) {
  $("allow").disabled = $("deny").disabled = true;
  try {
    const { url } = await post("connect/decide", { request, allow });
    say("正在返回…");
    location.replace(url);
  } catch (e) {
    $("allow").disabled = $("deny").disabled = false;
    if (e.status === 401) load();
    else say(e.status ? e.message : "连接失败，请重试");
  }
}

$("allow").addEventListener("click", () => decide(true));
$("deny").addEventListener("click", () => decide(false));
load();
