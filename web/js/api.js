/**
 * REST client.
 *
 * Access tokens are short lived (15 min by default). Every request that gets a
 * 401 first tries a single refresh, then replays once - concurrent 401s share
 * the same in-flight refresh promise so a burst of requests does not rotate the
 * refresh token repeatedly.
 *
 * Tokens live in localStorage, which is acceptable for this single-origin app
 * served over HTTPS. If you add third-party scripts later, move to an
 * HttpOnly cookie session issued by the server.
 */

const STORAGE_KEY = "desktopstream.tokens";

export class ApiError extends Error {
  constructor(message, status, code) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

class Api {
  constructor() {
    this.base = "";
    this._tokens = this._load();
    this._refreshing = null;
  }

  // -- token storage --------------------------------------------------------
  _load() {
    try {
      return JSON.parse(localStorage.getItem(STORAGE_KEY) || "null");
    } catch {
      return null;
    }
  }

  _save(tokens) {
    this._tokens = tokens;
    if (tokens) localStorage.setItem(STORAGE_KEY, JSON.stringify(tokens));
    else localStorage.removeItem(STORAGE_KEY);
  }

  get isAuthenticated() {
    return Boolean(this._tokens?.access_token);
  }

  get accessToken() {
    return this._tokens?.access_token || "";
  }

  logout() {
    this._save(null);
  }

  // -- transport ------------------------------------------------------------
  async _fetch(path, { method = "GET", body, auth = true } = {}) {
    const headers = {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (auth && this.accessToken) headers.Authorization = `Bearer ${this.accessToken}`;

    const response = await fetch(`${this.base}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });

    if (response.status === 204) return null;

    const text = await response.text();
    const data = text ? safeJson(text) : null;

    if (!response.ok) {
      const message = data?.error?.message || response.statusText || "request failed";
      throw new ApiError(message, response.status, data?.error?.code);
    }
    return data;
  }

  async request(path, options = {}, retried = false) {
    try {
      return await this._fetch(path, options);
    } catch (error) {
      const expired = error instanceof ApiError && error.status === 401 && !retried;
      const refreshable = options.auth !== false && this._tokens?.refresh_token;
      if (expired && refreshable) {
        await this._refreshOnce();
        return this.request(path, options, true);
      }
      throw error;
    }
  }

  _refreshOnce() {
    // Single-flight: N parallel 401s must not each rotate the refresh token.
    if (!this._refreshing) {
      this._refreshing = this._fetch("/api/auth/refresh", {
        method: "POST",
        body: { refresh_token: this._tokens.refresh_token },
        auth: false,
      })
        .then((tokens) => {
          this._save(tokens);
          return tokens;
        })
        .catch((error) => {
          this.logout();
          throw error;
        })
        .finally(() => {
          this._refreshing = null;
        });
    }
    return this._refreshing;
  }

  // -- endpoints ------------------------------------------------------------
  async login(username, password) {
    const tokens = await this._fetch("/api/auth/login", {
      method: "POST",
      body: { username, password },
      auth: false,
    });
    this._save(tokens);
    return tokens;
  }

  me() {
    return this.request("/api/auth/me");
  }

  friends() {
    return this.request("/api/friends");
  }

  streamInfo() {
    return this.request("/api/stream/info", { auth: false });
  }

  viewers() {
    return this.request("/api/stream/viewers");
  }

  iceConfig() {
    return this.request("/api/stream/ice-config");
  }

  startStream() {
    return this.request("/api/stream/start", { method: "POST" });
  }

  stopStream() {
    return this.request("/api/stream/stop", { method: "POST" });
  }

  recordingStatus() {
    return this.request("/api/recording");
  }

  startRecording() {
    return this.request("/api/recording/start", { method: "POST" });
  }

  stopRecording() {
    return this.request("/api/recording/stop", { method: "POST" });
  }

  settings() {
    return this.request("/api/settings");
  }

  updateSettings(patch) {
    return this.request("/api/settings", { method: "PUT", body: patch });
  }
}

function safeJson(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

export const api = new Api();
