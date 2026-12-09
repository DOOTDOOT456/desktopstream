"""Application entry point.

Composition happens once in ``lifespan``: build the stores, the realtime hub,
the capture pipelines and the broadcast manager, then hand the whole container
to the routers. Shutdown is ordered - viewers, then capture, then sockets - so
nothing is left reading a closed pipe.
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
from typing import AsyncIterator

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api import (
    routes_auth,
    routes_friends,
    routes_recording,
    routes_settings,
    routes_stream,
    routes_ws,
)
from app.core.errors import AppError, RateLimited
from app.core.hub import RealtimeHub
from app.core.presence import PresenceManager
from app.core.ratelimit import TokenBucketLimiter
from app.logging_conf import configure_logging, get_logger
from app.media.audio_devices import list_audio_devices_cached
from app.media.capture import DesktopCapture, SystemAudioCapture
from app.media.encoder import (
    HARDWARE_BACKENDS,
    detect_capabilities,
    resolve_capture_backend,
)
from app.media.fanout import FrameHub
from app.media.peers import BroadcastManager
from app.services.chat import ChatService
from app.services.friends import FriendService
from app.services.users import UserStore
from app.settings import BASE_DIR, get_settings
from app.state import AppState

log = get_logger(__name__)
WEB_DIR = BASE_DIR / "web"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    log.info("DesktopStream %s starting", __version__)
    log.info("config: %s", settings.config_path)

    # --- services -----------------------------------------------------------
    hub = RealtimeHub()
    users = UserStore(settings)
    friends = FriendService(users)
    chat = ChatService(hub, history_size=settings.app.chat.history_size)
    presence = PresenceManager(hub, friends)
    owner = users.broadcaster()

    # --- media plane --------------------------------------------------------
    video_hub: FrameHub = FrameHub("video", maxsize=2)
    audio_hub: FrameHub = FrameHub("audio", maxsize=4)

    # Decide once, before any capture starts: the requested backend (VIDEO_BACKEND
    # in .env, else config.yaml) is only honoured if this machine can run it.
    capabilities = await detect_capabilities()
    backend = resolve_capture_backend(
        settings.requested_video_backend, capabilities.backends
    )
    settings.set_active_backend(backend)
    if backend in HARDWARE_BACKENDS:
        log.info(
            "video encoding: %s on the GPU (%s)",
            HARDWARE_BACKENDS[backend].label,
            capabilities.version,
        )
    elif capabilities.gpu_available:
        log.info("video encoding: software, raw capture (hardware available but not selected)")
    else:
        log.info("video encoding: software, raw capture (%s)", capabilities.version)

    # Warm the audio device list so pressing Start stream never waits on a probe.
    if settings.audio.enabled:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(list_audio_devices_cached)

    broadcaster = BroadcastManager(
        settings=settings,
        video_hub=video_hub,
        audio_hub=audio_hub,
        chat=chat,
        hub=hub,
        owner_id=owner.id,
    )

    rate = settings.security.rate_limit
    state = AppState(
        settings=settings,
        users=users,
        friends=friends,
        chat=chat,
        hub=hub,
        presence=presence,
        broadcaster=broadcaster,
        video_hub=video_hub,
        audio_hub=audio_hub,
        capture=DesktopCapture(settings, video_hub),
        audio_capture=SystemAudioCapture(settings, audio_hub) if settings.audio.enabled else None,
        signaling_limiter=TokenBucketLimiter(rate.burst, rate.signaling_per_minute, name="signaling"),
        login_limiter=TokenBucketLimiter(rate.burst_login, rate.login_per_minute, name="login"),
        capabilities=capabilities,
    )
    app.state.services = state

    log.info("ready: broadcaster=%s viewers<=%d", owner.username, settings.webrtc.max_viewers)

    try:
        yield
    finally:
        log.info("shutting down")
        with contextlib.suppress(Exception):
            await broadcaster.close_all()
        # Finalise a recording before the capture process goes away.
        if state.recorder is not None:
            with contextlib.suppress(Exception):
                await state.recorder.stop()
        for pipeline in (state.audio_capture, state.capture):
            if pipeline is not None:
                with contextlib.suppress(Exception):
                    await pipeline.stop()
        video_hub.close()
        audio_hub.close()
        await hub.close_all()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title="DesktopStream",
        version=__version__,
        description="GPU-accelerated desktop streaming over WebRTC",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.app.server.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

    # Uniform error envelope: {"error": {"code", "message"}}
    @app.exception_handler(AppError)
    async def _app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        headers = {}
        if isinstance(exc, RateLimited):
            headers["Retry-After"] = str(max(1, int(exc.retry_after)))
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
            headers=headers,
        )

    # Body/query validation failures use the same envelope as domain errors, so
    # the client always has error.message to show.
    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        parts: list[str] = []
        for error in exc.errors():
            where = ".".join(str(bit) for bit in error.get("loc", ())[1:])
            parts.append(f"{where}: {error.get('msg')}" if where else str(error.get("msg")))
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_failed",
                    "message": "; ".join(parts) or "invalid request",
                }
            },
        )

    @app.get("/api/health", tags=["ops"])
    async def health(request: Request) -> dict:
        state: AppState = request.app.state.services
        return {
            "status": "ok",
            "live": state.broadcaster.is_live,
            "viewers": state.broadcaster.viewer_count,
            "connections": state.hub.connection_count,
            "encoding": state.settings.active_backend,
            "version": __version__,
        }

    @app.get("/config", include_in_schema=False)
    async def config_page() -> FileResponse:
        """The settings on a page of their own: http://<host>:<port>/config."""
        return FileResponse(WEB_DIR / "config.html")

    app.include_router(routes_auth.router)
    app.include_router(routes_friends.router)
    app.include_router(routes_stream.router)
    app.include_router(routes_settings.router)
    app.include_router(routes_recording.router)
    app.include_router(routes_ws.router)

    # Static client last: "/" catches everything the API did not.
    if WEB_DIR.exists():
        app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
    else:  # pragma: no cover
        log.warning("web/ directory missing - serving API only")

    return app


app = create_app()


def run() -> None:
    settings = get_settings()
    # Pass the app object, not the "app.main:app" import string: a frozen
    # (PyInstaller/Nuitka) build would otherwise import app.main a second time
    # and serve a duplicate instance with its own settings cache.
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        ws="websockets",
        # Only trust proxy headers from loopback; put your reverse proxy there.
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        timeout_keep_alive=30,
    )


if __name__ == "__main__":
    run()
