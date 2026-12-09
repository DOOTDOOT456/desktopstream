/**
 * Settings form plumbing shared by the in-app dialog and the /config page.
 *
 * The markup lives once, in web/settings-form.html, and is mounted into
 * `#settings-slot` on either page. Only the owner's own machine is configured
 * here, so both surfaces talk to the same owner-only `/api/settings` endpoint.
 */

import { el } from "./ui.js";

export async function mountSettingsForm(selector = "#settings-slot") {
  const host = document.querySelector(selector);
  if (!host) throw new Error(`no ${selector} to mount the settings form into`);
  if (host.dataset.mounted) return host;

  const response = await fetch("/settings-form.html", { cache: "no-cache" });
  if (!response.ok) throw new Error(`could not load the settings form (HTTP ${response.status})`);
  host.innerHTML = await response.text();
  host.dataset.mounted = "1";
  return host;
}

// Field name on the API -> input id in the form.
const NUMERIC = {
  width: "settings-width",
  height: "settings-height",
  fps: "settings-fps",
  keyframe_interval_s: "settings-keyframe",
  bitrate_kbps: "settings-bitrate",
  max_bitrate_kbps: "settings-max-bitrate",
  max_viewers: "settings-max-viewers",
  port: "settings-port",
  audio_bitrate_kbps: "settings-audio-bitrate",
  signaling_per_minute: "settings-signaling-rate",
  signaling_burst: "settings-signaling-burst",
  login_per_minute: "settings-login-rate",
  login_burst: "settings-login-burst",
  recording_bitrate_kbps: "settings-recording-bitrate",
};

const text = (id) => (el(id)?.value ?? "").trim();

/** Read the form into the partial update the API expects. */
export function buildSettingsPatch() {
  const patch = {
    capture_size: text("settings-capture-size"),
    audio_enabled: Boolean(el("settings-audio-enabled")?.checked),
    capture_mouse: Boolean(el("settings-capture-mouse")?.checked),
    capture_backend: el("settings-backend")?.value,
    recording_codec: el("settings-recording-codec")?.value,
    recording_container: el("settings-recording-container")?.value,
    recording_directory: text("settings-recording-dir"),
    host: text("settings-host"),
    ice_servers_text: el("settings-ice")?.value ?? "",
    nvenc_preset: el("settings-nvenc-preset")?.value,
    viewer_policy: el("settings-viewer-policy")?.value,
    log_level: el("settings-log-level")?.value,
    audio_source: text("settings-audio-source"),
    preferred_codec: el("settings-preferred-codec")?.value,
  };

  // Empty inputs are omitted, never sent as 0/NaN: the server validates ranges.
  for (const [field, id] of Object.entries(NUMERIC)) {
    const value = Number.parseInt(el(id)?.value ?? "", 10);
    if (Number.isFinite(value)) patch[field] = value;
  }
  return patch;
}
