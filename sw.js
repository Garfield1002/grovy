// grovy's service worker, served at /sw.js (grovyd.py) so it covers the whole app. It does two things:
//   * Web Push: the daemon's push plugin (plugins/push.py) sends an *empty* push through the browser's push service,
//     so that service never sees what happened. Here the worker asks grovy itself for the messages and shows them.
//   * One notification per session, stacking in the system tray; tapping it opens that session.
// It caches nothing and never answers a page request: the app always comes from grovy, as it is now.
// Turning notifications on and off is extensions/push.js.

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));

async function messages() {
  const sub = await self.registration.pushManager.getSubscription();
  if (!sub) return null;
  const r = await fetch("/api/x/push/pending", {
    method: "POST", credentials: "same-origin",
    headers: {"Content-Type": "application/json", "X-Grovy": "1"},
    body: JSON.stringify({endpoint: sub.endpoint})});
  if (!r.ok) throw new Error("grovy answered " + r.status);
  return r.json();   // {messages: [...], latest: {...} | null}
}

// One notification per session (tag "grovy:NAME"): a new one stacks in the system tray next to the others, and later
// news from the same session replaces its own. A new one buzzes; an update only if it needs you (a question, a
// permission, a failure), so a turn that finished again is quiet.
const SEEN = "grovy-seen", PREFIX = "grovy:";
const ICON = "/assets/icon-192.png", BADGE = "/assets/badge-96.png";   // the badge: white on transparent (Android)
const TITLES = {input: "needs you", done: "finished", error: "failed"};
const URGENT = new Set(["input", "error"]);

function draw(m, alert) {
  const t = String(m.text || "").replace(/^finished: /, ""), name = m.session || "grovy";
  return self.registration.showNotification(m.title || `${name} ${TITLES[m.kind] || ""}`.trim(), {
    body: t.length > 200 ? t.slice(0, 199) + "…" : t, tag: PREFIX + name, icon: ICON, badge: BADGE,
    data: {url: m.session ? "/#/s/" + encodeURIComponent(m.session) : "/", item: m}, renotify: alert, silent: !alert});
}

self.addEventListener("push", e => e.waitUntil((async () => {
  let got = null;
  try { got = await messages(); } catch (err) { /* grovy unreachable or logged out: say so, without details */ }
  const shown = await self.registration.getNotifications();
  for (const n of shown) if (n.tag === SEEN) n.close();   // the "can't reach" one
  const mine = shown.filter(n => n.tag.startsWith(PREFIX));
  // Every push must show something (browsers count silent ones against the site). Each message has its own push, but
  // one fetch can take several: a push that finds none quietly redraws the newest notification (or the latest message).
  const fresh = got ? got.messages : [];
  if (!got || (!fresh.length && !mine.length && !got.latest))
    return self.registration.showNotification("grovy", {body: "Something happened: open grovy to see.", tag: SEEN,
      icon: ICON, badge: BADGE});
  if (!fresh.length) return draw(mine.length && mine[mine.length - 1].data.item || got.latest, false);
  // grovy is open and in front: it shows all this itself. Shown (browsers require it), then gone at once.
  const wins = await self.clients.matchAll({type: "window", includeUncontrolled: true});
  if (wins.some(c => c.focused && c.visibilityState === "visible")) {
    await self.registration.showNotification("grovy", {tag: SEEN, silent: true, icon: ICON, badge: BADGE});
    for (const n of await self.registration.getNotifications({tag: SEEN})) n.close();
    return;
  }
  for (const m of fresh) await draw(m, !mine.some(n => n.tag === PREFIX + (m.session || "grovy")) || URGENT.has(m.kind));
})()));

self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || "/", self.location.origin).href;
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({type: "window", includeUncontrolled: true});
    for (const c of wins) {
      if (c.frameType !== "top-level" || new URL(c.url).origin !== self.location.origin) continue;
      try { await c.focus(); } catch (err) { continue; }
      try { await c.navigate(url); } catch (err) { /* not ours to steer: focusing it is enough */ }
      return;
    }
    await self.clients.openWindow(url);
  })());
});
