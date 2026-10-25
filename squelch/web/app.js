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
  function newPara(prev, seg, paraWords) {
    if (!prev) return true;
    if (seg.t0 - prev.t1 > 4) return true;
    return paraWords >= 60 && /[.?!]$/.test(prev.text.trim());
  }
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

  function segEl(seg) {
    const p = el("span", "seg" + (seg.edited ? " edited" : ""), seg.text);
    p.dataset.id = seg.id;
    p.title = seg.edited ? "Edited by you" : "Click to correct";
    return p;
  }

  function renderAll() {
    if (S.editing) { S.pendingRender = true; return; }
    const box = $("segments");
    box.textContent = "";
    let turn = null, prev = null;
    for (const s of S.segs) {
      const same = prev && prev.source === s.source && s.t0 - prev.t1 <= 60;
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
      const same = turn && prev && prev.source === seg.source && seg.t0 - prev.t1 <= 60;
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
    S.segs[i] = seg;
    if (S.editing === seg.id) return;
    const p = $("segments").querySelector(`.seg[data-id="${seg.id}"]`);
    if (p) { p.textContent = seg.text; p.classList.toggle("edited", seg.edited); }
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
      c.append(el("p", "q"), el("p", "a"));
      const actions = el("div", "actions");
      for (const [label, state] of [["Keep", "accepted"], ["Dismiss", "dismissed"]]) {
        const b = el("button", "link", label);
        b.type = "button";
        b.onclick = () => api("PATCH", `/api/cards/${card.id}`, { state }).catch(fail);
        actions.append(b);
      }
      c.append(actions);
      box.append(c);
    }
    c.className = `card ${card.state}`;
    c.querySelector(".q").textContent = card.title;
    c.querySelector(".a").textContent = card.body;
    box.scrollTop = box.scrollHeight;
  }

  function resetCards() {
    S.cards.clear();
    $("cards").innerHTML = '<p class="hint">Answers to your questions appear here.</p>';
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

  function updateViewingBar() {
    const past = S.view && !isViewingLive();
    if (!S.view) { $("viewing").hidden = true; return; }
    const d = new Date(S.view.started_at);
    $("viewing-text").textContent = past
      ? `${S.view.title}, ${d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}`
      : "Live meeting";
    $("export").hidden = !past;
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
      case "transcript.updated":
      case "transcript.edited":
        if (S.view && ev.meeting_id === S.view.id) updateSegment(ev.segment);
        break;
      case "card.posted":
      case "card.updated":
        renderCard(ev.card);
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
      $("cloud-wrap").hidden = S.provider === "ollama";
      $("language").value = settings.asr.language;
      $("settings").close();
      toast("Settings saved");
    } catch (err) { fail(err); }
  };

  // ------------------------------------------------------------ boot
  if (!token) {
    setAsrStatus({ state: "error", error: "open the link printed by squelch in the terminal (it carries the access token)." });
  } else {
    api("GET", "/api/settings").then(({ settings }) => { $("language").value = settings.asr.language; }).catch(() => {});
    connect();
  }
})();
