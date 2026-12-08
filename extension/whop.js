/* whop.js — reads a Whop room you already have open. PRECISE reader now.
 *
 * Same rules as the Discord reader: it never logs in, never talks to Whop's
 * servers, never sends a request the page didn't already make. It reads what
 * is on your screen, because you're allowed to read the room you pay for.
 *
 * Rewritten 8/18 from a live DOM map of the FirstStepTrading rooms (the old
 * wide-net version captured 943 lines of storefront junk and zero alerts).
 * Real messages live in exactly two structures, and this reads ONLY those:
 *
 * TYPE A — "FEED" rooms (the four live alert rooms: Day Trades, Futures,
 *   High Risk, 2K Challenge — Swing Trades was cut 9/7 with swings paused):
 *     post container:  div[id^="post_"] whose id ends "_container"
 *                      (id embeds a globally unique post id — the dedup key)
 *     body text:       descendant div[class*="post-body"]
 *     author:          first innerText line of the container
 *     NOTE: match the id with a prefix query + JS endsWith filter — the
 *     compound CSS [id$="_container"] form intermittently returned 0 while
 *     the page hydrates (seen in live testing).
 *
 * TYPE B — "CHAT" rooms (Trading Chat, Gains):
 *     row:     [class*="ChatMessageContainer"]
 *     header:  [class*="ChatMessageHeaderUsername"] → "Felony • 9:19 PM";
 *              consecutive messages from one author share a header, so the
 *              last seen author carries forward.
 *     body:    [class*="ChatMessageRichContent"]
 *     Class hashes change between Whop deploys — always [class*="..."] on
 *     the stable suffix, never a full class name.
 *
 * If the page is NEITHER type (storefront, still loading), emit NOTHING —
 * never fall back to scraping page text. That fallback was the whole bug.
 *
 * CRITICAL: real messages only render on the room app URL — since Whop's
 * 2026 redesign that is:
 *   https://whop.com/<business>/exp_<id>/app/
 * (/joined/ links are DEAD — they redirect to Townhall, which renders
 * neither structure. That redirect is why Whop produced zero signals for
 * months.) rooms.txt must use the exp_ form.
 */
(function () {
"use strict";

if (typeof window.__SNIPER_WHOP_STOP__ === "function") {
  try { window.__SNIPER_WHOP_STOP__(); } catch (e) { /* old copy gone */ }
}

const SEEN = new Set();       // post ids / chat keys already sent
const WHEALTH = { containers: 0, bodiesEmpty: 0, ageMiss: 0 };  // selector-rot tell (12/6 F-S5)
function _hashWhop(t) {
  let h = 5381;
  const str = String(t || "");
  for (let i = 0; i < str.length; i++) h = ((h << 5) + h + str.charCodeAt(i)) | 0;
  return h;
}
function _pruneSeen() {
  if (SEEN.size > 6000) {
    let n = SEEN.size - 5000;
    for (const k of SEEN) { if (n-- <= 0) break; SEEN.delete(k); }
  }
}
const PENDING_TEXT = new Map(); // feed id -> first-seen ts, sent image-only, text may still paint
const STARTED = Date.now();
let timer = null;

function roomId() {
  // The path names the room well enough to keep two Whop rooms' lexicons
  // apart, and background.js's whopRoomOf() maps it to the canonical id.
  return "whop:" + location.pathname.replace(/\/+$/, "");
}

// The room's real name the way Whop shows it, for the popup's channel list.
function roomName() {
  try {
    let t = (document.title || "").split(" | ")[0].split(" - ")[0].trim();
    if (t && !/^whop$/i.test(t)) return t;
  } catch (e) {}
  try {
    const h = document.querySelector("h1, h2, [class*='title']");
    if (h && h.textContent.trim()) return h.textContent.trim().slice(0, 60);
  } catch (e) {}
  return "";
}

function clean(s) {
  return String(s || "").replace(/\s+/g, " ").trim();
}

// Screenshots posted in a Whop room (his ask, 8/19) — real uploaded images
// only, never tiny avatars/emojis. Whop serves uploads from its own CDN and
// from imgix/cloudfront; keep the full signed url so the reader can fetch it.
function imagesIn(el) {
  const urls = [];
  try {
    el.querySelectorAll("img").forEach(im => {
      const src = im.currentSrc || im.src || im.getAttribute("src") || "";
      if (!src || /^data:/.test(src)) return;
      if (/(avatar|emoji|icon|reaction|sticker|profile)/i.test(
            src + " " + (im.className || ""))) return;
      const w = im.naturalWidth || im.width || 0;
      if (w && w < 64) return;
      if (urls.indexOf(src) === -1) urls.push(src);
    });
  } catch (e) {}
  return urls.slice(0, 3);
}

/* The post's own age, read from its header lines: "34s", "1m", "9h", "2d",
 * "Jul 23". Stamping Date.now() on everything is how a JULY 23rd VXX post
 * traded as fresh on AUGUST 18th — the reader must report the REAL time and
 * let guardCheck's staleness rule ("too stale to chase") do the refusing,
 * loudly, in the log. No age found = assume fresh; the staleness guard still
 * rules — 90s for Whop (guards.js is lag-aware here), 20s for Discord. */
function ageToTs(lines) {
  const RE_REL = /^·?\s*(just now|now|(\d+)\s*([smhd]))$/i;
  const RE_MON = /^·?\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})$/i;
  for (const l of (lines || []).slice(0, 6)) {
    let m = RE_REL.exec(l);
    if (m) {
      if (!m[2]) return Date.now();
      const mult = { s: 1e3, m: 6e4, h: 36e5, d: 864e5 }[m[3].toLowerCase()];
      return Date.now() - parseInt(m[2], 10) * (mult || 6e4);
    }
    m = RE_MON.exec(l);
    if (m) {
      const mon = ["jan", "feb", "mar", "apr", "may", "jun",
                   "jul", "aug", "sep", "oct", "nov", "dec"]
                  .indexOf(m[1].toLowerCase());
      const d = new Date();
      d.setMonth(mon, parseInt(m[2], 10));
      d.setHours(12, 0, 0, 0);
      if (d.getTime() > Date.now()) d.setFullYear(d.getFullYear() - 1);
      return d.getTime();
    }
  }
  return Date.now();
}

function send(text, author, at, images, mid) {
  const ts = at || Date.now();
  chrome.runtime.sendMessage({
    type: "MESSAGE",
    platform: "whop",
    mid: mid || "",
    text: text,
    images: images || [],
    author: author || "?",
    channelId: roomId(),
    channelName: roomName(),
    postedAt: ts,
    // History = the post's own age says it's old, OR the first 15 seconds
    // after a (re)load (the page painting what already happened). History
    // is captured, studied, never traded.
    // FRESHNESS PARITY (12/6 F-S6): Discord marks history by post age
    // (>3 min), Whop also blanketed the first 15s after load — a live
    // alert painted 10s after a reload was filed as history and never
    // traded. History is now age-based with only a 3s initial-paint grace.
    history: (Date.now() - ts) > 3 * 60 * 1000 || (Date.now() - STARTED) < 3000,
    url: location.href
  }).then(function (r) {
    // 9/18: SAY what happened to every post. A whole morning of Whop reads
    // vanished with no trace — the console is the only place a content
    // script can leave one. r is the worker's reply ({ok, ignored?}).
    console.log("[sniper] whop sent → " + JSON.stringify(r || null) +
                " · " + String(text).slice(0, 50));
  }).catch(function (e) {
    console.warn("[sniper] whop send FAILED: " + String(e && e.message || e) +
                 " · " + String(text).slice(0, 50));
  });
}

/* ---- TYPE A: feed rooms (the alert rooms) ---- */
function readFeedPosts() {
  // Prefix query + endsWith filter on purpose — see header note.
  const containers = [];
  try {
    for (const e of document.querySelectorAll('div[id^="post_"]')) {
      if (e.id && e.id.endsWith("_container")) containers.push(e);
    }
  } catch (e) { return; }
  for (const c of containers) {
    const id = "p|" + c.id.slice(5, -10);   // strip "post_" and "_container"
    if (SEEN.has(id)) continue;
    WHEALTH.containers++;
    let text = "";
    try {
      const body = c.querySelector('div[class*="post-body"]');
      text = body ? clean(body.innerText) : "";
      if (!text) {
        // POST-BODY FALLBACK (12/6 F-S5): post-body is a single point of
        // failure — a Whop class rename would blank every feed alert
        // silently. If the container carries substantive text beyond its
        // header lines, read that (minus the header) instead of nothing.
        WHEALTH.bodiesEmpty++;
        const lines = String(c.innerText || "").split("\n")
          .map(x => x.trim()).filter(Boolean);
        const rest = clean(lines.slice(2).join(" "));
        if (rest && rest.length >= 12) text = rest;
      }
    } catch (e) { text = ""; }
    const images = imagesIn(c);
    // Text OR a screenshot is enough now — an image-only alert used to be
    // dropped here and never reached the reader.
    if (!text && !images.length) continue;
    let author = "?";
    let at = Date.now();
    try {
      const lines = String(c.innerText || "").split("\n")
        .map(s => s.trim()).filter(Boolean);
      author = lines[0] || "?";
      at = ageToTs(lines);          // the post's REAL age (the VXX lesson)
    } catch (e) {}
    // DON'T BURN THE ID ON AN UNPAINTED BODY (12/6 audit): a feed post
    // whose text selector missed during hydration was sent image-only and
    // marked SEEN — when the real text painted a sweep later it was never
    // re-sent, leaving a blank export row and a missed call. Image-only
    // sends now park in PENDING_TEXT: the screenshot read fires at once,
    // and if text arrives within 10 minutes it is sent as the same post
    // (same mid, longer text — the worker's dedupe lets the fuller read
    // through and the bridge's revision path supersedes, never doubles).
    if (!text) {
      if (!PENDING_TEXT.has(id)) {
        PENDING_TEXT.set(id, Date.now());
        send(text, author, at, images, id);
      } else if (Date.now() - PENDING_TEXT.get(id) > 10 * 60 * 1000) {
        PENDING_TEXT.delete(id);
        SEEN.add(id);               // genuinely image-only; finalize
      }
      continue;
    }
    PENDING_TEXT.delete(id);
    SEEN.add(id);
    _pruneSeen();
    send(text, author, at, images, id);
  }
}

// "1:42 PM" / "13:42" on today's date; a clock later than now by more than
// 5 minutes belongs to yesterday. Anything unreadable = now.
function clockToTs(clock) {
  const m = /^(\d{1,2}):(\d{2})\s*([AP]M)?$/i.exec(String(clock || "").trim());
  if (!m) return Date.now();
  let h = parseInt(m[1], 10);
  const min = parseInt(m[2], 10);
  if (m[3]) {
    const pm = m[3].toUpperCase() === "PM";
    if (h === 12) h = pm ? 12 : 0; else if (pm) h += 12;
  }
  const d = new Date();
  d.setHours(h, min, 0, 0);
  if (d.getTime() > Date.now() + 5 * 60000) d.setDate(d.getDate() - 1);
  return d.getTime();
}

/* ---- TYPE B: chat rooms ---- */
let lastAuthor = "?";
function readChatMessages() {
  let rows;
  try { rows = document.querySelectorAll('[class*="ChatMessageContainer"]'); }
  catch (e) { return; }
  let lastTime = "";
  for (const r of rows) {
    try {
      const hdr = r.querySelector('[class*="ChatMessageHeaderUsername"]');
      if (hdr && hdr.parentElement) {
        // header renders as "Name\n•\n9:19 PM"
        const parts = String(hdr.parentElement.innerText || "").split("\n")
          .map(s => s.trim()).filter(s => s && s !== "•");
        lastAuthor = parts[0] || lastAuthor;
        lastTime = parts[1] || lastTime;
      }
      const body = r.querySelector('[class*="ChatMessageRichContent"]');
      const text = body ? clean(body.innerText) : "";
      if (!text) continue;
      // Chat rows carry no DOM id — synthesize a stable mid (12/6 F-S12)
      // so the worker's dedupe and any cross-path comparison see the same
      // identity a feed post carries: room|author|clock|hash(text).
      const key = "c|" + roomId() + "|" + lastAuthor + "|" + lastTime +
                  "|" + _hashWhop(text);
      if (SEEN.has(key)) continue;
      SEEN.add(key);
      _pruneSeen();
      // 9/18: the header clock ("1:42 PM") IS the row's time. Date.now()
      // here made every chat row painted after a reload's first 15 s look
      // brand new — the 14:29 reload re-sent 2:07 PM chatter as fresh, and
      // a trade-like line from an hour ago would have passed the 3-min
      // stale gate. No clock parsed = now (the staleness guard still rules).
      send(text, lastAuthor, clockToTs(lastTime), [], key);
    } catch (e) { /* one bad row never stops the sweep */ }
  }
}

function sweep() {
  // Room-type detection each pass (a SPA navigation can change it): feed
  // wins if any post container exists; chat if any chat row; NEITHER means
  // storefront or still loading — read nothing, on purpose.
  let isFeed = false;
  try {
    for (const e of document.querySelectorAll('div[id^="post_"]')) {
      if (e.id && e.id.endsWith("_container")) { isFeed = true; break; }
    }
  } catch (e) {}
  if (isFeed) { readFeedPosts(); return; }
  try {
    if (document.querySelector('[class*="ChatMessageContainer"]')) {
      readChatMessages();
    }
  } catch (e) {}
}

let pulseTimer = null;
let stopped = false;
window.__SNIPER_WHOP_STOP__ = function () {
  // 9/9: also stop the health pulse — a replaced copy must go fully silent
  // (same zombie-interval bug that reloaded Discord rooms 662 times).
  stopped = true;
  console.log("[sniper] whop reader stopped (replaced or context gone)");
  try { if (observer) observer.disconnect(); } catch (e) {}
  if (mutTimer) clearTimeout(mutTimer);
  observer = null;
  mutTimer = null;
  if (timer) clearInterval(timer);
  if (pulseTimer) clearInterval(pulseTimer);
  timer = null;
  pulseTimer = null;
};

// One loud line if this tab isn't on a room URL — the #1 cause of the
// zero-alerts months. Whop's 2026 redesign KILLED /joined/ links: they now
// redirect to /townhall/ (or mangle the room id), a page with neither post
// nor chat structures, so a tab parked on an old link reads nothing forever.
// Rooms now live at whop.com/<business>/exp_<id>/app/ (verified live 8/30:
// both the feed selectors and the chat selectors still match perfectly on
// the new pages — the reader was never blind, the tabs were just parked on
// a lobby). The tab still gets swept (harmlessly reads nothing), but the
// console says why nothing is arriving.
if (!/\/exp_[A-Za-z0-9]+\/app\/?/.test(location.pathname)) {
  try {
    console.warn("[sniper] this is NOT a room URL — messages only render at " +
                 "whop.com/<business>/exp_<id>/app/. Old /joined/ links are " +
                 "dead (they redirect to Townhall). Re-open the room from " +
                 "the community sidebar and pin THAT tab.");
  } catch (e) {}
}

// A 2-second poll instead of a MutationObserver: the stable ids make
// re-reads free (dedup by id), a poll survives Whop's SPA re-renders that
// used to orphan the observer, and 2s is faster than a human reads.
let SWEEPS = 0;
console.log("[sniper] whop reader up in " + (window === window.top ? "top" : "iframe") +
            " frame · " + location.pathname);
sweep();
timer = setInterval(function () {
  let alive = false;
  try { alive = !!(chrome.runtime && chrome.runtime.id); } catch (e) { alive = false; }
  if (!alive) {
    console.warn("[sniper] whop reader stopping — extension context gone");
    window.__SNIPER_WHOP_STOP__(); return;
  }
  _armObserver();   // F-S13: re-narrow after SPA navigation
  sweep();
  SWEEPS += 1;
  if (SWEEPS % 30 === 0) {          // once a minute: proof the poll is alive
    console.log("[sniper] whop reader alive · sweeps=" + SWEEPS +
                " · seen=" + SEEN.size);
  }
}, 2000);

// THE POLL IS NOT ENOUGH IN A BACKGROUND TAB (measured 9/18): Chrome wakes a
// hidden tab's setInterval once a MINUTE once it has been hidden a while —
// "probe eight" sat in the DOM 54 s before the 2-s poll saw it. A
// MutationObserver is not a timer: Chrome fires it the moment Whop paints a
// post, and the short setTimeout it arms is a fresh, shallow timer that the
// throttle lets through within a second. The poll stays as the backstop.
let mutTimer = null;
let observer = null;
let observedEl = null;
// F-S13 (12/6): narrow the observer to the feed/chat container once one
// exists. Observing documentElement with characterData armed the
// debounce on every text change anywhere on a busy Whop page (nav
// badges, presence dots, timers) — the sweep cost was the same, but
// the wakeups were constant. The document-level watch stays only
// until the first container is found, and the 2s poll re-arms onto
// the new container after a SPA navigation. The poll remains the
// backstop either way, so a too-narrow target can only cost latency
// the poll already bounds.
function _observeTarget() {
  try {
    const nodes = [];
    document.querySelectorAll('div[id^="post_"]').forEach(function (e) {
      if (e.id && e.id.endsWith("_container")) nodes.push(e);
    });
    if (!nodes.length) {
      document.querySelectorAll('[class*="ChatMessageContainer"]')
        .forEach(function (e) { nodes.push(e); });
    }
    if (!nodes.length) return null;
    let el = nodes[0];
    for (const n of nodes.slice(1)) {
      while (el && !el.contains(n)) el = el.parentElement;
    }
    return (el && el !== document.documentElement) ? el : null;
  } catch (e) { return null; }
}
function _armObserver() {
  try {
    if (!observer) return;
    const target = _observeTarget() || document.documentElement;
    if (target === observedEl) return;
    try { observer.disconnect(); } catch (e) {}
    observedEl = target;
    observer.observe(target, { childList: true, subtree: true,
                               characterData: true });
  } catch (e) { /* the poll backstop still runs */ }
}
try {
  observer = new MutationObserver(function () {
    if (stopped || mutTimer) return;
    mutTimer = setTimeout(function () { mutTimer = null; if (!stopped) sweep(); }, 300);
  });
  _armObserver();
} catch (e) { observer = null; }

// HEALTH PULSE (8/25): once a minute, tell the worker whether this page
// actually RENDERED — a black/stuck Whop shell runs scripts but paints no
// text. The watchdog reloads on "running but blank", never on "quiet room",
// so an evening with no messages stops looking like a dead tab.
pulseTimer = setInterval(function () {
  if (stopped) return;
  try {
    if (!(chrome.runtime && chrome.runtime.id)) { window.__SNIPER_WHOP_STOP__(); return; }
    const txt = (document.body && document.body.innerText) || "";
    chrome.runtime.sendMessage({
      type: "WHOP_PULSE",
      ok: txt.replace(/\s+/g, "").length > 120,
      health: { containers: WHEALTH.containers,
                bodiesEmpty: WHEALTH.bodiesEmpty },
      href: location.href
    }, function () { void chrome.runtime.lastError; });
  } catch (e) {}
}, 30 * 1000);   // 9/18: 60→30 s — the pulse is the reader's heartbeat now
})();
