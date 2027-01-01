// SPE Remote Control - WebSocket Client
(function () {
  "use strict";

  // --- WebSocket ---
  let ws = null;
  let reconnectDelay = 1000;
  const MAX_RECONNECT = 16000;

  function connect() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws`);

    ws.onopen = () => {
      reconnectDelay = 1000;
      setConnected(true);
      // Pull the current radio config so the settings panel reflects it.
      ws.send("get_config");
      // (Re)connected — possibly to a freshly updated server.
      checkUpdateStatus();
    };

    ws.onclose = () => {
      setConnected(false);
      setTimeout(connect, reconnectDelay);
      reconnectDelay = Math.min(reconnectDelay * 2, MAX_RECONNECT);
    };

    ws.onerror = () => ws.close();

    ws.onmessage = (evt) => {
      try {
        const d = JSON.parse(evt.data);
        if (d.power_result) {
          handlePowerResult(d);
        } else if (d.config_event === "radio") {
          handleRadioConfig(d.radio, d.persisted);
        } else if (d.tune_event) {
          handleTuneEvent(d);
        } else if (d.amp_notice) {
          // One-line server message, e.g. "OPERATE refused: the amp
          // stayed in STANDBY" (spe/operate_guard.py).
          showNotice(d.amp_notice, d.level === "warning" ? "warning" : "power-ok", 6000);
          if (d.level === "warning") Sound.play("fail");
        } else if (d.heartbeat) {
          // presence heartbeat — no UI surface yet
        } else if (d.op_status) {
          updateUI(d);
        }
      } catch (e) {
        console.error("Parse error:", e);
      }
    };
  }

  function setConnected(ok) {
    document.getElementById("statusDot").classList.toggle("connected", ok);
    document.getElementById("statusText").textContent = ok ? "Connected" : "Disconnected";
  }

  // Expose for inline onclick
  window.sendCmd = function (cmd) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(cmd);
      // A drop to STANDBY right after our own OPERATE key is no alert.
      if (cmd === "oper") lastOwnOperAt = Date.now();
    }
  };

  // --- Keyboard: Shift+O = the Operate button ---
  // Works while this tab is in front; ignored while typing in a field,
  // on key repeat, and within 1 s of the last press (OPERATE is a toggle).
  // Safari on macOS has no Shift+O shortcut of its own.
  let lastKeyOperAt = 0;
  document.addEventListener("keydown", (e) => {
    if (e.code !== "KeyO" || !e.shiftKey || e.metaKey || e.ctrlKey || e.altKey) return;
    const t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|SELECT|TEXTAREA)$/.test(t.tagName))) return;
    e.preventDefault();
    if (e.repeat || Date.now() - lastKeyOperAt < 1000) return;
    lastKeyOperAt = Date.now();
    window.sendCmd("oper");
    const btn = document.getElementById("btnOper");
    if (btn) {
      btn.classList.add("key-flash");
      setTimeout(() => btn.classList.remove("key-flash"), 250);
    }
  });

  // Power on/off with confirmation and busy state
  window.sendPower = function (cmd) {
    const label = cmd === "power_on" ? "POWER ON" : "POWER OFF";
    if (!confirm(`Are you sure you want to ${label} the amplifier?`)) return;

    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(cmd);
      // Set busy state on both buttons
      document.getElementById("btnPowerOn").classList.add("busy");
      document.getElementById("btnPowerOff").classList.add("busy");
      // Auto-clear busy after 5s safety timeout
      setTimeout(clearPowerBusy, 5000);
    }
  };

  function clearPowerBusy() {
    document.getElementById("btnPowerOn").classList.remove("busy");
    document.getElementById("btnPowerOff").classList.remove("busy");
  }

  // Live °C/°F toggle. Sends a "set_temp_unit:F" or "set_temp_unit:C"
  // text command; the server flips the in-memory unit, persists it back
  // to config.yaml, and rebroadcasts state to all clients.
  document.addEventListener("DOMContentLoaded", () => {
    const toggle = document.getElementById("unitToggle");
    if (!toggle) return;
    toggle.addEventListener("click", () => {
      const next = toggle.dataset.next || "F";
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(`set_temp_unit:${next}`);
      }
    });
  });

  function handlePowerResult(d) {
    clearPowerBusy();
    const action = d.power_result === "power_on" ? "POWER ON" : "POWER OFF";
    if (d.status === "ok") {
      showNotice(`${action} command sent successfully`, "power-ok", 4000);
    } else {
      showNotice(`${action} failed — check serial connection`, "error", 4000);
    }
  }

  // --- Alert bar ---
  // Order: a live alarm (STATUS) always shows; then a held notice (power
  // result, amp_notice) for its few seconds; then a live warning; then the
  // latest alarm / trip event (alarm_event, kept by the server) for 30 min.
  let lastState = null;
  let alertHoldUntil = 0;
  const EVENT_SHOW_MS = 30 * 60 * 1000;

  function setAlert(cls, text) {
    const bar = document.getElementById("alertBar");
    bar.className = `alert-bar ${cls}`;
    bar.textContent = text;
  }

  function showNotice(text, cls, ms) {
    const d = lastState || {};
    if (!(d.error && d.error.trim())) setAlert(cls, text);
    alertHoldUntil = Date.now() + ms;
    setTimeout(renderAlert, ms + 50);
  }

  function eventText(ev) {
    const when = new Date(ev.at * 1000).toLocaleTimeString([], { hour12: false });
    const what = [ev.alarm, ev.message].filter(Boolean).join(" — ");
    return `Last ${ev.kind} at ${when}: ${what || "amp left OPERATE"}`;
  }

  function renderAlert() {
    const d = lastState || {};
    const ev = d.alarm_event;
    if (d.error && d.error.trim()) {
      setAlert("error", d.error);
    } else if (Date.now() < alertHoldUntil) {
      // keep the notice
    } else if (d.warnings && d.warnings.trim()) {
      setAlert("warning", d.warnings);
    } else if (ev && Date.now() - ev.at * 1000 < EVENT_SHOW_MS) {
      setAlert("event", eventText(ev));
    } else {
      setAlert("clear", "");
    }
  }

  // --- SWR text ---
  // SWR arrives as text: " 1.25", " 0.00" in RX, and " inf " from 31 up
  // (found by danweecc/SPE-dash). parseFloat(" inf ") is NaN, which used
  // to draw as a green 1.0.
  function swrValue(s) {
    const t = String(s == null ? "" : s).trim().toLowerCase();
    if (t.startsWith("inf")) return Infinity;
    const v = parseFloat(t);
    return isNaN(v) ? 0 : v;
  }
  function swrText(s) {
    return swrValue(s) === Infinity ? "∞" : String(s == null ? "" : s).trim();
  }

  // --- Sound alerts (off until switched on; saved in this browser) ---
  // Short Web Audio tones, no sound files. A browser plays audio only
  // after a click or key on the page, so switching Sound on is that
  // click; a page reloaded with Sound on arms itself on the first click
  // or key anywhere. A phone may stop them while its screen is locked.
  const Sound = (() => {
    let ctx = null;
    let on = false;
    try { on = localStorage.getItem("spe.sound") === "on"; } catch (e) { /* private mode */ }
    // [Hz, start s, length s, wave]
    const PATTERNS = {
      done:    [[660, 0, 0.12], [990, 0.15, 0.2]],
      fail:    [[440, 0, 0.15], [330, 0.2, 0.3]],
      standby: [[880, 0, 0.12], [660, 0.16, 0.12], [440, 0.32, 0.3]],
      alarm:   [[1000, 0, 0.12, "square"], [1000, 0.22, 0.12, "square"],
                [1000, 0.44, 0.12, "square"]],
      warning: [[740, 0, 0.18, "triangle"]],
      swr:     [[1320, 0, 0.08, "square"], [1320, 0.13, 0.08, "square"]],
    };

    function context() {
      if (!ctx) {
        const AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) return null;
        ctx = new AC();
      }
      if (ctx.state === "suspended") ctx.resume().then(render, () => {});
      return ctx;
    }

    function tone(c, freq, at, len, wave) {
      const osc = c.createOscillator();
      const gain = c.createGain();
      osc.type = wave || "sine";
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, at);
      gain.gain.exponentialRampToValueAtTime(0.2, at + 0.01);
      gain.gain.exponentialRampToValueAtTime(0.0001, at + len);
      osc.connect(gain).connect(c.destination);
      osc.start(at);
      osc.stop(at + len + 0.02);
    }

    function play(name) {
      if (!on || !PATTERNS[name]) return;
      const c = context();
      if (!c || c.state !== "running") return;
      const t0 = c.currentTime + 0.02;
      for (const [f, start, len, wave] of PATTERNS[name]) tone(c, f, t0 + start, len, wave);
    }

    function render() {
      const el = document.getElementById("soundToggle");
      if (!el) return;
      const armed = ctx && ctx.state === "running";
      el.textContent = !on ? "Sound off" : armed ? "Sound on" : "Sound on (click the page)";
      el.classList.toggle("on", on);
      el.title = on
        ? "Sound alerts: high SWR in TX, a drop to STANDBY, alarms and warnings, a finished tune. Click to turn off."
        : "Click to turn on sound alerts (high SWR in TX, a drop to STANDBY, alarms and warnings, a finished tune).";
    }

    function toggle() {
      on = !on;
      try { localStorage.setItem("spe.sound", on ? "on" : "off"); } catch (e) { /* private mode */ }
      if (on) {
        context();
        setTimeout(() => play("done"), 60);    // so you hear it works
      }
      render();
    }

    function arm() {
      if (on && (!ctx || ctx.state !== "running")) {
        context();
        setTimeout(render, 100);
      }
    }
    document.addEventListener("pointerdown", arm, { passive: true });
    document.addEventListener("keydown", arm);
    document.addEventListener("DOMContentLoaded", () => {
      const el = document.getElementById("soundToggle");
      if (el) el.addEventListener("click", toggle);
      render();
    });
    return { play };
  })();

  // What the alerts compare against. The first state after the page
  // loads only sets the baseline, so a reload doesn't replay old alerts.
  const SWR_ALERT = 2.0;               // SWR at or above this in TX
  const QUIET_WARNINGS = ["POWER SWITCH HELD BY REMOTE"];  // shown, no sound
  let lastOwnOperAt = 0;
  let lastSwrAlertAt = 0;
  const warningSoundAt = {};
  // The orchestrator's tune / sweep, from tune_event: no "tune finished"
  // from the TUNE LED while it runs (its own end events sound instead).
  let orchSweep = false;
  let orchBusyUntil = 0;

  function soundAlerts(prev, d) {
    if (!prev) return;
    const now = Date.now();
    if (d.error && d.error.trim() && d.error !== prev.error) {
      Sound.play("alarm");
    } else if (d.warnings && d.warnings.trim() && d.warnings !== prev.warnings
               && !QUIET_WARNINGS.includes(d.warnings.trim())
               && now - (warningSoundAt[d.warnings] || 0) > 10000) {
      warningSoundAt[d.warnings] = now;
      Sound.play("warning");
    }
    if (d.tx_status === "TX" && swrValue(d.swr) >= SWR_ALERT
        && now - lastSwrAlertAt > 3000) {
      lastSwrAlertAt = now;
      Sound.play("swr");
    }
    const orchBusy = orchSweep || now < orchBusyUntil;
    if (prev.op_status === "Oper" && d.op_status === "Stby"
        && !orchBusy && now - lastOwnOperAt > 5000) {
      Sound.play("standby");
    }
    if (prev.tune_active && !d.tune_active && !orchBusy) {
      Sound.play("done");
    }
  }

  // --- Model + power-level scaling ---
  // MODELS holds the per-model bits that don't depend on the selected
  // power level: display name and whether to surface the 2K-FA extra
  // temp readings (lower heatsink + combiner).
  const MODELS = {
    "13K": { name: "SPE 1.3K-FA", extraTemps: false },
    "15K": { name: "SPE 1.5K-FA", extraTemps: false },
    "15T": { name: "SPE 1.5K-FA Taurus", extraTemps: false },
    "20K": { name: "SPE 2K-FA",   extraTemps: true  },
  };
  const MODEL_DEFAULT = { name: "SPE Expert", extraTemps: false };

  // Power-bar full-scale + tick labels per (model, p_level). p_level is
  // L/M/H from the amp; values come from the SPE manuals for each model.
  const LEVELS = {
    "13K": {
      L: { maxW: 500,  ticks: ["0","100","200","300","400","450","500"] },
      M: { maxW: 800,  ticks: ["0","200","400","500","600","700","800"] },
      H: { maxW: 1300, ticks: ["0","250","500","750","1.0k","1.2k","1.3k"] },
    },
    "15K": {
      L: { maxW: 500,  ticks: ["0","100","200","300","400","450","500"] },
      M: { maxW: 1000, ticks: ["0","200","400","500","600","800","1.0k"] },
      H: { maxW: 1500, ticks: ["0","250","500","750","1.0k","1.3k","1.5k"] },
    },
    "20K": {
      L: { maxW: 700,  ticks: ["0","150","300","400","500","600","700"] },
      M: { maxW: 1400, ticks: ["0","250","500","750","1.0k","1.2k","1.4k"] },
      H: { maxW: 2000, ticks: ["0","400","800","1.0k","1.3k","1.6k","2.0k"] },
    },
  };
  LEVELS["15T"] = LEVELS["15K"];       // Taurus: the 1.5K-FA's power levels
  // Fallback scale when neither model nor level has been heard from yet.
  const SCALE_DEFAULT = { maxW: 1500, ticks: ["0","250","500","750","1.0k","1.3k","1.5k"] };

  let currentModelKey = "";
  let currentLevelKey = "";
  let currentModel = MODEL_DEFAULT;
  let currentScale = SCALE_DEFAULT;

  function applyModel(modelCode) {
    if (modelCode === currentModelKey) return;
    currentModelKey = modelCode;
    currentModel = MODELS[modelCode] || MODEL_DEFAULT;

    document.getElementById("modelLabel").textContent = currentModel.name;

    const extraEl = document.getElementById("extraTemps");
    if (extraEl) extraEl.style.display = currentModel.extraTemps ? "" : "none";

    // Scale depends on (model, level); reapply with the current level
    // because the model just changed underneath it.
    applyScale(currentLevelKey, true);
  }

  // Pick the power-bar scale for the current (model, level). p_level is
  // L/M/H once parsed; the dataclass default of "0" means we haven't seen
  // a real frame yet, so fall back to H for the current model. forceRebuild
  // is used by applyModel to redraw ticks when only the model changed.
  function applyScale(levelCode, forceRebuild) {
    const sameLevel = levelCode === currentLevelKey;
    currentLevelKey = levelCode || "";
    const levelTable = LEVELS[currentModelKey];
    const next = (levelTable && levelTable[currentLevelKey])
              || (levelTable && levelTable.H)
              || SCALE_DEFAULT;
    if (next === currentScale && sameLevel && !forceRebuild) return;
    currentScale = next;

    const ticksEl = document.getElementById("powerTicks");
    if (ticksEl) {
      ticksEl.innerHTML = currentScale.ticks.map(t => `<span>${t}</span>`).join("");
    }
  }

  // --- UI Update ---
  function updateUI(d) {
    // Model auto-detection (header + extra temps); scale is applied
    // separately so it can react to the user changing the L/M/H level
    // on the amp's front panel without the model itself changing.
    if (d.model_id !== undefined) applyModel(d.model_id || "");
    if (d.p_level !== undefined) applyScale(d.p_level || "");

    // Power
    const pOut = parseInt(d.p_out, 10) || 0;
    document.getElementById("powerValue").textContent = pOut;
    const pct = Math.min((pOut / currentScale.maxW) * 100, 100);
    document.getElementById("powerBar").style.width = pct + "%";

    // SWR (0.00 in RX; ∞ from 31 up)
    const swr = swrValue(d.swr);
    document.getElementById("swrDisplay").textContent = `SWR: 1:${swrText(d.swr)}`;
    document.getElementById("valSWR").textContent = `1:${swrText(d.swr)}`;

    // Drain, temp, voltage. The server stamps temperature_unit ("C"/"F")
    // onto every state. STATUS doesn't carry it: with the setting on auto
    // (temperature_unit_auto) the server reads it off the amp's home
    // screen; otherwise it is fixed in config.yaml (or by the link below,
    // which writes back to config.yaml).
    const unit = d.temperature_unit === "F" ? "F" : "C";
    document.getElementById("valDrain").textContent = d.drain;
    document.getElementById("valTemp").innerHTML = `${d.pa_temp}&deg;${unit}`;
    document.getElementById("valVolt").textContent = d.voltage;

    // The unit link shows the setting a click switches to: auto → °C →
    // °F → auto. Stash it on the element for the click handler.
    const toggle = document.getElementById("unitToggle");
    if (toggle) {
      const mode = d.temperature_unit_auto ? "auto" : unit;
      const next = { auto: "C", C: "F", F: "auto" }[mode];
      toggle.textContent = next === "auto" ? "→ auto" : `→ °${next}`;
      toggle.dataset.next = next;
      toggle.title = (mode === "auto"
        ? `Unit follows the amp's display (°${unit} now).`
        : `Unit fixed to °${unit}.`)
        + ` Click for ${next === "auto" ? "auto (follow the amp)" : "°" + next + " fixed"}.`;
    }

    // 2K-FA extra temps (only rendered if applyModel revealed the row)
    if (currentModel.extraTemps) {
      const lwr = document.getElementById("valTempLower");
      const cmb = document.getElementById("valTempCombiner");
      if (lwr && d.pa_temp_lower !== undefined) lwr.textContent = d.pa_temp_lower;
      if (cmb && d.pa_temp_combiner !== undefined) cmb.textContent = d.pa_temp_combiner;
      // Update the °C / °F suffix on both extra-temp chips.
      document.querySelectorAll(".tempUnitSuffix").forEach(el => el.textContent = unit);
    }

    // Info chips
    const txEl = document.getElementById("txStatus");
    const chipTX = document.getElementById("chipTX");
    txEl.textContent = d.tx_status;
    chipTX.classList.toggle("tx-on", d.tx_status === "TX");
    chipTX.classList.toggle("rx-on", d.tx_status === "RX");

    document.getElementById("bandDisplay").textContent = d.band;
    autoSelectBand(d.band);
    document.getElementById("antDisplay").textContent = d.tx_antenna;
    document.getElementById("inputDisplay").textContent = d.input;
    document.getElementById("levelDisplay").textContent = d.p_level;

    // Operate button highlight
    document.getElementById("btnOper").classList.toggle("active", d.op_status === "Oper");

    // Alerts: the bar, then the sounds (against the previous state)
    const prev = lastState;
    lastState = d;
    renderAlert();
    soundAlerts(prev, d);

    // Draw gauges (∞ pins the SWR needle at full scale)
    drawGauge("gaugeSWR", swr > 0 ? swr : 1, 1, 3.5, swrColors);
    drawGauge("gaugeDrain", parseFloat(d.drain) || 0, 0, 60, drainColors);
    // Scale the temperature gauge by unit. 80°C ≈ 176°F so the Fahrenheit
    // dial gets a 0–180 range; warning thresholds in tempColors are
    // proportional, so they convert automatically.
    const tempMax = unit === "F" ? 180 : 80;
    drawGauge("gaugeTemp", parseFloat(d.pa_temp) || 0, 0, tempMax, tempColors);
    drawGauge("gaugeVolt", parseFloat(d.voltage) || 0, 40, 60, voltColors);
  }

  // --- Gauge Drawing ---
  const swrColors = [
    [0, "#4caf50"], [0.4, "#4caf50"], [0.6, "#ff9800"], [0.8, "#f44336"], [1, "#f44336"]
  ];
  const drainColors = [
    [0, "#00bcd4"], [0.7, "#00bcd4"], [0.85, "#ff9800"], [1, "#f44336"]
  ];
  const tempColors = [
    [0, "#00bcd4"], [0.5, "#4caf50"], [0.75, "#ff9800"], [1, "#f44336"]
  ];
  const voltColors = [
    [0, "#f44336"], [0.2, "#ff9800"], [0.3, "#4caf50"], [0.7, "#4caf50"], [0.85, "#ff9800"], [1, "#f44336"]
  ];

  function drawGauge(canvasId, value, min, max, colorStops) {
    const canvas = document.getElementById(canvasId);
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;
    const cx = w / 2;
    const cy = h - 5;
    const r = Math.min(cx, cy) - 8;

    ctx.clearRect(0, 0, w, h);

    const startAngle = Math.PI;
    const endAngle = 2 * Math.PI;
    const range = max - min;
    const norm = Math.max(0, Math.min(1, (value - min) / range));
    const valueAngle = startAngle + norm * Math.PI;

    // Background arc
    ctx.beginPath();
    ctx.arc(cx, cy, r, startAngle, endAngle);
    ctx.lineWidth = 10;
    ctx.strokeStyle = "#1a1a2e";
    ctx.stroke();

    // Colored arc
    const grad = ctx.createLinearGradient(cx - r, cy, cx + r, cy);
    for (const [stop, color] of colorStops) {
      grad.addColorStop(stop, color);
    }
    ctx.beginPath();
    ctx.arc(cx, cy, r, startAngle, valueAngle);
    ctx.lineWidth = 10;
    ctx.lineCap = "round";
    ctx.strokeStyle = grad;
    ctx.stroke();

    // Needle
    const nx = cx + (r - 5) * Math.cos(valueAngle);
    const ny = cy + (r - 5) * Math.sin(valueAngle);
    ctx.beginPath();
    ctx.moveTo(cx, cy);
    ctx.lineTo(nx, ny);
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#e0e0e0";
    ctx.stroke();

    // Center dot
    ctx.beginPath();
    ctx.arc(cx, cy, 3, 0, 2 * Math.PI);
    ctx.fillStyle = "#e0e0e0";
    ctx.fill();
  }

  // ─────────────────────────────────────────────────────────────
  //  ATU band sweep — panel state + tune_event handling
  // ─────────────────────────────────────────────────────────────
  //
  // Sends `tune_band:<band>` and `tune_stop` over WS; reacts to the
  // server's `tune_event` JSON broadcasts to drive the panel UI.
  // Phases the server emits (see spe/tune_orchestrator.py PHASES):
  //   STARTED PREFLIGHT_OK STBY_SET OPER_WAIT OPER_RESTORED VFO_SAVED FREQ_SET
  //   TUNE_SENT LED_ON CARRIER_ON LED_OFF TUNE_CHECKED TUNE_FAILED
  //   TUNE_RETRY SUBBAND_FAILED CARRIER_OFF VFO_RESTORED
  //   SUCCESS FAIL ABORT
  //   BAND_CHECKED SWEEP_STARTED SWEEP_STEP SWEEP_DONE
  //
  // Terminal phases that release the Start button: SUCCESS FAIL
  // ABORT SWEEP_DONE.

  const SWEEP_BANDS = ["160m", "80m", "60m", "40m", "30m",
                       "20m", "17m", "15m", "12m", "10m", "6m"];
  let selectedBand = "20m";
  let isSweeping = false;

  function renderBandButtons() {
    const wrap = document.getElementById("sweepBands");
    if (!wrap) return;
    wrap.innerHTML = "";
    SWEEP_BANDS.forEach((band) => {
      const b = document.createElement("button");
      b.textContent = band;
      b.dataset.band = band;
      if (band === selectedBand) b.classList.add("selected");
      b.onclick = () => {
        if (isSweeping) return;
        selectedBand = band;
        wrap.querySelectorAll("button").forEach((x) =>
          x.classList.toggle("selected", x.dataset.band === band)
        );
        document.getElementById("btnSweepStart").disabled = !ws ||
          ws.readyState !== WebSocket.OPEN;
      };
      wrap.appendChild(b);
    });
    document.getElementById("btnSweepStart").disabled = !ws ||
      ws.readyState !== WebSocket.OPEN;
  }

  // The band picker follows the radio: the amp's band tracks the
  // radio's freq via CAT, so every state update pre-selects that band.
  // A manual click still works (the server only trusts it when the
  // radio's band can't be read — otherwise the radio rules anyway),
  // but the next band change re-follows.
  function autoSelectBand(band) {
    const key = String(band || "").toLowerCase();
    if (isSweeping || !SWEEP_BANDS.includes(key) || key === selectedBand) {
      return;
    }
    selectedBand = key;
    const wrap = document.getElementById("sweepBands");
    if (wrap) {
      wrap.querySelectorAll("button").forEach((x) =>
        x.classList.toggle("selected", x.dataset.band === key)
      );
    }
  }

  // Radio connection is on-demand: opening the Sweep menu pre-warms it,
  // closing it (while idle) drops it. The server also connects lazily at
  // tune start and disconnects when the cycle is over, so this is purely
  // a head-start, not a hard requirement.
  function radioConnect() {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send("radio_connect");
  }
  function radioDisconnect() {
    // Never drop the radio mid-sweep; the server ignores this while a
    // cycle is running, but guard here too to avoid the needless message.
    if (!isSweeping && ws && ws.readyState === WebSocket.OPEN) {
      ws.send("radio_disconnect");
    }
  }

  // ---- Radio settings panel (client-selected radio) -----------------
  // The server sends {config_event:"radio", persisted:<bool>,
  // radio:{kind, flex:{}, tci:{}}} on connect and after any change; we
  // mirror it into the form. Applying sends set_radio_config:<json>, which
  // the server validates, applies live, and persists. persisted:false means
  // the switch took but config.yaml couldn't be written — say so, because
  // the change reverts on the next restart.
  function val(id) { const el = document.getElementById(id); return el ? el.value : ""; }
  function setVal(id, v) { const el = document.getElementById(id); if (el && v !== undefined && v !== null) el.value = v; }

  function showRadioFields(kind) {
    const flex = document.getElementById("flexFields");
    const tci = document.getElementById("tciFields");
    if (flex) flex.hidden = kind !== "flex";
    if (tci) tci.hidden = kind !== "tci";
  }

  function handleRadioConfig(radio, persisted) {
    const note = document.getElementById("radioPersistNote");
    if (note) note.hidden = persisted !== false;
    if (!radio) return;
    setVal("radioKind", radio.kind);
    const f = radio.flex || {}, t = radio.tci || {};
    setVal("flexHost", f.host); setVal("flexPort", f.port);
    setVal("flexSlice", f.slice_rx); setVal("flexPower", f.tune_power_watts);
    setVal("tciHost", t.host); setVal("tciPort", t.port);
    setVal("tciTrx", t.trx); setVal("tciMode", t.mode); setVal("tciDrive", t.tune_drive);
    showRadioFields(radio.kind);
  }

  window.onRadioKindChange = function () { showRadioFields(val("radioKind")); };

  window.toggleRadioPanel = function () {
    const panel = document.getElementById("radioPanel");
    if (!panel) return;
    panel.hidden = !panel.hidden;
    if (!panel.hidden && ws && ws.readyState === WebSocket.OPEN) ws.send("get_config");
  };

  window.applyRadioConfig = function () {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    const kind = val("radioKind");
    const payload = { kind };
    if (kind === "flex") {
      payload.flex = {
        host: val("flexHost"), port: Number(val("flexPort")) || 4992,
        slice_rx: Number(val("flexSlice")) || 0,
        tune_power_watts: Number(val("flexPower")) || 10,
      };
    } else if (kind === "tci") {
      payload.tci = {
        host: val("tciHost"), port: Number(val("tciPort")) || 50001,
        trx: Number(val("tciTrx")) || 0, mode: val("tciMode") || "CW",
        tune_drive: Number(val("tciDrive")) || 0,
      };
    }
    ws.send("set_radio_config:" + JSON.stringify(payload));
  };

  window.toggleSweepPanel = function () {
    const panel = document.getElementById("sweepPanel");
    if (!panel) return;
    panel.hidden = !panel.hidden;
    if (!panel.hidden) {
      renderBandButtons();
      radioConnect();
    } else {
      radioDisconnect();
    }
  };

  window.startSelectedSweep = function () {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (isSweeping) return;
    if (!confirm(
      `Start ATU sweep on ${selectedBand}? ` +
      `Select the antenna on the amp first. The radio's current ` +
      `band rules the sweep, and STBY/OPERATE is handled ` +
      `automatically.`
    )) return;
    isSweeping = true;
    setSweepUI({ phase: "STARTED", message: `${selectedBand} requested` });
    ws.send(`tune_band:${selectedBand}`);
  };

  function setSweepUI(state) {
    const wrap = document.getElementById("sweepStatus");
    const phaseEl = document.getElementById("sweepPhase");
    const msgEl = document.getElementById("sweepMessage");
    const startBtn = document.getElementById("btnSweepStart");
    const stopBtn = document.getElementById("btnSweepStop");
    if (!wrap) return;

    const phase = state.phase || "";
    phaseEl.textContent = phase.replace(/_/g, " ") || "Ready";
    msgEl.textContent = state.message || "";

    const terminal = ["SUCCESS", "FAIL", "ABORT", "SWEEP_DONE"]
      .includes(phase);
    const failure = phase === "FAIL" || phase === "ABORT";
    const success = phase === "SUCCESS" || phase === "SWEEP_DONE";

    wrap.classList.remove("running", "success", "fail");
    if (terminal) {
      if (failure) wrap.classList.add("fail");
      else if (success) wrap.classList.add("success");
      isSweeping = false;
    } else if (phase) {
      wrap.classList.add("running");
    }

    startBtn.disabled = isSweeping || !ws || ws.readyState !== WebSocket.OPEN;
    stopBtn.disabled = !isSweeping;

    // Disable band buttons while running
    document.querySelectorAll("#sweepBands button").forEach((b) => {
      b.disabled = isSweeping;
    });
  }

  function handleTuneEvent(d) {
    const phase = d.tune_event;
    const message = d.tune_message || "";

    // Radio connection-lifecycle events. Show pre-tune feedback
    // (connecting / connected / error) but never flip sweeping state or
    // clobber a finished sweep's terminal status with the housekeeping
    // RADIO_DISCONNECTED that follows it. RADIO_CONFIG_UPDATED is handled
    // via the config_event message, so ignore it here. (FLEX_ kept for
    // tolerance with an older server.)
    if (phase && (phase.indexOf("RADIO_") === 0 || phase.indexOf("FLEX_") === 0)) {
      if (phase === "RADIO_CONFIG_UPDATED") return;
      if (phase !== "RADIO_DISCONNECTED" && phase !== "FLEX_DISCONNECTED") {
        setSweepUI({ phase, message });
      }
      return;
    }

    if (phase === "STARTED" || phase === "SWEEP_STARTED") {
      isSweeping = true;
    }
    // Sounds: the end of a single tune or of a whole sweep (a sweep sends
    // SUCCESS after every sub-band; only SWEEP_DONE / FAIL / ABORT end it).
    if (phase === "SWEEP_STARTED") orchSweep = true;
    if (phase === "STARTED" || phase === "SWEEP_STARTED") orchBusyUntil = Infinity;
    const ended = phase === "SWEEP_DONE" || phase === "FAIL" || phase === "ABORT"
      || (phase === "SUCCESS" && !orchSweep);
    if (ended) {
      Sound.play(phase === "FAIL" || phase === "ABORT" ? "fail" : "done");
      orchSweep = false;
      orchBusyUntil = Date.now() + 3000;   // the LED-off state may still follow
    }

    setSweepUI({ phase, message });

    // Progress bar from SWEEP_STEP "N/M: freq MHz" messages
    if (phase === "SWEEP_STEP") {
      const m = message.match(/^(\d+)\s*\/\s*(\d+)/);
      if (m) {
        const pct = (parseInt(m[1], 10) - 1) / parseInt(m[2], 10) * 100;
        const wrap = document.getElementById("sweepProgressWrap");
        const bar = document.getElementById("sweepProgressBar");
        if (wrap && bar) {
          wrap.hidden = false;
          bar.style.width = pct + "%";
        }
      }
    } else if (phase === "SWEEP_DONE") {
      const bar = document.getElementById("sweepProgressBar");
      if (bar) bar.style.width = "100%";
    }
  }

  // Render band buttons once on first page load so reopening the
  // panel is instant.
  document.addEventListener("DOMContentLoaded", renderBandButtons);

  // --- New-release banner ---
  // The server asks GitHub for the latest release on its own thread
  // (shortly after start, then daily) and caches the answer; this only
  // reads that cache from /api/update, so it never calls GitHub itself.
  // Built with textContent / createElement — no release text is ever
  // interpreted as HTML.
  function checkUpdateStatus() {
    fetch("/api/update", { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then(renderUpdateBanner)
      .catch(() => {});
  }

  function renderUpdateBanner(u) {
    const el = document.getElementById("updateBanner");
    if (!el) return;
    el.textContent = "";
    if (!u || !u.update_available || !u.latest) {
      el.hidden = true;
      return;
    }
    el.append(`spe-remote ${u.latest} is available (running ${u.current}) — `);
    const link = document.createElement("a");
    link.href = u.html_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = "release notes";
    el.append(link);
    if (u.update_command) {
      el.append(". Update: in the spe-remote folder run ");
      const cmd = document.createElement("code");
      cmd.textContent = u.update_command;
      el.append(cmd);
    }
    el.hidden = false;
  }

  // The first server-side check lands ~60 s after the server starts, so
  // re-read the cache now and then rather than only at page load.
  setInterval(checkUpdateStatus, 10 * 60 * 1000);

  // --- Init ---
  connect();
})();
