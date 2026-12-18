# Deployment Guide — Linux Docker + Home Assistant

This guide walks through deploying the Alarm.com SkyBell SRTP bridge on a Linux Docker host and connecting live video + 2-way audio to Home Assistant.

---

## 1. Prerequisites

- **Linux host** with Docker Engine and Docker Compose v2 (`docker compose version`)
- **Home Assistant** running in Docker (either on the same Linux host or on the same LAN)
- **Supported doorbell:** Alarm.com-managed SkyBell (`ADC-VDB101`, `ADC-VDB102`, `ADC-VDB105`, `ADC-VDB106`, `ADC-VDB105x`, `ADC-VDB106x`)
- **Alarm.com credentials** (including dealer logins such as Telus SmartHome Security)
- **Official Alarm.com Android APK or APKM** (e.g. `com.alarm.alarmmobile.android` from APKMirror) to extract `ALARM_HAIKU` once during setup

---

## 2. Clone the Repository on Your Linux Host

```bash
git clone https://github.com/bunyonline/ha-adcskybell.git alarm-skybell-bridge
cd alarm-skybell-bridge
```

---

## 3. Extract `ALARM_HAIKU` & Configure `.env`

Secrets and session state are gitignored (`*.apkm`, `*.apk`, `.env`, `data/`).

### Step 1 — Extract `ALARM_HAIKU` from the Alarm.com Android APK

Alarm.com's MWS API requires a client identifier (`Haiku`) bundled in the Android app. Because this repository does not redistribute Alarm.com's proprietary string, extract it once from an official `com.alarm.alarmmobile.android` `.apk` or `.apkm` bundle using the built-in Python stdlib helper (no Java or extra dependencies needed):

```bash
python3 -m skybell extract-haiku path/to/com.alarm.alarmmobile.android.apkm
```

This prints `ALARM_HAIKU=...` ready to paste into `.env`. *(You can also pass `--save` to write it directly into `data/state.json` without printing it, or delete the `.apkm` file afterward.)*

### Step 2 — Create `.env`

```bash
cp .env.example .env
chmod 600 .env
nano .env
```

Set:
- `ALARM_USERNAME` — your Alarm.com (or dealer, e.g. Telus SmartHome) username
- `ALARM_PASSWORD` — your password
- `ALARM_HAIKU` — the string printed by `extract-haiku`
- `SKYBELL_DEVICE_ID` — optional (leave blank to auto-select the first doorbell, or set after running `list`)
- `ALARM_TWO_FACTOR_ID` — only required if 2FA is enabled on your account (see [2FA Setup](#two-factor-authentication-if-enabled))
- `SKYBELL_WEBRTC_CANDIDATE` — optional; set to `<reachable-host-ip>:8555` (e.g. your LAN or Tailscale IP) when browsers cannot reach the default STUN-resolved candidate for WebRTC media/talkback. Leave commented out (not blank) to keep the default `stun:8555`.
- `SKYBELL_API_ORIGIN` — optional; set to your Home Assistant origin (e.g. `https://<hostname>.<tailnet>.ts.net`) or `*` if a dashboard card served from another host/port opens a WebSocket directly to `go2rtc`'s `:1984` API. Leave unset for same-origin only.

#### Two-Factor Authentication (if enabled)
If `login` reports `lr=9` (2FA required):
1. Sign in to Alarm.com (or your dealer portal) in a desktop browser and check **"Trust this device"** when completing 2FA.
2. Open browser DevTools → **Application → Cookies → `https://www.alarm.com`**.
3. Copy the value of the `twoFactorAuthenticationId` cookie into `ALARM_TWO_FACTOR_ID=` in `.env`.

---

## 4. Check Ports & Networking Before Starting

[docker/docker-compose.yml](docker/docker-compose.yml) uses **`network_mode: host`**.

Why host networking matters:
- Alarm.com's SRTP relay learns your router's external UDP mapping via NAT hole-punching from local ports **`5004–5007`** (video RTP/RTCP + audio RTP/RTCP).
- Docker bridge NAT can rewrite source ports or drop symmetric return packets; `network_mode: host` avoids that completely.

### Check for port conflicts on your Linux host

By default, [docker/go2rtc.yaml](docker/go2rtc.yaml) listens on:
- `1984/tcp` — `go2rtc` web UI & HTTP/WebRTC API
- `8554/tcp` — RTSP server
- `8555/tcp+udp` — WebRTC media

Check if anything (like an existing `go2rtc` or Frigate instance) is already using those ports:

```bash
ss -tulpn | grep -E ':(1984|8554|8555|5004|5005|5006|5007)\b'
```

If `1984`, `8554`, or `8555` is already taken, edit [docker/go2rtc.yaml](docker/go2rtc.yaml) to use free ports (for example `1985`, `8556`, `8557`) and update the internal loopback RTSP URL on the `skybell_doorbell_webrtc` line to match:

```yaml
api:
  listen: ":1985"
  origin: "${SKYBELL_API_ORIGIN:}"
rtsp:
  listen: ":8556"
webrtc:
  listen: ":8557"
  candidates:
    - "${SKYBELL_WEBRTC_CANDIDATE:stun:8557}"

streams:
  skybell_doorbell:
    - "exec:python3 -m skybell stream --backchannel-sock /tmp/skybell-talk.sock --talk-keepalive-silence#backchannel=0"
    - "exec:python3 -m skybell talk --sock /tmp/skybell-talk.sock#backchannel=1#format=pcm#audio=PCML/8000"
  skybell_doorbell_webrtc:
    - "ffmpeg:rtsp://127.0.0.1:8556/skybell_doorbell#video=copy#audio=opus"
    - "exec:python3 -m skybell talk --sock /tmp/skybell-talk.sock#backchannel=1#format=pcm#audio=PCML/8000"
```

### Firewall & security notes
- **Never expose `go2rtc` port `1984` to the public internet.** With `network_mode: host`, `:1984` listens on all interfaces without authentication by default, and `go2rtc`'s HTTP API allows playing audio to the doorbell or editing streams. Keep `:1984` restricted to your LAN/tailnet (or bind `api.listen: "127.0.0.1:1984"` in `docker/go2rtc.yaml` if Home Assistant runs on the same host via the built-in `go2rtc:` integration), and prefer setting `SKYBELL_API_ORIGIN` to your exact Home Assistant origin rather than `*` when possible.
- **Outbound UDP** to Alarm.com's AWS relays (`*.amazonaws.com`, ephemeral UDP ports) must be allowed (true by default on standard Linux setups). Stateful return packets on UDP `5004–5007` are automatically permitted by connection tracking.
- If Home Assistant runs on a different machine or in a bridged Docker network, allow LAN access to `1984/tcp`, `8554/tcp`, and `8555/tcp+udp`.

---

## 5. Build, Start & Verify the Container

### Build and start

```bash
docker compose -f docker/docker-compose.yml up -d --build
```

Check container status and logs:

```bash
docker compose -f docker/docker-compose.yml ps
docker compose -f docker/docker-compose.yml logs -f --tail=50
```

### Step-by-step verification inside the container

1. **Test authentication & discover your doorbell:**
   ```bash
   docker exec skybell-go2rtc python3 -m skybell login
   docker exec skybell-go2rtc python3 -m skybell list
   ```
   Confirm your `ADC-VDB105` appears and note its `DeviceId` (set `SKYBELL_DEVICE_ID=<ID>` in `.env` if you haven't already).

2. **Test SRTP relay negotiation + clean teardown:**
   ```bash
   docker exec skybell-go2rtc python3 -m skybell probe
   ```
   Confirm `"protocol": "SRTP"` and `"Sent EndLiveStream cleanly."`.

3. **Test a live 6-second GStreamer video + 1-way audio capture:**
   ```bash
   docker exec skybell-go2rtc python3 -m skybell stream --backend gstreamer --duration 6 -o /tmp/test.ts
   docker exec skybell-go2rtc ffprobe -hide_banner -show_streams /tmp/test.ts
   docker exec skybell-go2rtc rm -f /tmp/test.ts
   ```
   Verify `ffprobe` shows **two streams**:
   - Stream 0: `h264` (`1280x720`)
   - Stream 1: `aac` (`48000 Hz`, `mono`)

4. **Test live playback in your browser:**
   Open `http://<linux-host>:1984/` and click **stream** next to:
   - `skybell_doorbell` (MSE — H.264 + AAC)
   - `skybell_doorbell_webrtc` (WebRTC — H.264 + Opus)

   Confirm you see live video and hear clean (non-static) 1-way audio, and check `docker logs skybell-go2rtc` after closing the browser tab to confirm `Sent EndLiveStream` appears within ~5–10 seconds.

5. **Test 2-way doorbell speaker output (without needing browser mic permissions):**
   While a live stream is open in `go2rtc` (so `/tmp/skybell-talk.sock` is active), send a 2-second 440 Hz test tone to the doorbell speaker:
   ```bash
   docker exec skybell-go2rtc python3 -m skybell talk --test-tone --tone-duration 2
   ```
   You should hear a clean 440 Hz tone from the SkyBell's speaker. If the speaker stays silent, check the 2-way audio troubleshooting notes in Section 10 (e.g., `--talk-keepalive-silence` or `--talk-gain`).

---

## 6. Enable HTTPS via Tailscale Serve (Required for 2-Way Microphone)

Browsers and the Home Assistant Companion App **block microphone access (`getUserMedia`) over plain `http://`** (except `localhost`). If you use Tailscale for remote access, **`tailscale serve`** gives you a trusted Let's Encrypt HTTPS URL with zero router port-forwarding:

1. In the **Tailscale Admin Console → DNS**, enable **MagicDNS** and **HTTPS Certificates**.
2. On your Linux host running Home Assistant, expose HA over Tailscale HTTPS:
   ```bash
   tailscale serve --bg http://127.0.0.1:8123
   ```
   This serves Home Assistant at `https://<hostname>.<tailnet>.ts.net` (accessible only to devices on your tailnet).
3. Add `trusted_proxies` to Home Assistant's `configuration.yaml` (otherwise HA returns `400 Bad Request` behind `tailscale serve`), and restart Home Assistant:
   ```yaml
   http:
     use_x_forwarded_for: true
     trusted_proxies:
       - 127.0.0.1
       - ::1
   ```
   *(If Home Assistant runs in Docker bridge networking instead of `network_mode: host`, also add your Docker bridge subnet such as `172.16.0.0/12`.)*

> Your plain `http://` local URL continues to work for normal viewing; use the `https://<hostname>.<tailnet>.ts.net` URL (or set it in the Home Assistant Companion App) whenever you want 2-way microphone access.

---

## 7. Connect to Home Assistant (Docker)

> **Docker networking tip:** If your Home Assistant container runs on a Docker bridge network (not `network_mode: host`), use your Linux host's **LAN IP** (e.g. `192.168.1.50`) instead of `127.0.0.1` in Home Assistant URLs.

### Step 1 — Point Home Assistant at `go2rtc` (HA 2024.11+)

Add the built-in `go2rtc` integration to Home Assistant's `configuration.yaml` so HA proxies WebRTC signaling over your HTTPS Tailscale URL (you do **not** need to expose port `1984` separately):

```yaml
go2rtc:
  url: http://<linux-host>:1984
```

Restart Home Assistant after saving `configuration.yaml`.

### Step 2 — Add the Generic Camera Entity

1. In Home Assistant, go to **Settings → Devices & Services → Add Integration → Generic Camera**.
2. Configure:
   - **Still Image URL:** `http://<linux-host>:1984/api/frame.jpeg?src=skybell_doorbell` *(optional — fetching a still image wakes the doorbell stream briefly; leave blank if you only want the doorbell woken when actively viewing live video)*
   - **Stream Source URL:** `rtsp://<linux-host>:8554/skybell_doorbell`
   - **RTSP transport protocol:** `TCP`
   - **Verify SSL certificate:** unchecked
3. After creation, open the camera entity → **Settings** and make sure **"Preload stream"** is **OFF** (unchecked).
   > Keeping Preload Stream OFF is essential so Home Assistant does not try to hold a 24/7 stream open against Alarm.com's cloud relay.

### Step 3 — Add Advanced Camera Card (HACS) for 2-Way Push-to-Talk

Install **Advanced Camera Card** (formerly Frigate Card) via **HACS → Frontend**, reload your browser, and add a card on a dedicated camera view (avoid auto-playing live video on your main landing dashboard so it doesn't wake the doorbell every time you open HA):

```yaml
type: custom:advanced-camera-card
cameras:
  - camera_entity: camera.skybell_doorbell   # Replace with your Generic Camera entity ID
    live_provider: go2rtc
    go2rtc:
      stream: skybell_doorbell_webrtc
      modes:
        - webrtc
    capabilities:
      force:
        - 2-way-audio
menu:
  buttons:
    microphone:
      enabled: true
      type: moment   # Press-and-hold Push-to-Talk (ideal for half-duplex ADC-VDB105); use "toggle" for hot mic
    mute:
      enabled: true
    play:
      enabled: true
```

Open Home Assistant via `https://<hostname>.<tailnet>.ts.net`, tap the live stream, unmute to listen, and **press and hold the microphone button** to talk through the SkyBell speaker.

*(Tip: You can also test WebRTC 2-way audio directly in `go2rtc` on the host machine before setting up the HA card by visiting `http://localhost:1984/webrtc.html?src=skybell_doorbell_webrtc&media=video+audio+microphone`.)*

---

## 8. Multiple SkyBell Doorbells

If you have more than one Alarm.com SkyBell on the same account, assign a unique `--device-id`, `--base-port` (each stream uses 4 UDP ports: `base..base+3`), and `--backchannel-sock` path in [docker/go2rtc.yaml](docker/go2rtc.yaml):

```yaml
streams:
  skybell_front:
    - "exec:python3 -m skybell stream --device-id 2050 --base-port 5004 --backchannel-sock /tmp/skybell-front.sock --talk-keepalive-silence#backchannel=0"
    - "exec:python3 -m skybell talk --sock /tmp/skybell-front.sock#backchannel=1#format=pcm#audio=PCML/8000"
  skybell_back:
    - "exec:python3 -m skybell stream --device-id 2051 --base-port 5014 --backchannel-sock /tmp/skybell-back.sock --talk-keepalive-silence#backchannel=0"
    - "exec:python3 -m skybell talk --sock /tmp/skybell-back.sock#backchannel=1#format=pcm#audio=PCML/8000"
```

---

## 9. Updating

```bash
cd ~/alarm-skybell-bridge
git pull
docker compose -f docker/docker-compose.yml build --pull
docker compose -f docker/docker-compose.yml up -d
```

Your `.env` and `data/state.json` are preserved across rebuilds.

---

## 10. Troubleshooting

| Symptom | Cause & Fix |
|---|---|
| `ALARM_HAIKU is not set` | Run `python3 -m skybell extract-haiku <alarm.apkm>` and paste the `ALARM_HAIKU=...` line into `.env` (or pass `--save` to store it in `data/state.json`). |
| `Two-factor authentication ... required (lr=9)` | Complete 2FA once in a browser with "Trust this device", then put the `twoFactorAuthenticationId` cookie value into `ALARM_TWO_FACTOR_ID` in `.env`. |
| `SRTP video UDP timeout after 15s` | 1) Verify `network_mode: host` is active in `docker/docker-compose.yml`. 2) Check that no other process holds UDP `5004–5007`. 3) Wait ~20s if a previous stream crashed without sending `EndLiveStream` so Alarm.com's relay clears the prior session. |
| Audio sounds like loud static / wrong pitch | Ensure you're running the GStreamer backend (`python3 -m skybell stream --backend gstreamer`). If your specific doorbell model sends stereo instead of mono, add `--audio-channels 2` to the `exec:` line in `docker/go2rtc.yaml`. |
| Video plays in `go2rtc` MSE but WebRTC has no audio | Use `skybell_doorbell_webrtc` (which transcodes AAC → Opus) instead of `skybell_doorbell` for WebRTC cards, since WebRTC does not carry AAC audio. |
| Microphone button disabled or fails in browser | Confirm you opened Home Assistant via `https://<hostname>.<tailnet>.ts.net` (not plain `http://`), granted browser/app mic permission, and have `go2rtc:` configured in HA's `configuration.yaml`. |
| `400 Bad Request` when opening Tailscale HTTPS URL | Add `http: { use_x_forwarded_for: true, trusted_proxies: [127.0.0.1, ::1] }` to Home Assistant's `configuration.yaml` and restart HA. |
| `websocket: origin not allowed` in `go2rtc` logs | A dashboard card is connecting to `go2rtc` from another host/port. Set `SKYBELL_API_ORIGIN` to your Home Assistant origin (or `*` on a trusted LAN) in `.env` and restart the container. |
| WebRTC fails to connect or stalls on ICE (especially over Tailscale/LAN) | Set `SKYBELL_WEBRTC_CANDIDATE=<host-lan-or-tailscale-ip>:8555` in `.env` (make sure it isn't set to an empty string) and restart the container. |
| Stream cuts off after ~47 seconds when only listening | Keep `--talk-keepalive-silence` enabled on `skybell stream` in `docker/go2rtc.yaml` (enabled by default); Alarm.com's relay expects continuous two-way SRTP audio traffic to hold the session open. |
| Doorbell speaker is silent during talkback / `--test-tone` | 1) Check `docker logs skybell-go2rtc` for `Enabled 2-way SRTP audio TX` and `Backchannel talker connected`. 2) Ensure `--talk-keepalive-silence` is enabled in `docker/go2rtc.yaml`. 3) Try `--talk-gain 2.0` if output is just very quiet. |
| Echo / feedback while talking | The `ADC-VDB105` is half-duplex (`sfd=false`). Use press-and-hold (`type: moment`) on Advanced Camera Card, and optionally add `--duck-on-talk` to the `skybell stream` command in `docker/go2rtc.yaml` to mute listen-in audio while speaking. |
| Port `1984` / `8554` already in use | Change the listen ports in `docker/go2rtc.yaml` (see Section 4) and restart the container. |
| Need verbose logs | Temporarily change the `exec:` command in `docker/go2rtc.yaml` to `exec:python3 -m skybell -v stream ...` and inspect `docker compose -f docker/docker-compose.yml logs -f`. |
