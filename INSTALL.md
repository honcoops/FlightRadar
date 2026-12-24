# Installing Flight Display

Works on a **Raspberry Pi 3 / 4 / 5 / Zero 2 W** and on a **ROCK64** (1 GB or more RAM; 2 GB or more is best). It also runs on any Debian/Ubuntu-style Linux box.
A **Pi Zero W (original)** has only 512 MB and a single slow core. The backend runs there, but the full-screen browser doesn't. Use it as a backend only and open `http://<its-ip>:8080` on a phone or tablet.

You need: the board, a power supply, a microSD card (8 GB or more), an HDMI screen, and wifi or Ethernet.

## 1. Put an OS on the SD card

**Raspberry Pi**
1. On a PC, install [Raspberry Pi Imager](https://www.raspberrypi.com/software/).
2. Choose *Raspberry Pi OS (64-bit) with desktop* (use the 32-bit version for a Pi Zero W / Pi 1).
3. Open the settings (gear icon or "Edit settings") and set a hostname, username and password, your wifi, and **enable SSH**.
4. Write the card and boot the Pi.

**ROCK64**
1. Download an **Armbian** image for the ROCK64 from [armbian.com](https://www.armbian.com/rock64/). Pick a **Debian (Bookworm or newer) with a desktop** build. The XFCE desktop is fine. Plain "minimal" images have no screen output.
2. Write it to the card with [balenaEtcher](https://etcher.balena.io/) and boot. The first boot walks you through creating a user and password (use a keyboard or SSH in).
3. For wifi, run `sudo armbian-config` > Network. The ROCK64 has no built-in wifi, so Ethernet or a USB wifi dongle is easiest.

## 2. Turn on desktop auto-login
The kiosk starts when the desktop starts, so the desktop has to log in by itself.
- Raspberry Pi: `sudo raspi-config` > System Options > Boot / Auto Login > **Desktop Autologin**.
- Armbian: it offers auto-login during first-boot setup. To change it later, use `sudo armbian-config` > Personal > Desktop > Autologin.

## 3. Install the app
Log in (or SSH in) as your normal user, then run:

```bash
sudo apt-get update && sudo apt-get install -y git
git clone <YOUR-REPO-URL> ~/flightDisplay
cd ~/flightDisplay
bash pi/setup.sh
```

`setup.sh` installs Python, Chromium and git, creates the backend service, the fullscreen kiosk autostart, and the daily auto-update. It is safe to run again.

## 4. Configure
Edit `~/flightDisplay/config.json`:
- `address`: the address to watch. It is geocoded once and cached. You can use `lat` and `lon` instead.
- `radius_nm`: how far out to look. 15 to 30 is good for a city.
- `units`: `imperial` or `metric`.
- Optional: `aeroapi_key` and `aviationstack_key` (see README.md). Leave them empty if you have none.

Then `sudo reboot`. After a minute the display should come up full screen.

Settings can also be changed from another device's browser at `http://<board-ip>:8080/setup.html`. The first time the server starts without a `setup_pin` it generates a 6-digit one (printed in the log, saved in `config.json`, shown on the display when idle, or press `P` on the display). Change it by editing `setup_pin`; set `"allow_open_setup": true` to turn the PIN requirement off. (5 wrong PINs lock that device out for 5 minutes). Open `http://<board-ip>:8080/status` any time to check the device's health (feed, display, disk, temperature, budgets). The server only answers requests addressed by IP, `localhost`, a single-word name or a `.local`/`.lan`/`.home` name; if you reach it by another DNS name, list it in `allowed_hosts` in `config.json`.

## Updates

### How it works
`pi/update.sh` runs on every boot and every night around 3:30am (systemd timer `flightdisplay-update.timer`). A device installed before the boot check was added needs `bash pi/setup.sh` run once more to get it. The script:
1. Fetches the repo. If offline, it quietly retries the next night.
2. Fast-forwards to the newest commit, restarts the backend, and reloads the on-screen page.
3. **Rolls back automatically** if the new version doesn't start within 40 seconds.

`config.json`, the flight history, and the caches are git-ignored, so updates never overwrite them. The script logs to `~/flightDisplay/update.log`.

### Publishing an update (from your PC)
```bash
git add -A && git commit -m "describe the change" && git push
```
Every device picks it up that night. To update one right away: `sudo systemctl start flightdisplay-update.service`.

### First-time repo setup (on your PC)
1. Create a **private** GitHub repo and push this folder to it. `.gitignore` already excludes `config.json`, API keys, history and caches.
2. A private repo needs a read-only deploy key on each device:
   ```bash
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519      # on the device
   cat ~/.ssh/id_ed25519.pub                             # paste into GitHub: repo > Settings > Deploy keys (leave "write access" off)
   git clone git@github.com:<you>/<repo>.git ~/flightDisplay
   ```
   A public repo needs no key: use the `https://` clone URL. It is simpler, but anyone can read the code.

### Remote help
Install [Tailscale](https://tailscale.com/download/linux) (`curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`) and you can SSH to the device from anywhere without touching his router.

## Troubleshooting
- Black screen or no browser: check auto-login is on, then `~/flightDisplay/pi/kiosk.sh` from a terminal on the desktop.
- Backend status and logs: `systemctl status flightdisplay` and `journalctl -u flightdisplay -e`.
- Update status: `tail ~/flightDisplay/update.log` and `systemctl list-timers flightdisplay-update.timer`.
- Screen sleeps (Armbian/XFCE): turn off the screensaver and power management in the desktop settings. The kiosk also tries `xset s off -dpms`.
- Wrong location or no planes: check `address` or `lat`/`lon` and `radius_nm` in `config.json`, then `sudo systemctl restart flightdisplay`.
