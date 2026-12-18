/* app.js - MAX ROBO dashboard. Talks to robot_hub.py:
 *   GET  /api/stream   live state (Server-Sent Events)
 *   POST /api/robot/move|turn, /api/stop, /api/led, /api/expression, /api/sim ...
 */
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const face = new MaxFace($("face"));
  let S = null;                       // latest state from the hub
  let lastExprPreview = 0;

  // ------------------------------------------------------------ helpers
  async function api(path, body, method) {
    try {
      const r = await fetch(path, {
        method: method || (body === undefined ? "GET" : "POST"),
        headers: body instanceof Blob ? {} : { "Content-Type": "application/json" },
        body: body === undefined ? undefined : body instanceof Blob ? body : JSON.stringify(body),
      });
      return await r.json();
    } catch (e) {
      return { ok: false, error: "network", detail: String(e) };
    }
  }
  let toastTimer;
  function toast(msg) {
    let t = document.querySelector(".toast");
    if (!t) { t = document.createElement("div"); t.className = "toast"; document.body.appendChild(t); }
    t.textContent = msg; t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, 3500);
  }
  const fmtTime = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour12: false });
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  // ------------------------------------------------------------ expressions
  const exprBox = $("exprButtons");
  MaxFace.EXPRESSIONS.forEach(name => {
    const b = document.createElement("button");
    b.textContent = name; b.dataset.expr = name;
    b.onclick = async () => {
      lastExprPreview = Date.now();
      face.set(name);
      await api("/api/expression", { name, seconds: 5 });
    };
    exprBox.appendChild(b);
  });

  // ------------------------------------------------------------ drive
  async function move(kind, dir) {
    const body = kind === "move" ? { dir, m: parseFloat($("dist").value), wait: false }
                                 : { dir, deg: parseInt($("deg").value, 10), wait: false };
    const r = await api(`/api/robot/${kind}`, body);
    if (!r.ok && !r.started) toast(r.say || `Refused: ${r.error || r.result}`);
  }
  const stop = () => api("/api/stop", {});
  $("btnF").onclick = () => move("move", "forward");
  $("btnB").onclick = () => move("move", "backward");
  $("btnL").onclick = () => move("turn", "left");
  $("btnR").onclick = () => move("turn", "right");
  $("btnStop").onclick = stop;
  document.addEventListener("keydown", (e) => {
    if (e.target.matches("input, select, textarea")) return;
    const k = e.key.toLowerCase();
    if (k === " " ) { e.preventDefault(); stop(); }
    else if (k === "arrowup" || k === "w") { e.preventDefault(); move("move", "forward"); }
    else if (k === "arrowdown" || k === "s") { e.preventDefault(); move("move", "backward"); }
    else if (k === "arrowleft" || k === "a") { e.preventDefault(); move("turn", "left"); }
    else if (k === "arrowright" || k === "d") { e.preventDefault(); move("turn", "right"); }
  });

  // ------------------------------------------------------------ camera
  const cam = $("cam");
  // Start the endless MJPEG stream only after the page has loaded, otherwise
  // the browser treats the page as "still loading" forever.
  const startCam = () => { cam.src = "/api/camera.mjpg"; };
  if (document.readyState === "complete") startCam(); else window.addEventListener("load", startCam);
  cam.onerror = () => setTimeout(() => { cam.src = "/api/camera.mjpg?" + Date.now(); }, 3000);
  $("testPhoto").onchange = async (e) => {
    const f = e.target.files[0]; if (!f) return;
    const r = await api("/api/camera/test_image", f);
    toast(r.ok ? "Test photo loaded - looking for faces…" : `Upload failed: ${r.error}`);
    e.target.value = "";
  };
  $("liveCam").onclick = async () => { await api("/api/camera/test_image", undefined, "DELETE"); toast("Back to the live camera"); };
  $("snap").onclick = async () => {
    const r = await api("/api/camera/capture", {});
    toast(r.ok ? `Saved ${r.path.split("/").slice(-2).join("/")}` : `No snapshot: ${r.detail || r.error}`);
  };
  $("enroll").onclick = async () => {
    const name = $("enrollName").value.trim() || (S && S.config.user_name) || "";
    const r = await api("/api/faces/enroll", { name });
    toast(r.ok ? `Learned ${r.name}'s face 👍` : `Couldn't learn: ${r.error === "no_face_found" ? "no face in the picture" : r.error}`);
  };

  function drawFaces() {
    const cv = $("camOverlay"), wrap = cv.parentElement;
    const W = wrap.clientWidth, H = wrap.clientHeight;
    if (cv.width !== W || cv.height !== H) { cv.width = W; cv.height = H; }
    const ctx = cv.getContext("2d");
    ctx.clearRect(0, 0, W, H);
    if (!S || !S.faces || !cam.naturalWidth) return;
    const ir = cam.naturalWidth / cam.naturalHeight, wr = W / H;
    let dw, dh, ox, oy;
    if (ir > wr) { dw = W; dh = W / ir; ox = 0; oy = (H - dh) / 2; }
    else { dh = H; dw = H * ir; oy = 0; ox = (W - dw) / 2; }
    S.faces.forEach(f => {
      const [x, y, w, h] = f.box;
      const X = ox + x * dw, Y = oy + y * dh, FW = w * dw, FH = h * dh;
      const known = !!f.name;
      ctx.lineWidth = 3; ctx.strokeStyle = known ? "#4ade80" : "#fbbf24";
      ctx.strokeRect(X, Y, FW, FH);
      const label = known ? `${f.name} ${(f.similarity * 100).toFixed(0)}%` : `face ${(f.score * 100).toFixed(0)}%`;
      ctx.font = "bold 14px system-ui";
      const tw = ctx.measureText(label).width + 10;
      ctx.fillStyle = known ? "#15803d" : "#a16207";
      ctx.fillRect(X, Math.max(0, Y - 22), tw, 20);
      ctx.fillStyle = "#fff"; ctx.fillText(label, X + 5, Math.max(14, Y - 7));
    });
  }
  window.addEventListener("resize", drawFaces);

  // ------------------------------------------------------------ map
  const map = $("map"), mctx = map.getContext("2d");
  let view = null;                    // {scale, ox, oy, H} world->canvas
  function w2c(x, y) { return [view.ox + x * view.scale, view.oy + (view.H - y) * view.scale]; }
  function c2w(px, py) { return [(px - view.ox) / view.scale, view.H - (py - view.oy) / view.scale]; }

  function distColor(cm) {
    if (cm == null) return "#64748b";
    if (cm < 20) return "#f87171";
    if (cm < 50) return "#fbbf24";
    return "#4ade80";
  }

  function drawMap() {
    if (!S) return;
    const W = map.width, H = map.height, pad = 30;
    const ctx = mctx;
    ctx.clearRect(0, 0, W, H);
    const pose = S.pose, world = S.world;
    if (world) {
      const scale = Math.min((W - 2 * pad) / world.width, (H - 2 * pad) / world.height);
      view = { scale, ox: (W - world.width * scale) / 2, oy: (H - world.height * scale) / 2, H: world.height };
    } else {                          // real mode: follow the robot
      const scale = 170;
      const vw = W / scale, vh = H / scale;
      view = { scale, ox: -(pose.x - vw / 2) * scale, oy: 0, H: pose.y + vh / 2 };
    }
    // floor grid (0.5 m)
    ctx.strokeStyle = "#1a2234"; ctx.lineWidth = 1;
    const [gx0, gy0] = c2w(0, H), [gx1, gy1] = c2w(W, 0);
    for (let x = Math.floor(gx0 * 2) / 2; x <= gx1; x += 0.5) { const [cx] = w2c(x, 0); ctx.beginPath(); ctx.moveTo(cx, 0); ctx.lineTo(cx, H); ctx.stroke(); }
    for (let y = Math.floor(gy0 * 2) / 2; y <= gy1; y += 0.5) { const [, cy] = w2c(0, y); ctx.beginPath(); ctx.moveTo(0, cy); ctx.lineTo(W, cy); ctx.stroke(); }

    if (world) {
      const [rx, ry] = w2c(0, world.height);
      ctx.fillStyle = "#121a29"; ctx.fillRect(rx, ry, world.width * view.scale, world.height * view.scale);
      ctx.strokeStyle = "#475569"; ctx.lineWidth = 4;
      ctx.strokeRect(rx, ry, world.width * view.scale, world.height * view.scale);
      world.boxes.forEach((b, i) => {
        const [bx, by] = w2c(b.x, b.y + b.h);
        ctx.fillStyle = "#6b4f2a"; ctx.strokeStyle = "#a07a45"; ctx.lineWidth = 2;
        ctx.fillRect(bx, by, b.w * view.scale, b.h * view.scale);
        ctx.strokeRect(bx, by, b.w * view.scale, b.h * view.scale);
      });
      ctx.fillStyle = "#64748b"; ctx.font = "12px system-ui";
      ctx.fillText(`${world.width} m × ${world.height} m room`, rx + 6, ry + world.height * view.scale - 6);
    }

    // trail
    if (S.trail && S.trail.length > 1) {
      ctx.strokeStyle = "rgba(124,196,255,.35)"; ctx.lineWidth = 2; ctx.setLineDash([4, 5]);
      ctx.beginPath();
      S.trail.forEach(([x, y], i) => { const [cx, cy] = w2c(x, y); i ? ctx.lineTo(cx, cy) : ctx.moveTo(cx, cy); });
      ctx.stroke(); ctx.setLineDash([]);
    }

    // ultrasonic rays
    const len = world ? world.robot_len : 0.25;
    const h = pose.heading * Math.PI / 180;
    const se = S.sensors || {};
    [["front", se.front_cm, 0], ["rear", se.rear_cm, Math.PI]].forEach(([name, cm, off]) => {
      const a = h + off, dx = Math.cos(a), dy = Math.sin(a);
      const sx = pose.x + dx * len / 2, sy = pose.y + dy * len / 2;
      const d = cm == null ? 0.3 : Math.min(cm, 250) / 100;
      const [c0x, c0y] = w2c(sx, sy), [c1x, c1y] = w2c(sx + dx * d, sy + dy * d);
      ctx.strokeStyle = distColor(cm); ctx.lineWidth = 2; ctx.setLineDash(cm == null ? [3, 4] : []);
      ctx.beginPath(); ctx.moveTo(c0x, c0y); ctx.lineTo(c1x, c1y); ctx.stroke(); ctx.setLineDash([]);
      ctx.fillStyle = distColor(cm);
      ctx.beginPath(); ctx.arc(c1x, c1y, 4, 0, 7); ctx.fill();
      ctx.font = "bold 12px system-ui";
      ctx.fillText(cm == null ? "no echo" : `${Math.round(cm)} cm`, c1x + 6, c1y - 6);
    });

    // robot (top view, like the real one: 4 wheels, screen at the front)
    const [cx, cy] = w2c(pose.x, pose.y);
    const L = len * view.scale, Wd = len * 0.78 * view.scale;
    ctx.save(); ctx.translate(cx, cy); ctx.rotate(-h);
    const moving = S.leds && (S.leds.white_l || S.leds.white_r);
    if (moving) {                     // headlights
      const g = ctx.createRadialGradient(L / 2, 0, 2, L / 2, 0, L * 1.4);
      g.addColorStop(0, "rgba(255,255,230,.45)"); g.addColorStop(1, "rgba(255,255,230,0)");
      ctx.fillStyle = g; ctx.beginPath(); ctx.moveTo(L / 2, 0); ctx.arc(L / 2, 0, L * 1.4, -0.5, 0.5); ctx.fill();
    }
    // 4 wheels; tread stripes scroll while moving
    const wl = L * 0.34, ww = Wd * 0.24, phase = moving ? (Date.now() / 40) % 8 : 0;
    [[-L * 0.42, -Wd / 2 - ww * 0.7], [L * 0.08, -Wd / 2 - ww * 0.7],
     [-L * 0.42, Wd / 2 - ww * 0.3], [L * 0.08, Wd / 2 - ww * 0.3]].forEach(([x, y]) => {
      ctx.fillStyle = "#0b0f17"; ctx.fillRect(x, y, wl, ww);
      ctx.fillStyle = "#374151";
      for (let t = -8 + phase; t < wl; t += 8) if (t > 0) ctx.fillRect(x + t, y, 2, ww);
    });
    ctx.fillStyle = "#1f2937"; ctx.strokeStyle = "#94a3b8"; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.roundRect(-L / 2, -Wd / 2, L, Wd, 6); ctx.fill(); ctx.stroke();
    ctx.fillStyle = "#f8fafc"; ctx.fillRect(L * 0.12, -Wd * 0.36, L * 0.16, Wd * 0.72);   // screen
    ctx.fillStyle = "#111"; ctx.beginPath(); ctx.arc(L * 0.2, -Wd * 0.14, 2.5, 0, 7); ctx.arc(L * 0.2, Wd * 0.14, 2.5, 0, 7); ctx.fill();
    ctx.fillStyle = "#cbd5e1";                                                              // sensors
    ctx.beginPath(); ctx.arc(L / 2, -Wd * 0.18, 3, 0, 7); ctx.arc(L / 2, Wd * 0.18, 3, 0, 7); ctx.fill();
    ctx.beginPath(); ctx.arc(-L / 2, -Wd * 0.18, 3, 0, 7); ctx.arc(-L / 2, Wd * 0.18, 3, 0, 7); ctx.fill();
    ctx.fillStyle = "#7cc4ff"; ctx.beginPath(); ctx.moveTo(L / 2 + 10, 0); ctx.lineTo(L / 2 + 2, -5); ctx.lineTo(L / 2 + 2, 5); ctx.fill();
    ctx.restore();
  }
  map.addEventListener("click", async (e) => {
    if (!S || !S.world || !view) return;
    const r = map.getBoundingClientRect();
    const px = (e.clientX - r.left) * map.width / r.width, py = (e.clientY - r.top) * map.height / r.height;
    const [x, y] = c2w(px, py);
    if (x < 0 || y < 0 || x > S.world.width || y > S.world.height) return;
    await api("/api/sim", { add_box: { x, y, size: 0.3 } });
  });

  // ------------------------------------------------------------ 3D / map view tabs
  function showView(v) {
    $("viewTabs").querySelectorAll("button").forEach(b => b.classList.toggle("current", b.dataset.view === v));
    $("sim3dWrap").hidden = v !== "3d";
    $("mapWrap").hidden = v !== "2d";
    ["followWrap", "topView", "resetView"].forEach(id => { $(id).hidden = v !== "3d"; });
    if (v === "3d" && window.MaxSim3D) window.MaxSim3D.resize(); else drawMap();
  }
  $("viewTabs").querySelectorAll("button").forEach(b => b.onclick = () => showView(b.dataset.view));
  $("follow3d").onchange = (e) => window.MaxSim3D && window.MaxSim3D.setFollow(e.target.checked);
  $("topView").onclick = () => { $("follow3d").checked = true; window.MaxSim3D && (window.MaxSim3D.setFollow(true), window.MaxSim3D.topView()); };
  $("resetView").onclick = () => window.MaxSim3D && window.MaxSim3D.resetView();
  document.addEventListener("sim3d-unavailable", () => {
    showView("2d"); toast("3D view needs WebGL - showing the map instead");
  });

  // ------------------------------------------------------------ ESP32 board
  const LEDS = [["yellow", "Yellow", "listening"], ["blue", "Blue", "processing"], ["green", "Green", "speaking"],
                ["red", "Red", "fault"], ["white_l", "White L", "moving"], ["white_r", "White R", "moving"]];
  $("leds").innerHTML = LEDS.map(([k, n, why]) =>
    `<div><div class="led ${k.startsWith("white") ? "white" : k}" data-led="${k}" title="${why}"></div>
     <div class="small">${n}</div><div class="small muted">${why}</div></div>`).join("");
  document.querySelectorAll(".led").forEach(d => d.onclick = async () => {
    const k = d.dataset.led, name = k.startsWith("white") ? "white" : k;
    const on = !d.classList.contains("on");
    const r = await api("/api/led", { name, on });
    if (!r.ok) toast(`LED: ${r.error}`);
  });

  function renderBoard() {
    const L = S.leds || {};
    document.querySelectorAll(".led").forEach(d => {
      const v = L[d.dataset.led];
      d.classList.toggle("on", v === true || v === "solid" || v === "blink");
      d.classList.toggle("blink", v === "blink");
    });
    const st = S.selftest || {};
    const parts = [["wifi", "Wi-Fi", st.wifi], ["usb", "USB", st.usb], ["bt", "Bluetooth", st.bt],
                   ["usf", "Ultrasonic F", st.ultrasonic && st.ultrasonic.front],
                   ["usr", "Ultrasonic R", st.ultrasonic && st.ultrasonic.rear], ["tilt", "Tilt", st.tilt]];
    $("selftest").innerHTML = (st.ok ? parts.map(([, n, v]) =>
      `<span class="chip ${v ? "ok" : "fail"}">${v ? "✓" : "✗"} ${n}</span>`).join("") +
      `<span class="chip ${st.passed ? "ok" : "fail"}"><b>${st.passed ? "PASSED" : "FAILED"}</b></span>` +
      (st.passed && !st.moves_allowed ? `<span class="chip fail">moves blocked</span>` : "")
      : `<span class="muted small">waiting for ESP32…</span>`);

    const se = S.sensors || {};
    [["front", se.front_cm], ["rear", se.rear_cm]].forEach(([k, cm]) => {
      $(k + "Val").textContent = cm == null ? "no echo" : `${cm.toFixed(0)} cm`;
      const pct = cm == null ? 0 : Math.min(100, cm / 200 * 100);
      const f = $(k + "Fill"); f.style.width = pct + "%"; f.style.background = distColor(cm);
      $(k + "Limit").style.left = (20 / 200 * 100) + "%";
    });
    const p = se.pitch ?? 0, r = se.roll ?? 0;
    $("pitchVal").textContent = se.pitch == null ? "–" : `${p.toFixed(1)}°`;
    $("rollVal").textContent = se.roll == null ? "–" : `${r.toFixed(1)}°`;
    $("pitchBot").setAttribute("transform", `rotate(${-p} 55 52)`);
    $("rollBot").setAttribute("transform", `rotate(${r} 55 52)`);
    $("tippedBadge").innerHTML = se.tipped || (S.status && S.status.tipped)
      ? `<span class="badge bad">TIPPED OVER</span>` : `<span class="badge good">upright</span>`;

    const s = S.status || {};
    const lr = s.last_result;
    $("statusKv").innerHTML = [
      ["Wi-Fi", s.wifi == null ? "–" : s.wifi ? `connected (${s.rssi ?? "?"} dBm)` : "LOST"],
      ["IP", s.ip || "–"],
      ["Link", `${S.transport}${S.last_transport && S.last_transport !== S.transport ? ` (last via ${S.last_transport})` : ""}`],
      ["Moving", s.moving ? `${s.action} · ${s.remaining_ms} ms left` : "no"],
      ["Last move", lr ? `${lr.action} → ${lr.reason} (${lr.elapsed_ms}/${lr.planned_ms} ms)` : "–"],
      ["Red LED", s.red_reason ? `${s.red} (${s.red_reason})` : "off"],
      ["Calibration", `${S.config.ms_per_meter} ms/m · ${S.config.ms_per_90_deg} ms/90°`],
    ].map(([k, v]) => `<div>${k}</div><div>${esc(v)}</div>`).join("");
    $("espLine").textContent = S.esp_online ? (s.uptime_ms ? `up ${(s.uptime_ms / 1000).toFixed(0)} s` : "") : "offline";
  }

  // ------------------------------------------------------------ simulator panel
  function simSend(body) { return api("/api/sim", body); }
  const bindRange = (id, fmt, send) => {
    const el = $(id);
    el.oninput = () => { $(id + "V").textContent = fmt(el.value); };
    el.onchange = () => send(parseFloat(el.value));
  };
  bindRange("simFront", v => `${v} cm`, v => simSend({ front_cm: v }));
  bindRange("simRear", v => `${v} cm`, v => simSend({ rear_cm: v }));
  bindRange("simPitch", v => `${v}°`, v => simSend({ pitch: v }));
  bindRange("simRoll", v => `${v}°`, v => simSend({ roll: v }));
  $("simFrontAuto").onclick = () => simSend({ front_cm: "auto" });
  $("simRearAuto").onclick = () => simSend({ rear_cm: "auto" });
  $("simFrontNone").onclick = () => simSend({ front_cm: "none" });
  $("simRearNone").onclick = () => simSend({ rear_cm: "none" });
  $("simTip").onclick = () => simSend({ pitch: 60, roll: 10 });
  $("simLevel").onclick = () => simSend({ pitch: 0, roll: 0 });
  $("simWifi").onclick = () => simSend({ wifi: !(S && S.sim && S.sim.wifi) });
  $("simHttp").onclick = () => simSend({ http_fault: S && S.sim && S.sim.http_fault ? null : "hang" });
  $("simReset").onclick = () => simSend({ reset_pose: true });
  $("simClear").onclick = () => simSend({ clear_boxes: true });

  const SIM_ST = [["wifi", "Wi-Fi"], ["usb", "USB"], ["bt", "Bluetooth"], ["us_front", "Ultrasonic F"], ["us_rear", "Ultrasonic R"], ["tilt", "Tilt"]];
  function renderSim() {
    const sim = S.sim;
    $("simPanel").hidden = !sim;
    if (!sim) return;
    const o = sim.override;
    const show = (side, v) => {
      const el = $(side === "front" ? "simFrontV" : "simRearV");
      if (document.activeElement && document.activeElement.id === (side === "front" ? "simFront" : "simRear")) return;
      el.textContent = v === "auto" || v == null ? "auto" : v === "none" ? "no echo" : `${Math.round(v)} cm`;
    };
    show("front", o.front); show("rear", o.rear);
    if (document.activeElement.id !== "simPitch") { $("simPitch").value = sim.pitch; $("simPitchV").textContent = `${Math.round(sim.pitch)}°`; }
    if (document.activeElement.id !== "simRoll") { $("simRoll").value = sim.roll; $("simRollV").textContent = `${Math.round(sim.roll)}°`; }
    $("simWifi").textContent = `Wi-Fi: ${sim.wifi ? "on" : "OFF"}`;
    $("simWifi").classList.toggle("on", sim.wifi);
    $("simHttp").textContent = `HTTP: ${sim.http_fault ? "BROKEN" : "working"}`;
    $("simHttp").classList.toggle("on", !sim.http_fault);
    $("simSelftest").innerHTML = SIM_ST.map(([k, n]) =>
      `<button class="chip ${sim.selftest[k] ? "ok" : "fail"}" data-k="${k}">${sim.selftest[k] ? "✓" : "✗"} ${n}</button>`).join("");
    $("simSelftest").querySelectorAll("button").forEach(b => b.onclick = () =>
      simSend({ selftest: { [b.dataset.k]: !sim.selftest[b.dataset.k] } }));
  }

  // ------------------------------------------------------------ logs
  const EV_ICON = { obstacle: "🚧", tipped: "🙃", level: "🙂", wifi_lost: "📵", wifi_ok: "📶", move_start: "▶",
                    move_end: "⏹", move_refused: "⛔", stop: "🛑", face_seen: "👀", capture: "📸", boot: "⚡",
                    selftest: "🧪", link_lost: "🔌", sensor_fault: "⚠", esp_online: "✅", esp_offline: "❌",
                    sim_change: "🎛", hub_started: "🚀", esp_boot: "⚡" };
  const EV_BAD = new Set(["obstacle", "tipped", "wifi_lost", "move_refused", "link_lost", "sensor_fault", "esp_offline"]);
  function evText(e) {
    const skip = new Set(["id", "ts", "type", "source", "esp_id", "t_ms"]);
    return Object.entries(e).filter(([k, v]) => !skip.has(k) && v !== null && v !== undefined && v !== "")
      .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`).join(" ");
  }
  let lastEvId = -1, lastChatLen = -1;
  function renderLogs() {
    const evs = S.events || [];
    const top = evs.length ? evs[evs.length - 1].id : 0;
    if (top !== lastEvId) {
      lastEvId = top;
      $("events").innerHTML = evs.slice().reverse().map(e =>
        `<div class="ev ${EV_BAD.has(e.type) ? "bad" : ""}"><span class="t">${fmtTime(e.ts)}</span>
         <span>${EV_ICON[e.type] || "•"} <span class="type">${esc(e.type)}</span> <span class="muted">${esc(evText(e))}</span></span></div>`).join("");
    }
    const chat = S.chat || [];
    if (chat.length && chat.length !== lastChatLen || (chat.length && chat[chat.length - 1].ts !== $("chat").dataset.last)) {
      lastChatLen = chat.length;
      $("chat").dataset.last = chat[chat.length - 1].ts;
      $("chat").innerHTML = chat.map(c => `<div class="bubble ${c.role}">${esc(c.text)}</div>`).join("");
      $("chat").scrollTop = 1e9;
    }
  }
  async function loadMemory() {
    const m = await api("/api/memory");
    if (!m.ok) { $("facts").innerHTML = `<li class="muted">memory not available</li>`; return; }
    $("facts").innerHTML = m.facts.length ? m.facts.map(f => `<li>${esc(f)}</li>`).join("") : `<li class="muted">nothing yet - say "remember that…"</li>`;
    $("summary").textContent = m.summary ? `Summary: ${m.summary}` : `${m.messages} messages stored`;
  }
  $("memRefresh").onclick = loadMemory;
  loadMemory(); setInterval(loadMemory, 15000);

  // ------------------------------------------------------------ main render
  function render() {
    if (!S) return;
    $("modeBadge").textContent = S.mode === "sim" ? "SIMULATOR" : "REAL ROBOT";
    $("modeBadge").className = "badge " + S.mode;
    $("linkBadge").textContent = S.esp_online ? "ESP32 online" : "ESP32 offline";
    $("linkBadge").className = "badge " + (S.esp_online ? "good" : "bad");
    $("transportBadge").textContent = `via ${S.transport === "http" ? "Wi-Fi HTTP" : "USB serial"}`;

    if (Date.now() - lastExprPreview > 300) face.set(S.expression);
    face.look(S.gaze.x, S.gaze.y);
    $("exprName").textContent = S.expression;
    exprBox.querySelectorAll("button").forEach(b => b.classList.toggle("current", b.dataset.expr === S.expression));

    const c = S.camera || {};
    $("camStatus").textContent = c.source === "test_image" ? "test photo" :
      c.connected ? `live · ${c.fps} fps` : `offline${c.error ? " · retrying" : ""}`;
    $("faceTags").innerHTML = (S.faces || []).map(f => f.name
      ? `<span class="tag known">👋 ${esc(f.name)} · ${(f.similarity * 100).toFixed(0)}% match</span>`
      : `<span class="tag">unknown face · ${(f.similarity * 100).toFixed(0)}% best match</span>`).join("") ||
      `<span class="muted small">no faces in view</span>`;
    const ppl = Object.entries(S.people || {});
    $("peopleLine").textContent = S.face_error ? `Face ID: ${S.face_error}` :
      ppl.length ? `Knows: ${ppl.map(([n, k]) => `${n} (${k} photo${k > 1 ? "s" : ""})`).join(", ")}` : "Knows nobody yet - teach it your face.";
    if (!$("enrollName").value && S.config.user_name) $("enrollName").placeholder = S.config.user_name;
    drawFaces();

    const p = S.pose;
    $("poseLine").textContent = `x ${p.x.toFixed(2)} m · y ${p.y.toFixed(2)} m · heading ${p.heading.toFixed(0)}°`;
    const mv = S.active_move;
    if (mv) {
      $("moveLine").textContent = `${mv.action || mv.cmd} ${mv.args.m ? mv.args.m + " m" : mv.args.deg ? mv.args.deg + "°" : ""}…`;
      $("moveProg").style.width = ((mv.progress || 0) * 100) + "%";
    } else {
      const lm = S.last_move;
      $("moveLine").textContent = lm ? `Last: ${lm.action || lm.cmd || ""} → ${lm.result}${lm.error ? ` (${lm.error})` : ""}` : "Idle";
      $("moveProg").style.width = "0%";
    }
    $("mapHint").textContent = S.world
      ? "Keys: ↑ ↓ ← → or W A S D, Space = stop. Click the map to drop an obstacle; drive at it to test the obstacle stop."
      : "Real mode: position is estimated from move timing (no wheel encoders).";
    window.__lastState = S;
    if (window.MaxSim3D) window.MaxSim3D.update(S);
    if (!$("mapWrap").hidden) drawMap();
    renderBoard();
    renderSim();
    renderLogs();
  }

  // ------------------------------------------------------------ live connection
  function connect() {
    const es = new EventSource("/api/stream");
    es.onmessage = (m) => { S = JSON.parse(m.data); requestAnimationFrame(render); };
    es.onerror = () => {
      $("linkBadge").textContent = "hub offline"; $("linkBadge").className = "badge bad";
    };
  }
  // open the live stream after page load (an early EventSource can hold the load event)
  if (document.readyState === "complete") connect(); else window.addEventListener("load", connect);
  setInterval(() => { if (S && S.active_move && !$("mapWrap").hidden) drawMap(); }, 100);
  // ------------------------------------------------------------ logs panel
  let logName = "hub", logPaused = false, logTimer = null;
  function lineClass(l) {
    if (/\b(ERROR|CRITICAL|Traceback|PROBLEM)\b|ERROR\]|\[STT ERROR|\[LLM ERROR/.test(l)) return "l-err";
    if (/\bWARNING\b|\[WARN|warning only|refused|offline|lost|obstacle|tipped|sensor_fault/i.test(l)) return "l-warn";
    if (/\bYou: /.test(l)) return "l-you";
    if (/\[MAX\]|🔊/.test(l)) return "l-max";
    if (/\[TOOL\]|\[mcp_server\]|move_start|move_end/.test(l)) return "l-tool";
    if (/\[TIMING\]|level=|\[IDLE\]/.test(l)) return "l-dim";
    return "";
  }
  async function loadLogs() {
    if (logPaused) return;
    const box = $("logBox");
    const r = await api(`/api/logs?name=${logName}&lines=400`);
    if (!r.ok) { box.textContent = `Could not load log: ${r.error || "hub offline"}`; return; }
    $("logPath").textContent = r.path || "";
    const filt = $("logFilter").value.trim().toLowerCase();
    const errOnly = $("logErrors").checked;
    if (logName === "timing") {
      let rows = (r.rows || []).slice().reverse();
      if (filt) rows = rows.filter(x => JSON.stringify(x).toLowerCase().includes(filt));
      if (errOnly) rows = rows.filter(x => x.status === "ERROR");
      box.innerHTML = rows.length ? `<table><tr><th>Time</th><th>You said</th><th>STT s</th><th>LLM 1st s</th>
        <th>Total s</th><th>Max said</th><th>Tools</th><th>Moves</th><th>Status</th></tr>` +
        rows.map(x => `<tr class="${x.status === "ERROR" ? "l-err" : ""}"><td>${esc((x.timestamp || "").slice(11, 19))}</td>
          <td>${esc(x.transcript)}</td><td>${esc(x.stt_latency_seconds)}</td><td>${esc(x.llm_first_token_seconds)}</td>
          <td>${esc(x.total_processing_seconds)}</td><td>${esc(x.llm_response)}</td><td>${esc(x.tool_calls)}</td>
          <td>${esc(x.move_results)}</td><td>${esc(x.status)}${x.error ? `<br><span class="small">${esc(x.error)}</span>` : ""}</td></tr>`).join("") +
        `</table>` : `<span class="l-dim">No conversations logged yet. Start the voice loop and talk to Max.</span>`;
      return;
    }
    let lines = r.lines || [];
    if (filt) lines = lines.filter(l => l.toLowerCase().includes(filt));
    if (errOnly) lines = lines.filter(l => ["l-err", "l-warn"].includes(lineClass(l)));
    const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
    box.innerHTML = lines.length ? lines.map(l => `<div class="${lineClass(l)}">${esc(l)}</div>`).join("")
      : `<span class="l-dim">${r.exists === false ? "This log doesn't exist yet - start that program first." : "No matching lines."}</span>`;
    if ($("logFollow").checked && (atBottom || !box.dataset.seen)) box.scrollTop = box.scrollHeight;
    box.dataset.seen = "1";
  }
  $("logTabs").querySelectorAll("button").forEach(b => b.onclick = () => {
    logName = b.dataset.log;
    $("logTabs").querySelectorAll("button").forEach(x => x.classList.toggle("current", x === b));
    $("logBox").dataset.seen = ""; loadLogs();
  });
  $("logFilter").oninput = loadLogs;
  $("logErrors").onchange = loadLogs;
  $("logPause").onclick = () => {
    logPaused = !logPaused;
    $("logPause").textContent = logPaused ? "Resume" : "Pause";
    $("logPause").classList.toggle("on", logPaused);
    if (!logPaused) loadLogs();
  };
  loadLogs();
  logTimer = setInterval(() => { if (!document.hidden) loadLogs(); }, 2000);
})();
