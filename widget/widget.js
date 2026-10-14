/* MyTron Labs chat widget.
   Embed:  <script src="https://YOUR_HOST/widget/widget.js" data-api="https://YOUR_HOST"></script>
   Optional attribute: data-history="off" disables the mobile back-button (History API) integration.

   View modes:  closed -> open (normal) <-> expanded (desktop, larger) ; open/expanded -> fullscreen (CSS-based).
   The UI lives in a Shadow DOM so host-site CSS cannot affect it and it cannot affect the host. */
(function () {
  if (window.__mytronWidget) return; // never mount twice
  window.__mytronWidget = true;

  const script = document.currentScript;
  const api = (script && script.dataset.api) || "";
  const useHistory = !(script && script.dataset.history === "off");
  const SID_KEY = "mytron_sid";
  const readSid = () => { try { const v = localStorage.getItem(SID_KEY); if (v) return v; } catch (e) {} try { return sessionStorage.getItem(SID_KEY); } catch (e) {} return null; };
  const saveSid = (v) => { try { localStorage.setItem(SID_KEY, v); return; } catch (e) {} try { sessionStorage.setItem(SID_KEY, v); } catch (e) {} };
  let sid = readSid(); // the conversation lives on the server; this id only says WHICH one (never a new one per page load)

  // ---------------------------------------------------------------- styles
  const CSS = `
  :host { all: initial; }
  *, *::before, *::after { box-sizing: border-box; }
  .root {
    --bg:#000; --alt:#1e1e24; --hover:#252530; --bd:#40424d; --muted:#6e7180; --sec:#9da2b3; --pri:#edeff7;
    --safe-b: env(safe-area-inset-bottom, 0px); --safe-t: env(safe-area-inset-top, 0px);
    --safe-l: env(safe-area-inset-left, 0px);   --safe-r: env(safe-area-inset-right, 0px);
    font: 14px/1.5 Manrope, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    color: var(--pri); -webkit-text-size-adjust: 100%; text-size-adjust: 100%;
  }
  button { font: inherit; color: inherit; touch-action: manipulation; -webkit-tap-highlight-color: transparent; }
  [hidden] { display: none !important; }

  /* floating bubble */
  .bubble { position: fixed; right: max(20px, var(--safe-r)); bottom: max(20px, var(--safe-b)); width: 56px; height: 56px;
    border-radius: 50%; border: 1px solid var(--bd); background: var(--pri); color: #000; cursor: pointer;
    box-shadow: 0 4px 20px #000a; display: grid; place-items: center; padding: 0; }
  .bubble svg { width: 24px; height: 24px; }
  @media (hover: hover) { .bubble:hover { transform: scale(1.06); } }

  /* panel: normal size, bottom-right */
  .panel { position: fixed; right: max(20px, var(--safe-r)); bottom: calc(max(20px, var(--safe-b)) + 68px);
    width: 360px; max-width: calc(100vw - 40px);
    height: 500px; max-height: calc(var(--mt-vh, 100vh) - 108px - var(--safe-b));
    display: none; flex-direction: column; overflow: hidden; background: var(--bg); color: var(--pri);
    border: 1px solid var(--bd); border-radius: 12px; box-shadow: 0 12px 40px #000c; }
  .root[data-mode="open"] .panel, .root[data-mode="expanded"] .panel, .root[data-mode="fullscreen"] .panel { display: flex; }

  /* expanded (desktop / tablet): larger, still anchored bottom-right */
  .root[data-mode="expanded"] .panel { width: min(640px, calc(100vw - 40px)); height: min(760px, calc(var(--mt-vh, 100vh) - 108px - var(--safe-b))); }

  /* fullscreen: the whole visible viewport */
  .root[data-mode="fullscreen"] .panel { top: var(--mt-top, 0px); left: 0; right: 0; bottom: auto; width: 100%; max-width: none;
    height: var(--mt-vh, 100dvh); max-height: none; border: 0; border-radius: 0; box-shadow: none; }
  .root[data-mode="fullscreen"] .bubble { display: none; }

  /* header */
  .head { flex: none; display: flex; align-items: center; gap: 6px; min-height: 52px; padding: 8px 10px 8px 16px;
    background: var(--alt); border-bottom: 1px solid var(--bd); font-weight: 700; }
  .root[data-mode="fullscreen"] .head { padding-top: calc(8px + var(--safe-t)); padding-left: max(16px, var(--safe-l)); padding-right: max(10px, var(--safe-r)); }
  .brand { display: flex; align-items: center; gap: 8px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .dot { flex: none; width: 8px; height: 8px; border-radius: 50%; background: var(--pri); }
  .status { margin-left: auto; padding: 2px 9px; font: 700 11px "JetBrains Mono", ui-monospace, monospace; letter-spacing: .08em; text-transform: uppercase; color: var(--pri);
    white-space: nowrap; border: 1px solid var(--pri); border-radius: 999px; animation: betaglow 2s ease-in-out infinite; }
  @keyframes betaglow { 0%, 100% { box-shadow: 0 0 3px rgba(237,239,247,.35), inset 0 0 2px rgba(237,239,247,.15); } 50% { box-shadow: 0 0 10px rgba(237,239,247,.9), inset 0 0 5px rgba(237,239,247,.35); } }
  @media (prefers-reduced-motion: reduce) { .status { animation: none; box-shadow: 0 0 6px rgba(237,239,247,.6); } }
  .idbar a { color: var(--pri); font-weight: 700; text-decoration: underline; }
  .sep { flex: none; width: 1px; height: 20px; background: var(--bd); margin: 0 2px; }
  .ibtn { flex: none; width: 36px; height: 36px; display: grid; place-items: center; padding: 0; cursor: pointer;
    border: 1px solid transparent; border-radius: 8px; background: transparent; color: var(--sec); }
  .ibtn svg { width: 18px; height: 18px; pointer-events: none; }
  @media (hover: hover) { .ibtn:hover { background: var(--hover); border-color: var(--bd); color: var(--pri); } }
  .ibtn:active { background: var(--hover); color: var(--pri); }
  .ibtn:focus-visible, .bubble:focus-visible, .send:focus-visible, .newpill:focus-visible, .input:focus-visible { outline: 2px solid var(--pri); outline-offset: 2px; }
  .back { display: none; margin-left: -6px; }
  .ibtn > span { display: contents; }                       /* each button holds two icons; only one shows */
  .ibtn .ic-collapse, .ibtn .ic-exitfs { display: none; }
  .root[data-mode="expanded"] .ibtn .ic-expand, .root[data-mode="fullscreen"] .ibtn .ic-fs { display: none; }
  .root[data-mode="expanded"] .ibtn .ic-collapse, .root[data-mode="fullscreen"] .ibtn .ic-exitfs { display: contents; }

  /* saved-history bar */
  .idbar { flex: none; display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; padding: 8px 14px; background: var(--bg);
    border-bottom: 1px solid var(--bd); font-size: 12.5px; color: var(--sec); }
  .idbar[hidden] { display: none; }
  .idbar .idtxt { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }
  .root[data-mode="fullscreen"] .idbar { padding-left: max(14px, var(--safe-l)); padding-right: max(14px, var(--safe-r)); }

  /* conversation */
  .body { position: relative; flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; }
  .log { flex: 1 1 auto; min-height: 0; overflow-y: auto; overscroll-behavior: contain; -webkit-overflow-scrolling: touch;
    padding: 14px; display: flex; flex-direction: column; gap: 8px; scrollbar-width: thin; scrollbar-color: var(--bd) transparent; }
  .root[data-mode="fullscreen"] .log { padding-inline: max(14px, calc((100% - 880px) / 2)); }
  .m { max-width: 85%; padding: 9px 12px; border-radius: 10px; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word; }
  .u { align-self: flex-end; background: var(--pri); color: #000; }
  .b { align-self: flex-start; background: var(--alt); color: var(--pri); border: 1px solid var(--bd); }
  .m.b.h { border-color: var(--sec); }
  .who { display: block; margin-bottom: 2px; font: 700 11px "JetBrains Mono", ui-monospace, monospace; color: var(--sec); }
  .sys { align-self: center; max-width: 92%; text-align: center; background: transparent; color: var(--sec); border: 1px dashed var(--bd); font-size: 12.5px; }
  .pending { opacity: .65; }
  .failed::after { content: " · not sent"; font-size: 11px; font-weight: 700; }
  .err { color: var(--sec); font-style: italic; }
  .earlier { align-self: center; flex: none; min-height: 32px; padding: 4px 14px; border-radius: 999px; border: 1px solid var(--bd); background: transparent; color: var(--sec); font-size: 12px; cursor: pointer; }
  @media (hover: hover) { .earlier:hover { background: var(--hover); color: var(--pri); } }
  .newpill { position: absolute; left: 50%; bottom: 10px; transform: translateX(-50%); padding: 6px 14px; min-height: 32px;
    border-radius: 999px; border: 1px solid var(--bd); background: var(--pri); color: #000; font-weight: 700; font-size: 12px; cursor: pointer; box-shadow: 0 4px 14px #000a; }

  /* composer */
  .form { flex: none; display: flex; align-items: stretch; border-top: 1px solid var(--bd); background: var(--bg); }
  .root[data-mode="fullscreen"] .form { padding-bottom: var(--safe-b); }
  .input { flex: 1 1 auto; min-width: 0; min-height: 48px; border: 0; padding: 12px 14px; font: inherit; font-size: 16px; /* 16px stops iOS zoom-on-focus */
    outline: none; background: transparent; color: var(--pri); border-radius: 0; -webkit-appearance: none; appearance: none; }
  .input::placeholder { color: var(--muted); }
  .send { flex: none; min-width: 72px; border: 0; background: none; color: var(--pri); font-weight: 700; padding: 0 16px; cursor: pointer; }
  @media (hover: hover) { .send:hover:not(:disabled) { background: var(--hover); } }
  .send:disabled { color: var(--muted); cursor: default; }
  .root[data-mode="fullscreen"] .form { padding-left: max(0px, calc((100% - 880px) / 2), var(--safe-l)); padding-right: max(0px, calc((100% - 880px) / 2), var(--safe-r)); }

  /* ----- phones, and short landscape screens ----- */
  @media (max-width: 640px), (max-height: 520px) {
    .root[data-mode="open"] .bubble, .root[data-mode="expanded"] .bubble { display: none; } /* the panel has its own close button */
    .panel, .root[data-mode="expanded"] .panel { left: max(8px, var(--safe-l)); right: max(8px, var(--safe-r)); bottom: calc(max(8px, var(--safe-b)) + var(--mt-kb, 0px));
      width: auto; max-width: none; height: min(720px, calc(var(--mt-vh, 100vh) - 16px - var(--safe-b) - var(--safe-t))); max-height: none; }
    .root[data-mode="fullscreen"] .panel { left: 0; right: 0; bottom: auto; width: 100%; height: var(--mt-vh, 100dvh); }
    .expand { display: none; }                                  /* size toggle is desktop-only; phones use fullscreen */
    .root[data-mode="fullscreen"] .back { display: grid; }       /* clear way back to the floating widget */
    .ibtn { width: 44px; height: 44px; }
    .head { min-height: 56px; }
    .m { font-size: 15px; max-width: 90%; }
    .input { min-height: 52px; }
    .send { min-width: 80px; }
  }

  /* ----- motion (respects reduced-motion) ----- */
  @media (prefers-reduced-motion: no-preference) {
    .bubble { transition: transform .15s ease; }
    .root[data-anim="size"] .panel { transition: width .18s ease, height .18s ease; } /* only open <-> expanded; fullscreen switches instantly */
    .root[data-mode="open"] .panel, .root[data-mode="expanded"] .panel { animation: mt-pop .16s ease-out; }
    .root[data-mode="fullscreen"] .panel { animation: mt-fade .14s ease-out; }
    @keyframes mt-pop { from { opacity: 0; transform: translateY(8px); } }
    @keyframes mt-fade { from { opacity: .6; } }
  }`;

  // ---------------------------------------------------------------- icons (stroke, inherit colour)
  const svg = (d) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${d}</svg>`;
  const ICON = {
    chat: svg('<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/>'),
    expand: svg('<path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/>'),            // diagonal arrows out
    collapse: svg('<path d="M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"/>'),           // diagonal arrows in
    fullscreen: svg('<path d="M8 3H5a2 2 0 0 0-2 2v3M21 8V5a2 2 0 0 0-2-2h-3M3 16v3a2 2 0 0 0 2 2h3M16 21h3a2 2 0 0 0 2-2v-3"/>'), // corners out
    exitfs: svg('<path d="M8 3v3a2 2 0 0 1-2 2H3M21 8h-3a2 2 0 0 1-2-2V3M3 16h3a2 2 0 0 1 2 2v3M16 21v-3a2 2 0 0 1 2-2h3"/>'),   // corners in
    back: svg('<path d="M19 12H5M12 19l-7-7 7-7"/>'),
    close: svg('<path d="M18 6 6 18M6 6l12 12"/>'),
  };

  // ---------------------------------------------------------------- DOM (Shadow DOM isolates host CSS both ways)
  const font = document.createElement("link");
  font.rel = "stylesheet";
  font.href = "https://fonts.googleapis.com/css2?family=Manrope:wght@400;700&family=JetBrains+Mono&display=swap";
  document.head.appendChild(font); // @font-face from the document is usable inside shadow trees

  const host = document.createElement("div");
  host.setAttribute("data-mytron-chat", "");
  host.style.cssText = "position:fixed;top:0;left:0;width:0;height:0;z-index:2147483000;"; // above typical banners/chat tools, below the max
  const shadow = host.attachShadow({ mode: "open" });
  shadow.innerHTML = `
    <style>${CSS}</style>
    <div class="root" data-mode="closed">
      <button class="bubble" type="button" aria-label="Open chat" aria-expanded="false" aria-controls="mt-panel">${ICON.chat}</button>
      <section class="panel" id="mt-panel" role="dialog" aria-label="MyTron Labs chat" aria-modal="false">
        <header class="head">
          <button class="ibtn back" type="button" aria-label="Back to the website" title="Back">${ICON.back}</button>
          <span class="brand"><i class="dot" aria-hidden="true"></i>MyTron Labs</span>
          <span class="status" aria-label="Status: beta">Beta</span>
          <span class="sep" aria-hidden="true"></span>
          <button class="ibtn expand" type="button" aria-label="Expand chat window" title="Expand" aria-pressed="false">
            <span class="ic-expand">${ICON.expand}</span><span class="ic-collapse">${ICON.collapse}</span></button>
          <button class="ibtn fsbtn" type="button" aria-label="Full screen" title="Full screen" aria-pressed="false">
            <span class="ic-fs">${ICON.fullscreen}</span><span class="ic-exitfs">${ICON.exitfs}</span></button>
          <button class="ibtn close" type="button" aria-label="Close chat" title="Close">${ICON.close}</button>
        </header>
        <div class="idbar" role="region" aria-label="Saved chat history" hidden></div>
        <div class="body">
          <div class="log" role="log" aria-live="polite" aria-relevant="additions text" aria-label="Conversation" tabindex="0"></div>
          <button class="newpill" type="button" hidden>New message ↓</button>
        </div>
        <form class="form" autocomplete="off">
          <input class="input" type="text" name="message" placeholder="Type a message…" maxlength="2000" autocomplete="off"
                 autocapitalize="sentences" enterkeyhint="send" aria-label="Message" />
          <button class="send" type="submit">Send</button>
        </form>
      </section>
    </div>`;
  document.body.appendChild(host);

  const $ = (sel) => shadow.querySelector(sel);
  const root = $(".root"), bubble = $(".bubble"), panel = $(".panel"), log = $(".log"), pill = $(".newpill");
  const form = $(".form"), input = $(".input"), send = $(".send"), idbar = $(".idbar");
  const btnBack = $(".back"), btnExpand = $(".expand"), btnFs = $(".fsbtn"), btnClose = $(".close");

  // ---------------------------------------------------------------- viewport: real visible height (mobile browser chrome / keyboard)
  const vv = window.visualViewport;
  const mobileMQ = window.matchMedia("(max-width: 640px), (max-height: 520px)");
  function syncViewport() {
    const h = vv ? vv.height : window.innerHeight;
    host.style.setProperty("--mt-vh", h + "px");
    host.style.setProperty("--mt-top", (vv ? vv.offsetTop : 0) + "px"); // iOS shifts the visual viewport when the keyboard opens
    // Space at the bottom of the layout viewport that the on-screen keyboard covers (fixed elements are NOT moved by browsers).
    const covered = vv ? Math.round(window.innerHeight - vv.height - vv.offsetTop) : 0;
    host.style.setProperty("--mt-kb", (covered > 80 ? covered : 0) + "px");
  }
  syncViewport();
  if (vv) { vv.addEventListener("resize", syncViewport); vv.addEventListener("scroll", syncViewport); }
  window.addEventListener("resize", syncViewport);
  window.addEventListener("orientationchange", syncViewport);

  // ---------------------------------------------------------------- scroll lock (fullscreen only; restores exactly what it changed)
  let lock = null;
  function lockScroll() {
    if (lock) return;
    const b = document.body, h = document.documentElement;
    lock = { y: window.scrollY, pos: b.style.position, top: b.style.top, left: b.style.left, right: b.style.right, width: b.style.width, ov: h.style.overflow };
    b.style.position = "fixed"; b.style.top = -lock.y + "px"; b.style.left = "0"; b.style.right = "0"; b.style.width = "100%";
    h.style.overflow = "hidden";
  }
  function unlockScroll() {
    if (!lock) return;
    const b = document.body, h = document.documentElement, l = lock; lock = null;
    b.style.position = l.pos; b.style.top = l.top; b.style.left = l.left; b.style.right = l.right; b.style.width = l.width; h.style.overflow = l.ov;
    window.scrollTo(0, l.y);
  }

  // ---------------------------------------------------------------- view-mode state machine
  let mode = "closed", prevMode = "open", historyPushed = false;

  function labelFs() { // on phones this button is THE expand control, so say so
    const t = mode === "fullscreen" ? "Exit full screen" : (mobileMQ.matches ? "Expand chat" : "Full screen");
    btnFs.setAttribute("aria-label", t); btnFs.title = t;
  }

  function setMode(next) {
    if (next === mode) return;
    syncViewport(); // re-measure on every transition; don't rely only on resize events
    const wasPinned = pinned;
    root.dataset.anim = mode !== "closed" && mode !== "fullscreen" && next !== "closed" && next !== "fullscreen" ? "size" : "";
    mode = next;
    root.dataset.mode = next;
    const isOpen = next !== "closed";
    bubble.setAttribute("aria-expanded", String(isOpen));
    bubble.setAttribute("aria-label", isOpen ? "Close chat" : "Open chat");
    panel.setAttribute("aria-modal", String(next === "fullscreen"));
    btnExpand.setAttribute("aria-pressed", String(next === "expanded"));
    btnExpand.setAttribute("aria-label", next === "expanded" ? "Collapse chat window" : "Expand chat window");
    btnExpand.title = next === "expanded" ? "Collapse" : "Expand";
    btnFs.setAttribute("aria-pressed", String(next === "fullscreen"));
    labelFs();
    if (next === "fullscreen") lockScroll(); else unlockScroll();
    if (wasPinned) { scrollToBottom(); requestAnimationFrame(scrollToBottom); } // keep the latest message in view across layout changes (sync + next frame)
  }

  function openChat() {
    setMode("open");
    if (!mobileMQ.matches) input.focus({ preventScroll: true }); // on phones focusing would raise the keyboard immediately
  }
  function closeChat() {
    if (mode === "fullscreen") exitFullscreen();
    setMode("closed");
    bubble.focus({ preventScroll: true });
  }
  function enterFullscreen() {
    if (mode === "fullscreen" || mode === "closed") return;
    prevMode = mode;
    setMode("fullscreen");
    // One history entry so the phone's Back gesture leaves fullscreen instead of the website. Existing state is preserved so
    // SPA routers (e.g. Next.js) keep recognising the entry as their own and don't reload the page.
    if (useHistory && mobileMQ.matches && !historyPushed) {
      try { history.pushState(Object.assign({}, history.state, { mtFs: 1 }), ""); historyPushed = true; } catch (e) {}
    }
  }
  function exitFullscreen(fromPopstate) {
    if (mode !== "fullscreen") return;
    setMode(prevMode);
    if (historyPushed) {
      historyPushed = false;
      if (!fromPopstate) { try { history.back(); } catch (e) {} } // pop the entry we added (the popstate handler then ignores it)
    }
  }
  window.addEventListener("popstate", () => { if (mode === "fullscreen" && historyPushed) { historyPushed = false; exitFullscreen(true); } });

  bubble.addEventListener("click", () => (mode === "closed" ? openChat() : closeChat()));
  btnClose.addEventListener("click", closeChat);
  btnExpand.addEventListener("click", () => setMode(mode === "expanded" ? "open" : "expanded"));
  btnFs.addEventListener("click", () => (mode === "fullscreen" ? exitFullscreen() : enterFullscreen()));
  btnBack.addEventListener("click", () => exitFullscreen());
  shadow.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.isComposing) return;
    e.stopPropagation();
    if (mode === "fullscreen") exitFullscreen(); else if (mode !== "closed") closeChat();
  });
  mobileMQ.addEventListener && mobileMQ.addEventListener("change", () => {
    if (mode === "expanded" && mobileMQ.matches) setMode("open"); // the size toggle doesn't exist on phones
    labelFs();
  });
  labelFs();

  // ---------------------------------------------------------------- messages & scrolling
  let pinned = true; // true while the user is reading the newest messages
  const nearBottom = () => log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  function scrollToBottom() { log.scrollTop = log.scrollHeight; pinned = true; pill.hidden = true; }
  let lastH = 0; // scroll events caused by the box itself resizing (mode change, keyboard, rotation) must not count as the user scrolling away
  log.addEventListener("scroll", () => {
    if (log.clientHeight !== lastH) { lastH = log.clientHeight; return; }
    pinned = nearBottom(); if (pinned) pill.hidden = true;
  }, { passive: true });
  pill.addEventListener("click", () => { scrollToBottom(); input.focus({ preventScroll: true }); });
  if (window.ResizeObserver) new ResizeObserver(() => { lastH = log.clientHeight; if (pinned) scrollToBottom(); }).observe(log);

  // ---------------------------------------------------------------- conversation history: the SERVER is the source of truth
  // One list for every sender (user / assistant / human_agent / system), ordered by `seq`, de-duplicated by message id.
  // Everything here only ever MERGES into what is on screen; nothing replaces the whole conversation with a partial response.
  const byId = new Map();        // message id -> element (persisted messages)
  const byClient = new Map();    // client_msg_id -> element (optimistic bubbles waiting for the server's copy)
  let lastSeq = 0, firstSeq = 0; // cursors, advanced ONLY from history pages (gapless, commit-ordered), never from a single POST reply
  let hasMoreBefore = false, loadedOnce = false, busy = false;

  const greet = document.createElement("div"); greet.className = "m b"; greet.textContent = "Hi! Please let us know how we can help you.";
  const earlier = document.createElement("button"); earlier.type = "button"; earlier.className = "earlier"; earlier.textContent = "Load earlier messages";
  const typing = document.createElement("div"); typing.className = "m b"; typing.textContent = "…"; typing.setAttribute("aria-label", "Assistant is typing");
  const order = (n) => (n === greet || n === earlier ? -1 : n.dataset.seq ? +n.dataset.seq : Infinity); // pending bubbles & typing sort last

  function makeEl(m) { // textContent only (never innerHTML) so model output can't inject markup
    const d = document.createElement("div");
    const t = m.sender_type;
    d.className = "m " + (t === "user" ? "u" : t === "system" ? "sys" : t === "human_agent" ? "b h" : "b");
    if (t === "human_agent") { const w = document.createElement("span"); w.className = "who"; w.textContent = (m.sender_name || "Support") + " · MyTron team"; d.append(w); }
    d.append(document.createTextNode(m.content));
    return d;
  }
  function place(node, seq) { // insert in seq order (append in the common case)
    node.dataset.seq = seq;
    const kids = Array.from(log.children);
    const anchor = kids.find((k) => k !== node && order(k) > seq);
    log.insertBefore(node, anchor || null);
  }
  function chrome() { // greeting only at the true start of the conversation; "load earlier" only when older pages exist
    if (hasMoreBefore) greet.remove(); else if (!greet.isConnected) log.insertBefore(greet, log.firstChild);
    if (hasMoreBefore) { if (!earlier.isConnected) log.insertBefore(earlier, log.firstChild); } else earlier.remove();
  }
  function merge(list, opts) {
    opts = opts || {};
    const stick = opts.force || nearBottom();
    const prevH = log.scrollHeight, prevTop = log.scrollTop;
    let incoming = false;
    for (const m of list) {
      if (byId.has(m.id)) continue;                                  // de-duplicate on the stable message id
      const cid = m.metadata && m.metadata.client_msg_id;
      let node = cid && byClient.get(cid);
      if (node) { byClient.delete(cid); node.classList.remove("pending", "failed"); node.remove(); } // optimistic bubble becomes the persisted message
      else { node = makeEl(m); if (m.sender_type !== "user") incoming = true; }
      byId.set(m.id, node);
      place(node, m.seq);
      if (opts.track !== false) {
        lastSeq = Math.max(lastSeq, m.seq);
        firstSeq = firstSeq ? Math.min(firstSeq, m.seq) : m.seq;
      }
    }
    if (opts.older) log.scrollTop = prevTop + (log.scrollHeight - prevH); // keep what the user was reading in place
    else if (stick) scrollToBottom();
    else if (incoming) pill.hidden = false;                          // don't yank someone who is reading older messages
  }

  async function getPage(params) {
    const r = await fetch(`${api}/api/chat/${encodeURIComponent(sid)}/messages?` + new URLSearchParams(params));
    if (!r.ok) throw new Error("history " + r.status);
    return r.json();
  }
  async function loadLatest() { // page load / first open: the whole recent conversation, from the backend
    if (!sid || busy) return;
    busy = true;
    try {
      const j = await getPage({ limit: 50 });
      hasMoreBefore = !!j.has_more_before;
      merge(j.messages, { force: !loadedOnce });
      loadedOnce = true; chrome();
    } catch (err) { /* retried by the next poll tick */ } finally { busy = false; }
  }
  async function loadEarlier() {
    if (!sid || busy || !hasMoreBefore) return;
    busy = true; earlier.disabled = true;
    try {
      const j = await getPage({ before_seq: firstSeq, limit: 50 });
      hasMoreBefore = !!j.has_more_before;
      merge(j.messages, { older: true }); chrome();
    } catch (err) {} finally { busy = false; earlier.disabled = false; }
  }
  earlier.addEventListener("click", loadEarlier);
  async function pollNew() { // new messages from ANY sender since the last one we have; also recovers after being offline
    if (!sid || busy) return;
    if (!loadedOnce) return loadLatest();
    busy = true;
    try {
      for (let i = 0; i < 20; i++) {
        const j = await getPage({ after_seq: lastSeq, limit: 100 });
        merge(j.messages);
        if (!j.has_more_after) break;
      }
    } catch (err) {} finally { busy = false; }
  }
  setInterval(() => { if (!document.hidden) pollNew(); }, 3000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) pollNew(); });
  window.addEventListener("online", pollNew);
  window.addEventListener("focus", pollNew);
  chrome();           // a brand-new visitor sees the greeting immediately
  loadLatest();       // a returning visitor gets their conversation back (also while the bubble is still closed)

  // ---------------------------------------------------------------- human contact bar
  const el = (tag, cls, txt) => { const e = document.createElement(tag); if (cls) e.className = cls; if (txt) e.textContent = txt; return e; };
  const wa = el("a", "", "+91 81474 99090"); wa.href = "https://wa.me/918147499090"; wa.target = "_blank"; wa.rel = "noopener noreferrer";
  idbar.append(el("span", "idtxt", "If you want to talk to a human, contact us on WhatsApp "), wa);
  idbar.hidden = false;

  // ---------------------------------------------------------------- sending
  const rid = () => (window.crypto && crypto.randomUUID ? crypto.randomUUID().replace(/-/g, "").slice(0, 24) : Math.random().toString(16).slice(2, 12) + Date.now().toString(16));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (!text || send.disabled) return; // no double submits
    input.value = ""; send.disabled = true;
    const cid = rid();
    const mine = makeEl({ sender_type: "user", content: text }); mine.classList.add("pending");   // optimistic; reconciled by client_msg_id
    byClient.set(cid, mine); log.insertBefore(mine, null); log.appendChild(typing); scrollToBottom();
    try {
      const r = await fetch(api + "/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ message: text, session_id: sid, client_msg_id: cid }) });
      if (!r.ok) throw new Error();
      const j = await r.json(); sid = j.session_id; saveSid(sid);
      typing.remove();
      merge(j.messages || [], { force: true, track: false }); // what the server persisted for this turn (cursor is advanced by history pages only)
      if (!loadedOnce) loadLatest();
    } catch (err) {
      typing.remove(); mine.classList.add("failed");
      const e2 = document.createElement("div"); e2.className = "m b err"; e2.textContent = "Sorry, something went wrong. Please try again."; log.appendChild(e2); scrollToBottom();
      setTimeout(pollNew, 1500); // if the message did reach the server, its persisted copy replaces this bubble
    }
    send.disabled = false;
    if (!mobileMQ.matches || document.activeElement === host) input.focus({ preventScroll: true });
  });

  // ---------------------------------------------------------------- website login -> saved history
  // The host page passes the logged-in user's token; the server verifies it and links this chat to that person's email.
  let siteToken = null;
  function switchConversation(newSid) {
    sid = newSid; byId.clear(); byClient.clear(); lastSeq = 0; firstSeq = 0; hasMoreBefore = false; loadedOnce = false;
    log.replaceChildren(); pill.hidden = true; pinned = true; chrome(); if (sid) loadLatest();
  }
  async function signIn(token) {
    if (!token || token === siteToken) return;
    siteToken = token;
    try {
      const r = await fetch(api + "/api/identity/site-login", { method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer " + token }, body: JSON.stringify({ session_id: sid }) });
      if (!r.ok) { siteToken = null; return; }
      const j = await r.json(); saveSid(j.session_id);
      if (j.session_id !== sid) switchConversation(j.session_id);
    } catch (e) { siteToken = null; }
  }
  function signOut() { // user is not logged in on the site: forget any chat kept on this device (it stays saved for them on the server)
    if (siteToken === null && !sid) return;
    siteToken = null;
    try { localStorage.removeItem(SID_KEY); } catch (e) {} try { sessionStorage.removeItem(SID_KEY); } catch (e) {}
    switchConversation(null);
  }
  window.MytronChat = { open: openChat, close: closeChat, fullscreen: enterFullscreen, signIn, signOut, get mode() { return mode; } }; // small public hook for host pages
})();
