const $ = (selector) => document.querySelector(selector);
const labels = {
  idle: "Idle",
  queued: "Queued",
  waiting_for_files: "Waiting for files to close",
  backing_up: "Copying SSD backup",
  copying_masters: "Copying 4K masters",
  creating_proxies: "Creating proxy files",
  copying_proxies: "Copying proxies",
  copying_audio: "Copying audio stems",
  cancelling: "Cancelling safely…",
  cancelled: "Cancelled",
  complete: "Complete",
  failed: "Failed",
};
const order = ["creating_proxies", "copying_proxies", "copying_audio", "copying_masters", "complete"];
let busy = false;
let idleMonitorEnabled = true;
let vuInFlight = false;
const peakHold = new Map();

function formatSeconds(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "00:00";
  const whole = Math.floor(seconds);
  const mins = Math.floor(whole / 60);
  const secs = whole % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function dbToPercent(db) {
  if (!Number.isFinite(db) || db <= -60) return 0;
  if (db >= 0) return 100;
  return ((db + 60) / 60) * 100;
}

function renderMeters(data) {
  const badge = $("#vuBadge");
  const statusEl = $("#vuStatusText");
  const droppedEl = $("#vuDropped");
  if (data.silence_alert && data.recording) {
    badge.className = "vuBadge silence";
    badge.textContent = "SILENCE ALERT";
    statusEl.textContent = "Digital silence detected!";
  } else if (data.recording) {
    badge.className = "vuBadge recording";
    badge.textContent = "RECORDING · 4 STEMS";
    statusEl.textContent = "Capturing 24-bit WAV stems";
  } else if (data.process_crashed || data.last_error) {
    badge.className = "vuBadge error";
    badge.textContent = "AUDIO ATTENTION";
    statusEl.textContent = "Attention required";
  } else if (data.monitoring && !data.stale) {
    badge.className = "vuBadge monitoring";
    badge.textContent = "IDLE LIVE METERS";
    statusEl.textContent = "Monitoring (not recording)";
  } else {
    badge.className = "vuBadge";
    badge.textContent = data.device_found ? "STANDBY" : "NO DEVICE";
    statusEl.textContent = data.device_found ? "Ready" : "Waiting for RØDECaster";
  }

  $("#vuElapsed").textContent = formatSeconds(data.elapsed_sec || 0);
  $("#vuBytes").textContent = bytes(data.bytes || 0) || "0 B";
  const dropped = Number(data.dropped_frames || 0);
  droppedEl.textContent = String(dropped);
  droppedEl.className = dropped > 0 ? "bad" : "good";
  $("#vuDevice").textContent = data.device_name || (data.device_found ? "Detected" : "Unavailable");
  $("#vuError").textContent = data.last_error || "";

  const now = performance.now();
  const list = $("#vuMeters");
  const meters = data.meters || [];
  if (list.childElementCount !== meters.length) {
    list.innerHTML = meters.map((m) => `
      <div class="vuRow" data-key="${m.key}">
        <span class="vuLabel">${m.label}</span>
        <div class="vuTrack">
          <div class="vuFill"></div>
          <div class="vuPeak"></div>
        </div>
        <span class="vuDb">-∞ dB</span>
      </div>
    `).join("");
  }

  meters.forEach((m, index) => {
    const row = list.children[index];
    if (!row) return;
    const peakDb = data.stale ? -96 : Number(m.peak_db);
    const pct = dbToPercent(peakDb);
    const prev = peakHold.get(m.key) || { pct: 0, at: 0 };
    let holdPct = prev.pct;
    let holdAt = prev.at;
    if (pct >= holdPct || (now - holdAt) > 1200) {
      holdPct = pct;
      holdAt = now;
    }
    peakHold.set(m.key, { pct: holdPct, at: holdAt });

    const fill = row.querySelector(".vuFill");
    const peak = row.querySelector(".vuPeak");
    const dbEl = row.querySelector(".vuDb");
    fill.style.width = `${pct.toFixed(1)}%`;
    peak.style.left = `${Math.max(0, Math.min(99.5, holdPct)).toFixed(1)}%`;
    peak.style.opacity = holdPct > 1 ? "0.9" : "0";
    if (peakDb <= -90) {
      dbEl.textContent = "-∞ dB";
      dbEl.className = "vuDb";
    } else if (m.clipping) {
      dbEl.textContent = "CLIP 0.0";
      dbEl.className = "vuDb clip";
    } else {
      dbEl.textContent = `${peakDb.toFixed(1)} dB`;
      dbEl.className = peakDb >= -12 ? "vuDb hot" : "vuDb";
    }
  });
}

async function refreshMeters() {
  if (document.hidden || vuInFlight) return;
  vuInFlight = true;
  try {
    const query = idleMonitorEnabled ? "?monitor=1" : "?monitor=0";
    const response = await fetch(`/v4/audio/levels${query}`, { cache: "no-store" });
    if (response.ok) {
      renderMeters(await response.json());
    }
  } catch (_error) {
    // Main /v4/status poll reports bridge connectivity.
  } finally {
    vuInFlight = false;
  }
}

function bytes(value) {
  if (!Number.isFinite(value)) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) { value /= 1000; unit += 1; }
  return `${value.toFixed(unit > 1 ? 1 : 0)} ${units[unit]}`;
}

function clock(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return null;
  const whole = Math.round(seconds);
  return `${Math.floor(whole / 3600)}h ${String(Math.floor((whole % 3600) / 60)).padStart(2, "0")}m`;
}

function elapsedSince(isoTime) {
  const started = Date.parse(isoTime || "");
  return Number.isFinite(started) ? Math.max(0, (Date.now() - started) / 1000) : null;
}

function toast(message, isError = false) {
  const el = $("#toast");
  el.textContent = message;
  el.style.border = `1px solid ${isError ? "#ff5d66" : "#46545d"}`;
  el.classList.add("show");
  window.setTimeout(() => el.classList.remove("show"), 3500);
}

async function action(path, body = {}) {
  if (busy) return;
  busy = true;
  try {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({commandId: crypto.randomUUID(), ...body}),
    });
    const payload = await response.json();
    if (!response.ok || payload.ok === false) throw new Error(payload.error || `Request failed (${response.status})`);
    toast("Command accepted");
    await refresh();
  } catch (error) {
    toast(error.message, true);
  } finally {
    busy = false;
  }
}

let control = {};
function render(data) {
  control = data.studioOrchestrator || {};
  const warn = [
    data.stale && "Status stale. Readiness unavailable.",
    control.criticalError,
    control.error,
    control.partialRecording && "Partial recording. Preserve footage and check all devices.",
    control.reconciliationRequired && `Take ${control.takeId}, last MIDI action ${control.midi?.action}. Inspect physical REC and timer.`,
    Boolean(data.email?.needsReconciliation?.length) && "Check unresolved notification delivery with provider.",
    control.maintenance && "Maintenance in progress"
  ].filter(Boolean);
  const retry = ["failed", "attention", "deferred", "cancelled"].includes(data.postRecord?.state);
  const stop = control.state === "recording" || control.rodecasterMidiActive || control.camerasStarted;
  $("#operatorWarning").hidden = !warn.length && !retry && !stop;
  $("#checkRec").hidden = !control.reconciliationRequired;
  $("#studioStop").hidden = !stop;
  $("#retryJob").hidden = !retry;
  $("#recoveryDetail").textContent = [...warn, ...Object.entries(control.cameras || {}).map(([id, state]) => id + " " + state)].join(" · ");
  $("#connectionDot").classList.add("ok");
  $("#connection").textContent = "Bridge live";

  $("#recordingValue").textContent = data.recording ? "RECORDING" : "Standby";
  $("#recordingValue").style.color = data.recording ? "var(--red)" : "var(--text)";
  $("#recordingSub").textContent = data.apiReachable
    ? "Just In Mac Lite NDI connected"
    : (data.recording ? "Just In Mac Lite NDI API lost during recording!" : "Standby (Just In closed until ARM)");

  const health = data.recordingHealth || { state: "idle", alerts: [] };
  const watchdogBanner = $("#recordingWatchdogBanner");
  if (watchdogBanner) {
    const showAlert = health.state === "alert" && Array.isArray(health.alerts) && health.alerts.length > 0;
    watchdogBanner.classList.toggle("show", showAlert);
    if (showAlert) {
      $("#recordingWatchdogList").replaceChildren(...health.alerts.map((msg) => {
        const li = document.createElement("li");
        li.textContent = msg;
        return li;
      }));
      $("#recordingWatchdogBackupNote").textContent = health.backupNote || "";
    }
  }

  const summary = data.postRecordSummary || { state: "pending", checks: [] };
  const hero = $("#postRecordHero");
  hero.className = `postHero ${summary.state || "pending"}`;
  $("#postRecordHeadline").textContent = summary.headline || "NO COMPLETED POST-RECORD CHECK YET";
  $("#postRecordDetail").textContent = summary.detail || "Run STOP + DELIVER to produce a verified completion result.";
  $("#postRecordCompletedAt").textContent = summary.completedAt ? `Last verified ${summary.completedAt}` : "No completed check loaded";
  $("#postRecordChecks").replaceChildren(...(summary.checks || []).map((check) => {
    const item = document.createElement("div");
    item.className = `heroCheck ${check.passed ? "pass" : (summary.state === "pending" || summary.state === "running" || summary.state === "recording" ? "pending" : "fail")}`;
    const label = document.createElement("span");
    label.textContent = `${check.label}${Number.isFinite(check.count) ? ` (${check.count})` : ""}`;
    const result = document.createElement("strong");
    result.textContent = check.passed ? "PASS" : (summary.state === "pending" || summary.state === "running" || summary.state === "recording" ? "PENDING" : "ATTENTION");
    item.append(label, result);
    return item;
  }));

  const post = data.postRecord || { state: "idle" };
  const active = ["queued", "waiting_for_files", "backing_up", "creating_proxies", "copying_proxies", "copying_audio", "copying_masters", "cancelling"].includes(post.state);
  $("#startButton").disabled = busy || data.recording || active || !data.ok || data.stale || control.maintenance || control.reconciliationRequired;
  $("#stopButton").disabled = busy || !data.recording;
  $("#cancelButton").disabled = busy || !post.cancellable;

  $("#postValue").textContent = labels[post.state] || post.state;
  const fileText = post.currentFile ? ` · ${post.currentFile}` : "";
  const countText = Number.isFinite(post.totalFiles) ? `${post.completedFiles || 0} of ${post.totalFiles} files` : (post.jobId ? `Job ${post.jobId}` : "No post-record work running");
  const byteText = Number.isFinite(post.bytesTotal) ? ` · ${bytes(post.bytesCopied || 0)} of ${bytes(post.bytesTotal)}` : "";
  $("#postSub").textContent = `${countText}${byteText}${fileText}`;
  const timing = post.proxyTiming || summary.proxyTiming;
  let timingText = "Proxy timing will appear while proxies are being made.";
  if (post.state === "creating_proxies") {
    const elapsed = elapsedSince(post.proxyStartedAt);
    const completed = post.completedFiles || 0;
    const total = post.totalFiles || 0;
    if (elapsed !== null && completed > 0 && total > completed) {
      const estimatedTotal = elapsed / completed * total;
      timingText = `Proxies: ${clock(elapsed)} elapsed · about ${clock(estimatedTotal - elapsed)} remaining at this take's measured pace.`;
    } else if (elapsed !== null) {
      timingText = `Proxies: ${clock(elapsed)} elapsed · measuring the first file.`;
    }
  } else if (timing && Number.isFinite(timing.elapsedSeconds)) {
    const count = timing.sourceCount || summary.proxyCount || 0;
    const perCamera = count ? timing.elapsedSeconds / count : null;
    timingText = `Last proxy job: ${clock(timing.elapsedSeconds)} total${count ? ` · ${clock(perCamera)} per source file` : ""}.`;
  }
  $("#proxyTiming").textContent = timingText;
  $("#postError").textContent = post.error || "";

  let percent = 0;
  if (post.bytesTotal) percent = (post.bytesCopied || 0) / post.bytesTotal * 100;
  else if (post.totalFiles) percent = (post.completedFiles || 0) / post.totalFiles * 100;
  else if (post.state === "complete") percent = 100;
  $("#progressBar").style.width = `${Math.max(0, Math.min(100, percent))}%`;

  const effectiveState = post.state === "cancelling" ? post.previousState : post.state;
  const currentIndex = order.indexOf(effectiveState);
  document.querySelectorAll(".stage").forEach((stage, index) => {
    stage.classList.toggle("active", index === currentIndex && post.state !== "complete");
    stage.classList.toggle("done", post.state === "complete" || (currentIndex > index));
  });

  const channels = data.channels || [];
  const readyChannels = channels.filter((channel) => channel.active && channel.canRecord && !channel.error).length;
  $("#channelValue").textContent = `${readyChannels} / ${data.requestedChannels.length}`;
  const channelProblems = channels.filter((channel) => !channel.active || channel.error || !channel.canRecord).map((channel) => {
    if (channel.error) return `${channel.name}: ${channel.error}`;
    if (!channel.active) return `${channel.name}: inactive`;
    return `${channel.name}: cannot record`;
  });
  $("#channelSub").textContent = data.apiReachable
    ? (channelProblems.length ? `Not ready: ${channelProblems.join("; ")}` : "All requested channels active and record-ready")
    : (data.error || "Connection unavailable");

  const readiness = data.postRecordReadiness || { checks: {} };
  $("#storageValue").textContent = readiness.ok ? "Ready" : "Attention";
  $("#storageValue").style.color = readiness.ok ? "var(--green)" : "var(--amber)";
  const friendly = {
    sourceRoot: "Live recording folder",
    backupVolume: "Mac recording workspace",
    deliveryVolume: "Delivery volume",
    proxyWorkingParent: "Local proxy folder",
    proxyDeliveryVolume: "Proxy delivery volume",
    audioDeliveryVolume: "Audio delivery volume",
    ffmpeg: "FFmpeg",
    ffprobe: "FFprobe",
  };
  $("#checks").innerHTML = Object.entries(readiness.checks || {}).map(([name, ok]) =>
    `<div class="check"><span>${friendly[name] || name}</span><b class="${ok ? "" : "bad"}">${ok ? "READY" : "OFFLINE"}</b></div>`
  ).join("");

  const storage = data.storageReport || { status: "unavailable", surfaces: [] };
  const rodeCapacity = (storage.surfaces || []).find((surface) => surface.key === "rodecaster-capacity") || {};
  const capacityState = rodeCapacity.state || "unavailable";
  $("#capacityValue").textContent = capacityState === "confirmed" ? "RØDE CONFIRMED" : capacityState === "override" ? "AMBER OVERRIDE" : capacityState.replaceAll("-", " ").toUpperCase();
  $("#capacityValue").style.color = capacityState === "confirmed" ? "var(--green)" : ["override", "below-threshold", "attention"].includes(capacityState) ? "var(--amber)" : "var(--red)";
  const projectedMinutes = rodeCapacity.remainingMinutes == null ? "No projected capacity" : `${Math.floor(rodeCapacity.remainingMinutes)} minutes projected remaining`;
  const confirmationScope = rodeCapacity.confirmationScope || "current bridge session and production day";
  $("#capacitySub").textContent = `${projectedMinutes} · ${rodeCapacity.requiredMinutes || 207} minutes required · fresh device/app check after ${confirmationScope}, or after any incomplete take`;
  $("#capacitySurfaces").innerHTML = (storage.surfaces || []).map((surface) => {
    const good = ["ready", "bypassed"].includes(surface.status);
    const detail = surface.estimatedHours != null ? `${surface.message} · ${surface.estimatedHours.toFixed(1)} h estimated` : surface.message;
    return `<div class="check"><span><b>${surface.label}</b><br><small>${detail || "No detail"}</small></span><b class="${good ? "" : "bad"}">${surface.status.toUpperCase()}</b></div>`;
  }).join("");
  const cleanup = data.rodecasterCleanup || { state: "idle" };
  $("#cleanupStatus").textContent = cleanup.error ? `${cleanup.state}: ${cleanup.error}` : `RØDECaster Mac archive: ${cleanup.state}${cleanup.take ? ` · ${cleanup.take}` : ""}`;
  $("#cleanStorageButton").disabled = busy || data.recording || active || ["checking", "copying", "verifying", "cleaning"].includes(cleanup.state);
  $("#confirmCapacityButton").disabled = busy || data.recording || active;
  $("#overrideCapacityButton").disabled = busy || data.recording || active;
  $("#recoverCapacityButton").disabled = busy || data.recording || active;
  $("#openDeliveredFilesButton").disabled = busy || !(summary.checks || []).some((check) => check.passed);
  $("#acknowledgePostRecordButton").disabled = busy || data.recording || active || summary.state !== "attention";

  const last = data.lastResult;
  if (last) {
    $("#activityValue").textContent = last.action ? last.action.replaceAll("-", " ") : "Updated";
    $("#activitySub").textContent = last.completedAt || last.stoppedAt || last.startedAt || last.cancelledAt || "Most recent bridge action";
  }
}

async function refresh() {
  try {
    const response = await fetch("/v4/status", { cache: "no-store" });
    if (!response.ok) throw new Error(`Status ${response.status}`);
    render(await response.json());
  } catch (error) {
    $("#connectionDot").classList.remove("ok");
    $("#connection").textContent = "Bridge disconnected";
    $("#startButton").disabled = true;
  }
}

$("#startButton").addEventListener("click", () => action("/v4/record/start"));
$("#stopButton").addEventListener("click", () => action("/v4/record/stop", {takeId: control.takeId}));
$("#cancelButton").addEventListener("click", () => {
  if (window.confirm("Hard-cancel the active post-record task? The current child process will be terminated. Completed masters and verified files will remain in place; partial output will be removed.")) {
    action("/v4/post-record/cancel");
  }
});
$("#storageRefreshButton").addEventListener("click", () => action("/v4/storage/refresh"));
$("#confirmCapacityButton").addEventListener("click", () => {
  const remainingMinutes = window.prompt("Read the remaining recording time from the supported RØDECaster screen or app. Enter minutes:");
  if (remainingMinutes === null) return;
  const source = window.prompt("Source (for example: RØDECaster device screen):", "RØDECaster device screen");
  if (source !== null) action("/v4/capacity/confirm", { remainingMinutes, source });
});
$("#overrideCapacityButton").addEventListener("click", () => {
  const phrase = window.prompt("Type the explicit override phrase shown in the capacity status:");
  if (phrase === null) return;
  const reason = window.prompt("Reason for this five-minute, single-use override:");
  if (reason !== null) action("/v4/capacity/override", { phrase, reason });
});
$("#recoverCapacityButton").addEventListener("click", () => {
  if (window.confirm("Clear the capacity evidence? Recording stays blocked until a new confirmation.")) action("/v4/capacity/recover");
});
$("#openDeliveredFilesButton").addEventListener("click", () => action("/v4/files/open", { target: "all" }));
$("#acknowledgePostRecordButton").addEventListener("click", () => {
  if (window.confirm("Acknowledge this historical post-record warning? This clears only the dashboard receipt. No recording or media file will be changed.")) {
    action("/v4/post-record/acknowledge");
  }
});
$("#cleanStorageButton").addEventListener("click", () => {
  if (window.confirm("This will enter RØDECaster Transfer Mode and archive stable takes to the Mac recording workspace only. The card copies will be retained. Continue?")) {
    action("/v4/storage/rodecaster-archive");
  }
});

$("#vuMonitorToggle").addEventListener("click", async () => {
  idleMonitorEnabled = !idleMonitorEnabled;
  $("#vuMonitorToggle").textContent = idleMonitorEnabled ? "Idle Meters: ON" : "Idle Meters: OFF";
  try {
    await fetch("/v4/audio/monitor", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: idleMonitorEnabled }),
    });
  } catch (_error) {}
  refreshMeters();
});

refresh();
refreshMeters();
window.setInterval(refresh, 1000);
window.setInterval(refreshMeters, 150);

$("#studioStop").onclick = () => action("/studio/stop", {takeId: control.takeId});
$("#retryJob").onclick = () => action("/v4/post-record/retry");
$("#checkRec").onclick = () => {
  const takeId = control.takeId;
  const operator = prompt("Enter your name after checking the physical RØDECaster REC light and timer.");
  if (!operator?.trim()) return;
  const answer = prompt("Type REC if recording with advancing timer or IDLE if stopped. Cancel if unsure.");
  if (answer === "REC" || answer === "IDLE") {
    action("/studio/reconcile", {operator, recording: answer === "REC", takeId});
  }
};
