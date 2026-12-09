# =============================================================================
# DesktopStream server image.
#
# Capture happens on the host desktop, so the normal deployment is a native
# process (see deploy/systemd). This image is for running the signaling server
# next to a capture pipeline, e.g. on a Linux box with an X11 socket mounted:
#
#   docker run --gpus all \
#     -v /tmp/.X11-unix:/tmp/.X11-unix:ro \
#     -e DISPLAY=:0 -p 8000:8000 --env-file .env desktopstream
# =============================================================================
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg: capture + NVENC; libopus/libvpx/libx264: WebRTC codecs;
# libglib2.0-0 + libgl1: PyAV/aiortc native deps on slim images.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        libopus0 \
        libvpx9 \
        libx264-164 \
        libglib2.0-0 \
        libgl1 \
        libgomp1 \
        tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv/desktopstream

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY web ./web
COPY config ./config

# Drop privileges; the app needs no write access to its own tree.
RUN useradd --create-home --uid 10001 streamer \
    && chown -R streamer:streamer /srv/desktopstream
USER streamer

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status==200 else 1)"

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "app.main"]
