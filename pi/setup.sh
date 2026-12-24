#!/usr/bin/env bash
# Installs Flight Display on Raspberry Pi OS, or Debian/Armbian/Ubuntu on a ROCK64 (or any ARM/x86 Linux box).
# Run as your normal user (not root), from the cloned folder:
#   cd ~/flightDisplay && bash pi/setup.sh
set -e
DIR="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME="$(whoami)"
[ "$USER_NAME" = root ] && { echo "Run as a normal user (with sudo rights), not root."; exit 1; }

MODEL="$(tr -d '\0' </proc/device-tree/model 2>/dev/null || echo unknown)"
echo "Board: $MODEL"
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$MEM_MB" -lt 700 ]; then
  echo "WARNING: only ${MEM_MB} MB RAM. Chromium kiosk will be very slow here (Pi Zero W class)."
  echo "         Consider running only the backend and viewing http://<this-ip>:8080 from another device."
  if [ -z "$FD_FORCE" ]; then read -r -p "Continue anyway? [y/N] " a; [ "$a" = y ] || exit 1; fi
fi

# 1) Packages (Debian names the browser 'chromium'; Raspberry Pi OS older releases use 'chromium-browser')
sudo apt-get update
sudo apt-get install -y python3 git curl unclutter x11-xserver-utils 2>/dev/null \
  || sudo apt-get install -y python3 git curl
sudo apt-get install -y chromium 2>/dev/null || sudo apt-get install -y chromium-browser
BROWSER="$(command -v chromium || command -v chromium-browser)"
[ -n "$BROWSER" ] || { echo "Could not install Chromium"; exit 1; }

# 2) Per-device config (never overwritten, never touched by updates)
if [ ! -f "$DIR/config.json" ]; then
  cp "$DIR/config.example.json" "$DIR/config.json"
  echo "Created config.json from the example. EDIT IT: set your address and radius."
fi

# 3) Backend service (starts at boot, restarts on failure)
sudo tee /etc/systemd/system/flightdisplay.service >/dev/null <<EOF
[Unit]
Description=Flight display backend
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 $DIR/server.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now flightdisplay.service

# 4) Kiosk launcher: waits for the backend, keeps Chromium running (relaunches if it exits, which is how updates reload the page)
cat > "$DIR/pi/kiosk.sh" <<EOF
#!/usr/bin/env bash
# only one kiosk loop may run (labwc and XDG autostart can both start this script)
exec 9>/tmp/flightdisplay-kiosk.lock
flock -n 9 || exit 0
until curl -s http://localhost:8080/api/config >/dev/null; do sleep 2; done
if [ -n "\$DISPLAY" ] && command -v xset >/dev/null; then xset s off; xset -dpms; xset s noblank; fi
command -v unclutter >/dev/null && [ -n "\$DISPLAY" ] && (unclutter -idle 1 &)
delay=2
while true; do
  start=\$(date +%s)
  $BROWSER --kiosk --noerrdialogs --disable-infobars --no-first-run \\
    --disable-session-crashed-bubble --check-for-update-interval=31536000 \\
    --password-store=basic --autoplay-policy=no-user-gesture-required http://localhost:8080/
  # ran a while = normal exit (update reload): relaunch fast. Died within 30 s = crash: back off up to 60 s
  if [ \$((\$(date +%s) - start)) -ge 30 ]; then delay=2; else delay=\$((delay < 5 ? 5 : delay * 2)); [ \$delay -gt 60 ] && delay=60; fi
  sleep \$delay
done
EOF
chmod +x "$DIR/pi/kiosk.sh"

# 5) Autostart the kiosk on login (covers labwc, Wayfire, LXDE, XFCE and other XDG desktops)
mkdir -p ~/.config/labwc ~/.config/autostart
grep -qs kiosk.sh ~/.config/labwc/autostart || echo "$DIR/pi/kiosk.sh &" >> ~/.config/labwc/autostart
cat > ~/.config/autostart/flightdisplay.desktop <<EOF
[Desktop Entry]
Type=Application
Name=Flight Display
Exec=$DIR/pi/kiosk.sh
EOF

# 6) Raspberry Pi only: no screen blanking
command -v raspi-config >/dev/null && sudo raspi-config nonint do_blanking 1 2>/dev/null || true

# 7) Automatic updates (needs this folder to be a git clone)
if [ -d "$DIR/.git" ]; then
  chmod +x "$DIR/pi/update.sh"
  echo "$USER_NAME ALL=(root) NOPASSWD: /usr/bin/systemctl restart flightdisplay.service" | sudo tee /etc/sudoers.d/flightdisplay >/dev/null
  sudo chmod 440 /etc/sudoers.d/flightdisplay
  sudo tee /etc/systemd/system/flightdisplay-update.service >/dev/null <<EOF
[Unit]
Description=Flight display self-update
After=network-online.target flightdisplay.service
Wants=network-online.target

[Service]
Type=oneshot
User=$USER_NAME
ExecStart=$DIR/pi/update.sh

[Install]
WantedBy=multi-user.target
EOF
  sudo tee /etc/systemd/system/flightdisplay-update.timer >/dev/null <<EOF
[Unit]
Description=Check for Flight Display updates daily

[Timer]
OnCalendar=*-*-* 03:30:00
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now flightdisplay-update.timer
  sudo systemctl enable flightdisplay-update.service      # also check once on every boot
  echo "Auto-update enabled (on every boot and daily ~3:30am). Run now with: sudo systemctl start flightdisplay-update.service"
else
  echo "Not a git clone, so auto-update is NOT enabled. See README (Updates)."
fi

echo
echo "Done. Edit $DIR/config.json (address / radius), then: sudo reboot"
