"use strict";
// Movement that explains what happened: where things come from, where they go and what changed.
// Everything here does nothing for people who asked their system for less motion.

const calm = matchMedia("(prefers-reduced-motion: reduce)");
const narrow = matchMedia("(max-width: 920px)");
const EASE = "cubic-bezier(.2, .8, .2, 1)";
const SPRING = "cubic-bezier(.3, 1.5, .5, 1)"; // goes a little too far, then settles

function move(node, frames, options = {}) {
  if (calm.matches || document.hidden) return null;
  return node.animate(frames, { duration: 300, easing: EASE, fill: "backwards", ...options });
}

// Lets things come in one after another; those far below the fold need no delay of their own.
function cascade(nodes, { y = 10, step = 24, duration = 340 } = {}) {
  [...nodes].slice(0, 16).forEach((node, i) =>
    move(node, [{ opacity: 0, transform: `translateY(${y}px)` }, { opacity: 1, transform: "none" }], { duration, delay: i * step }));
}

// A new mail makes room for itself, then glows for a moment (style.css).
function arrive(li) {
  const height = li.offsetHeight;
  move(li, [{ height: 0, opacity: 0, overflow: "clip" }, { height: height + "px", opacity: 1, overflow: "clip" }], { duration: 460 });
  const badge = li.querySelector(".badge");
  if (badge) move(badge, [{ transform: "scale(.3)" }, { transform: "none" }], { duration: 520, delay: 160, easing: SPRING });
  li.classList.add("arrived");
}

function depart(li) {
  li.leaving = true;
  const going = move(li, [{ height: li.offsetHeight + "px", opacity: 1, overflow: "clip" }, { height: 0, opacity: 0, overflow: "clip" }], { duration: 260 });
  if (going) going.finished.catch(() => {}).then(() => li.remove());
  else li.remove();
}

const bump = (node) => move(node, [{ transform: "scale(1)" }, { transform: "scale(1.35)" }, { transform: "scale(1)" }], { duration: 420, easing: "ease-out" });
const shake = (node) => move(node, [0, -7, 6, -4, 2, 0].map((x) => ({ transform: `translateX(${x}px)` })), { duration: 360, easing: "ease-out" });

// The marker behind the selected entry of a navigation slides to the next one.
function glide(nav, jump = false) {
  const pill = nav.querySelector(".pill"), on = nav.querySelector("[aria-pressed=true], [aria-current=page]");
  if (!on?.offsetParent) { pill.style.opacity = "0"; return; }
  const still = jump || pill.style.opacity !== "1";
  if (still) pill.style.transition = "none";
  Object.assign(pill.style, { opacity: "1", width: on.offsetWidth + "px", height: on.offsetHeight + "px",
    transform: `translate(${on.offsetLeft}px, ${on.offsetTop}px)` });
  if (still) { void pill.offsetWidth; pill.style.transition = ""; }
}

// Changes the page and lets the old view leave while the new one comes in. `kind` picks the direction (style.css).
let morphing = 0;
async function morph(kind, change) {
  if (!document.startViewTransition || calm.matches || document.hidden) return change();
  const mine = ++morphing;
  document.documentElement.dataset.motion = kind;
  const t = document.startViewTransition(change);
  t.ready.catch(() => {}); // skipped because another one started
  t.finished.catch(() => {}).then(() => { if (mine === morphing) delete document.documentElement.dataset.motion; });
  await t.updateCallbackDone;
}
