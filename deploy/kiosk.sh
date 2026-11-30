#!/bin/sh
# Started from ~/.config/lxsession/LXDE-pi/autostart.
# Waits for the manager, then opens the /screen page full-screen.
URL=http://127.0.0.1:8090/screen
i=0
until curl -fs -o /dev/null http://127.0.0.1:8090/healthz || [ $i -ge 90 ]; do i=$((i+1)); sleep 1; done
xset s off -dpms s noblank 2>/dev/null
exec chromium-browser --kiosk --incognito --noerrdialogs --disable-infobars \
  --disable-session-crashed-bubble --check-for-update-interval=31536000 \
  --overscroll-history-navigation=0 "$URL"
