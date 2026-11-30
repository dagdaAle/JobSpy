# Linux x86-64 only: the stealth Firefox of invisible-playwright-mcp has no arm64 build.
# bookworm pinned: trixie renames libgtk-3-0/libasound2 to their t64 variants.
FROM --platform=linux/amd64 python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DISPLAY=:99

RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb x11vnc novnc websockify \
        libgtk-3-0 libasound2 libx11-xcb1 libdbus-glib-1-2 \
        fonts-dejavu fonts-liberation ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY worker.py entrypoint.sh ./
RUN chmod +x entrypoint.sh && mkdir -p /data/apply

EXPOSE 6080 8001
CMD ["./entrypoint.sh"]
