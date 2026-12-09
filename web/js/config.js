/**
 * The dedicated settings page, served at /config.
 *
 * Same endpoint as the in-app dialog (`/api/settings`, owner only), same form
 * markup - this page just has the whole window and its own address, which is
 * easier to keep open on a second screen.
 */

import { ApiError, api } from "./api.js";
import { buildSettingsPatch, mountSettingsForm } from "./settings.js";
import * as ui from "./ui.js";

const state = { settings: null };

function showGate(message, linkLabel, href) {
  ui.el("config-gate-text").textContent = message;
  const link = ui.el("config-gate-link");
  link.textContent = linkLabel;
  link.href = href;
  ui.el("config-gate").hidden = false;
  ui.el("config-form-card").hidden = true;
}

function showForm() {
  ui.el("config-gate").hidden = true;
  ui.el("config-form-card").hidden = false;
}

function showStatus() {
  const pill = ui.el("config-live");
  const live = Boolean(state.settings?.streaming);
  pill.hidden = false;
  pill.textContent = live ? "live - stop it to save" : "stream offline";
  pill.className = `pill ${live ? "pill--on" : "pill--off"}`;
}

async function load() {
  state.settings = await api.settings();
  ui.editSettingsForm(state.settings);
  ui.el("settings-error").hidden = true;
  showStatus();
  showForm();
}

async function save(event) {
  event.preventDefault();
  const error = ui.el("settings-error");
  const button = ui.el("settings-save");
  error.hidden = true;
  button.disabled = true;

  try {
    state.settings = await api.updateSettings(buildSettingsPatch());
    ui.editSettingsForm(state.settings);
    showStatus();
    ui.toast("Settings saved - they apply on the next Start stream.");
  } catch (err) {
    error.textContent = err.message || "Could not save settings";
    error.hidden = false;
    button.disabled = Boolean(state.settings?.streaming);
  }
}

function wire(form) {
  // On this page "Cancel" means "go back to the room", not "close a dialog".
  const cancel = ui.el("settings-cancel");
  if (cancel) {
    cancel.textContent = "Back to the room";
    cancel.addEventListener("click", () => {
      location.href = "/";
    });
  }
  form?.addEventListener("submit", save);

  ui.el("config-logout").addEventListener("click", () => {
    api.logout();
    location.href = "/";
  });
}

async function boot() {
  try {
    const host = await mountSettingsForm();
    wire(host.querySelector("#settings-form"));
  } catch (error) {
    showGate(error.message || "Could not load the settings form.", "Back to the room", "/");
    return;
  }

  if (!api.isAuthenticated) {
    showGate(
      "You are not signed in. Sign in on the room page, then open this page again.",
      "Go to sign in",
      "/",
    );
    return;
  }

  try {
    const me = await api.me();
    if (!me.is_broadcaster) {
      showGate(
        "Only the stream owner can change these settings. Sign in as the owner to edit them.",
        "Back to the stream",
        "/",
      );
      return;
    }
    ui.el("config-user").textContent = me.display_name || me.username;
    await load();
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      api.logout();
      showGate("Your session expired. Sign in again on the room page.", "Go to sign in", "/");
      return;
    }
    showGate(error.message || "Could not load the settings.", "Try again", "/config");
  }
}

boot();
