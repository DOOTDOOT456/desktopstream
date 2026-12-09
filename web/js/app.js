/**
 * Client bootstrap.
 *
 * One `ViewerSession` per tab carries signaling + chat + presence. The UI is
 * derived state: every inbound message updates `state`, then a render function
 * paints the parts that changed.
 */

import { api } from "./api.js";
import { ViewerSession } from "./rtc.js";
import { buildSettingsPatch, mountSettingsForm } from "./settings.js";
import { maybeStartTutorial, startTutorial } from "./tutorial.js";
import * as ui from "./ui.js";

const state = {
  session: null,
  user: null,
  isBroadcaster: false,
  live: false,
  watching: false,
  paused: false,
  muted: false,
  quality: "720p",
  friends: [],
  settings: null,
};

const video = ui.el("remote-video");

// =============================================================================
// Boot
// =============================================================================
async function boot() {
  ui.el("login-screen").hidden = true;
  ui.el("app-screen").hidden = false;

  const me = await api.me();
  state.user = me;
  state.isBroadcaster = Boolean(me.is_broadcaster);
  ui.el("current-user").textContent = me.display_name || me.username;
  ui.el("broadcaster-controls").hidden = !state.isBroadcaster;
  ui.el("settings-btn").hidden = !state.isBroadcaster;
  ui.el("record-btn").hidden = !state.isBroadcaster;
  ui.setBroadcasterControls(false);

  await attachSession();
  refreshRecording();

  // First sign-in in this browser = first time the app was opened here.
  maybeStartTutorial();
}

async function attachSession() {
  const session = new ViewerSession({
    onEvent: handleEvent,
    onStream: (stream) => {
      video.srcObject = stream;
      video.play().catch(() => {
        ui.toast("Click the video to enable audio playback.");
      });
    },
    onStateChange: (connectionState) => {
      ui.setSocketState(connectionState);
      if (connectionState === "connected") ui.toast("Connected to the stream.");
    },
  });
  state.session = session;

  try {
    await session.connect();
  } catch (error) {
    ui.toast("Signaling unavailable. Is the server running?", "error");
    throw error;
  }
}

// =============================================================================
// Inbound events
// =============================================================================
function handleEvent(message) {
  switch (message.type) {
    case "hello":
      onHello(message);
      break;

    case "stream":
      applyStreamState(Boolean(message.live));
      break;

    case "viewers":
      ui.renderViewers(message.viewers || []);
      break;

    case "chat":
      ui.appendChat(message, state.user?.id);
      break;

    case "reaction":
      ui.burstReaction(message.emoji);
      break;

    case "presence":
      onPresence(message);
      break;

    case "control":
      onControlEcho(message);
      break;

    case "stats":
      ui.setStats(message);
      break;

    case "error":
      ui.toast(message.error?.message || "Request failed", "error");
      break;

    case "log":
      ui.toast(message.text);
      break;

    default:
      break;
  }
}

async function onHello(message) {
  state.friends = message.friends || [];
  ui.renderFriends(state.friends);
  ui.renderViewers(message.viewers || []);

  (message.history || []).forEach((entry) => ui.appendChat(entry, state.user?.id));

  if (message.is_broadcaster) {
    state.isBroadcaster = true;
    ui.el("broadcaster-controls").hidden = false;
  }

  const live = Boolean(message.stream?.live);
  ui.setLive(live, message.stream?.viewer_count ?? 0);
  ui.setBroadcasterControls(live);
  applyStreamState(live, { silent: true });
}

function applyStreamState(live, { silent = false } = {}) {
  const changed = state.live !== live;
  state.live = live;
  ui.setLive(live);
  ui.setBroadcasterControls(live);

  if (live && !state.watching) {
    startWatching().catch(() => {});
  } else if (!live && state.watching) {
    stopWatching();
    if (!silent && changed) ui.systemMessage("Stream went offline.");
  }
}

async function startWatching() {
  if (!state.session || state.watching) return;
  state.watching = true;
  try {
    await state.session.watch();
  } catch (error) {
    state.watching = false;
    ui.toast(error.message || "Could not start playback", "error");
  }
}

function stopWatching() {
  state.watching = false;
  state.session?.stopWatching();
  video.srcObject = null;
  ui.setStats(null);
}

function onPresence(message) {
  const friend = state.friends.find((entry) => entry.id === message.user_id);
  if (friend) friend.online = Boolean(message.online);
  ui.renderFriends(state.friends);
}

function onControlEcho(message) {
  if (message.action === "set_quality" && message.applied && message.value) {
    state.quality = message.value;
    const select = ui.el("quality-select");
    if (select) select.value = message.value;
  }
  if (message.action === "pause") state.paused = true;
  if (message.action === "resume") state.paused = false;
  setPauseLabel();
}

function setPauseLabel() {
  const button = ui.el("pause-btn");
  if (!button) return;
  button.textContent = state.paused ? "Resume" : "Pause";
  button.dataset.icon = state.paused ? "▶" : "⏸";
}

// =============================================================================
// Encoder settings (stream owner only)
// =============================================================================
async function openSettings() {
  try {
    state.settings = await api.settings();
    ui.editSettingsForm(state.settings);
    ui.el("settings-error").hidden = true;
    ui.el("settings-dialog").showModal();
  } catch (error) {
    ui.toast(error.message || "Could not load settings", "error");
  }
}

async function saveSettings(event) {
  event.preventDefault();
  const error = ui.el("settings-error");
  const button = ui.el("settings-save");
  error.hidden = true;
  button.disabled = true;

  const patch = buildSettingsPatch();

  try {
    state.settings = await api.updateSettings(patch);
    ui.editSettingsForm(state.settings);
    ui.toast("Settings saved - they apply on the next Start stream.");
  } catch (err) {
    error.textContent = err.message || "Could not save settings";
    error.hidden = false;
    button.disabled = Boolean(state.settings?.streaming);
  }
}

// =============================================================================
// Recording (stream owner only)
// =============================================================================
let lastRecording = null;

async function refreshRecording() {
  if (!state.isBroadcaster || !api.isAuthenticated) return;
  try {
    const status = await api.recordingStatus();
    // ffmpeg can die mid-recording (driver reset, disk full); say so once.
    if (status.error && lastRecording?.recording) ui.toast(status.error, "error");
    lastRecording = status;
    ui.setRecording(status);
  } catch {
    /* a dropped poll is not worth a toast */
  }
}

async function toggleRecording() {
  const button = ui.el("record-btn");
  button.disabled = true;
  try {
    const status = lastRecording?.recording
      ? await api.stopRecording()
      : await api.startRecording();
    lastRecording = status;
    ui.setRecording(status);
    if (status.recording) ui.toast(`Recording with ${status.label}`);
    else if (status.path) ui.toast(`Recording saved: ${status.path}`);
  } catch (error) {
    ui.toast(error.message || "Recording failed", "error");
  } finally {
    button.disabled = false;
  }
}

// =============================================================================
// UI wiring
// =============================================================================
function wireUi() {
  // -- login ---------------------------------------------------------------
  ui.el("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const error = ui.el("login-error");
    error.hidden = true;
    const button = ui.el("login-submit");
    button.disabled = true;

    try {
      await api.login(ui.el("login-username").value.trim(), ui.el("login-password").value);
      await boot();
    } catch (err) {
      error.textContent = err.message || "Sign in failed";
      error.hidden = false;
    } finally {
      button.disabled = false;
    }
  });

  ui.el("logout-btn").addEventListener("click", () => {
    state.session?.close();
    api.logout();
    location.reload();
  });

  // -- chat / reactions ----------------------------------------------------
  ui.el("chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const input = ui.el("chat-input");
    const text = input.value.trim();
    if (!text || !state.session) return;
    state.session.chat(text);
    input.value = "";
  });

  document.querySelectorAll(".reaction").forEach((button) => {
    button.addEventListener("click", () => {
      state.session?.react(button.dataset.emoji);
      ui.burstReaction(button.dataset.emoji);
    });
  });

  // -- controls ------------------------------------------------------------
  ui.el("quality-select").addEventListener("change", (event) => {
    state.quality = event.target.value;
    state.session?.control("set_quality", event.target.value);
  });

  ui.el("pause-btn").addEventListener("click", () => {
    state.paused = !state.paused;
    state.session?.control(state.paused ? "pause" : "resume");
    setPauseLabel();
  });

  ui.el("mute-btn").addEventListener("click", () => {
    state.muted = !state.muted;
    video.muted = state.muted;
    ui.el("mute-btn").textContent = state.muted ? "Unmute" : "Mute";
    ui.el("mute-btn").dataset.icon = state.muted ? "🔇" : "🔊";
  });

  // Fullscreen works for viewers and the broadcaster alike.
  ui.el("fullscreen-btn").addEventListener("click", async () => {
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else await ui.el("stage-frame").requestFullscreen();
    } catch {
      ui.toast("Fullscreen is not available in this browser.", "error");
    }
  });

  // -- broadcaster ---------------------------------------------------------
  ui.el("start-stream-btn").addEventListener("click", async () => {
    try {
      const info = await api.startStream();
      ui.toast("Capture started.");
      applyStreamState(Boolean(info.live));
    } catch (error) {
      ui.toast(error.message || "Could not start capture", "error");
    }
  });

  ui.el("stop-stream-btn").addEventListener("click", async () => {
    try {
      await api.stopStream();
      ui.toast("Capture stopped.");
      stopWatching();
      applyStreamState(false);
    } catch (error) {
      ui.toast(error.message || "Could not stop capture", "error");
    }
  });

  // -- recording -----------------------------------------------------------
  ui.el("record-btn").addEventListener("click", () => toggleRecording());
  setInterval(refreshRecording, 3000);

  // -- tour ----------------------------------------------------------------
  ui.el("tour-btn")?.addEventListener("click", () => startTutorial());

  // -- encoder settings ----------------------------------------------------
  ui.el("settings-btn").addEventListener("click", () => openSettings());
  ui.el("settings-cancel")?.addEventListener("click", () => ui.el("settings-dialog").close());
  ui.el("settings-form")?.addEventListener("submit", saveSettings);

  // -- stage ---------------------------------------------------------------
  ui.el("watch-btn").addEventListener("click", () => startWatching());
  video.addEventListener("click", () => {
    if (video.paused) video.play().catch(() => {});
  });

  // -- sidebar tabs --------------------------------------------------------
  document.querySelectorAll(".tabs__btn").forEach((button) => {
    button.addEventListener("click", () => {
      document.querySelectorAll(".tabs__btn").forEach((other) => other.classList.remove("is-active"));
      document.querySelectorAll(".panel").forEach((panel) => panel.classList.remove("is-active"));
      button.classList.add("is-active");
      document.querySelector(`.panel[data-panel="${button.dataset.tab}"]`)?.classList.add("is-active");
      if (button.dataset.tab === "viewers") state.session?.requestViewers();
    });
  });

  // Refresh the sidebar when the tab regains focus (badge counts go stale).
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && state.session?.wsReady) {
      state.session.requestViewers();
    }
  });
}

// =============================================================================
// Static hosts (GitHub Pages)
// =============================================================================
// These files can be published as a plain site (see .github/workflows/pages.yml).
// Such a host serves files only: a sign-in POST to /api/auth/login comes back as
// "405 Method Not Allowed". Say that in the page instead of letting people try.
function isStaticPreview() {
  return (
    /\.github\.io$/.test(location.hostname) ||
    /\.pages\.dev$/.test(location.hostname) ||
    location.protocol === "file:"
  );
}

function showStaticPreview() {
  const form = ui.el("login-form");
  const error = ui.el("login-error");
  const button = ui.el("login-submit");

  error.hidden = true;
  form.querySelectorAll("input, button").forEach((node) => {
    node.disabled = true;
  });
  button.textContent = "Preview only";

  const note = document.createElement("p");
  note.className = "login__preview";
  note.textContent =
    "Static preview. This page is hosted as plain files, without the app, so " +
    "sign-in cannot work here. Start desktopstream.exe on your PC, then open " +
    "http://127.0.0.1:8000 to sign in and stream.";
  error.before(note);
}

// =============================================================================
// Entry point
// =============================================================================
async function main() {
  if (isStaticPreview()) {
    showStaticPreview();
    return;
  }

  // The settings form is a shared fragment (also used by /config), so it is
  // fetched once before the dialog's buttons are wired to it.
  try {
    await mountSettingsForm();
  } catch {
    ui.toast("Could not load the settings form.", "error");
  }

  wireUi();

  if (api.isAuthenticated) {
    boot().catch(() => {
      api.logout();
      ui.el("app-screen").hidden = true;
      ui.el("login-screen").hidden = false;
    });
  }
}

main();
