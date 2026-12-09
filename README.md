# DesktopStream

Low-latency desktop streaming over WebRTC: your screen and system audio, encrypted
end to end, watchable by a handful of friends in a browser tab. Python/FastAPI +
aiortc on the server, plain HTML/JS on the client, FFmpeg for hardware encoding
(NVIDIA NVENC, Intel Quick Sync or AMD AMF — whichever the machine has).

---

## 1. What it does

| Area | Implementation |
| --- | --- |
| Desktop capture | FFmpeg (`x11grab` / `gdigrab` / `avfoundation`) → decoded frames |
| System audio | FFmpeg PulseAudio/PipeWire monitor source → Opus on the wire |
| Hardware encoding | FFmpeg `h264_nvenc` / `h264_qsv` / `h264_amf` wrapper, one-frame probe, automatic `libx264` fallback |
| Recording | One **Record** button: AV1 on GPUs that encode it (`av1_nvenc` / `av1_qsv` / `av1_amf`), H.264 otherwise |
| Transport | WebRTC (DTLS/SRTP), ICE with optional TURN |
| Multi-viewer | One capture, one decode, N PeerConnections (fan-out at the frame hub) |
| DataChannel | Chat, reactions, per-viewer quality/pause control |
| Signaling | FastAPI WebSocket: offer/answer, trickle ICE, multiplexed chat/presence |
| Auth | JWT access + refresh tokens, scrypt password hashing, token buckets |
| Social | Friends list, multi-tab-aware presence, viewer list |
| Client | Vanilla HTML/CSS/JS: player, chat, friends, viewers, control panel |

---

## 2. Architecture

```
                    ┌──────────────────────────── your desktop ────────────────────────────┐
                    │                                                                      │
  screen ──┐        │  DesktopCapture (ffmpeg)          SystemAudioCapture (ffmpeg)         │
  audio  ──┴──────► │      │  raw yuv420p frames              │  s16le 48k stereo           │
                    │      ▼                                  ▼                             │
                    │  FrameHub("video")                 FrameHub("audio")                  │
                    │   drop-oldest, max 2               drop-oldest, max 4                 │
                    │      │                                  │                             │
                    │      ├──────────► GpuEncoderPipeline ───┼──► GPU encode → file/RTMP/HLS
                    │      │            (egress, 1 encode)    │                             │
                    │      ▼                                  ▼                             │
                    │  ┌────────────────────────────────────────────────┐                   │
                    │  │ BroadcastManager                               │                   │
                    │  │  viewer A: PeerConnection(video, audio, DC)     │                   │
                    │  │  viewer B: PeerConnection(video, audio, DC)     │                   │
                    │  │  viewer C: ...                                  │                   │
                    │  └────────────────────────────────────────────────┘                   │
                    │      ▲                              ▲                                │
                    │  RealtimeHub (WebSocket)        ChatService / PresenceManager          │
                    │      │                              │                                │
                    └──────┼──────────────────────────────┼────────────────────────────────┘
                           │  SDP / ICE / chat / presence │
                    ┌──────┴────────┐              ┌──────┴───────┐
                    │  browser A    │              │  browser B   │
                    │  <video> + DC │              │  <video> + DC│
                    └───────────────┘              └──────────────┘
```

**Request flow**

1. `POST /api/auth/login` → JWT pair. The browser stores it and opens
   `wss://…/ws?token=…`.
2. The socket returns a `hello` snapshot (user, stream state, friends, viewers,
   recent chat) so the UI paints immediately.
3. To watch, the browser creates a PeerConnection with two `recvonly`
   transceivers plus one DataChannel, and sends `{type:"offer"}`.
4. The server checks the viewer policy (friend of the owner), creates a
   PeerConnection, attaches one `VideoTrack` + one `AudioTrack` bound to that
   viewer's mailboxes, and answers. ICE is trickled both ways.
5. Chat and reactions go over the DataChannel when it is open (lowest latency)
   and are mirrored through `ChatService` so late joiners get history.

### On "encode once, fan out RTP packets"

aiortc accepts *frames*, not pre-encoded RTP, so each viewer gets its own encode.
This project therefore fans out at the **decoded frame** level:

* capture and any GPU decode happen **once**, regardless of viewer count;
* each viewer is encoded separately, which is what enables per-viewer quality
  switching without renegotiating SDP;
* `GpuEncoderPipeline` performs one hardware encode for recording/egress, where
  the hardware encoder genuinely does the heavy lifting.

For dozens of viewers the right move is an SFU that forwards RTP packets
(MediaMTX, Janus, LiveKit) instead of re-encoding. The seam is
`BroadcastManager.handle_offer()`: replace the per-viewer `VideoTrack` with a
rented stream from the SFU and nothing else in the app changes. Viewer limits
(`webrtc.max_viewers`) exist because per-viewer encoding is CPU-linear.

---

## 3. Folder structure

```
desktopstream/
├── app/
│   ├── main.py                 # app factory, lifespan, error envelope, static mount
│   ├── settings.py             # YAML + env configuration, validated with pydantic
│   ├── state.py                # AppState composition root (injected via Depends)
│   ├── logging_conf.py
│   ├── api/
│   │   ├── deps.py             # auth dependency, owner guard, rate-limit dependency
│   │   ├── routes_auth.py      # login / refresh / me
│   │   ├── routes_friends.py   # friends + presence snapshot
│   │   ├── routes_stream.py    # info, viewers, ice-config, start/stop
│   │   ├── routes_settings.py  # encoder/quality settings, runtime.yaml (owner only)
│   │   └── routes_ws.py        # signaling WebSocket (SDP, ICE, chat, control)
│   ├── core/
│   │   ├── security.py         # scrypt passwords, JWT issue/verify
│   │   ├── ratelimit.py        # async token bucket
│   │   ├── presence.py         # multi-tab presence + friend notifications
│   │   ├── hub.py              # WebSocket registry, serialised sends
│   │   └── errors.py           # typed errors → stable JSON envelope
│   ├── media/
│   │   ├── capture.py          # desktop + system audio capture (supervised ffmpeg)
│   │   ├── encoder.py          # NVENC/QSV/AMF detection + builders, GPU egress
│   │   ├── fanout.py           # FrameHub / FrameSubscriber (drop-oldest)
│   │   ├── tracks.py           # per-viewer VideoTrack/AudioTrack, quality, pause
│   │   └── peers.py            # PeerConnection manager, DataChannel, viewer list
│   ├── models/schemas.py       # request/response validation
│   └── services/               # users, friends, chat
├── web/
│   ├── index.html              # the room
│   ├── config.html             # the same settings form at /config
│   ├── settings-form.html      # form markup shared by the dialog and /config
│   ├── tutorial.html           # first-run tour cards
│   ├── css/styles.css
│   └── js/{api,rtc,ui,app,settings,config,tutorial}.js
├── config/config.yaml          # bitrate, resolution, TURN, policies
├── deploy/                     # Dockerfile, compose + coturn, systemd unit
├── scripts/                    # dev.sh, build_exe.py
└── tests/test_security.py, test_encoders.py
```

---

## 4. Quickstart

### Requirements

* Python 3.11+
* FFmpeg 6+ on `PATH` (`ffmpeg -encoders | grep -E 'nvenc|qsv|amf'` to see what it was built with)
* A current GPU driver for hardware encoding — NVIDIA, Intel or AMD (software
  fallback works without one)
* Linux with X11/Wayland-XWayland, Windows, or macOS for capture

### Run it

```bash
cd desktopstream
cp .env.example .env                  # then edit JWT_SECRET, ADMIN_PASSWORD
./scripts/dev.sh                      # venv + deps + uvicorn --reload
```

Open <http://localhost:8000>, sign in as the admin account, press **Start stream**,
then sign in from another browser profile (or as a demo user) to watch.

Ship it as a service:

```bash
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

> **Run exactly one worker.** Capture state, presence and viewer sessions live in
> the process. Scaling out means moving presence/signaling to Redis and media to
> an SFU.

### Capture specifics

* **Linux audio** — `pactl list short sources` and pick the `*.monitor` source of
  your sink; set `AUDIO_SOURCE` to it. `@DEFAULT_MONITOR@` follows the default sink.
* **Wayland** — run under XWayland, or swap the input in `capture.py` for
  `-f pipewire -i <node>` (FFmpeg 6+).
* **Windows** — screen capture via `gdigrab`. Set *Capture region* in
  **Settings → Video** so a 4K desktop is grabbed at the size you stream instead
  of being scaled after the pipe. System audio needs a loopback device (VB-Cable,
  VoiceMeeter, or "Stereo Mix"); **Settings → Audio** lists the devices on the PC
  and picks a loopback one automatically.
* **macOS** — `avfoundation` screen device `1`, and a loopback driver
  (BlackHole/Loopback) for system audio. Grant Screen Recording permission to the
  terminal/executable.
* **Multi-monitor / 4K** — set `video.width`/`video.height` to the capture size you
  want; FFmpeg scales before the frames reach the hub.

---

## 5. Configuration

`config/config.yaml` (tunables) — restart to apply:

| Key | Meaning |
| --- | --- |
| `video.width/height/fps` | Capture and scale target; H.264 needs even numbers |
| `video.bitrate_kbps` / `max_bitrate_kbps` | Target + ceiling for the encoder |
| `video.capture_backend` | `auto` (default), `raw`, `nvenc`, `qsv` or `amf`; `auto` uses the best hardware encoder the probe found (see §8.4) |
| `video.keyframe_interval_s` | IDR period; lower = faster recovery on loss |
| `video.nvenc_preset` | NVENC speed/quality `p1` (fastest, default) … `p7` (best); ignored by the other encoders |
| `audio.capture_backend` | `pcm` (single Opus encode) or `opus` (ffmpeg-encoded) |
| `audio.source` | Audio device captured; blank = use `AUDIO_SOURCE` from `.env` (also editable in **Settings → Audio**, where the list comes from this PC) |
| `server.host` / `server.port` | Where the app listens (also editable in **Settings → Network**) |
| `server.log_level` | `DEBUG` / `INFO` / `WARNING` / `ERROR` (also editable in **Settings → Advanced**) |
| `webrtc.ice_servers` | STUN/TURN list; blank list = LAN only |
| `webrtc.max_viewers` | Hard cap on PeerConnections (CPU per viewer) |
| `webrtc.viewer_policy` | `friends` (owner's friend list) or `authenticated` (any account); also editable in **Settings → Room** |
| `webrtc.video_codecs` | Codecs in preference order; the first one is what aiortc sends (`H264` then `VP8` by default); also editable in **Settings → Video** |
| `security.access_token_ttl_s` | Access token lifetime (default 900) |
| `security.rate_limit.*` | Token bucket sizes for signaling and login (also editable in **Settings → Advanced**) |

`.env` (secrets, never commit, **optional**): `JWT_SECRET`, `JWT_ISSUER`,
`JWT_AUDIENCE`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `DEMO_USERS`, `STREAM_OWNER`,
`AUDIO_SOURCE` (only used when `audio.source` is blank), `DISPLAY`, `VIDEO_BACKEND`
(`auto`/`raw`/`nvenc`/`qsv`/`amf`, empty = auto-detect), `RUNTIME_CONFIG` (where
the settings panel persists), `LOG_LEVEL`, `HOST`, `PORT`.

Nothing in `.env` is required to run: with no `.env`, a signing key is generated
on first start and saved as `jwt_secret.txt` beside `runtime.yaml`, and every
knob is in the **Settings** panel. The owner password is the one exception — it
lives in `.env` only, so the first thing to do on a new machine is copy
`.env.example`, set `ADMIN_PASSWORD` and delete `DEMO_USERS`. The default
`admin/admin` is for a first look on a trusted network only.

Generate a secret: `python -c "import secrets; print(secrets.token_urlsafe(48))"`.

### 5.1 Changing settings from inside the app (frozen builds)

A shipped `.exe` has no convenient way to edit YAML, so the owner gets a
**Settings** button in the top bar, and the same form also has its own address:
`http://localhost:8000/config` (substitute your host and port). One panel covers
every runtime knob, grouped into **Video** (encoder, preferred codec, width/height, fps, target
and max bitrate, keyframe interval, NVENC preset, capture region, mouse cursor),
**Audio** (on/off, device, bitrate), **Recording** (codec, container, folder,
bitrate), **Network** (listening address, port, STUN/TURN servers), **Room** (who
can watch, viewer cap) and **Advanced** (log level, rate limits). A
row of chips at the top shows which encoders the startup probe found — H.264 and
AV1 — and which one is running. Saving writes `runtime.yaml` and the new values
apply the next time you press *Start stream* (recording settings apply on the
next recording); `config.yaml` is never modified, so deleting `runtime.yaml`
restores the defaults.

* **Dedicated page:** `http://localhost:8000/config` — the same form as the
  dialog, filling the whole window, so it is comfortable on a small screen or in
  a second tab (the dialog links to it with *Open in its own tab*). It uses the
  room page's sign-in, refuses anyone who is not the owner, and saves through the
  same endpoint; after changing an address or port, open it on the new one.
* **Where it lives:** beside `desktopstream.exe` in a frozen build, beside
  `config.yaml` in a source checkout. Override with `RUNTIME_CONFIG=/path/file.yaml`.
* **Who can change it:** only the stream owner (`STREAM_OWNER`). A viewer calling
  the API gets `403`.
* **While live:** the save is refused with `409 stop the stream before changing
  encoder settings`. Restarting capture underneath viewers would renegotiate
  every PeerConnection, so this is deliberate.
* **Validation:** the panel is held to the same pydantic rules as startup; a bad
  value comes back as `400` with the field named, not a stack trace.
* **Encoder availability:** the panel shows what the startup probe found
  (NVENC / Quick Sync / AMF / not detected) and disables encoders this machine
  cannot drive, so you cannot pick one that will fail at *Start stream*.
* **Recording codec:** *Auto* (AV1 when the GPU supports it, else H.264), *AV1*
  or *H.264*. This only affects files written by the **Record** button — the live
  stream always stays H.264 (see 8.4.2).
* **Preferred video codec:** H.264 (default, best hardware support) or VP8 (for
  older browsers). The choice is stored as `webrtc.video_codecs` with the chosen
  codec first, and applied when the answer for a new viewer is built — anyone
  already watching keeps the codec they negotiated until they reconnect.
* **Audio device:** a list built from this PC every time the panel opens (no
  file editing, no `pactl` or `ffmpeg` typing). *Default* follows the sound
  output. Devices that carry the sound the PC plays — VB-Cable, *Stereo Mix*, a
  `<sink>.monitor` source, BlackHole — are marked *system sound* and are picked
  automatically when the saved name is not on this machine. When there is no
  loopback device at all, the hint says what to install and the stream keeps
  working without sound. It applies on the next *Start stream*.
* **Width / height / FPS:** the three boxes in **Video**. They are what the
  capture is scaled to and how often it is grabbed, so they are the usual fix
  for a CPU that cannot keep up (e.g. 1920×1080 at 30 fps). Applied on the next
  *Start stream*.
* **Rate limits:** signaling requests/minute and burst, login attempts/minute
  and burst, per user (per IP when anonymous). These are token buckets built at
  startup, so a change needs an app restart.
* **NVENC preset:** p1 … p7, the speed/quality trade-off for NVIDIA's encoder.
  Only NVENC reads it, so the choice makes no difference on Intel, AMD or
  software encoding. Applies on the next *Start stream*.
* **Who can watch:** *Only my friends* keeps the stream to your friend list;
  *Anyone with an account* lets every signed-in user on this server watch. It is
  checked when a viewer connects, so a change takes effect without a restart
  (viewers already connected stay connected).
* **Log level:** *DEBUG* records everything, *INFO* the normal startup and
  streaming messages, *WARNING* / *ERROR* only problems. A new level applies
  after restarting the app, because logging is configured once at startup;
  `LOG_LEVEL` in `.env` overrides the saved value and the panel says so.
* **Network:** *Address* (`0.0.0.0` = every interface, `127.0.0.1` = this PC
  only) and *Port* need a restart of the app, because the listening socket is
  opened once at startup; `HOST`/`PORT` in `.env` override them and the panel
  says so. The **ICE / TURN servers** box is one server per line — the address,
  then the username and password when it needs them:
  `turn:turn.example.com:3478 coturn s3cret`; comma-separate several addresses
  for one server (`turn:…:3478,turns:…:5349`), `#` starts a comment, and an
  empty box means LAN only. Changes apply on the next viewer connection
  (immediately in `runtime.yaml`, no stream restart needed).

Because it is the same code path as the API, the panel is equally usable on a
LAN: `GET`/`PUT /api/settings` (owner token required).

### 5.2 First-run tour

The first time the app is opened in a browser - which is what double-clicking
`desktopstream.exe` leads to - a short tour appears over the room and points at
the controls in order: the stage, **Start stream**, the viewer controls,
**Settings**, **Record**, the chat, and a closing card. It explains what each one
does and, on the settings step, links to `/config`.

* **It never blocks the app.** The highlighted control stays clickable, so you
  can press *Start stream* while reading the card.
* **It adapts.** Steps whose control is not on screen (a viewer account has no
  *Settings* or *Record* button) are skipped, so a viewer sees the shorter tour.
* **Once per browser.** Finishing or skipping saves a flag in the browser's local
  storage; clearing site data or using another browser brings it back.
* **Replay it** with the **Tour** button in the top bar at any time.
* **Leave it on:** untick *Do not show this again* before you finish, and the
  tour returns on the next sign-in.

---

## 6. Security model

* **Media** is encrypted by DTLS/SRTP, mandatory in WebRTC. Keys are per
  PeerConnection; the browser will refuse an unencrypted track.
* **Signaling** carries SDP and ICE over WSS — terminate TLS at a reverse proxy
  (Caddy/nginx) or pass certificates to uvicorn. Never expose plain `ws://` on a
  public interface: SDP contains local IP addresses and ICE credentials.
* **Tokens**: HS256, short-lived access + long-lived refresh, with `iss`, `aud`
  and a `typ` claim so a refresh token can never act as an access token. The
  algorithm is pinned at verification (blocks `alg: none` and confusion attacks).
  There is no server-side revocation list — a stolen refresh token stays valid
  until it expires, so keep TTLs and TLS tight.
* **Passwords** use scrypt (16 MB, per-password salt), verified in constant time.
  Unknown usernames still cost a hash, so timing does not reveal account existence.
* **Permissions**: only `STREAM_OWNER` may start/stop capture; viewers must pass
  the policy check before an offer is accepted; a viewer can only control its own
  stream. Admin-role checks are server-side, never inferred from client messages.
* **Abuse**: token buckets on login (per IP *and* per username), on REST signaling,
  on every WebSocket message, and on DataChannel messages (60 burst / 240 per min).
  SDP and ICE inputs are length-capped before parsing.
* **Deployment**: put the app behind HTTPS, run as an unprivileged user, set
  `cors_origins` to your real origin, and only trust `X-Forwarded-For` from a
  proxy you control (the `_client_key` helper in `routes_auth.py`).

---

## 7. Deployment

### TURN (needed for many real-world viewers)

```bash
export TURN_SECRET="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
docker compose -f deploy/docker-compose.yml up -d   # app + coturn
```

Open `3478/udp+tcp`, `5349/tcp` and `49160-49200/udp`. Then add the relay to
`config/config.yaml`:

```yaml
webrtc:
  ice_servers:
    - urls: ["turn:your-host:3478?transport=udp"]
      username: "turn-user"
      credential: "turn-password"
```

For production use `coturn --use-auth-secret` and mint short-lived credentials
inside `/api/stream/ice-config` (HMAC of `expiry:username`) instead of shipping a
static password.

### systemd (native, recommended for a desktop)

```bash
sudo useradd -r -m streamer
sudo mkdir -p /opt/desktopstream && sudo chown streamer: /opt/desktopstream
# copy the project, create .venv, install requirements
sudo cp deploy/systemd/desktopstream.service /etc/systemd/system/
sudo systemctl enable --now desktopstream
```

The service user must own the graphical session (`DISPLAY`, `XAUTHORITY`).

### Reverse proxy (TLS)

```caddy
stream.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Caddy's automatic HTTPS handles WSS too. If you use nginx, set
`proxy_set_header Upgrade $http_upgrade;` and `Connection "upgrade"` for `/ws`,
and a long `proxy_read_timeout` so idle sockets are not cut.

---

## 8. Building a Windows `.exe`

These are the steps for the **build machine** — usually the Windows PC that will
stream, but any Windows PC will do, since the finished folder can be copied to
another machine afterwards. **Python is only needed to build.** The result
bundles the interpreter and every dependency, so the PC that actually runs it
needs no Python, no `pip`, and no virtualenv — just the folder in 8.3.

PyInstaller cannot cross-compile, and aiortc's native DLLs (`pylibsrtp`, `av`)
are built per OS — a Linux build will not run on Windows.

### 8.1 Prerequisites (build machine only)

| Need | Notes |
| --- | --- |
| Windows 10 21H2+ / 11, 64-bit | Build on the *oldest* Windows you intend to support |
| Python 3.11 or 3.12, 64-bit | Tick **Add python.exe to PATH**; 3.13 may not have wheels for `av` yet |
| Visual C++ 2015-2022 Redistributable | aiortc/PyAV DLLs link against it |
| FFmpeg 6+ (`ffmpeg.exe`) | Only for local builds — see 8.4; the GitHub workflow adds it (8.8) |
| GPU driver (optional) | Needed for NVENC / Quick Sync / AMF; software encoding works without it |

### 8.2 Build

```powershell
cd desktopstream
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements-dev.txt

python scripts\build_exe.py              # one-folder build (recommended)
python scripts\build_exe.py --onefile    # single portable .exe (slower start)
```

Output:

```
dist\desktopstream\
├── desktopstream.exe
└── _internal\               # Python runtime + aiortc/av native DLLs
    ├── web\                 # HTML/CSS/JS client
    └── config\              # default config.yaml
```

With `--onefile` you get `dist\desktopstream.exe` alone, but `web/` and
`config/` are unpacked into a temp folder on every launch — first start takes a
few seconds and antivirus scanners like to inspect freshly extracted binaries.
One-folder is the better choice for a machine that runs this repeatedly.

**No Windows PC to build on?** GitHub can run exactly these steps for you and
hand you a zip — see 8.8.

`python scripts\build_exe.py --name myscreen` renames the artefact. The same script
builds on Linux/macOS (`--onefile`, no `.exe` suffix) if you need a binary for a
Mac or a Linux box — there it also needs the shared Python library
(`sudo apt install python3-dev`).

### 8.3 What to ship to the streaming PC

```
DesktopStream\
├── desktopstream.exe      # or the whole one-folder directory
├── .env                   # OPTIONAL: ADMIN_PASSWORD, DEMO_USERS, fixed JWT_SECRET
├── jwt_secret.txt         # made on first start when .env has no JWT_SECRET
├── ffmpeg.exe             # included by the GitHub build, else see 8.4
└── config\config.yaml     # required for onefile, optional for one-folder
```

The machine that streams needs nothing else installed — no Python, no packages.
Run it **from that folder** (double-click, or `cd` there and start the exe): the
`.env` file and a relative `CONFIG_FILE` are resolved against the *working
directory*, not the executable's location. Two frozen-build specifics:

* A one-folder build finds its bundled `config/config.yaml` under `_internal\`,
  so you only add your own top-level copy when you want to change tunables.
* A onefile build unpacks the bundled config to a temporary folder that is
  deleted on exit — copy `config\config.yaml` next to the exe and set
  `CONFIG_FILE=config\config.yaml` in `.env` so your settings survive a restart.

Then open <http://localhost:8000>, sign in as the admin account and press
**Start stream**. Nothing to configure for the GPU: `auto` uses whichever
hardware encoder the startup probe found (NVENC, Quick Sync or AMF) and falls
back to software when there is none. To force one — or turn GPU encoding off —
use the **Settings** button in the top bar, or `VIDEO_BACKEND=nvenc|qsv|amf|raw`
in `.env`; no YAML editing and no rebuild needed.

### 8.4 FFmpeg

**If you build with the GitHub workflow (8.8),** `ffmpeg.exe` is downloaded and
put in the release folder for you — skip this section. A local build does not
include it, because a 100 MB+ binary should not live in the repository.

The app finds ffmpeg in this order, first hit wins:

1. `FFMPEG_BINARY` — an environment variable pointing at a specific binary
   (handy when you keep a tuned NVENC build somewhere else),
2. `ffmpeg.exe` in the same folder as `desktopstream.exe` (or as `app/main.py`
   when running from source),
3. `ffmpeg` anywhere on `PATH`.

So a local build has two options:

1. **Sit it beside the exe (simplest)** — drop `ffmpeg.exe` (and its DLLs, if the
   build is not static) into the same folder as `desktopstream.exe`.
2. **Install it system-wide** and make sure `ffmpeg` is on `PATH`.

Check the build you downloaded:

```powershell
ffmpeg -hide_banner -encoders | findstr nvenc   # h264_nvenc = GPU encoding available
```

**GPU or CPU?** All three vendors are supported, and the startup log says which
one is running:

```
video encoding: NVIDIA NVENC on the GPU (ffmpeg version 8.0 …)
video encoding: Intel Quick Sync on the GPU (ffmpeg version 8.0 …)
video encoding: AMD AMF on the GPU (ffmpeg version 8.0 …)
video encoding: software, raw capture (hardware available but not selected)
video encoding: software, raw capture (unavailable)      # no ffmpeg at all
```

| Backend | Encoder | What it needs |
| --- | --- | --- |
| `auto` (default) | best usable hardware | nothing — falls back to `raw` |
| `raw` | software (`libx264` per viewer) | nothing, any GPU or none |
| `nvenc` | `h264_nvenc` | NVIDIA Turing (RTX 20 / GTX 16) or newer + current driver |
| `qsv` | `h264_qsv` | Intel 6th-gen iGPU or newer, or Intel Arc + current driver |
| `amf` | `h264_amf` | AMD Radeon RX 400+ / Vega-and-newer Ryzen iGPU + Adrenalin driver |

`auto` tries NVENC, then Quick Sync, then AMF, and uses the first that actually
encoded a test frame — so an NVIDIA laptop with a broken driver still gets Quick
Sync instead of falling all the way back to the CPU.

**Changing it, three ways (highest wins):**

1. `.env` next to the app — `VIDEO_BACKEND=nvenc` (or `raw`/`qsv`/`amf`/`auto`).
2. **The in-app Settings panel** — sign in as the owner, click **Settings** in the
   top bar. Encoder, resolution, fps, bitrates, keyframe interval, max viewers
   and audio are all there; saving writes `runtime.yaml` beside the exe and the
   change applies on the next *Start stream*. No YAML editing, no rebuild.
3. `config/config.yaml` — `video.capture_backend`.

Two things worth knowing:

* **A backend this machine cannot drive never breaks the stream.** Asking for
  `nvenc` on an AMD box, `qsv` on a desktop, or anything on a VM logs
  `NVIDIA NVENC requested but not usable on this machine - using …` and continues
  with the best encoder that works. `auto` is the quiet way to say "use it if you
  can".
* **Hardware encoding does not make many viewers cheap.** Every viewer still gets
  its own encode; the backend only moves the *capture* chain onto the GPU (an
  extra encode plus one decode). That pays off with 4K captures being downscaled,
  heavy filters, or a recording running alongside — at plain 1080p the raw path is
  usually the cheaper one.

### 8.4.1 How the encoder is chosen (hybrid, Intel-only, AMD-only, none)

"ffmpeg was built with `h264_nvenc`/`h264_qsv`/`h264_amf`" and "this machine can
encode with it" are different things — the bundled binary lists all three on
*every* PC. So the app does not trust the list: at startup it encodes one
throwaway 320×240 frame with each candidate and only counts the ones that
succeed (`encoder.py`, `_probe_encoder`). Costs well under a second per
candidate, and it is why a wrong guess never reaches *Start stream*.

**Hybrid laptop (Intel/AMD graphics + NVIDIA GPU, Optimus / MUX-less)**

* It works. Screen capture stays on the CPU (`gdigrab`), and only the encode
  step runs on the discrete GPU, so it does not matter which GPU drives the
  internal panel.
* The cost is a frame upload over PCIe to the dGPU plus a few milliseconds of
  extra latency, and the dGPU stays awake (fan, heat, battery). On a laptop
  `raw` is often the nicer choice; `auto` picks NVENC because the probe
  succeeded, not because it is faster for you.
* If Windows keeps the dGPU powered down, the card is disabled in Device
  Manager, or the driver predates the encoder, the probe fails and you see
  `NVIDIA NVENC is compiled into this ffmpeg but not usable on this machine: …`.
  `auto` then falls through to Quick Sync on the integrated GPU, which is a
  perfectly good outcome.
* The Windows *Graphics settings* per-app GPU preference does **not** apply here:
  it chooses a rendering GPU for app windows, while NVENC always runs on the
  NVIDIA device once the driver exposes it. On a desktop with two NVIDIA cards,
  select one with `CUDA_VISIBLE_DEVICES=0` in the environment.

**Intel-only laptop or desktop (no discrete GPU)**

* `auto` probes `h264_qsv` and uses it — Quick Sync is the integrated GPU, so
  encoding is local and cheap. Nothing to configure.
* If the Intel driver is missing or too old, the probe fails and the stream runs
  on `raw`. The startup line says
  `Intel Quick Sync is compiled into this ffmpeg but not usable on this machine: …`;
  updating the graphics driver is what turns it back on.

**AMD-only machine (Radeon card or Ryzen iGPU)**

* `auto` probes `h264_amf`. AMF has fewer low-latency knobs than NVENC — the app
  uses `-usage lowlatency -quality speed -rc cbr`, B-frames off — so expect
  slightly softer output at the same bitrate.
* Older cards (pre-RX 400 / pre-GCN) and some laptop dGPUs left in a powered-down
  state fail the probe; the stream continues on `raw`.

**No usable hardware encoder (VM, server, very old GPU)**

* `raw` capture plus software encoding, exactly as before. One info line at
  startup per candidate explains why:
  `… is compiled into this ffmpeg but not usable on this machine: Cannot load nvcuda.dll`
  (or the Linux equivalent).
* A VM or a Remote Desktop session can pass the probe (the host GPU is visible)
  yet capture a blank desktop — that is a capture problem, unrelated to encoding.

**Which NVIDIA cards and drivers count as "available"**

NVENC exists on every NVIDIA GPU from Turing (RTX 20 / GTX 16) onwards, including
mobile parts and the whole 40/50 series — an RTX 5070 laptop has a single 9th-gen
NVENC chip and encodes H.264, HEVC and AV1 (12 concurrent sessions). So the card
is almost never the limiting factor; the **driver** is.

| Card generation | `h264_nvenc` | Notes |
| --- | --- | --- |
| RTX 50 (Blackwell), RTX 40 (Ada) | yes | full support, plus `av1_nvenc` on both |
| RTX 30 (Ampere), RTX 20 / GTX 16 (Turing) | yes | the oldest cards that work at all |
| GTX 10 series and older | no | no NVENC in the build's reach — probe fails, `raw` |
| NVIDIA data-centre parts with no NVENC engine | no | e.g. some compute-only cards — `raw` |

A current ffmpeg build can demand a current driver: the bundled BtbN
`master-latest` tracks the newest NVENC SDK, whose floor is around driver **610**
(SDK 13.1) on Windows. If your card is fine but the driver is a year old, the
probe fails with `The minimum required Nvidia driver for nvenc is 610.00 or newer`
or `Driver does not support the required nvenc API version` — the exact number is
in that line. Update the driver, or stay on `raw`; streaming works either way.

### 8.4.2 Recording with AV1 (the Record button)

The **Record** button in the top bar writes the stream to a file while it plays;
press it again to stop and finish the file. It is owner-only, video-only, and
records the same frames the viewers receive at `video.width` × `video.height`
and `video.fps`.

**Why AV1 only for recordings?** The live stream is sent by `aiortc`, which has
no AV1 encoder or RTP packetiser — browsers can only ever be sent H.264/VP8 from
this app. A file has no such constraint, and AV1 gives roughly half the file
size of H.264 at the same quality, which matters for hour-long captures.

| Codec setting | What runs | When to pick it |
| --- | --- | --- |
| `auto` (default) | `av1_nvenc` / `av1_qsv` / `av1_amf` if the startup probe passed, otherwise the H.264 encoder already in use | leave it here |
| `av1` | hardware AV1, or software `libsvtav1` if no AV1 GPU was found | you specifically want AV1 files; software AV1 is slow at 1080p60 |
| `h264` | the same encoder as the live stream | you need files that play on an old device |

Hardware AV1 needs a fairly recent GPU: RTX 40/50 (Ada/Blackwell), Intel Arc or
11th-gen+ integrated graphics, AMD RDNA 3/4. Each is probed by encoding one real
frame at startup, exactly like the H.264 encoders, so a card without AV1 is
detected rather than assumed — `auto` then records H.264 and the panel says
`no AV1 encoder on this PC`.

Where files go, and the other knobs, live under `recording:` in `config.yaml`
(or the Settings panel):

```yaml
recording:
  codec: auto          # auto | av1 | h264
  container: mkv       # mkv survives a crash; mp4 plays everywhere
  directory: ""        # empty = recordings/ next to config.yaml or the .exe
  bitrate_kbps: 8000
```

The file is named `desktopstream-YYYYMMDD-HHMMSS.mkv`. Stopping the stream (or
quitting the app) finishes the current recording instead of leaving an
unfinished file; if ffmpeg dies mid-recording the button reverts and the last
ffmpeg error is shown. Recordings are silent: audio capture feeds the WebRTC
senders only.

Same actions over the API (owner token): `POST /api/recording/start`,
`POST /api/recording/stop`, `GET /api/recording` (current or last file, size and
length).

### 8.5 Windows capture notes

* **Screen** — `gdigrab` grabs the desktop at the region given in
  **Settings → Video → Capture region** (`"3840x2160"`), then scales it to
  *Width* × *Height*. Without a region it grabs the whole desktop first, which
  is why a 4K screen used to cost so much CPU.
* **System audio** — Windows has no loopback source by default. Install
  [VB-CABLE](https://vb-audio.com/Cable/) (or enable *Stereo Mix*), then open
  **Settings → Audio**: the device list is read from this PC, and the loopback
  device is chosen for you. dshow buffers 500 ms of sound by default; the app
  asks for 50 ms, which is what keeps sound in step with the picture.
* **No loopback device** — the panel says "no system-sound device found" and
  the stream runs without audio. This is a Windows limitation, not an app
  failure: there is nothing to capture until a virtual device exists.
* **Start stream says capture did not start** — the message is ffmpeg's own
  line (locked screen, display in use, failing GPU probe). The app waits for
  the first frame before it reports *live*, so a black screen is now an error
  with a reason instead of an empty stage.
* **Window firewall** — Windows asks once about inbound connections; allow
  *Private* networks if viewers are on your LAN, and skip *Public* unless you
  mean it (see section 9 for the safer remote option).

### 8.6 Start automatically at sign-in

Task Scheduler — **Create Task** (not *Basic Task*, which hides these options):

| Tab | Setting |
| --- | --- |
| General | *Run only when user is logged on* (capture needs the desktop), *Run with highest privileges* if the display is managed by admin tooling |
| Triggers | At log on → your user |
| Actions | Start a program: the `desktopstream.exe`; **Start in**: its folder — this is what makes `.env` resolve |

Alternatively, run it as a service with [NSSM](https://nssm.cc/):

```powershell
nssm install DesktopStream "C:\DesktopStream\desktopstream.exe"
nssm set DesktopStream AppDirectory "C:\DesktopStream"
nssm set DesktopStream AppStdout "C:\DesktopStream\logs\out.log"
nssm set DesktopStream AppStderr "C:\DesktopStream\logs\err.log"
nssm start DesktopStream
```

A service runs in session 0 and cannot see the interactive desktop, so
`gdigrab` captures a black screen; use the scheduled task unless you capture a
physical/secondary display with a tool that works from session 0.

### 8.7 Build problems

| Symptom | Cause / fix |
| --- | --- |
| `ModuleNotFoundError: No module named 'app'` | build with the bundled script from the project root (it puts the project root on the analysis path); do not point PyInstaller at `app/main.py` by hand |
| `PythonLibraryNotFoundError: libpython3.x.so` | you are building on Linux without `python3-dev`; the `.exe` must be built on Windows anyway |
| `DLL load failed while importing _srtp/_av` | missing VC++ redistributable, or built on a newer Windows than the target |
| exe starts, `web/ directory missing` in the log | `--add-data` did not run — use `scripts/build_exe.py` rather than a hand-written command |
| `ffmpeg not found: put ffmpeg.exe next to the executable…` | nothing was found beside the exe, on `PATH`, or at `FFMPEG_BINARY` — see 8.4 |
| SmartScreen: *Unknown publisher* | unsigned binary; click *More info → Run anyway*, or code-sign it (below) |
| Antivirus deletes the exe | PyInstaller onefile is a common false positive; prefer one-folder, add an exclusion, or sign it |
| Nothing appears in the browser | check `logs`/console for the uvicorn port, and that you opened the same port as `PORT` |
| Log says `software, raw capture (hardware available but not selected)` | the GPU works, the backend is set to `raw` — pick `auto` in **Settings** or `VIDEO_BACKEND=auto` |
| `… requested but not usable on this machine - using …` | the chosen encoder is not on this machine (or its driver is missing); the app already fell back, change the setting to silence the warning |
| `… is compiled into this ffmpeg but not usable on this machine: …` | the probe encoded one frame and the GPU refused it — wrong vendor, old driver, or the GPU disabled/powered down. Streaming continues on the next best encoder; see §8.4.1 |
| `Settings` button missing | you are signed in as a viewer; only the owner (`STREAM_OWNER`) sees the encoder panel |
| Save fails with `409 stop the stream` | stop the stream, save, start again — capture is never restarted under viewers |

Code signing (optional but it removes the SmartScreen prompt):

```powershell
signtool sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 `
  /f mycert.pfx /p $env:CERT_PASS dist\desktopstream\desktopstream.exe
```

### 8.8 Letting GitHub build it (nothing installed on your PC)

The repository ships a workflow at `.github/workflows/build-exe.yml` that does
the whole of 8.2 on a Windows machine in the cloud and gives you the packaged
folder as a download. The only things you need locally are a browser and a
GitHub account.

**One-off build**

1. Put the project in a GitHub repository (`git init`, `git add .`,
   `git commit -m "initial"`, then create an empty repo on github.com and follow
   the `git remote add` / `git push` lines it shows).
2. On GitHub open the **Actions** tab → **build-windows-exe** in the left
   column → **Run workflow** → *Run workflow*. Leave *single .exe* unticked
   unless you want the onefile variant.
3. Wait ~4–6 minutes for the green tick (the first run is slower: pip has to
   download everything).
4. Open the finished run and download **DesktopStream-windows-x64** from the
   *Artifacts* box at the bottom. It is a zip of `dist\desktopstream\` — unzip
   it anywhere and follow 8.3 from there.

Artifacts are deleted after 30 days. To get a permanent download link, tag a
release instead:

```bash
git tag v1.0.0
git push origin v1.0.0
```

The same build runs and its zip is attached to the GitHub release, so you can
send that link to whoever installs it.

**What the workflow does**

| Step | Why it is there |
| --- | --- |
| `windows-2022` runner | Win10-era APIs, so the exe runs on Windows 10 and 11 alike; PyInstaller cannot cross-compile |
| Python 3.12 + `requirements-dev.txt` | identical to a local build, pip cache enabled |
| `pytest` | a build that fails its tests is stopped before packaging |
| `scripts/build_exe.py` | the same script from 8.2, so local and CI builds never drift |
| FFmpeg download | fetches a static `ffmpeg.exe` (NVENC, Quick Sync, AMF and libx264 all compiled in) and drops it beside the exe; the binary is executed once to prove it works |
| frozen smoke test | starts the exe on port 8123 and requires HTTP 200 on `/`; catches missing data files and broken entry points that only appear once frozen |
| zip + artifact | the download you take to the streaming PC |

**Things to know**

* **No secrets are baked in.** `.env` is not in the repository, so the zip ships
  with no signing key and no admin password — you write your own `.env` on the
  streaming PC (8.3). Never add `.env` to the repo to "make the build complete".
* **FFmpeg is included.** The workflow downloads the latest static "gpl" win64
  build from [BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds) and
  ships it as `ffmpeg.exe` next to the app, so the streaming PC needs nothing
  installed. Two consequences: the zip grows by well over 100 MB, and the binary
  is **GPL-licensed** — fine for personal use, worth knowing if you redistribute
  it commercially. Untick *Also ship ffmpeg.exe* on a manual run (or point
  `FFMPEG_URL` at a smaller build) if you would rather manage FFmpeg yourself;
  the app then falls back to `PATH` and `FFMPEG_BINARY` as described in 8.4.
* **The exe is unsigned**, so the first launch shows *Windows protected your PC*.
  That is expected; sign it yourself (8.7) if you want the prompt gone.
* **Private repositories** spend GitHub Actions minutes (Windows runners cost
  about 2× Linux minutes); public repositories are free. A build uses roughly
  5 minutes.
* **Untick/leave the input alone** for the one-folder build — it is the one this
  guide assumes, because `_internal\web` loads without antivirus drama.
* Change the runner or the Python version only in the workflow file, in one
  place, and update 8.1 to match.

---

## 9. Exposing it with Tailscale

Tailscale puts your streaming PC and your friends' machines on a private
WireGuard network (a *tailnet*). Each device gets a stable `100.x.y.z` address
and a `machine.tailnet-name.ts.net` name. You get three things without touching
your router, port forwarding or a public IP:

* **Reachability** — friends can open the app from anywhere, on any network.
* **HTTPS** — a real certificate for your tailnet name, which browsers require
  for `crypto.randomUUID()` and other secure-context APIs the player uses.
* **A closed door** — the app is not on the public internet; only devices in
  your tailnet can reach it (and you can narrow that further with ACLs).

Media does **not** go through the tailnet relay in the usual case: both peers are
Tailscale nodes, so the browser's ICE candidates include the `100.x` addresses and
video flows directly between them (still DTLS/SRTP encrypted — Tailscale adds a
second layer, it does not replace WebRTC's).

### 9.1 Install and join the tailnet

On the streaming PC **and** on every viewer's machine:

```powershell
# Windows: https://tailscale.com/download/windows  (or winget install Tailscale.Tailscale)
tailscale up                # sign in with the same account for each of your devices
tailscale status            # devices in the tailnet
tailscale ip -4             # this machine's 100.x address
```

Linux: `curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`.
macOS/Android/iOS have apps. Everyone you invite must be in *your* tailnet —
share a single device with them (Admin console → Machines → **Share**) rather
than handing out your account.

### 9.2 Serve it over HTTPS (recommended)

`tailscale serve` terminates TLS with a certificate for
`your-pc.tailnet-name.ts.net` and proxies to the app on loopback. Nothing is
exposed to the internet.

```powershell
# 1. one-time: enable HTTPS certificates for the tailnet
#    Admin console -> DNS -> HTTPS Certificates -> Enable

# 2. run the app on loopback only, so nothing listens on Wi-Fi/LAN
#    (in .env)
#    HOST=127.0.0.1
#    PORT=8000
.\desktopstream.exe

# 3. proxy it
#    Windows / macOS / Linux with Tailscale 1.50+
tailscale serve --bg 8000                     # https:// -> http://127.0.0.1:8000
tailscale serve status
```

Friends then open:

```
https://your-pc.tailnet-name.ts.net
```

`tailscale serve` keeps running in the background (`--bg`), survives reboots, and
can be removed with `tailscale serve reset`. Path-prefix and port variants:

```bash
tailscale serve --bg --https=443 8000        # explicit port
tailscale serve --bg --set-path=/screen 8000 # https://host/screen  (needs matching paths in the client)
```

Keep it simple: serve at the root, as shown first.

**Why HTTPS matters here:** the client calls `crypto.randomUUID()` when it creates
its viewer id. Browsers only expose `crypto.*` on secure contexts, i.e. `https://`
or `localhost`. Over plain `http://100.x.y.z` the player fails to start. If you
skip `serve`, use the certificate route in 9.4.

### 9.3 Alternative: bind straight to the Tailscale interface

If you would rather not run a proxy:

```ini
# .env — listen *only* on the tailnet address, never on LAN or Wi-Fi
HOST=100.x.y.z
PORT=8000
```

Viewers open `http://100.x.y.z:8000`. This is inside your private network, so the
thresholds are lower, but it is still plain HTTP: the JWT and the SDP travel
unencrypted across the tailnet (WireGuard encrypts the link, so it is not exposed
to the internet — but any browser-side secure-context feature is unavailable).
Allow the port in Windows Firewall for the *Tailscale* interface only:

```powershell
New-NetFirewallRule -DisplayName "DesktopStream (Tailscale)" -Direction Inbound `
  -Protocol TCP -LocalPort 8000 -InterfaceAlias "Tailscale" -Action Allow
```

### 9.4 Alternative: real certificate, uvicorn does TLS

Useful if you do not want `tailscale serve` in front of the app:

```powershell
tailscale cert your-pc.tailnet-name.ts.net
# writes your-pc.tailnet-name.ts.net.crt / .key into the current folder
python -m uvicorn app.main:app --host 0.0.0.0 --port 443 `
  --ssl-keyfile your-pc.tailnet-name.ts.net.key `
  --ssl-certfile your-pc.tailnet-name.ts.net.crt
```

Certificates expire after ~90 days; `tailscale cert` is idempotent, so re-run it
from a scheduled task. Port 443 needs an elevated shell or a port-forward rule:

```powershell
netsh interface portproxy add v4tov4 listenport=443 listenaddress=0.0.0.0 `
  connectport=8443 connectaddress=127.0.0.1
```

### 9.5 ICE settings on a tailnet

* **Everyone on the tailnet** — no TURN needed. You can drop the public STUN
  server, which also stops candidates for interfaces your friends cannot reach:

  ```yaml
  webrtc:
    ice_servers: []      # empty list = host candidates only (the 100.x addresses)
  ```

  If a connection still fails (some corporate browsers block non-standard
  ranges), keep the STUN entry, or run coturn on the same machine and advertise
  it by its tailnet name — the relay then stays inside the private network.
* **Viewers outside the tailnet (Funnel, section 9.6)** — TURN becomes mandatory:
  the only candidates the browser can produce are the `100.x` addresses, which
  strangers cannot route to.
* **Codec/bitrate** — a tailnet link is usually WireGuard over the internet, so
  treat it like a WAN: `video.bitrate_kbps: 4000`, 1080p30 is a good default for
  three or four remote viewers.

### 9.6 Optional: Tailscale Funnel (public URL)

Funnel publishes `https://your-pc.tailnet-name.ts.net` to the open internet
through Tailscale's edge. Enable it under Admin console → DNS → HTTPS
Certificates → *Enable Funnel*, then:

```bash
tailscale funnel --bg 8000
tailscale funnel status
tailscale funnel --bg off        # turn it back off
```

Before you do, understand what it means:

* **Anyone with the URL reaches the login page.** Keep `viewer_policy: friends`,
  a strong `JWT_SECRET`, and the default rate limits; disable `DEMO_USERS`.
* **Media needs TURN.** Public viewers cannot reach your `100.x` host candidates,
  so configure `webrtc.ice_servers` with a TURN relay (section 7) or they will
  see "connecting" forever.
* **Funnel is HTTP(S) only** — it forwards the signalling and the static client;
  the video still tries to go peer-to-peer and falls back to your TURN server.

For a handful of friends, sharing the tailnet device (9.1) is both simpler and
tighter than Funnel.

### 9.7 Lock it down with ACLs (optional)

By default every device in a tailnet can reach every other device. Tailscale's
ACL file (Admin console → **Access controls**) can limit who may reach the
streaming PC at all:

```json
{
  "grants": [
    { "src": ["group:friends"], "dst": ["stream-pc"], "ip": ["tcp:443"] },
    { "src": ["autogroup:self"], "dst": ["*"], "ip": ["*"] }
  ],
  "groups": { "group:friends": ["alice@example.com", "bob@example.com"] }
}
```

WebRTC media uses ephemeral UDP ports between the two browsers, so do not try to
ACL individual media ports — allow the devices that should see each other and
let the signalling (`tcp:443`) be the gate.

### 9.8 Tailscale troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `tailscale serve` says HTTPS is not enabled | enable HTTPS Certificates in the admin console DNS page, then retry |
| Friends get *site can't be reached* | they are not in the tailnet, or a device share was revoked; `tailscale status` on both ends |
| `500` from `tailscale serve` | the app is not listening on the proxied port; check `HOST`/`PORT` and `curl http://127.0.0.1:8000/api/health` on the host |
| Page loads, video stuck on *connecting* | TURN missing (Funnel/public viewers), or the firewall blocks the browsers' UDP; check `chrome://webrtc-internals` |
| Works on LAN, not over Tailscale | you are testing `http://100.x` in a browser that needs a secure context — use `https://…ts.net` |
| `tailscale serve` stops after a reboot | re-run with `--bg`, and check `tailscale serve status`; on Windows make sure the Tailscale service starts at boot |
| Slow video | traffic is relaying through a DERP region — `tailscale ping <peer>` shows `via DERP`; allow direct UDP (`41641/udp`) on both firewalls |

---

## 10. What to verify by hand

Automated coverage is limited to security primitives (`pytest -q`). Media paths
need a GPU and a display, so verify these before trusting a deployment:

1. `curl -s localhost:8000/api/health` → `{"status":"ok",...}`.
2. Start a stream as the owner: the log shows `video-capture: starting …` and the
   preview appears within ~1 s.
3. A second browser profile signs in as a demo user and receives video + audio.
4. `chrome://webrtc-internals` shows DTLS `connected`, SRTP, and a stable bitrate.
5. Quality switch to 360p drops the resolution in the viewer's stats and leaves
   the other viewer untouched.
6. Pause → the viewer's last frame freezes, the session does not time out.
7. Chat from both sides arrives in both tabs; a late joiner sees history.
8. Sign in as a non-friend (after editing `viewer_policy`) → offer rejected.
9. Kill ffmpeg (`pkill -f x11grab`) → the pipeline restarts and viewers recover.
10. **Settings** as the owner: change fps, save, start again — the log line and
    the viewer's stats reflect the new value, and `runtime.yaml` appeared beside
    the executable. Try it on a viewer account: the request is refused with 403.

---

## 11. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `422` on login | wrong body shape, or rate limited (`429` with `Retry-After`) |
| Video black, audio works | viewer lacks H.264; check `webrtc.video_codecs` |
| "stream is offline" | the owner has not pressed **Start stream** |
| Connects on LAN, not remotely | no TURN relay; add one and open the relay range |
| `software, raw capture` in the startup log | no usable hardware encoder was detected; software encoding is used (see §8.4.1 for why) |
| `ffmpeg is not installed` | install FFmpeg 6+ and put it on PATH |
| Cracks / dropouts in audio | too many viewers for the CPU; lower `max_viewers` or use 480p |
| Capture fails after dpms/sleep | display went away; restart the service (supervisor logs it) |
| `Cannot read properties of undefined (reading 'randomUUID')` | the page is not a secure context; serve it over HTTPS (section 9) |
| Exe works on the build machine only | missing VC++ redistributable or a newer Windows than the target; build on the oldest OS you support |

---

## 12. Extending

* **Recording** — instantiate `GpuEncoderPipeline(cfg, encoder="h264_nvenc",
  output="recording.mp4", output_format="mp4")` and `await write(frame)` from the
  capture loop; `ensure_parent_dir` handles missing folders.
* **SFU instead of per-viewer encode** — replace the `VideoTrack` in
  `handle_offer` with an SFU subscriber.
* **Persistent storage** — swap `UserStore`/`FriendService` dicts for repositories;
  nothing outside those classes touches the data.
* **Horizontal scale** — move `RealtimeHub` and `PresenceManager` to Redis pub/sub,
  run signaling in multiple workers, and move media to a dedicated node.

---

Licensed under MIT. Use it responsibly: you are streaming your own desktop.
