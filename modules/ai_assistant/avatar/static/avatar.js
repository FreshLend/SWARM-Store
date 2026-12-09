(function () {
  "use strict";

  const params = new URLSearchParams(location.search);
  const isWindow = params.get("window") === "1";
  if (isWindow) document.body.classList.add("window-mode");

  const canvas = document.getElementById("stage");
  const statusEl = document.getElementById("status");
  const subsBox = document.getElementById("subtitles");
  const subsText = document.getElementById("subtitle-text");
  const styleLink = document.getElementById("sub-style");
  const closeBtn = document.getElementById("close-btn");

  let app = null;
  let model = null;
  let internalModel = null;
  let modelUrl = null;
  let loadToken = 0;
  let expressions = new Map();
  let activeEmotions = new Map();
  let transform = { x: 0, y: 0, zoom: 1 };
  let subtitlesEnabled = true;
  let subtitleTimer = null;
  let statusTimer = null;
  let currentLine = null;
  let mouth = 0;
  let wheelZoom = 1;
  let ws = null;
  let pingTimer = null;
  let reconnectTimer = null;
  let drag = null;
  let pendingMove = { dx: 0, dy: 0 };
  let pendingResize = { dx: 0, dy: 0, edge: "" };
  let moveRaf = 0;
  let resizeRaf = 0;

  styleLink.dataset.base = styleLink.getAttribute("href") || "/subs/default/style.css";

  function setStatus(text, autoHide) {
    if (!statusEl) return;
    statusEl.textContent = text;
    statusEl.classList.remove("hidden");
    if (statusTimer) {
      clearTimeout(statusTimer);
      statusTimer = null;
    }
    if (autoHide) {
      statusTimer = setTimeout(function () {
        statusEl.classList.add("hidden");
      }, autoHide);
    }
  }

  function send(payload) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    try {
      ws.send(JSON.stringify(payload));
    } catch (err) {}
  }

  function sendWindow(action, extra) {
    const payload = Object.assign({ type: "window", action: action }, extra || {});
    send(payload);
  }

  function connectWS() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    const proto = location.protocol === "https:" ? "wss" : "ws";
    try {
      ws = new WebSocket(proto + "://" + location.host + "/ws");
    } catch (err) {
      scheduleReconnect();
      return;
    }
    ws.onopen = function () {
      if (pingTimer) clearInterval(pingTimer);
      pingTimer = setInterval(function () {
        send({ type: "ping" });
      }, 20000);
      if (statusEl && statusEl.textContent.indexOf("WebSocket") >= 0) {
        setStatus("Reconnected", 1200);
      }
    };
    ws.onmessage = function (event) {
      let msg = null;
      try {
        msg = JSON.parse(event.data);
      } catch (err) {
        return;
      }
      if (msg && typeof msg === "object") handleMessage(msg);
    };
    ws.onclose = function () {
      if (pingTimer) {
        clearInterval(pingTimer);
        pingTimer = null;
      }
      setStatus("WebSocket disconnected. Reconnecting...", 0);
      scheduleReconnect();
    };
    ws.onerror = function () {};
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    reconnectTimer = setTimeout(function () {
      reconnectTimer = null;
      connectWS();
    }, 1200);
  }

  function handleMessage(msg) {
    switch (msg.type) {
      case "state":
        applyState(msg.state);
        break;
      case "model":
        applyState(Object.assign({}, msg.state || {}, { model: msg.model || null }));
        break;
      case "transform":
        if (msg.transform) {
          transform = Object.assign({}, transform, msg.transform);
          applyTransform();
        }
        break;
      case "subtitles":
        if (msg.subtitles) applySubtitles(msg.subtitles);
        break;
      case "speak":
        onSpeak(msg);
        break;
      case "line_end":
        onLineEnd(msg);
        break;
      case "stopped":
        onStopped();
        break;
      case "subtitle_preview":
        showSubtitle(msg.text || "", Number(msg.duration || 4));
        break;
      case "emote_preview":
        activateEmotes(msg.emotes || [], msg.line_id || "preview");
        break;
      case "error":
        setStatus(String(msg.error || "Avatar error"), 0);
        break;
      default:
        break;
    }
  }

  async function applyState(state) {
    if (!state || state.error) {
      if (state && state.error) setStatus(String(state.error), 0);
      return;
    }
    if (state.subtitles) applySubtitles(state.subtitles);
    if (state.transform) {
      transform = Object.assign({}, transform, state.transform);
      applyTransform();
    }
    if (state.model && state.model.url) {
      if (state.model.url !== modelUrl) {
        await loadModel(state.model);
      } else {
        applyTransform();
      }
    } else {
      clearModel();
      setStatus("Live2D model is not installed", 0);
    }
  }

  function clearModel() {
    currentLine = null;
    mouth = 0;
    hideSubtitle();
    clearAllEmotions();
    expressions = new Map();
    activeEmotions.clear();
    if (model) {
      try { app.stage.removeChild(model); } catch (err) {}
      try { model.destroy(); } catch (err) {}
    }
    model = null;
    internalModel = null;
    modelUrl = null;
    if (app) app.stage.removeChildren();
  }

  function applySubtitles(sub) {
    subtitlesEnabled = !!sub.enabled;
    if (sub.url) {
      const base = styleLink.dataset.base;
      if (base !== sub.url) {
        styleLink.dataset.base = sub.url;
        styleLink.href = sub.url + "?v=" + Date.now();
      }
    }
    if (!subtitlesEnabled) hideSubtitle();
  }

  function initPixi() {
    app = new PIXI.Application({
      view: canvas,
      autoStart: true,
      resizeTo: window,
      backgroundAlpha: 0,
      antialias: true,
      powerPreference: "high-performance"
    });
    app.renderer.resize(window.innerWidth, window.innerHeight);
  }

  async function loadModel(info) {
    if (!info || !info.url) return;
    const token = ++loadToken;
    modelUrl = info.url;
    setStatus("Loading model...");
    try {
      if (!app) initPixi();
      await loadExpressions(info.expressions || []);
      if (token !== loadToken) return;
      const loaded = await PIXI.live2d.Live2DModel.from(info.url, { autoFocus: false });
      if (token !== loadToken) {
        try { loaded.destroy(); } catch (err) {}
        return;
      }
      if (model) {
        try { app.stage.removeChild(model); } catch (err) {}
        try { model.destroy(); } catch (err) {}
      }
      model = loaded;
      internalModel = model.internalModel;
      model.anchor.set(0.5, 0.5);
      setupHooks();
      app.stage.addChild(model);
      applyTransform();
      setStatus("Ready", 1200);
    } catch (err) {
      console.error(err);
      setStatus("Avatar error: " + (err && err.message ? err.message : err), 0);
    }
  }

  async function loadExpressions(list) {
    expressions = new Map();
    activeEmotions.clear();
    const tasks = list.map(async function (item) {
      try {
        const response = await fetch(item.url, { cache: "no-store" });
        if (!response.ok) return;
        const data = await response.json();
        const name = String(item.name || "").toLowerCase();
        if (name) expressions.set(name, { name: item.name, data: data });
      } catch (err) {}
    });
    await Promise.all(tasks);
  }

  function setupHooks() {
    if (!internalModel || typeof internalModel.on !== "function") return;
    if (typeof internalModel.off === "function") {
      internalModel.off("beforeModelUpdate", beforeModelUpdate);
    }
    internalModel.on("beforeModelUpdate", beforeModelUpdate);
  }

  function parameterIndex(core, id) {
    try {
      if (typeof core.getParameterIndex === "function") {
        const index = core.getParameterIndex(id);
        if (index >= 0) return index;
      }
    } catch (err) {}
    try {
      const ids = core._model && core._model.parameters && core._model.parameters.ids;
      if (ids) return ids.indexOf(id);
    } catch (err) {}
    return -1;
  }

  function getParameter(core, index) {
    try {
      if (typeof core.getParameterValueByIndex === "function") {
        return core.getParameterValueByIndex(index);
      }
    } catch (err) {}
    return 0;
  }

  function setParameter(core, index, value) {
    try {
      if (typeof core.setParameterValueByIndex === "function") {
        core.setParameterValueByIndex(index, value);
      }
    } catch (err) {}
  }

  function beforeModelUpdate() {
    if (!internalModel) return;
    const core = internalModel.coreModel;
    if (!core) return;
    applyEmotions(core);
    applyMouth(core);
  }

  function applyEmotions(core) {
    activeEmotions.forEach(function (entry, key) {
      if (entry.target === 1) {
        entry.weight = Math.min(1, entry.weight + 0.14);
      } else {
        entry.weight = Math.max(0, entry.weight - 0.14);
      }
      if (entry.weight <= 0 && entry.target === 0) {
        activeEmotions.delete(key);
        return;
      }
      if (entry.weight <= 0) return;
      const parameters = entry.data.Parameters || entry.data.parameters;
      if (!Array.isArray(parameters)) return;
      parameters.forEach(function (param) {
        const id = param.Id || param.id;
        if (!id) return;
        const index = parameterIndex(core, id);
        if (index < 0) return;
        const target = param.Value !== undefined ? param.Value : param.value;
        const blend = param.Blend || param.blend || "Add";
        const current = getParameter(core, index);
        let value = current;
        if (blend === "Multiply") {
          value = current * (1 + (target - 1) * entry.weight);
        } else if (blend === "Add") {
          value = current + target * entry.weight;
        } else {
          value = current + (target - current) * entry.weight;
        }
        setParameter(core, index, value);
      });
    });
  }

  function synthMouth(line, elapsed) {
    const seed = line.seed || 1;
    const a = Math.sin(elapsed * 17 + seed * 0.7);
    const b = Math.sin(elapsed * 29 + seed * 1.3);
    return 0.08 + 0.5 * (0.5 + 0.5 * a) * (0.5 + 0.5 * b);
  }

  function applyMouth(core) {
    let target = 0;
    if (currentLine) {
      const elapsed = Date.now() / 1000 - currentLine.startAt;
      if (elapsed >= 0 && elapsed <= currentLine.duration + 0.1) {
        const envelope = currentLine.envelope;
        if (envelope && envelope.length) {
          const index = Math.floor(elapsed * 30);
          target = envelope[Math.max(0, Math.min(envelope.length - 1, index))] || 0;
        } else {
          target = synthMouth(currentLine, elapsed);
        }
      }
    }
    mouth += (target - mouth) * 0.42;
    mouth = Math.max(0, Math.min(1, mouth));
    let index = parameterIndex(core, "ParamMouthOpenY");
    if (index < 0) index = parameterIndex(core, "PARAM_MOUTH_OPEN_Y");
    if (index >= 0) setParameter(core, index, mouth);
  }

  function getRawHeight() {
    if (!model) return 1;
    const sy = Math.abs((model.scale && model.scale.y) || 1) || 1;
    const h = (model.height || 0) / sy;
    if (h > 0) return h;
    if (internalModel) {
      const oh = internalModel.originalHeight || internalModel.height;
      if (typeof oh === "number" && oh > 0) return oh;
    }
    return 1;
  }

  function applyTransform() {
    if (!model) return;
    const zoom = (Number(transform.zoom) || 1) * wheelZoom;
    const base = (window.innerHeight * 0.82) / getRawHeight();
    model.anchor.set(0.5, 0.5);
    model.scale.set(base * zoom);
    model.x = window.innerWidth / 2 + (Number(transform.x) || 0);
    model.y = window.innerHeight / 2 + (Number(transform.y) || 0);
  }

  function hashText(text) {
    let hash = 0;
    for (let i = 0; i < text.length; i += 1) {
      hash = ((hash << 5) - hash + text.charCodeAt(i)) | 0;
    }
    return Math.abs(hash) || 1;
  }

  function onSpeak(msg) {
    const duration = Number(msg.duration || 0);
    const startAt = Number(msg.start_at || Date.now() / 1000);
    currentLine = {
      id: msg.line_id,
      startAt: startAt,
      duration: duration,
      envelope: Array.isArray(msg.envelope) ? msg.envelope : [],
      seed: hashText(String(msg.text || ""))
    };
    if (subtitlesEnabled && msg.text && duration > 0) {
      const elapsed = Math.max(0, Date.now() / 1000 - startAt);
      showSubtitle(String(msg.text), Math.max(0.3, duration - elapsed));
    }
    activateEmotes(msg.emotes || [], msg.line_id);
  }

  function onLineEnd(msg) {
    releaseUntimed(msg.line_id);
    if (currentLine && currentLine.id === msg.line_id) currentLine = null;
  }

  function onStopped() {
    currentLine = null;
    mouth = 0;
    hideSubtitle();
    clearAllEmotions();
  }

  function showSubtitle(text, duration) {
    if (!subtitlesEnabled || !text) {
      hideSubtitle();
      return;
    }
    subsText.textContent = text;
    subsBox.classList.add("visible");
    subsText.classList.remove("enter");
    void subsText.offsetWidth;
    subsText.classList.add("enter");
    if (subtitleTimer) clearTimeout(subtitleTimer);
    subtitleTimer = null;
    if (duration > 0) {
      subtitleTimer = setTimeout(hideSubtitle, duration * 1000);
    }
  }

  function hideSubtitle() {
    if (subtitleTimer) {
      clearTimeout(subtitleTimer);
      subtitleTimer = null;
    }
    subsBox.classList.remove("visible");
    subsText.classList.remove("enter");
    subsText.textContent = "";
  }

  function resolveExpression(name) {
    const key = String(name || "").toLowerCase();
    if (!key) return null;
    if (expressions.has(key)) return expressions.get(key);
    let found = null;
    expressions.forEach(function (value, current) {
      if (!found && current.replace(/[\s_-]+/g, "") === key.replace(/[\s_-]+/g, "")) {
        found = value;
      }
    });
    return found;
  }

  function activateEmotes(list, lineId) {
    list.forEach(function (item) {
      const name = typeof item === "string" ? item : item.name;
      const rawDuration = typeof item === "string" ? null : item.duration;
      activateEmote(name, rawDuration, lineId);
    });
  }

  function activateEmote(name, rawDuration, lineId) {
    const expression = resolveExpression(name);
    if (!expression) {
      console.warn("Emotion not found:", name);
      return;
    }
    const key = expression.name.toLowerCase();
    let entry = activeEmotions.get(key);
    if (entry && entry.timer) {
      clearTimeout(entry.timer);
      entry.timer = null;
    }
    if (!entry) {
      entry = {
        name: expression.name,
        data: expression.data,
        weight: 0,
        target: 1,
        timed: false,
        lineId: lineId,
        timer: null
      };
      activeEmotions.set(key, entry);
    }
    entry.target = 1;
    entry.lineId = lineId;
    const duration = Number(rawDuration);
    entry.timed = Number.isFinite(duration) && duration > 0;
    if (entry.timed) {
      entry.timer = setTimeout(function () {
        entry.target = 0;
        entry.timer = null;
      }, duration * 1000);
    }
  }

  function releaseUntimed(lineId) {
    activeEmotions.forEach(function (entry) {
      if (entry.lineId === lineId && !entry.timed) {
        entry.target = 0;
      }
    });
  }

  function clearAllEmotions() {
    activeEmotions.forEach(function (entry) {
      if (entry.timer) {
        clearTimeout(entry.timer);
        entry.timer = null;
      }
      entry.target = 0;
      entry.timed = false;
    });
  }

  function hitModel(x, y) {
    if (!model) return false;
    try {
      const bounds = model.getBounds();
      return bounds && typeof bounds.contains === "function" && bounds.contains(x, y);
    } catch (err) {
      return false;
    }
  }

  function edgeAt(x, y) {
    const size = 10;
    let edge = "";
    if (y < size) edge += "n";
    else if (y > window.innerHeight - size) edge += "s";
    if (x < size) edge += "w";
    else if (x > window.innerWidth - size) edge += "e";
    return edge;
  }

  function cursorForEdge(edge) {
    if (edge === "n" || edge === "s") return "ns-resize";
    if (edge === "e" || edge === "w") return "ew-resize";
    if (edge === "nw" || edge === "se") return "nwse-resize";
    if (edge === "ne" || edge === "sw") return "nesw-resize";
    return "";
  }

  function updateCursor(event) {
    if (!isWindow || drag) return;
    const edge = edgeAt(event.clientX, event.clientY);
    if (edge) {
      canvas.style.cursor = cursorForEdge(edge);
      return;
    }
    canvas.style.cursor = hitModel(event.clientX, event.clientY) ? "grab" : "default";
  }

  function flushMove() {
    moveRaf = 0;
    const dx = Math.round(pendingMove.dx);
    const dy = Math.round(pendingMove.dy);
    pendingMove = { dx: 0, dy: 0 };
    if (dx || dy) sendWindow("move", { dx: dx, dy: dy });
  }

  function flushResize() {
    resizeRaf = 0;
    const dx = Math.round(pendingResize.dx);
    const dy = Math.round(pendingResize.dy);
    const edge = pendingResize.edge;
    pendingResize = { dx: 0, dy: 0, edge: "" };
    if (edge && (dx || dy)) sendWindow("resize", { edge: edge, dx: dx, dy: dy });
  }

  function onPointerDown(event) {
    if (!isWindow) return;
    const edge = edgeAt(event.clientX, event.clientY);
    if (edge) {
      drag = { type: "resize", edge: edge, x: event.screenX, y: event.screenY };
      canvas.setPointerCapture(event.pointerId);
      canvas.style.cursor = cursorForEdge(edge);
      return;
    }
    if (hitModel(event.clientX, event.clientY)) {
      drag = { type: "move", x: event.screenX, y: event.screenY };
      canvas.setPointerCapture(event.pointerId);
      canvas.style.cursor = "grabbing";
    }
  }

  function onPointerMove(event) {
    if (!isWindow) return;
    if (!drag) {
      updateCursor(event);
      return;
    }
    const dx = event.screenX - drag.x;
    const dy = event.screenY - drag.y;
    drag.x = event.screenX;
    drag.y = event.screenY;
    if (drag.type === "move") {
      pendingMove.dx += dx;
      pendingMove.dy += dy;
      if (!moveRaf) moveRaf = requestAnimationFrame(flushMove);
    } else {
      pendingResize.edge = drag.edge;
      pendingResize.dx += dx;
      pendingResize.dy += dy;
      if (!resizeRaf) resizeRaf = requestAnimationFrame(flushResize);
    }
  }

  function onPointerUp(event) {
    if (drag && canvas.hasPointerCapture(event.pointerId)) {
      canvas.releasePointerCapture(event.pointerId);
    }
    drag = null;
    canvas.style.cursor = "default";
    updateCursor(event);
  }

  if (closeBtn) {
    closeBtn.addEventListener("click", function () {
      sendWindow("close");
    });
  }

  canvas.addEventListener("pointerdown", onPointerDown);
  canvas.addEventListener("pointermove", onPointerMove);
  canvas.addEventListener("pointerup", onPointerUp);
  canvas.addEventListener("pointercancel", onPointerUp);

  window.addEventListener("resize", function () {
    if (app) app.renderer.resize(window.innerWidth, window.innerHeight);
    applyTransform();
  });

  window.addEventListener("wheel", function (event) {
    if (!model) return;
    event.preventDefault();
    const factor = Math.pow(1.0015, -event.deltaY);
    wheelZoom = Math.max(0.05, Math.min(50, wheelZoom * factor));
    applyTransform();
  }, { passive: false });

  connectWS();
})();