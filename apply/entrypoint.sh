#!/bin/sh
set -e
if [ -z "$VNC_PASSWORD" ]; then
  echo "VNC_PASSWORD is not set: refusing to expose the browser without a password." >&2
  exit 1
fi
Xvfb :99 -screen 0 1440x900x24 &
sleep 2  # let Xvfb open the display before x11vnc attaches
mkdir -p /tmp/vnc
x11vnc -storepasswd "$VNC_PASSWORD" /tmp/vnc/passwd >/dev/null
x11vnc -display :99 -forever -shared -rfbauth /tmp/vnc/passwd -rfbport 5900 -quiet &
websockify --web /usr/share/novnc 6080 localhost:5900 &
exec uvicorn worker:app --host 0.0.0.0 --port 8001
