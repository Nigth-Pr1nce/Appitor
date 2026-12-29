const SESSION_STORAGE_KEY = "monitorlink.session";
const setup = document.querySelector("#setup");
const viewer = document.querySelector("#viewer");
const form = document.querySelector("#connect-form");
const errorBox = document.querySelector("#error");
const displaySelect = document.querySelector("#display-select");
const stream = document.querySelector("#stream");
const video = document.querySelector("#webrtc-stream");
const screen = document.querySelector(".screen");
const connectionStatus = document.querySelector("#connection-status");

let hostAddress = "";
let sessionToken = "";
let savedCode = "";
let activeDisplayId = "";
let wantsConnected = false;
let inputSocket = null;
let inputReconnectTimer = null;
let inputBackoffMs = 250;
let videoReconnectTimer = null;
let videoBackoffMs = 250;
let sessionVerifyInFlight = false;
let streamAbort = null;
let streamGeneration = 0;
let displayGeneration = 0;
let rtcPeer = null;
let videoFrameCallbackId = null;
let rtcStatsTimer = null;
let activeTransport = "";
let wakeLockSentinel = null;

document.querySelector("#host").value = window.location.origin;
video.hidden = true;
stream.hidden = true;

function saveSessionState() {
  if (!wantsConnected || !hostAddress || !sessionToken) return;
  try {
    localStorage.setItem(
      SESSION_STORAGE_KEY,
      JSON.stringify({
        hostAddress,
        sessionToken,
        displayId: displaySelect.value || activeDisplayId || "1",
        code: savedCode,
      })
    );
  } catch { /* Ignore storage quota errors in private mode. */ }
}

function loadSessionState() {
  try {
    const raw = localStorage.getItem(SESSION_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed.hostAddress === "string" && typeof parsed.sessionToken === "string") {
      return parsed;
    }
  } catch { /* Ignore corrupt storage. */ }
  return null;
}

function clearSessionState() {
  try { localStorage.removeItem(SESSION_STORAGE_KEY); } catch { /* Ignore. */ }
}

async function requestWakeLock() {
  if (!wantsConnected || document.visibilityState !== "visible" || !("wakeLock" in navigator)) return;
  try {
    if (wakeLockSentinel && !wakeLockSentinel.released) return;
    wakeLockSentinel = await navigator.wakeLock.request("screen");
    wakeLockSentinel.addEventListener("release", () => { wakeLockSentinel = null; });
  } catch { /* iPad Safari may deny wake lock in low-power mode. */ }
}

function releaseWakeLock() {
  if (wakeLockSentinel) {
    wakeLockSentinel.release().catch(() => {});
    wakeLockSentinel = null;
  }
}

function fitFrameToScreen() {
  const surface = video.hidden ? stream : video;
  const width = video.hidden ? stream.width : video.videoWidth;
  const height = video.hidden ? stream.height : video.videoHeight;
  const bounds = screen.getBoundingClientRect();
  if (!width || !height || !bounds.width || !bounds.height) return;
  const fit = Math.min(bounds.width / width, bounds.height / height);
  surface.style.width = `${Math.floor(width * fit)}px`;
  surface.style.height = `${Math.floor(height * fit)}px`;
  if (activeTransport) connectionStatus.textContent = `${activeTransport} · кадр ${width}×${height}`;
}

video.addEventListener("loadedmetadata", fitFrameToScreen);
video.addEventListener("resize", fitFrameToScreen);
if (window.ResizeObserver) new ResizeObserver(fitFrameToScreen).observe(screen);
else window.addEventListener("resize", fitFrameToScreen);

function normalizeHost(value) {
  const url = new URL(value.trim());
  if (url.protocol !== "http:" && url.protocol !== "https:") throw new Error("Введите адрес, начинающийся с http://");
  return url.origin;
}

function sendStats(fps, decodeMs, packetLoss = 0) {
  if (inputSocket?.readyState === WebSocket.OPEN) {
    inputSocket.send(JSON.stringify({ type: "stats", fps, decodeMs, packetLoss }));
  }
}

function findBytes(haystack, needle, start = 0) {
  outer: for (let i = start; i <= haystack.length - needle.length; i++) {
    for (let j = 0; j < needle.length; j++) if (haystack[i + j] !== needle[j]) continue outer;
    return i;
  }
  return -1;
}

function appendBytes(a, b) {
  const out = new Uint8Array(a.length + b.length);
  out.set(a);
  out.set(b, a.length);
  return out;
}

function populateDisplays(displays, preferredId = "", targetWidth = 0, targetHeight = 0) {
  displaySelect.replaceChildren(...displays.map((item, index) => {
    const option = document.createElement("option");
    option.value = String(item.id);
    option.textContent = `${item.isVirtual ? "Виртуальный экран" : `Экран ${index + 1}`} · ${item.width}×${item.height}`;
    return option;
  }));
  const byId = preferredId ? displays.find((item) => String(item.id) === String(preferredId)) : null;
  const virtualDisplay =
    (targetWidth && targetHeight
      ? displays.find((item) => item.isVirtual && item.width === targetWidth && item.height === targetHeight)
      : null)
    || displays.find((item) => item.isVirtual)
    || byId;
  if (!virtualDisplay) return null;
  displaySelect.value = String(virtualDisplay.id);
  activeDisplayId = String(virtualDisplay.id);
  return virtualDisplay;
}

async function consumeMjpeg(url, signal, generation) {
  const response = await fetch(url, { cache: "no-store", signal });
  if (!response.ok || !response.body) throw new Error(`Видеопоток: HTTP ${response.status}`);
  const reader = response.body.getReader();
  const headerEndBytes = new Uint8Array([13, 10, 13, 10]);
  const boundaryBytes = new Uint8Array([45, 45, 102, 114, 97, 109, 101]);
  let buffer = new Uint8Array(0);
  let latestFrame = null;
  let decoderRunning = false;
  let decodedFrames = 0;
  let decodeTotal = 0;
  let revealed = false;
  const decoder = new TextDecoder();
  const context = stream.getContext("2d", { alpha: false, desynchronized: true });

  const decodeNewest = async () => {
    if (decoderRunning) return;
    decoderRunning = true;
    try {
      while (latestFrame && !signal.aborted) {
        const jpeg = latestFrame;
        latestFrame = null;
        const decodeStart = performance.now();
        const bitmap = await createImageBitmap(new Blob([jpeg], { type: "image/jpeg" }));
        const decodeMs = performance.now() - decodeStart;
        decodeTotal += decodeMs;
        if (generation === streamGeneration && !signal.aborted) {
          if (stream.width !== bitmap.width || stream.height !== bitmap.height) {
            stream.width = bitmap.width;
            stream.height = bitmap.height;
          }
          context.drawImage(bitmap, 0, 0);
          if (!revealed) {
            revealed = true;
            stream.hidden = false;
            video.hidden = true;
            video.srcObject = null;
            videoBackoffMs = 250;
            fitFrameToScreen();
          }
          decodedFrames++;
        }
        bitmap.close();
      }
    } catch (error) {
      if (!signal.aborted) connectionStatus.textContent = `Не удалось декодировать кадр: ${error.message}`;
    } finally {
      decoderRunning = false;
      if (latestFrame && !signal.aborted) void decodeNewest();
    }
  };

  const statsTimer = setInterval(() => {
    sendStats(decodedFrames, decodedFrames ? decodeTotal / decodedFrames : 0);
    decodedFrames = 0;
    decodeTotal = 0;
  }, 1000);

  try {
    while (!signal.aborted) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer = appendBytes(buffer, value);
      while (!signal.aborted) {
        const boundary = findBytes(buffer, boundaryBytes);
        if (boundary < 0) {
          buffer = buffer.slice(Math.max(0, buffer.length - boundaryBytes.length + 1));
          break;
        }
        if (boundary > 0) buffer = buffer.subarray(boundary);
        const headerEnd = findBytes(buffer, headerEndBytes, boundaryBytes.length);
        if (headerEnd < 0) break;
        const headers = decoder.decode(buffer.subarray(boundaryBytes.length, headerEnd));
        const length = Number(headers.match(/content-length:\s*(\d+)/i)?.[1]);
        if (!Number.isFinite(length) || length <= 0 || length > 16_000_000) {
          buffer = buffer.subarray(boundaryBytes.length);
          continue;
        }
        const frameStart = headerEnd + headerEndBytes.length;
        const frameEnd = frameStart + length;
        if (buffer.length < frameEnd + 2) break;
        latestFrame = buffer.slice(frameStart, frameEnd);
        buffer = buffer.subarray(frameEnd + 2);
        void decodeNewest();
      }
      if (buffer.length > 16_000_000) buffer = new Uint8Array(0);
    }
  } finally {
    clearInterval(statsTimer);
    try { await reader.cancel(); } catch { /* Stream may already be closed. */ }
    if (wantsConnected && !signal.aborted && generation === streamGeneration) {
      scheduleVideoReconnect("Видеопоток прерван, переподключение…");
    }
  }
}

function stopVideoStats() {
  if (rtcStatsTimer) clearInterval(rtcStatsTimer);
  rtcStatsTimer = null;
  if (videoFrameCallbackId !== null && video.cancelVideoFrameCallback) {
    video.cancelVideoFrameCallback(videoFrameCallbackId);
  }
  videoFrameCallbackId = null;
}

function startVideoStats(pc) {
  stopVideoStats();
  let frames = 0;
  let decodeTotal = 0;
  let previousReceived = null;
  let previousLost = null;
  const onVideoFrame = (_now, metadata = {}) => {
    if (rtcPeer !== pc) return;
    frames++;
    if (Number.isFinite(metadata.processingDuration)) decodeTotal += metadata.processingDuration * 1000;
    videoFrameCallbackId = video.requestVideoFrameCallback(onVideoFrame);
  };
  if (video.requestVideoFrameCallback) {
    videoFrameCallbackId = video.requestVideoFrameCallback(onVideoFrame);
  } else {
    let lastTime = video.currentTime;
    const sample = () => {
      if (rtcPeer !== pc) return;
      if (video.currentTime !== lastTime) {
        lastTime = video.currentTime;
        frames++;
      }
      requestAnimationFrame(sample);
    };
    requestAnimationFrame(sample);
  }
  rtcStatsTimer = setInterval(async () => {
    let packetLoss = 0;
    try {
      const report = await pc.getStats();
      const inbound = [...report.values()].find((item) => item.type === "inbound-rtp" && (item.kind === "video" || item.mediaType === "video"));
      if (inbound && Number.isFinite(inbound.packetsReceived) && Number.isFinite(inbound.packetsLost)) {
        if (previousReceived !== null && previousLost !== null) {
          const received = Math.max(0, inbound.packetsReceived - previousReceived);
          const lost = Math.max(0, inbound.packetsLost - previousLost);
          packetLoss = lost / Math.max(1, received + lost);
        }
        previousReceived = inbound.packetsReceived;
        previousLost = inbound.packetsLost;
      }
    } catch { /* Keep the frame-rate feedback when receiver stats are unavailable. */ }
    sendStats(frames, frames ? decodeTotal / frames : 0, packetLoss);
    frames = 0;
    decodeTotal = 0;
  }, 1000);
}

function applyLowLatencyReceiverHints(receiver) {
  if (!receiver) return;
  try {
    if ("playoutDelayHint" in receiver) receiver.playoutDelayHint = 0;
  } catch { /* Unsupported in this browser. */ }
  try {
    if ("jitterBufferTarget" in receiver) receiver.jitterBufferTarget = 0;
  } catch { /* Unsupported in this browser. */ }
}

function waitForIceGathering(pc, maxTimeoutMs = 2000) {
  if (pc.iceGatheringState === "complete") return Promise.resolve();
  return new Promise((resolve) => {
    let finished = false;
    let candidateTimer = null;
    const finish = () => {
      if (finished) return;
      finished = true;
      clearTimeout(maxTimer);
      if (candidateTimer) clearTimeout(candidateTimer);
      pc.removeEventListener("icegatheringstatechange", onChange);
      pc.removeEventListener("icecandidate", onCandidate);
      resolve();
    };
    const onChange = () => {
      if (pc.iceGatheringState === "complete") finish();
    };
    const onCandidate = (event) => {
      if (!event.candidate) {
        finish();
        return;
      }
      if (!candidateTimer) {
        // Same-LAN host candidates appear almost instantly; resolve shortly after the first.
        candidateTimer = setTimeout(finish, 200);
      }
    };
    const maxTimer = setTimeout(finish, maxTimeoutMs);
    pc.addEventListener("icegatheringstatechange", onChange);
    pc.addEventListener("icecandidate", onCandidate);
  });
}

function scheduleInputReconnect() {
  if (!wantsConnected || !sessionToken || inputReconnectTimer) return;
  const delay = inputBackoffMs;
  inputBackoffMs = Math.min(3000, Math.round(inputBackoffMs * 1.9));
  inputReconnectTimer = setTimeout(() => {
    inputReconnectTimer = null;
    if (wantsConnected && sessionToken && (!inputSocket || inputSocket.readyState >= WebSocket.CLOSING)) {
      openInputSocket(displaySelect.value || activeDisplayId || "1");
    }
  }, delay);
}

function openInputSocket(display) {
  if (inputReconnectTimer) {
    clearTimeout(inputReconnectTimer);
    inputReconnectTimer = null;
  }
  if (inputSocket) {
    const old = inputSocket;
    inputSocket = null;
    try { old.close(); } catch { /* Ignore. */ }
  }
  const socketAddress = hostAddress.replace(/^http/, "ws");
  const socket = new WebSocket(`${socketAddress}/api/input/${sessionToken}?display=${encodeURIComponent(display)}`);
  inputSocket = socket;
  socket.addEventListener("open", () => {
    if (inputSocket === socket) {
      inputBackoffMs = 250;
      if (!activeTransport) connectionStatus.textContent = "Сенсор подключён · автонастройка потока";
    }
  });
  socket.addEventListener("message", (event) => {
    try {
      const message = JSON.parse(event.data);
      if (message.error && inputSocket === socket) connectionStatus.textContent = "Ошибка сенсора";
    } catch { /* Ignore non-JSON status messages. */ }
  });
  socket.addEventListener("close", () => {
    if (inputSocket !== socket) return;
    inputSocket = null;
    if (wantsConnected) {
      connectionStatus.textContent = "Сенсор переподключается…";
      scheduleInputReconnect();
    }
  });
  socket.addEventListener("error", () => {
    if (inputSocket === socket) connectionStatus.textContent = "Сенсор недоступен, повтор…";
  });
}

function scheduleVideoReconnect(reason = "Переподключение…") {
  if (!wantsConnected || !sessionToken || videoReconnectTimer) return;
  connectionStatus.textContent = reason;
  const delay = videoBackoffMs;
  videoBackoffMs = Math.min(3000, Math.round(videoBackoffMs * 1.9));
  videoReconnectTimer = setTimeout(() => {
    videoReconnectTimer = null;
    if (wantsConnected) void resumeOrReconnect();
  }, delay);
}

async function trySilentRepair() {
  if (!savedCode || !hostAddress) return false;
  try {
    const response = await fetch(`${hostAddress}/api/pair`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: savedCode, screen: getIpadScreen() }),
    });
    if (!response.ok) return false;
    const paired = await response.json();
    sessionToken = paired.token;
    const displaysResponse = await fetch(`${hostAddress}/api/displays`);
    if (displaysResponse.ok) {
      const displays = await displaysResponse.json();
      populateDisplays(
        displays,
        activeDisplayId,
        Number(paired.displaySetup?.width || 0),
        Number(paired.displaySetup?.height || 0)
      );
    }
    saveSessionState();
    return true;
  } catch {
    return false;
  }
}

async function verifySessionWithServer() {
  if (!hostAddress || !sessionToken) return { ok: false, unauthorized: true };
  try {
    const response = await fetch(`${hostAddress}/api/session/${encodeURIComponent(sessionToken)}`, {
      cache: "no-store",
    });
    if (response.status === 401 || response.status === 403) {
      return { ok: false, unauthorized: true };
    }
    if (!response.ok) return { ok: false, unauthorized: false };
    const data = await response.json();
    if (Array.isArray(data.displays) && data.displays.length > 0) {
      populateDisplays(data.displays, displaySelect.value || activeDisplayId);
      saveSessionState();
    }
    return { ok: true, unauthorized: false };
  } catch {
    return { ok: false, unauthorized: false };
  }
}

async function resumeOrReconnect() {
  if (!wantsConnected || sessionVerifyInFlight) return;
  if (document.visibilityState === "hidden") return;
  sessionVerifyInFlight = true;
  try {
    const status = await verifySessionWithServer();
    if (!wantsConnected) return;
    if (!status.ok) {
      if (status.unauthorized) {
        const repaired = await trySilentRepair();
        if (!repaired) {
          wantsConnected = false;
          clearSessionState();
          releaseWakeLock();
          viewer.hidden = true;
          setup.hidden = false;
          errorBox.textContent = "Сессия завершена. Введите код подключения.";
          return;
        }
      } else {
        scheduleVideoReconnect("Ожидаем доступность компьютера…");
        return;
      }
    }
    const display = displaySelect.value || activeDisplayId || "1";
    if (!inputSocket || inputSocket.readyState >= WebSocket.CLOSING) {
      openInputSocket(display);
    }
    await connectVideo(display);
    void requestWakeLock();
  } finally {
    sessionVerifyInFlight = false;
  }
}

async function startWebRtc(display, generation) {
  activeTransport = "WebRTC";
  if (!window.RTCPeerConnection) throw new Error("WebRTC недоступен в этом браузере");
  const pc = new RTCPeerConnection({ iceServers: [] });
  rtcPeer = pc;

  const transceiver = pc.addTransceiver("video", { direction: "recvonly" });
  applyLowLatencyReceiverHints(transceiver.receiver);

  let trackTimeout;
  const gotTrack = new Promise((resolve, reject) => {
    trackTimeout = setTimeout(() => reject(new Error("WebRTC не прислал видеопоток вовремя")), 6000);
    pc.addEventListener("track", (event) => {
      clearTimeout(trackTimeout);
      applyLowLatencyReceiverHints(event.receiver);
      const remoteStream = event.streams[0] || new MediaStream([event.track]);
      // Keep the previous surface visible until the new video frame is ready (zero black flash).
      const reveal = () => {
        if (rtcPeer !== pc || generation !== displayGeneration) return;
        video.hidden = false;
        stream.hidden = true;
        videoBackoffMs = 250;
        fitFrameToScreen();
      };
      video.addEventListener("loadeddata", reveal, { once: true });
      video.srcObject = remoteStream;
      video.play().then(reveal).catch(() => {});
      startVideoStats(pc);
      resolve();
    }, { once: true });
  });
  gotTrack.catch(() => {});

  try {
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    await waitForIceGathering(pc, 2000);
    const response = await fetch(`${hostAddress}/api/webrtc/offer`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        token: sessionToken,
        display: Number(display),
        sdp: pc.localDescription.sdp,
        type: pc.localDescription.type,
      }),
    });
    if (!response.ok) {
      const detail = (await response.text()).slice(0, 180);
      throw new Error(`WebRTC недоступен (HTTP ${response.status})${detail ? `: ${detail}` : ""}`);
    }
    const answer = await response.json();
    if (!answer.sdp || !answer.type) throw new Error("Хост вернул неполный WebRTC-ответ");
    await pc.setRemoteDescription(answer);
    await gotTrack;
    if (rtcPeer !== pc || generation !== displayGeneration) throw new Error("WebRTC-соединение заменено");
    let disconnectedTimer = null;
    pc.addEventListener("connectionstatechange", () => {
      if (rtcPeer !== pc) return;
      if (pc.connectionState === "failed" || pc.connectionState === "closed") {
        clearTimeout(disconnectedTimer);
        if (wantsConnected) scheduleVideoReconnect("WebRTC оборвался, переподключение…");
      } else if (pc.connectionState === "connected") {
        clearTimeout(disconnectedTimer);
        videoBackoffMs = 250;
        fitFrameToScreen();
      } else if (pc.connectionState === "disconnected") {
        clearTimeout(disconnectedTimer);
        disconnectedTimer = setTimeout(() => {
          if (rtcPeer === pc && pc.connectionState === "disconnected" && wantsConnected) {
            scheduleVideoReconnect("WebRTC потерял связь, переподключение…");
          }
        }, 1800);
      }
    });
  } catch (error) {
    clearTimeout(trackTimeout);
    if (rtcPeer === pc) rtcPeer = null;
    stopVideoStats();
    pc.close();
    throw error;
  }
}

async function startMjpeg(display, prefix = "MJPEG") {
  activeTransport = "MJPEG";
  streamAbort?.abort();
  const generation = ++streamGeneration;
  streamAbort = new AbortController();
  const url = `${hostAddress}/stream/${sessionToken}?display=${encodeURIComponent(display)}&t=${Date.now()}`;
  consumeMjpeg(url, streamAbort.signal, generation).catch((error) => {
    if (!streamAbort?.signal.aborted && wantsConnected) {
      scheduleVideoReconnect(error.message || "Видеопоток отключён, повтор…");
    }
  });
  connectionStatus.textContent = `${prefix} · автонастройка потока`;
}

async function connectVideo(display) {
  if (videoReconnectTimer) {
    clearTimeout(videoReconnectTimer);
    videoReconnectTimer = null;
  }
  streamAbort?.abort();
  streamGeneration++;
  const generation = ++displayGeneration;
  if (rtcPeer) {
    const oldPeer = rtcPeer;
    rtcPeer = null;
    stopVideoStats();
    oldPeer.close();
  }
  connectionStatus.textContent = "Устанавливаем WebRTC…";
  try {
    await startWebRtc(display, generation);
  } catch (error) {
    if (generation !== displayGeneration || !wantsConnected) return;
    connectionStatus.textContent = `WebRTC недоступен, включаем MJPEG: ${error.message}`;
    await startMjpeg(display, "Резервный MJPEG");
  }
}

async function connectDisplay() {
  const display = displaySelect.value || activeDisplayId || "1";
  activeDisplayId = display;
  saveSessionState();
  openInputSocket(display);
  await connectVideo(display);
  void requestWakeLock();
}

function normalizedImagePoint(event) {
  const surface = video.hidden ? stream : video;
  const width = video.hidden ? stream.width : video.videoWidth;
  const height = video.hidden ? stream.height : video.videoHeight;
  if (!width || !height) return null;
  const rect = surface.getBoundingClientRect();
  const scale = Math.min(rect.width / width, rect.height / height);
  const shownWidth = width * scale;
  const shownHeight = height * scale;
  const left = rect.left + (rect.width - shownWidth) / 2;
  const top = rect.top + (rect.height - shownHeight) / 2;
  return {
    x: Math.max(0, Math.min(1, (event.clientX - left) / shownWidth)),
    y: Math.max(0, Math.min(1, (event.clientY - top) / shownHeight)),
  };
}

function sendTouch(event, type) {
  if (!inputSocket || inputSocket.readyState !== WebSocket.OPEN) return;
  const point = normalizedImagePoint(event);
  if (point) inputSocket.send(JSON.stringify({ type, id: event.pointerId, ...point }));
}

function getIpadScreen() {
  const s = window.screen;
  return { width: s.width, height: s.height, pixelRatio: window.devicePixelRatio || 2 };
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  errorBox.textContent = "";
  try {
    hostAddress = normalizeHost(document.querySelector("#host").value);
    savedCode = document.querySelector("#code").value.trim();
    const response = await fetch(`${hostAddress}/api/pair`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: savedCode, screen: getIpadScreen() }),
    });
    if (!response.ok) throw new Error(response.status === 401 ? "Неверный код. Проверьте код на компьютере." : "Не удалось связаться с компьютером.");
    const paired = await response.json();
    sessionToken = paired.token;
    if (paired.displaySetup?.configured) connectionStatus.textContent = `Экран ${paired.displaySetup.width}×${paired.displaySetup.height}`;
    else if (paired.displaySetup?.reason) connectionStatus.textContent = "Не удалось настроить разрешение";
    else connectionStatus.textContent = paired.touchEnabled ? "Сенсор готов" : "Сенсор недоступен";
    const displaysResponse = await fetch(`${hostAddress}/api/displays`);
    if (!displaysResponse.ok) {
      fetch(`${hostAddress}/api/session/${sessionToken}`, { method: "DELETE" }).catch(() => {});
      sessionToken = "";
      throw new Error(`Не удалось получить список экранов (HTTP ${displaysResponse.status}).`);
    }
    const displays = await displaysResponse.json();
    const virtualDisplay = populateDisplays(
      displays,
      "",
      Number(paired.displaySetup?.width || 0),
      Number(paired.displaySetup?.height || 0)
    );
    if (!virtualDisplay) {
      fetch(`${hostAddress}/api/session/${sessionToken}`, { method: "DELETE" }).catch(() => {});
      sessionToken = "";
      throw new Error(paired.displaySetup?.reason || "Добавьте экран iPad в Monitor на компьютере.");
    }
    wantsConnected = true;
    saveSessionState();
    setup.hidden = true;
    viewer.hidden = false;
    await connectDisplay();
  } catch (error) {
    errorBox.textContent = error.message || "Ошибка подключения.";
  }
});

displaySelect.addEventListener("change", connectDisplay);
screen.addEventListener("pointerdown", (event) => {
  event.preventDefault();
  try { screen.setPointerCapture(event.pointerId); } catch { /* Continue without pointer capture. */ }
  sendTouch(event, "down");
});
screen.addEventListener("pointermove", (event) => {
  if (event.buttons || event.pressure > 0) {
    event.preventDefault();
    sendTouch(event, "move");
  }
});
screen.addEventListener("pointerup", (event) => sendTouch(event, "up"));
screen.addEventListener("pointercancel", (event) => sendTouch(event, "cancel"));

document.querySelector("#back").addEventListener("click", () => {
  wantsConnected = false;
  clearSessionState();
  releaseWakeLock();
  if (inputReconnectTimer) { clearTimeout(inputReconnectTimer); inputReconnectTimer = null; }
  if (videoReconnectTimer) { clearTimeout(videoReconnectTimer); videoReconnectTimer = null; }
  streamAbort?.abort();
  if (rtcPeer) {
    const oldPeer = rtcPeer;
    rtcPeer = null;
    stopVideoStats();
    oldPeer.close();
  }
  video.srcObject = null;
  video.hidden = true;
  stream.hidden = true;
  if (inputSocket) inputSocket.close();
  inputSocket = null;
  if (sessionToken) fetch(`${hostAddress}/api/session/${sessionToken}`, { method: "DELETE" }).catch(() => {});
  sessionToken = "";
  activeTransport = "";
  connectionStatus.textContent = "Отключено";
  viewer.hidden = true;
  setup.hidden = false;
});

document.querySelector("#fullscreen").addEventListener("click", async () => {
  try {
    if (!document.fullscreenElement) await viewer.requestFullscreen();
    else await document.exitFullscreen();
  } catch { /* iPad Safari may use its own full-screen controls. */ }
});

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && wantsConnected) {
    videoBackoffMs = 250;
    inputBackoffMs = 250;
    void resumeOrReconnect();
  }
});
window.addEventListener("pageshow", () => {
  if (wantsConnected) {
    videoBackoffMs = 250;
    inputBackoffMs = 250;
    void resumeOrReconnect();
  }
});
window.addEventListener("online", () => {
  if (wantsConnected) {
    videoBackoffMs = 250;
    inputBackoffMs = 250;
    void resumeOrReconnect();
  }
});

// Auto-restore saved session on page reload / Safari reopen.
(async function restoreSavedSession() {
  const saved = loadSessionState();
  if (!saved) return;
  hostAddress = saved.hostAddress;
  sessionToken = saved.sessionToken;
  activeDisplayId = saved.displayId || "1";
  savedCode = saved.code || "";
  document.querySelector("#host").value = hostAddress;
  if (savedCode) document.querySelector("#code").value = savedCode;
  wantsConnected = true;
  setup.hidden = true;
  viewer.hidden = false;
  connectionStatus.textContent = "Восстанавливаем сессию…";
  await resumeOrReconnect();
})();
