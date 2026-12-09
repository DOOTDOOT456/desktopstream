/**
 * DOM rendering helpers.
 *
 * Rendering is plain DOM building (no innerHTML for user content) so a chat
 * message containing markup is displayed as text, never parsed.
 */

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

export const el = (id) => document.getElementById(id);

export function escapeText(value) {
  const node = document.createElement("span");
  node.textContent = value ?? "";
  return node.innerHTML;
}

export function formatTime(ts) {
  const date = new Date((ts || Date.now() / 1000) * 1000);
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

// -- toasts ----------------------------------------------------------------
export function toast(message, kind = "info") {
  const host = el("toasts");
  if (!host) return;
  const node = document.createElement("div");
  node.className = `toast${kind === "error" ? " toast--error" : ""}`;
  node.textContent = message;
  host.appendChild(node);
  setTimeout(() => node.remove(), 4500);
}

// -- chat ------------------------------------------------------------------
export function appendChat(message, currentUserId) {
  const log = el("chat-log");
  if (!log) return;
  const wrap = document.createElement("div");
  wrap.className = `chat-msg${message.user_id === currentUserId ? " chat-msg--self" : ""}`;
  if (message.system) wrap.classList.add("chat-msg--system");

  const head = document.createElement("div");
  head.className = "chat-msg__head";

  const name = document.createElement("span");
  name.className = "chat-msg__name";
  name.textContent = message.display_name || message.username || "system";

  const time = document.createElement("span");
  time.className = "chat-msg__time";
  time.textContent = formatTime(message.ts);

  const text = document.createElement("div");
  text.className = "chat-msg__text";
  text.textContent = message.text;

  head.append(name, time);
  wrap.append(head, text);
  log.appendChild(wrap);
  log.scrollTop = log.scrollHeight;
}

export function systemMessage(text) {
  appendChat({ system: true, text, display_name: "room", ts: Date.now() / 1000 }, null);
}

// -- reactions -------------------------------------------------------------
export function burstReaction(emoji) {
  const layer = el("reaction-layer");
  if (!layer) return;
  const node = document.createElement("span");
  node.className = "reaction-burst";
  node.textContent = emoji;
  node.style.left = `${12 + Math.random() * 76}%`;
  layer.appendChild(node);
  setTimeout(() => node.remove(), 2600);
}

// -- friends ---------------------------------------------------------------
export function renderFriends(friends) {
  const list = el("friends-list");
  if (!list) return;
  list.replaceChildren();

  if (!friends.length) {
    list.appendChild(emptyItem("No friends yet."));
    return;
  }

  for (const friend of friends) {
    const item = document.createElement("li");
    item.className = "list__item";
    item.dataset.userId = friend.id;

    const avatar = document.createElement("span");
    avatar.className = "list__avatar";
    avatar.textContent = (friend.display_name || friend.username || "?").slice(0, 1).toUpperCase();

    const name = document.createElement("span");
    name.className = "list__name";
    name.textContent = friend.display_name || friend.username;

    const dot = document.createElement("span");
    dot.className = `dot${friend.online ? " is-online" : ""}`;
    dot.title = friend.online ? "online" : "offline";

    item.append(avatar, name, dot);
    list.appendChild(item);
  }
}

export function setFriendPresence(userId, online) {
  // Cheap targeted update: find the row by its stored user id.
  const list = el("friends-list");
  if (!list) return;
  for (const item of list.children) {
    if (item.dataset.userId === userId) {
      const dot = item.querySelector(".dot");
      if (dot) dot.className = `dot${online ? " is-online" : ""}`;
    }
  }
}

// -- viewers ---------------------------------------------------------------
export function renderViewers(viewers) {
  const list = el("viewers-list");
  if (!list) return;
  list.replaceChildren();

  if (!viewers.length) {
    list.appendChild(emptyItem("Nobody is watching yet."));
    return;
  }

  for (const viewer of viewers) {
    const item = document.createElement("li");
    item.className = "list__item";

    const avatar = document.createElement("span");
    avatar.className = "list__avatar";
    avatar.textContent = (viewer.display_name || viewer.username || "?").slice(0, 1).toUpperCase();

    const name = document.createElement("span");
    name.className = "list__name";
    name.textContent = viewer.display_name || viewer.username;

    const meta = document.createElement("span");
    meta.className = "list__meta";
    const bits = [viewer.quality];
    if (viewer.paused) bits.push("paused");
    if (viewer.rtt_ms) bits.push(`${Math.round(viewer.rtt_ms)} ms`);
    meta.textContent = bits.join(" · ");

    item.append(avatar, name, meta);
    list.appendChild(item);
  }

  const count = el("viewer-count");
  if (count) count.textContent = `${viewers.length} viewer${viewers.length === 1 ? "" : "s"}`;
}

function emptyItem(text) {
  const item = document.createElement("li");
  item.className = "list__empty";
  item.textContent = text;
  return item;
}

// -- status ----------------------------------------------------------------
export function setLive(live, viewerCount) {
  const pill = el("live-pill");
  if (pill) {
    pill.textContent = live ? "live" : "offline";
    pill.className = `pill ${live ? "pill--on" : "pill--off"}`;
  }
  const message = el("stage-message");
  const placeholder = el("stage-placeholder");
  const watch = el("watch-btn");
  if (placeholder) placeholder.classList.toggle("is-hidden", live);
  if (message && !live) message.textContent = "The stream is offline.";
  if (watch) watch.hidden = !live;
  if (typeof viewerCount === "number") {
    const count = el("viewer-count");
    if (count) count.textContent = `${viewerCount} viewer${viewerCount === 1 ? "" : "s"}`;
  }
}

export function setSocketState(state) {
  const dot = el("socket-pill");
  if (!dot) return;
  const online = ["connected", "connecting"].includes(state);
  dot.className = `dot${online ? " is-online" : ""}`;
  dot.title = `signaling: ${state}`;
}

export function setStats(stats) {
  const badge = el("stats-badge");
  if (!badge) return;
  if (!stats) {
    badge.hidden = true;
    return;
  }
  badge.hidden = false;
  badge.textContent = [
    `${stats.kbps} kb/s`,
    `${stats.fps} fps`,
    stats.width ? `${stats.width}×${stats.height}` : null,
  ]
    .filter(Boolean)
    .join(" · ");
}

// -- encoder settings ------------------------------------------------------
/**
 * Fill the audio device list from what the server found on this machine.
 * A saved device that is no longer plugged in stays visible, so opening the
 * panel cannot silently switch it.
 */
function fillAudioDevices(data) {
  const select = el("settings-audio-source");
  if (!select || select.tagName !== "SELECT") return;

  const current = data.audio_source || "";
  const fallback = data.audio_source_default || "";
  const options = [["", fallback ? `Default (${fallback})` : "Default device"]];
  for (const device of data.audio_devices || []) {
    options.push([
      device.name,
      device.loopback ? `${device.label} - system sound` : device.label,
    ]);
  }
  if (current && !options.some(([value]) => value === current)) {
    options.push([current, `${current} - not seen right now`]);
  }

  select.replaceChildren();
  for (const [value, label] of options) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    select.appendChild(option);
  }
  select.value = current;
}

export function editSettingsForm(data) {
  const select = el("settings-backend");
  if (!select) return;
  select.replaceChildren();

  // Auto and software are always valid; hardware encoders are offered but
  // disabled when the startup probe did not find them on this machine.
  const options = [
    ["auto", "Auto - best encoder on this PC"],
    ["raw", "Software (any GPU, or none)"],
  ];
  for (const [key, label] of Object.entries(data.backend_labels || {})) {
    options.push([key, data.available_backends?.[key] ? label : `${label} - not detected`]);
  }

  for (const [value, label] of options) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    option.disabled = value !== "auto" && value !== "raw" && !data.available_backends?.[value];
    select.appendChild(option);
  }
  select.value = data.capture_backend;

  const setValue = (id, value) => {
    const node = el(id);
    if (node) node.value = value ?? "";
  };
  setValue("settings-width", data.width);
  setValue("settings-height", data.height);
  setValue("settings-fps", data.fps);
  setValue("settings-keyframe", data.keyframe_interval_s);
  setValue("settings-bitrate", data.bitrate_kbps);
  setValue("settings-max-bitrate", data.max_bitrate_kbps);
  setValue("settings-max-viewers", data.max_viewers);
  setValue("settings-audio-bitrate", data.audio_bitrate_kbps);
  setValue("settings-capture-size", data.capture_size);
  setValue("settings-host", data.host);
  setValue("settings-port", data.port);
  setValue("settings-ice", data.ice_servers_text);
  setValue("settings-nvenc-preset", data.nvenc_preset || "p1");
  setValue("settings-viewer-policy", data.viewer_policy || "friends");
  setValue("settings-log-level", data.log_level || "INFO");
  fillAudioDevices(data);
  setValue("settings-preferred-codec", data.preferred_codec || "H264");
  setValue("settings-signaling-rate", data.signaling_per_minute);
  setValue("settings-signaling-burst", data.signaling_burst);
  setValue("settings-login-rate", data.login_per_minute);
  setValue("settings-login-burst", data.login_burst);
  el("settings-audio-enabled").checked = Boolean(data.audio_enabled);
  el("settings-capture-mouse").checked = Boolean(data.capture_mouse);

  const notes = [];
  if (data.env_backend_override) {
    notes.push(`VIDEO_BACKEND=${data.env_backend_override} in .env overrides the saved choice`);
  }
  if (data.streaming) notes.push("stop the stream to change settings");
  if (!Object.values(data.available_backends || {}).some(Boolean)) {
    notes.push("no hardware encoder detected - using software encoding");
  }

  el("settings-summary").textContent = `ffmpeg: ${data.ffmpeg_version}`;
  el("settings-backend-hint").textContent = notes.join(" · ");

  // Recording: codec, container, bitrate and target folder.
  setValue("settings-recording-codec", data.recording_codec || "auto");
  setValue("settings-recording-container", data.recording_container || "mkv");
  setValue("settings-recording-dir", data.recording_directory || "");
  setValue("settings-recording-bitrate", data.recording_bitrate_kbps);

  const av1 = Object.values(data.av1_backends || {}).some(Boolean) || Boolean(data.av1_software);
  const recordingNotes = [
    // An empty encoder means the chosen codec cannot run here; the label is
    // then the reason ("AV1 is not available on this machine ...").
    data.recording_encoder
      ? `Record button uses: ${data.recording_label}`
      : data.recording_label || "Recording unavailable",
  ];
  if (!av1) recordingNotes.push("no AV1 encoder on this PC - H.264 is used instead");
  el("settings-recording-hint").textContent = recordingNotes.join(" · ");

  // Network: what actually runs, plus the restart and .env caveats.
  const networkNotes = [
    `running on ${data.host}:${data.port}`,
    "a new address or port applies after restarting the app",
  ];
  if (data.env_host_override) {
    networkNotes.push(`HOST=${data.env_host_override} in .env overrides the saved address`);
  }
  if (data.env_port_override) {
    networkNotes.push(`PORT=${data.env_port_override} in .env overrides the saved port`);
  }
  el("settings-network-hint").textContent = networkNotes.join(" · ");

  // Audio device: what would really be captured if you started now, and why it
  // is not running when the machine has no loopback device.
  const devices = data.audio_devices || [];
  const chosen = devices.find((device) => device.name === data.audio_source);
  const captureSource = chosen ? chosen.label : data.audio_source || data.audio_source_default;
  const audioNotes = [`capturing from: ${captureSource}`];
  if (data.audio_enabled && devices.length === 0) {
    // The list can be empty on a machine with no pactl/ffmpeg yet; the saved
    // (or default) source is still tried, so this is a note, not a failure.
    audioNotes.push("no device list from this PC - the saved source is used as-is");
  } else if (data.audio_enabled && !devices.some((device) => device.loopback)) {
    audioNotes.push(
      "no system-sound device found - install VB-Cable or enable Stereo Mix (Windows) so viewers hear the PC",
    );
  }
  if (data.audio_error) audioNotes.push(`audio problem: ${data.audio_error}`);
  audioNotes.push("a new device applies on the next Start stream");
  el("settings-audio-hint").textContent = audioNotes.join(" · ");

  // Rate limits are built into token buckets at startup, so they need a restart.
  el("settings-limits-hint").textContent =
    "a change applies after restarting the app";

  // Log level: what runs now, plus the restart and .env caveats.
  const logNotes = [`current level: ${data.log_level}`];
  if (data.env_log_override) {
    logNotes.push(`LOG_LEVEL=${data.env_log_override} in .env overrides the saved level`);
  }
  logNotes.push("a new level applies after restarting the app");
  el("settings-log-hint").textContent = logNotes.join(" · ");

  renderEncoderChips(data);
  el("settings-save").disabled = Boolean(data.streaming);
}

function renderEncoderChips(data) {
  const host = el("settings-chips");
  if (!host) return;
  host.replaceChildren();

  const add = (text, kind = "") => {
    const chip = document.createElement("span");
    chip.className = `chip${kind ? ` ${kind}` : ""}`;
    chip.textContent = text;
    host.appendChild(chip);
  };

  const running = data.backend_labels?.[data.active_backend] || "software (raw capture)";
  add(`running: ${running}`, "chip--accent");

  // Only what actually works here, so the row stays short and readable.
  for (const [key, label] of Object.entries(data.backend_labels || {})) {
    if (data.available_backends?.[key]) add(`${label} H.264`, "chip--on");
  }

  const av1Labels = Object.entries(data.backend_labels || {})
    .filter(([key]) => data.av1_backends?.[key])
    .map(([, label]) => `${label} AV1`);
  if (data.av1_software) av1Labels.push(`software ${data.av1_software}`);
  if (av1Labels.length) av1Labels.forEach((label) => add(label, "chip--on"));
  else add("no AV1 encoder", "");
}

// -- recording -------------------------------------------------------------
export function setRecording(status) {
  const button = el("record-btn");
  if (!button) return;
  const on = Boolean(status?.recording);
  button.classList.toggle("btn--danger", on);

  if (on) {
    const total = Math.max(0, Math.round(status.seconds || 0));
    const mm = String(Math.floor(total / 60)).padStart(2, "0");
    const ss = String(total % 60).padStart(2, "0");
    button.textContent = `■ Stop recording ${mm}:${ss}`;
    button.title = `${status.label || status.codec} → ${status.path}`;
  } else {
    button.textContent = "● Record";
    button.title = status?.path ? `last recording: ${status.path}` : "Record the stream to a file";
  }
}

export function setBroadcasterControls(isLive) {
  const start = el("start-stream-btn");
  const stop = el("stop-stream-btn");
  if (start) start.hidden = isLive;
  if (stop) stop.hidden = !isLive;
}

export { $, $$ };
