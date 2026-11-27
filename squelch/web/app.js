"use strict";
(() => {
  // ------------------------------------------------------------ token
  const params = new URLSearchParams(location.search);
  let token = params.get("token") || sessionStorage.getItem("squelch-token") || "";
  if (params.get("token")) {
    sessionStorage.setItem("squelch-token", token);
    history.replaceState(null, "", "/");
  }

  const $ = (id) => document.getElementById(id);
  const LABEL = { mic: "Me", system: "Them" };

  async function api(method, path, body) {
    const headers = { "X-Squelch-Token": token };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const r = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
    if (!r.ok) {
      let detail = "";
      try { detail = (await r.json()).detail; } catch { /* not JSON */ }
      if (r.status === 401) detail = "This page has an old access link. Open the link printed by `squelch` in the terminal.";
      throw new Error(detail || `${r.status} ${r.statusText}`);
    }
    return r.json();
  }

  // ------------------------------------------------------------ state
  const S = {
    live: null,          // live meeting object, or null
    view: null,          // meeting being displayed
    segs: [],            // segments of the viewed meeting, sorted by t0
    partials: { mic: "", system: "" },
    cards: new Map(),
    sources: {},         // live sources -> device label
    provider: "ollama",
    follow: true,
    editing: null,       // segment id being edited
    pendingRender: false,
    clockBase: 0,        // Date.now() at meeting t=0
    alertWords: [],      // from Settings
    alertSurfaces: [],   // spellings that triggered alerts this session
  };

  // ------------------------------------------------------------ helpers
  const fmt = (s) => {
    s = Math.max(0, Math.floor(s));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
  };
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };
  let toastTimer = 0;
  function toast(msg, action, fn, ms = 7000) {
    const t = $("toast");
    t.textContent = msg;
    if (action) {
      const b = el("button", "link", action);
      b.type = "button";
      b.onclick = fn;
      t.append(b);
    }
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (t.hidden = true), ms);
  }
  const fail = (e) => toast(e.message || String(e));

  // ------------------------------------------------------------ transcript
  const tr = $("transcript");
  tr.addEventListener("scroll", () => {
    S.follow = tr.scrollTop + tr.clientHeight >= tr.scrollHeight - 48;
    $("jump").hidden = S.follow || !isViewingLive();
  });
  $("jump").onclick = () => { S.follow = true; scrollDown(); };
  function scrollDown() {
    if (S.follow) { tr.scrollTop = tr.scrollHeight; $("jump").hidden = true; }
    else if (isViewingLive()) $("jump").hidden = false;
  }
  const isViewingLive = () => S.live && S.view && S.live.id === S.view.id;

  function turnEl(source, t0) {
    const turn = el("div", "turn");
    turn.dataset.source = source;
    const who = el("div", "who", LABEL[source] || source);
    const time = el("time", "", fmt(t0));
    who.append(time);
    turn.append(who, el("div", "lines"));
    return turn;
  }

  // A turn is one speaker's run; inside it, segments flow as inline text and a new
  // paragraph starts after a sentence end once the paragraph is long, or after a gap.
  const words = (t) => t.split(/\s+/).filter(Boolean).length;
  // Same rule as export.new_paragraph: the model punctuates fast speech sparsely,
  // so pauses and length matter as much as full stops.
  function newPara(prev, seg, paraWords) {
    if (!prev) return true;
    const gap = seg.t0 - prev.t1;
    const sentenceEnd = /[.?!]$/.test(prev.text.trim());
    return (gap > 2 && paraWords >= 25) || (paraWords >= 50 && (sentenceEnd || gap > 0.6)) || paraWords >= 80;
  }
  const sameTurn = (prev, seg) =>
    prev && prev.source === seg.source && !seg.turn_start && seg.t0 - prev.t1 <= 60;
  function appendToTurn(turn, prev, seg) {
    const lines = turn.querySelector(".lines");
    let para = lines.lastElementChild;
    if (!para || newPara(prev, seg, Number(para.dataset.words || 0))) {
      para = el("p", "para");
      para.dataset.words = "0";
      lines.append(para);
    } else {
      para.append(" ");
    }
    para.append(segEl(seg));
    para.dataset.words = String(Number(para.dataset.words) + words(seg.text));
  }

  // Alert words (Settings) and the spellings that triggered alerts are highlighted.
  let hlRegex = null;
  function setHighlights(words) {
    const list = [...new Set(words.map((w) => w.trim()).filter((w) => w.length > 1))]
      .map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/\s+/g, "\\s+"));
    hlRegex = list.length ? new RegExp(`\\b(${list.join("|")})\\b`, "gi") : null;
  }
  function fillText(node, text) {
    node.textContent = "";
    if (!hlRegex) { node.textContent = text; return; }
    let at = 0;
    for (const m of text.matchAll(hlRegex)) {
      if (m.index > at) node.append(text.slice(at, m.index));
      node.append(el("mark", "", m[0]));
      at = m.index + m[0].length;
    }
    node.append(text.slice(at));
  }

  function segEl(seg) {
    const p = el("span", "seg" + (seg.edited ? " edited" : "") + (seg.stage === "refined" ? " refined" : ""));
    fillText(p, seg.text);
    p.dataset.id = seg.id;
    p.title = seg.edited ? "Edited by you" : seg.stage === "refined" ? "Improved after the meeting. Click to correct"
      : "Click to correct";
    return p;
  }

  function renderAll() {
    if (S.editing) { S.pendingRender = true; return; }
    const box = $("segments");
    box.textContent = "";
    let turn = null, prev = null;
    for (const s of S.segs) {
      const same = sameTurn(prev, s);
      if (!same) {
        turn = turnEl(s.source, s.t0);
        box.append(turn);
      }
      appendToTurn(turn, same ? prev : null, s);
      prev = s;
    }
    $("empty").hidden = S.segs.length > 0 || Object.values(S.partials).some(Boolean);
    scrollDown();
  }

  function addSegment(seg) {
    const i = S.segs.findIndex((s) => s.t0 > seg.t0);
    if (i === -1) {
      S.segs.push(seg);
      if (S.editing) { S.pendingRender = true; return; }
      // Fast path: append to the last turn or start a new one.
      const box = $("segments");
      const prev = S.segs[S.segs.length - 2];
      let turn = box.lastElementChild;
      const same = turn && sameTurn(prev, seg);
      if (!same) {
        turn = turnEl(seg.source, seg.t0);
        box.append(turn);
      }
      appendToTurn(turn, same ? prev : null, seg);
      $("empty").hidden = true;
      scrollDown();
    } else {
      S.segs.splice(i, 0, seg);
      renderAll();
    }
  }

  function updateSegment(seg) {
    const i = S.segs.findIndex((s) => s.id === seg.id);
    if (i === -1) return;
    const regroup = !!S.segs[i].turn_start !== !!seg.turn_start;
    S.segs[i] = seg;
    if (regroup) { renderAll(); return; }
    if (S.editing === seg.id) return;
    const p = $("segments").querySelector(`.seg[data-id="${seg.id}"]`);
    if (p) {
      fillText(p, seg.text);
      p.classList.toggle("edited", seg.edited);
      p.classList.toggle("refined", seg.stage === "refined");
    }
  }

  function renderPartials() {
    const box = $("partials");
    box.textContent = "";
    if (!isViewingLive()) return;
    for (const source of ["system", "mic"]) {
      const text = S.partials[source];
      if (!text) continue;
      const turn = turnEl(source, (Date.now() - S.clockBase) / 1000);
      turn.classList.add("partial");
      turn.querySelector("time").textContent = "now";
      turn.querySelector(".lines").append(el("p", "", text));
      box.append(turn);
    }
    $("empty").hidden = S.segs.length > 0 || Object.values(S.partials).some(Boolean);
    scrollDown();
  }

  // Inline editing: click a line, Enter or click away saves, Esc cancels.
  $("segments").addEventListener("click", (e) => {
    const p = e.target.closest(".seg");
    if (!p || p.isContentEditable) return;
    startEdit(p);
  });
  function startEdit(p) {
    const id = Number(p.dataset.id);
    const original = p.textContent;
    S.editing = id;
    p.contentEditable = "true";
    p.focus();
    const done = async (save) => {
      p.removeEventListener("keydown", onKey);
      p.removeEventListener("blur", onBlur);
      p.contentEditable = "false";
      S.editing = null;
      const text = p.textContent.replace(/\s+/g, " ").trim();
      if (save && text && text !== original) {
        p.classList.add("saving");
        try {
          const { segment } = await api("PATCH", `/api/segments/${id}`, { text });
          updateSegment(segment);
        } catch (e) { p.textContent = original; fail(e); }
        p.classList.remove("saving");
      } else {
        p.textContent = original;
      }
      if (S.pendingRender) { S.pendingRender = false; renderAll(); }
    };
    const onKey = (e) => {
      if (e.key === "Enter") { e.preventDefault(); p.blur(); }
      if (e.key === "Escape") { e.preventDefault(); p.removeEventListener("blur", onBlur); done(false); }
    };
    const onBlur = () => done(true);
    p.addEventListener("keydown", onKey);
    p.addEventListener("blur", onBlur);
  }

  // ------------------------------------------------------------ cards
  function renderCard(card) {
    if (!S.view || card.meeting_id !== S.view.id) return;
    S.cards.set(card.id, card);
    const box = $("cards");
    box.querySelector(".hint")?.remove();
    let c = box.querySelector(`.card[data-id="${card.id}"]`);
    if (!c) {
      c = el("article", "card");
      c.dataset.id = card.id;
      c.append(el("p", "q"), el("div", "a"));
      const actions = el("div", "actions");
      const btn = (label, fn) => {
        const b = el("button", "link", label);
        b.type = "button";
        b.onclick = fn;
        actions.append(b);
      };
      if (card.type === "alert") {
        btn("Show in transcript", () => jumpTo(S.cards.get(card.id)));
      } else if (card.type === "summary") {
        btn("Copy", () => navigator.clipboard.writeText(S.cards.get(card.id).body).then(() => toast("Summary copied")));
      } else {
        btn("Keep", () => api("PATCH", `/api/cards/${card.id}`, { state: "accepted" }).catch(fail));
      }
      btn("Dismiss", () => api("PATCH", `/api/cards/${card.id}`, { state: "dismissed" }).catch(fail));
      c.append(actions);
      box.append(c);
    }
    c.className = `card ${card.type} ${card.state}`;
    c.querySelector(".q").textContent = card.title;
    const a = c.querySelector(".a");
    if (card.type === "summary") renderSummary(a, card.body);
    else a.textContent = card.body;
    box.scrollTop = box.scrollHeight;
  }

  // Summary text: "Section:" lines become headings, "- " lines become list items. Built
  // with DOM nodes (never innerHTML), so model output can't inject markup.
  function renderSummary(node, text) {
    node.textContent = "";
    let ul = null;
    for (const raw of text.split("\n")) {
      const line = raw.trim();
      if (!line) { ul = null; continue; }
      const item = /^[-*•]\s+(.*)$/.exec(line);
      if (item) {
        if (!ul) { ul = el("ul"); node.append(ul); }
        ul.append(el("li", "", item[1]));
        continue;
      }
      ul = null;
      const head = /^([A-Z][A-Za-z ]{2,30}):\s*(.*)$/.exec(line);
      if (head) {
        node.append(el("h3", "", head[1]));
        if (head[2]) node.append(el("p", "", head[2]));
      } else {
        node.append(el("p", "", line));
      }
    }
  }

  function jumpTo(card) {
    const id = card && card.refs && card.refs[0];
    let target = id && $("segments").querySelector(`.seg[data-id="${id}"]`);
    if (!target && card) {
      // Alert raised from live text before its line was saved: among the lines containing
      // the alert word, take the one sharing the most words with the alert's text.
      const words = (t) => new Set(t.toLowerCase().match(/[\w']+/g) || []);
      const want = words(card.body);
      const key = (/“(.+)”/.exec(card.title) || [])[1];
      let best = 0;
      for (const n of $("segments").querySelectorAll(".seg")) {
        const have = words(n.textContent);
        if (key && ![...words(key)].every((w) => have.has(w))) continue;
        const score = [...want].filter((w) => have.has(w)).length;
        if (score > best) { best = score; target = n; }
      }
    }
    if (!target) { toast("That line is not in this transcript yet."); return; }
    S.follow = false;
    target.scrollIntoView({ block: "center", behavior: "smooth" });
    target.classList.add("flash");
    setTimeout(() => target.classList.remove("flash"), 2000);
  }

  // Two short tones; no audio file needed.
  let audioCtx;
  function chime() {
    try {
      audioCtx = audioCtx || new AudioContext();
      [0, 0.18].forEach((delay, i) => {
        const o = audioCtx.createOscillator(), g = audioCtx.createGain();
        o.frequency.value = i ? 988 : 784;
        g.gain.setValueAtTime(0.0001, audioCtx.currentTime + delay);
        g.gain.exponentialRampToValueAtTime(0.15, audioCtx.currentTime + delay + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + delay + 0.16);
        o.connect(g).connect(audioCtx.destination);
        o.start(audioCtx.currentTime + delay);
        o.stop(audioCtx.currentTime + delay + 0.18);
      });
    } catch { /* audio blocked until the page has been clicked once */ }
  }
  let flashTimer = 0;
  function flashTitle(text) {
    clearInterval(flashTimer);
    let on = false, n = 0;
    flashTimer = setInterval(() => {
      document.title = (on = !on) ? text : "Squelch";
      if (++n > 9 || document.hasFocus()) { clearInterval(flashTimer); document.title = "Squelch"; }
    }, 700);
  }

  function resetCards() {
    S.cards.clear();
    $("cards").innerHTML = '<p class="hint">Answers, alerts and the meeting summary appear here.</p>';
  }

  // ------------------------------------------------------------ meetings
  async function view(id) {
    const data = await api("GET", `/api/meetings/${id}`);
    S.view = data.meeting;
    S.segs = data.segments;
    S.partials = { mic: "", system: "" };
    resetCards();
    data.cards.forEach(renderCard);
    $("title").value = S.view.title;
    if (document.activeElement !== $("notes")) $("notes").value = S.view.notes || "";
    $("notes").disabled = false;
    $("question").disabled = false;
    $("ask").querySelector("button").disabled = false;
    S.follow = true;
    renderAll();
    renderPartials();
    updateViewingBar();
  }

  // "New meeting": empty the screen so the next recording starts from a blank page.
  // Nothing is deleted; the meeting that was on screen stays in Meetings. Not offered
  // while recording.
  function clearView() {
    if (S.editing) document.activeElement.blur();  // saves a line being corrected
    S.view = null;
    S.segs = [];
    S.partials = { mic: "", system: "" };
    resetCards();
    $("segments").textContent = "";
    $("partials").textContent = "";
    $("empty").hidden = false;
    $("title").value = "";
    $("notes").value = "";
    $("notes").disabled = true;
    $("notes-state").textContent = "";
    $("question").value = "";
    $("question").disabled = true;
    $("ask").querySelector("button").disabled = true;
    $("jump").hidden = true;
    S.follow = true;
    updateViewingBar();
    $("title").focus();
  }
  $("new-meeting").onclick = () => { if (!S.live) clearView(); };

  function updateViewingBar() {
    const past = S.view && !isViewingLive();
    $("new-meeting").hidden = !S.view || !!S.live;
    if (!S.view) { $("viewing").hidden = true; return; }
    const d = new Date(S.view.started_at);
    const mins = S.segs.length ? Math.max(1, Math.round(S.segs[S.segs.length - 1].t1 / 60)) : 0;
    $("viewing-text").textContent = past
      ? `Recorded ${d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}` +
        (mins ? `, ${mins} min` : "")
      : "Live meeting";
    if (S.summarizing !== S.view.id) setBusy("summarize", null);
    if (past && S.refining !== S.view.id) { setBusy("refine", null); setCancelVisible(false); }
    $("export").hidden = !past;
    $("summarize").hidden = !past;
    $("refine").hidden = !past;
    $("back-live").hidden = !(past && S.live);
    $("viewing").hidden = !past;
  }

  function setLive(meeting, sources, elapsed = 0) {
    S.live = meeting;
    document.body.classList.toggle("live", !!meeting);
    if (meeting) {
      S.sources = sources || {};
      S.clockBase = Date.now() - elapsed * 1000;
      $("cloud").checked = !!meeting.cloud_allowed;
      for (const m of document.querySelectorAll(".meter")) {
        const src = m.dataset.source;
        m.classList.toggle("off", !(src in S.sources));
        m.title = S.sources[src] || "Not capturing";
      }
    }
    updateViewingBar();
  }

  setInterval(() => {
    if (S.live) $("timer").textContent = fmt((Date.now() - S.clockBase) / 1000);
  }, 500);

  // meters: 10 bars from -60 dBFS to -10 dBFS
  for (const bars of document.querySelectorAll(".meter .bars")) {
    for (let i = 0; i < 10; i++) {
      const b = el("i");
      b.style.height = `${5 + i * 1.4}px`;
      bars.append(b);
    }
  }
  function setLevel(source, rms) {
    const db = 20 * Math.log10(Math.max(rms, 1e-6));
    const n = Math.round(Math.min(10, Math.max(0, (db + 60) / 5)));
    const bars = document.querySelectorAll(`.meter[data-source="${source}"] .bars i`);
    bars.forEach((b, i) => b.classList.toggle("on", i < n));
  }

  // ------------------------------------------------------------ status
  // A job running on the meeting on screen shows inside its button; otherwise in the status line.
  function setBusy(id, label, progress) {
    const b = $(id);
    if (!b.dataset.idle) b.dataset.idle = b.querySelector(".label").textContent;
    const busy = label !== null;
    if (busy && !b.classList.contains("busy")) b.style.minWidth = `${b.offsetWidth}px`;  // no layout jump
    if (!busy) b.style.minWidth = "";
    b.classList.toggle("busy", busy);
    b.disabled = busy;
    b.querySelector(".label").textContent = busy ? label : b.dataset.idle;
    b.style.setProperty("--p", busy && progress != null ? String(progress) : "0");
  }

  function setCancelVisible(on) {
    const b = $("refine-cancel");
    b.hidden = !on;
    if (!on) { b.disabled = false; b.querySelector(".label").textContent = "Cancel"; }
  }

  function setRefineStatus(ev) {
    S.refining = ["downloading", "loading", "running"].includes(ev.state) ? ev.meeting_id : null;
    if (!S.refining && S.cancelling === ev.meeting_id) S.cancelling = null;
    const box = $("status");
    const here = S.view && S.view.id === ev.meeting_id;
    const name = here ? "this meeting" : "the last meeting";
    if (here) {
      const pct = Math.round((ev.progress || 0) * 100);
      setCancelVisible(!!S.refining);
      if (S.cancelling === ev.meeting_id) { /* keep "Cancelling…" until the job stops */ }
      else if (ev.state === "downloading") setBusy("refine", `Downloading model ${pct}%`, ev.progress);
      else if (ev.state === "loading") setBusy("refine", "Loading model…", null);
      else if (ev.state === "running") setBusy("refine", `Improving… ${pct}%`, ev.progress);
      else setBusy("refine", null);
      if (ev.state === "done") toast(`Transcript improved: ${ev.changed} lines updated.`);
      if (ev.state === "cancelled") toast(cancelledMessage("this meeting", ev.changed));
      if (ev.state === "error") toast(`Could not improve the transcript: ${ev.error}`);
      if (!box.classList.contains("error")) box.hidden = true;
      return;
    }
    let text = "";
    if (ev.state === "downloading") text = `Downloading the re-transcription model (first time only): ${Math.round(ev.progress * 100)}%`;
    else if (ev.state === "loading") text = "Loading the re-transcription model…";
    else if (ev.state === "running") text = `Improving the transcript of ${name}: ${Math.round(ev.progress * 100)}%`;
    else if (ev.state === "done") toast(`Transcript of ${name} improved: ${ev.changed} lines updated.`);
    else if (ev.state === "cancelled") toast(cancelledMessage(name, ev.changed));
    else if (ev.state === "error") toast(`Could not improve the transcript: ${ev.error}`);
    box.classList.remove("error");
    box.textContent = text;
    box.hidden = !text;
  }

  const cancelledMessage = (name, n) =>
    n ? `Cancelled. ${n} line${n === 1 ? "" : "s"} of ${name} had already been improved and were kept.`
      : `Cancelled. The transcript of ${name} is unchanged.`;

  function setAsrStatus(st) {
    const box = $("status");
    let text = "";
    box.classList.toggle("error", st.state === "error");
    if (st.state === "loading") text = "Loading the speech model…";
    else if (st.state === "downloading") text = `Downloading the speech model (first run only): ${Math.round((st.progress || 0) * 100)}%`;
    else if (st.state === "error") text = `Speech model problem: ${st.error}`;
    else if (st.state === "finishing") text = "Transcribing the last few seconds before saving…";
    box.textContent = text;
    box.hidden = !text;
  }

  // ------------------------------------------------------------ websocket
  let ws, pingTimer;
  function connect() {
    ws = new WebSocket(`ws://${location.host}/ws?token=${encodeURIComponent(token)}`);
    ws.onmessage = (m) => handle(JSON.parse(m.data));
    ws.onopen = () => {
      clearInterval(pingTimer);
      pingTimer = setInterval(() => ws.readyState === 1 && ws.send("ping"), 20000);
    };
    ws.onclose = (e) => {
      clearInterval(pingTimer);
      if (e.code === 4403) {
        setAsrStatus({ state: "error", error: "this page's access link is out of date. Open the link printed by squelch." });
        return;
      }
      $("status").hidden = false;
      $("status").textContent = "Reconnecting to Squelch…";
      setTimeout(connect, 1500);
    };
  }

  function handle(ev) {
    switch (ev.type) {
      case "hello": {
        const st = ev.state;
        S.provider = st.llm.provider;
        S.alertWords = (st.alert_words || "").split(",");
        setHighlights([...S.alertWords, ...S.alertSurfaces]);
        $("cloud-wrap").hidden = S.provider === "ollama";
        setAsrStatus(st.asr);
        setLive(st.meeting, st.sources, st.elapsed);
        if (st.meeting) view(st.meeting.id).catch(fail);
        else if (S.view) view(S.view.id).catch(fail);
        break;
      }
      case "asr.status": setAsrStatus(ev); break;
      case "audio.level": setLevel(ev.source, ev.rms); break;
      case "meeting.started":
        setLive(ev.meeting, ev.sources);
        view(ev.meeting.id).catch(fail);
        if (ev.errors && ev.errors.length) toast("Could not open: " + ev.errors.join("; "));
        break;
      case "meeting.ended": {
        setLive(null);
        if (S.view && S.view.id === ev.meeting.id) {
          S.view = ev.meeting;
          S.partials = { mic: "", system: "" };
          renderPartials();
          updateViewingBar();
        }
        $("stop").disabled = false;
        $("stop").textContent = "Stop and save";
        toast(`Saved to ${ev.export_path}`, "Download", () => download(ev.meeting.id), 12000);
        break;
      }
      case "meeting.updated":
        if (S.view && ev.meeting.id === S.view.id) {
          S.view = ev.meeting;
          if (document.activeElement !== $("title")) $("title").value = ev.meeting.title;
          if (document.activeElement !== $("notes")) $("notes").value = ev.meeting.notes;
        }
        if (S.live && ev.meeting.id === S.live.id) { S.live = ev.meeting; $("cloud").checked = ev.meeting.cloud_allowed; }
        break;
      case "transcript.partial":
        if (S.view && ev.meeting_id === S.view.id) { S.partials[ev.source] = ev.text; renderPartials(); }
        break;
      case "transcript.final":
        if (S.view && ev.meeting_id === S.view.id) addSegment(ev.segment);
        break;
      case "transcript.split":
        if (S.view && ev.meeting_id === S.view.id) {
          const i = S.segs.findIndex((s) => s.id === ev.segment.id);
          if (i !== -1) S.segs[i] = ev.segment;
          S.segs.splice(i + 1, 0, ev.new);
          S.segs.sort((a, b) => a.t0 - b.t0 || a.id - b.id);
          renderAll();
        }
        break;
      case "transcript.updated":
      case "transcript.edited":
        if (S.view && ev.meeting_id === S.view.id) updateSegment(ev.segment);
        break;
      case "card.posted":
      case "card.updated":
        renderCard(ev.card);
        if (ev.card.type === "summary" && ev.done !== false && ev.card.state !== "dismissed"
            && ev.card.meeting_id === S.summarizing) {
          S.summarizing = null;
          setBusy("summarize", null);
        }
        break;
      case "alert":
        if (!S.alertSurfaces.includes(ev.surface)) {
          S.alertSurfaces.push(ev.surface);
          setHighlights([...S.alertWords, ...S.alertSurfaces]);
          renderAll();
        }
        if (ev.live) {
          if (ev.sound) chime();
          if (!document.hasFocus()) flashTitle(`“${ev.word}” mentioned`);
        }
        break;
      case "refine.status":
        setRefineStatus(ev);
        break;
    }
  }

  // ------------------------------------------------------------ actions
  $("start").onclick = async () => {
    const b = $("start");
    b.disabled = true;
    b.textContent = "Starting…";
    try {
      // When a past meeting is on screen, its title is in the box: don't reuse it.
      const reused = S.view && S.view.ended_at && $("title").value === S.view.title;
      await api("POST", "/api/meetings", { title: reused ? "" : $("title").value, language: $("language").value });
    } catch (e) { fail(e); }
    b.disabled = false;
    b.textContent = "Start recording";
  };

  $("stop").onclick = async () => {
    const b = $("stop");
    b.disabled = true;
    b.textContent = "Saving…";
    try { await api("POST", "/api/meetings/current/stop"); }
    catch (e) { fail(e); b.disabled = false; b.textContent = "Stop and save"; }
  };

  $("title").addEventListener("change", () => {
    const id = S.live ? S.live.id : S.view && S.view.ended_at ? S.view.id : null;
    if (id) api("PATCH", `/api/meetings/${id}`, { title: $("title").value }).catch(fail);
  });
  $("title").addEventListener("keydown", (e) => { if (e.key === "Enter") e.target.blur(); });

  $("cloud").onchange = () => {
    if (S.live) api("PATCH", `/api/meetings/${S.live.id}`, { cloud_allowed: $("cloud").checked }).catch(fail);
  };

  let notesTimer;
  $("notes").addEventListener("input", () => {
    if (!S.view) return;
    $("notes-state").textContent = "Saving…";
    clearTimeout(notesTimer);
    const id = S.view.id;
    notesTimer = setTimeout(async () => {
      try {
        await api("PATCH", `/api/meetings/${id}`, { notes: $("notes").value });
        $("notes-state").textContent = "Saved";
      } catch (e) { $("notes-state").textContent = "Not saved"; fail(e); }
    }, 700);
  });

  $("ask").onsubmit = async (e) => {
    e.preventDefault();
    const q = $("question").value.trim();
    if (!q || !S.view) return;
    $("question").value = "";
    try { await api("POST", `/api/meetings/${S.view.id}/ask`, { question: q }); }
    catch (err) { $("question").value = q; fail(err); }
  };

  async function download(id) {
    try {
      const r = await fetch(`/api/meetings/${id}/export`, { headers: { "X-Squelch-Token": token } });
      if (!r.ok) throw new Error(`Export failed (${r.status})`);
      const name = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "")?.[1] || "meeting.md";
      const a = el("a");
      a.href = URL.createObjectURL(await r.blob());
      a.download = name;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (e) { fail(e); }
  }
  $("export").onclick = () => S.view && download(S.view.id);
  $("summarize").onclick = () => {
    if (!S.view) return;
    S.summarizing = S.view.id;
    setBusy("summarize", "Summarizing…", null);
    api("POST", `/api/meetings/${S.view.id}/summarize`).catch((e) => { setBusy("summarize", null); fail(e); });
  };
  $("refine").onclick = () => {
    if (!S.view) return;
    setBusy("refine", "Starting…", null);
    setCancelVisible(true);
    api("POST", `/api/meetings/${S.view.id}/refine`)
      .catch((e) => { setBusy("refine", null); setCancelVisible(false); fail(e); });
  };
  $("refine-cancel").onclick = () => {
    if (!S.view) return;
    const id = S.view.id;
    S.cancelling = id;
    $("refine-cancel").disabled = true;
    $("refine-cancel").querySelector(".label").textContent = "Cancelling…";
    setBusy("refine", "Cancelling…", null);
    api("POST", `/api/meetings/${id}/refine/cancel`).then(({ cancelled }) => {
      if (!cancelled) {  // it finished a moment ago; the done message is already on its way or shown
        S.cancelling = null;
        setBusy("refine", null);
        setCancelVisible(false);
      }
    }).catch((e) => { S.cancelling = null; setBusy("refine", null); setCancelVisible(false); fail(e); });
  };
  $("back-live").onclick = () => S.live && view(S.live.id).catch(fail);

  // ------------------------------------------------------------ meetings sheet
  $("open-meetings").onclick = async () => {
    const list = $("meeting-list");
    list.textContent = "";
    try {
      const { meetings } = await api("GET", "/api/meetings");
      if (!meetings.length) list.append(el("li", "hint", "No meetings yet."));
      for (const m of meetings) {
        const li = el("li");
        const b = el("button");
        b.type = "button";
        const d = new Date(m.started_at);
        b.append(el("span", "m-title", m.title || "Untitled meeting"),
          el("span", "m-meta", `${d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}, ` +
            `${m.segments} lines${m.ended_at ? "" : ", recording"}`));
        b.onclick = () => { $("meetings").close(); view(m.id).catch(fail); };
        li.append(b);
        list.append(li);
      }
    } catch (e) { fail(e); }
    $("meetings").showModal();
  };

  // ------------------------------------------------------------ settings sheet
  const form = $("settings-form");
  $("open-settings").onclick = async () => {
    try {
      const [{ settings, ollama_models }, { devices }] = await Promise.all([
        api("GET", "/api/settings"), api("GET", "/api/devices"),
      ]);
      for (const [kind, name] of [["mic", "audio.mic_device"], ["system", "audio.system_device"]]) {
        const sel = form.elements[name];
        sel.textContent = "";
        const def = devices.find((d) => d.kind === kind && d.default);
        sel.append(new Option(def ? `System default (${def.name})` : "System default", ""));
        for (const d of devices.filter((d) => d.kind === kind)) sel.append(new Option(d.name, d.name));
      }
      const dl = $("ollama-models");
      dl.textContent = "";
      ollama_models.forEach((m) => dl.append(new Option(m)));
      for (const input of form.elements) {
        if (!input.name || !input.name.includes(".")) continue;
        const [sec, key] = input.name.split(".");
        const v = settings[sec][key];
        if (input.type === "checkbox") input.checked = !!v;
        else {
          if (input.tagName === "SELECT" && v !== "" && ![...input.options].some((o) => o.value === String(v))) {
            input.append(new Option(String(v), String(v)));
          }
          input.value = v;
        }
      }
      $("data-dir").textContent = `Meetings, audio and exports are stored in ${settings.paths.data_dir || "Documents/Squelch"}.`;
      $("settings").showModal();
    } catch (e) { fail(e); }
  };
  form.onsubmit = async (e) => {
    e.preventDefault();
    const data = {};
    for (const input of form.elements) {
      if (!input.name || !input.name.includes(".")) continue;
      const [sec, key] = input.name.split(".");
      data[sec] = data[sec] || {};
      data[sec][key] = input.type === "checkbox" ? input.checked
        : input.type === "number" || key === "chunk_ms" ? Number(input.value) : input.value;
    }
    try {
      const { settings } = await api("PUT", "/api/settings", data);
      S.provider = settings.llm.provider;
      S.alertWords = settings.plugins.alert_words.split(",");
      setHighlights([...S.alertWords, ...S.alertSurfaces]);
      renderAll();
      $("cloud-wrap").hidden = S.provider === "ollama";
      $("language").value = settings.asr.language;
      $("settings").close();
      toast("Settings saved");
    } catch (err) { fail(err); }
  };

  // ------------------------------------------------------------ splitters
  // Side panel width and the answers/notes split; remembered in this browser only.
  const layout = document.querySelector(".layout");
  const side = document.querySelector(".side");
  const store = {
    get: (k) => { try { return localStorage.getItem(k); } catch { return null; } },
    set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* private mode etc. */ } },
    del: (k) => { try { localStorage.removeItem(k); } catch { /* ignore */ } },
  };
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
  function setSideWidth(px) {
    const w = clamp(px, 260, Math.max(300, window.innerWidth - 420));
    layout.style.setProperty("--side-w", `${Math.round(w)}px`);
    return w;
  }
  function setNotesHeight(px) {
    const h = clamp(px, 80, side.clientHeight - 87);
    layout.style.setProperty("--notes-h", `${Math.round(h)}px`);
    return h;
  }
  const savedW = Number(store.get("squelch-side-w"));
  if (savedW) setSideWidth(savedW);
  const savedH = Number(store.get("squelch-notes-h"));
  if (savedH) requestAnimationFrame(() => setNotesHeight(savedH));

  function makeSplitter(el, axis, apply, key, current, reset) {
    el.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      el.setPointerCapture(e.pointerId);
      el.classList.add("dragging");
      document.body.classList.add("resizing", axis);
      const start = axis === "v" ? e.clientX : e.clientY;
      const from = current();
      const move = (ev) => {
        const delta = (axis === "v" ? ev.clientX : ev.clientY) - start;
        apply(from - delta);  // dragging left/up grows the panel to the right/below
      };
      const up = () => {
        el.removeEventListener("pointermove", move);
        el.removeEventListener("pointerup", up);
        el.removeEventListener("pointercancel", up);
        el.classList.remove("dragging");
        document.body.classList.remove("resizing", axis);
        store.set(key, String(Math.round(current())));
      };
      el.addEventListener("pointermove", move);
      el.addEventListener("pointerup", up);
      el.addEventListener("pointercancel", up);
    });
    el.addEventListener("keydown", (e) => {
      const grow = axis === "v" ? "ArrowLeft" : "ArrowUp";
      const shrink = axis === "v" ? "ArrowRight" : "ArrowDown";
      if (e.key !== grow && e.key !== shrink) return;
      e.preventDefault();
      apply(current() + (e.key === grow ? 24 : -24));
      store.set(key, String(Math.round(current())));
    });
    el.addEventListener("dblclick", () => { reset(); store.del(key); });
  }
  makeSplitter($("split-v"), "v", setSideWidth, "squelch-side-w",
    () => side.getBoundingClientRect().width,
    () => layout.style.removeProperty("--side-w"));
  makeSplitter($("split-h"), "h", setNotesHeight, "squelch-notes-h",
    () => document.querySelector(".notes").getBoundingClientRect().height,
    () => layout.style.removeProperty("--notes-h"));
  window.addEventListener("resize", () => {
    const w = Number(store.get("squelch-side-w"));
    if (w) setSideWidth(w);
  });

  // ------------------------------------------------------------ boot
  if (!token) {
    setAsrStatus({ state: "error", error: "open the link printed by squelch in the terminal (it carries the access token)." });
  } else {
    api("GET", "/api/settings").then(({ settings }) => { $("language").value = settings.asr.language; }).catch(() => {});
    connect();
  }
})();
