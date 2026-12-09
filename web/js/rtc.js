/**
 * Viewer-side WebRTC session.
 *
 * The server answers; the browser always offers. That keeps the browser simple
 * (no glare handling) and lets the server decide which tracks to attach based
 * on its own configuration.
 *
 * The viewer id is generated locally *before* the offer so trickled ICE
 * candidates can be attributed to the right PeerConnection even if they race
 * ahead of the answer.
 */

import { ApiError, api } from "./api.js";

const MAX_RECONNECT_ATTEMPTS = 6;

export class ViewerSession {
  constructor({ onEvent, onStream, onStateChange }) {
    this.onEvent = onEvent;
    this.onStream = onStream;
    this.onStateChange = onStateChange;

    this.viewerId = crypto.randomUUID();
    this.pc = null;
    this.channel = null;
    this.ws = null;
    this.wsReady = false;
    this.connected = false;
    this._attempts = 0;
    this._reconnectTimer = null;
    this._statsTimer = null;
    this._closed = false;
    // True while the app wants media. Prevents an automatic re-negotiation
    // when the server closes the session because the stream went offline.
    this.watching = false;
  }

  // -- signaling socket -----------------------------------------------------
  async connect() {
    if (this._closed) return;
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const url = `${scheme}://${location.host}/ws?token=${encodeURIComponent(api.accessToken)}`;

    await new Promise((resolve, reject) => {
      const ws = new WebSocket(url);
      this.ws = ws;
      let settled = false;

      ws.onopen = () => {
        this.wsReady = true;
        this._attempts = 0;
        settled = true;
        resolve();
      };

      ws.onmessage = (event) => {
        let message;
        try {
          message = JSON.parse(event.data);
        } catch {
          return;
        }
        this._handle(message);
      };

      ws.onclose = (event) => {
        this.wsReady = false;
        this._setState("disconnected");
        // 4401/4403 are deliberate rejections: do not retry them.
        if (event.code === 4401 || event.code === 4403) {
          if (!settled) reject(new ApiError("signaling rejected", 401, "unauthorized"));
          return;
        }
        if (!settled) {
          settled = true;
          reject(new ApiError("signaling unavailable", 0, "socket"));
          return;
        }
        this._scheduleReconnect();
      };

      ws.onerror = () => {
        if (!settled) {
          settled = true;
          reject(new ApiError("signaling unavailable", 0, "socket"));
        }
      };
    });
  }

  _scheduleReconnect() {
    if (this._closed || this._reconnectTimer) return;
    if (this._attempts >= MAX_RECONNECT_ATTEMPTS) {
      this.onEvent({ type: "log", text: "Signaling lost. Reload to reconnect." });
      return;
    }
    this._attempts += 1;
    const delay = Math.min(1000 * 2 ** (this._attempts - 1), 15000);
    this._reconnectTimer = setTimeout(async () => {
      this._reconnectTimer = null;
      try {
        await this.connect();
        // Re-negotiate: the old PeerConnection died with the old session.
        await this.watch();
      } catch {
        this._scheduleReconnect();
      }
    }, delay);
  }

  send(message) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(message));
      return true;
    }
    return false;
  }

  _handle(message) {
    switch (message.type) {
      case "hello":
        this.onEvent(message);
        break;
      case "answer":
        this._applyAnswer(message).catch((error) =>
          this.onEvent({ type: "error", message: `negotiation failed: ${error.message}` }),
        );
        break;
      case "ice":
        this._addRemoteCandidate(message.candidate);
        break;
      default:
        // chat / reaction / presence / viewers / stream / control / error
        this.onEvent(message);
    }
  }

  // -- media ----------------------------------------------------------------
  async watch() {
    if (!this.wsReady) throw new Error("signaling is not connected");
    this._teardownPeer();

    let iceServers = [];
    try {
      const config = await api.iceConfig();
      iceServers = config.ice_servers || [];
    } catch (error) {
      this.onEvent({ type: "log", text: "Using STUN-less ICE configuration." });
    }

    const pc = new RTCPeerConnection({
      iceServers,
      bundlePolicy: "max-bundle",
      rtcpMuxPolicy: "require",
    });
    this.pc = pc;
    this.watching = true;

    pc.addTransceiver("video", { direction: "recvonly" });
    pc.addTransceiver("audio", { direction: "recvonly" });

    const channel = pc.createDataChannel("stream", { ordered: true });
    this.channel = channel;
    channel.onopen = () => this._setState("connected");
    channel.onmessage = (event) => {
      try {
        this.onEvent(JSON.parse(event.data));
      } catch {
        /* ignore malformed */
      }
    };

    pc.ontrack = (event) => {
      const stream = event.streams[0] || new MediaStream([event.track]);
      this.onStream(stream);
    };

    pc.onicecandidate = (event) => {
      if (event.candidate) {
        this.send({ type: "ice", viewer_id: this.viewerId, candidate: event.candidate.toJSON() });
      }
    };

    pc.onconnectionstatechange = () => {
      const state = pc.connectionState;
      this._setState(state);
      if (state === "failed" && this.watching && !this._closed) {
        // ICE gave up (network change). One clean re-negotiation usually fixes it.
        this.watch().catch(() => {});
      }
    };

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    this.send({ type: "offer", sdp: offer.sdp, viewer_id: this.viewerId });
  }

  async _applyAnswer(message) {
    if (!this.pc) return;
    if (message.viewer_id) this.viewerId = message.viewer_id;
    await this.pc.setRemoteDescription({ type: "answer", sdp: message.sdp });
    this._startStats();
  }

  async _addRemoteCandidate(candidate) {
    if (!this.pc || !candidate) return;
    try {
      await this.pc.addIceCandidate(candidate);
    } catch {
      // Stale candidate from a previous negotiation: safe to ignore.
    }
  }

  // -- control --------------------------------------------------------------
  control(action, value) {
    const payload = { type: "control", action, value };
    // Prefer the DataChannel: it is direct, ordered and encrypted per session.
    if (this.channel && this.channel.readyState === "open") {
      this.channel.send(JSON.stringify(payload));
    } else {
      this.send(payload);
    }
  }

  chat(text) {
    if (this.channel && this.channel.readyState === "open") {
      this.channel.send(JSON.stringify({ type: "chat", text }));
    } else {
      this.send({ type: "chat", text });
    }
  }

  react(emoji) {
    if (this.channel && this.channel.readyState === "open") {
      this.channel.send(JSON.stringify({ type: "reaction", emoji }));
    } else {
      this.send({ type: "reaction", emoji });
    }
  }

  requestViewers() {
    this.send({ type: "viewers" });
  }

  // -- stats ----------------------------------------------------------------
  _startStats() {
    if (this._statsTimer) return;
    let previous = null;
    this._statsTimer = setInterval(async () => {
      if (!this.pc) return;
      const report = await this.pc.getStats();
      let inbound = null;
      report.forEach((stat) => {
        if (stat.type === "inbound-rtp" && stat.kind === "video") inbound = stat;
      });
      if (!inbound) return;

      const now = performance.now();
      let kbps = 0;
      if (previous && now > previous.at) {
        kbps = ((inbound.bytesReceived - previous.bytes) * 8) / (now - previous.at);
      }
      previous = { bytes: inbound.bytesReceived, at: now };

      this.onEvent({
        type: "stats",
        kbps: Math.round(kbps),
        fps: Math.round(inbound.framesPerSecond || 0),
        width: inbound.frameWidth,
        height: inbound.frameHeight,
        jitter: inbound.jitter,
      });
    }, 2000);
  }

  _setState(state) {
    this.connected = state === "connected";
    this.onStateChange?.(state);
  }

  // -- teardown -------------------------------------------------------------
  /** Stop receiving media but keep the signaling socket (chat, presence). */
  stopWatching() {
    this.watching = false;
    this._teardownPeer();
    this._setState("idle");
  }

  _teardownPeer() {
    this.watching = false;
    if (this._statsTimer) {
      clearInterval(this._statsTimer);
      this._statsTimer = null;
    }
    if (this.channel) {
      try {
        this.channel.close();
      } catch {}
      this.channel = null;
    }
    if (this.pc) {
      try {
        this.pc.close();
      } catch {}
      this.pc = null;
    }
  }

  close() {
    this._closed = true;
    if (this._reconnectTimer) clearTimeout(this._reconnectTimer);
    this._reconnectTimer = null;
    this._teardownPeer();
    if (this.ws) {
      try {
        this.ws.close(1000, "client closing");
      } catch {}
      this.ws = null;
    }
  }
}
