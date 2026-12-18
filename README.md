# Alarm.com SkyBell → Home Assistant Bridge

Headless live-video + 2-way audio + instant doorbell push-notification sensor bridge for Alarm.com-managed SkyBell doorbells (including Alarm.com dealer logins such as Telus SmartHome Security; verified on **ADC-VDB105**), designed for **Home Assistant in Linux Docker** via **`go2rtc`**.

> **Disclaimer:** Unofficial community project for personal interoperability using your own authorized Alarm.com account. Not affiliated with or endorsed by Alarm.com, SkyBell, or any security dealer.

## How It Works

Legacy Alarm.com SkyBell doorbells (such as the `ADC-VDB105` / `ADC-VDB106`) do not expose live video through Alarm.com's web portal; the mobile app streams them over **SRTP (UDP)** via Alarm.com's Mobile Web Services (MWS) API.

This bridge reproduces that flow cleanly without running the app:

1. Authenticates via Alarm.com MWS (`UberLoginNew`) and caches the session in `data/state.json`.
2. Calls `GetLiveVideoStream` to allocate an Alarm.com SRTP relay (`AES_CM_128_HMAC_SHA1_80`).
3. Performs UDP NAT hole-punching from local ports `5004–5007` and handles SRTP media:
   - **Video:** H.264 1280×720 passthrough (zero video re-encoding), arrival-time stamped
   - **Listen-in Audio:** SkyBell's little-endian `S16LE` 8 kHz mono PCM (via GStreamer `rtpL16depay` + `capssetter`), resampled and encoded to AAC
   - **2-way Talkback Audio:** Accepts raw `PCML/8000` (`S16LE` 8 kHz mono) from `go2rtc`'s on-demand backchannel (`skybell talk`), packetizes as 20 ms RTP L16 (`oassrc`), encrypts via `srtpenc`, and transmits on the shared UDP `5006` socket
4. Outputs MPEG-TS to `stdout` for **`go2rtc`** on demand, and always calls `EndLiveStream` on disconnect so the relay session closes cleanly.
5. **Optional instant push-notification sensor (`skybell events`):** Registers as a separate headless Android FCM push device via Alarm.com MWS (`UberSubscribeToPushNotifications`), listens over TLS on Google's MCS (`mtalk.google.com:5228`) with zero extra Python dependencies, and publishes doorbell button press / motion events to Home Assistant via **MQTT Discovery** (`binary_sensor` + `event`) and/or a **Home Assistant Webhook**.

> **Hardware Thermal Warning (`ADC-VDB105`):** Streams are **on-demand by default** and include built-in **thermal & serialization safeguards** (3-minute default session cap `SKYBELL_MAX_SESSION_SECONDS=180` + cross-process lock with `2.0 s` settle cooldown). The SkyBell `ADC-VDB105` has poor thermal dissipation (it uses an internal Li-Po battery for temporary power, so crashes under sustained streaming are primarily **overheating**, not just transformer power): streaming too long — especially in warm weather — can cause the doorbell to **overheat, disconnect from Wi-Fi, restart, or even factory/pairing-mode reset itself**. Keep streams short, **disable Alarm.com cloud recording rules on the doorbell if you can** to cut down extra encoding heat, and avoid `SKYBELL_PERSISTENT_STREAM=true` (see [DEPLOY.md](DEPLOY.md)).

---

## Setup on Your Linux Docker Host

> See **[DEPLOY.md](DEPLOY.md)** for the full step-by-step Linux Docker + Home Assistant deployment and troubleshooting guide.

### 1. Extract `ALARM_HAIKU` and Configure `.env`

Alarm.com's MWS API requires a client identifier (`Haiku`) bundled in the official Alarm.com Android app. This repository does not redistribute that string; extract it directly from your own copy of the official Alarm.com Android `.apk` or `.apkm` (Python 3.10+ stdlib only, no Java required):

```bash
python3 -m skybell extract-haiku path/to/com.alarm.alarmmobile.android.apkm
```

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
chmod 600 .env
```

Variables in `.env`:
- `ALARM_USERNAME` — your Alarm.com (or dealer, e.g. Telus SmartHome) username
- `ALARM_PASSWORD` — your password
- `ALARM_HAIKU` — value printed by `python3 -m skybell extract-haiku`
- `SKYBELL_DEVICE_ID` (optional) — your doorbell's `DeviceId` (leave blank to auto-select the first doorbell, or set after running `list`)
- `ALARM_TWO_FACTOR_ID` (optional) — only needed if your account has 2FA enabled (copy the `twoFactorAuthenticationId` cookie from a trusted browser login)
- `SKYBELL_WEBRTC_CANDIDATE` (optional) — `<host-ip>:8555` that browsers can reach, for WebRTC / two-way audio when the bridge runs behind a container or port forward
- `SKYBELL_API_ORIGIN` (optional) — allowed WebSocket origin for cross-origin dashboard cards (e.g. `https://ha.example.ts.net` or `*`)
- `SKYBELL_THERMAL_PROTECTION` (optional, default `true`) — master toggle for all thermal session caps and cooldowns (`SKYBELL_MAX_SESSION_SECONDS`, `SKYBELL_PREWARM_MAX_SECONDS`, `SKYBELL_PREWARM_COOLDOWN_SECONDS`, `SKYBELL_PERSISTENT_COOLDOWN_SECONDS`); set `false` to turn them all off (e.g. for non-overheating models)
- `SKYBELL_MAX_SESSION_SECONDS` (optional, default `180`) — cleanly closes any live stream after 3 minutes (`0` disables) to prevent SkyBell overheating / restarts
- `SKYBELL_REOPEN_COOLDOWN_SECONDS` (optional, default `2.0`) — minimum settle delay after `EndLiveStream` enforced by a cross-process per-device stream lock
- `SKYBELL_PERSISTENT_STREAM` (optional, default `false`) — opt-in duty-cycled persistent stream inside `skybell-go2rtc` (see thermal warning in [DEPLOY.md](DEPLOY.md); on-demand or motion/press pre-warming is strongly recommended instead)

### 2. Start the Container

```bash
docker compose -f docker/docker-compose.yml up -d --build
```

Verify your login and doorbell inside the container:

```bash
docker exec skybell-go2rtc python3 -m skybell login
docker exec skybell-go2rtc python3 -m skybell list
docker exec skybell-go2rtc python3 -m skybell probe
```

Open `http://<linux-host>:1984` in a browser and click **stream** next to `skybell_doorbell` (MSE) or `skybell_doorbell_webrtc` (WebRTC with Opus audio) to verify live video + 1-way audio!

> **Docker networking & security:** `docker/docker-compose.yml` uses `network_mode: host` so UDP NAT hole-punching on ports `5004–5007` preserves source ports. **Never expose `go2rtc` port `1984` to the public internet**—the API is unauthenticated by default and allows controlling streams and doorbell audio playback. If Home Assistant runs on the same host via the built-in `go2rtc:` integration, you can restrict `api.listen` to `127.0.0.1:1984` in `docker/go2rtc.yaml`. If you already run `go2rtc` on `1984`/`8554`/`8555`, change those ports in `docker/go2rtc.yaml` (see [DEPLOY.md](DEPLOY.md)).

---

## Adding to Home Assistant

### Option A — Built-in Generic Camera (simplest)
1. In Home Assistant: **Settings → Devices & Services → Add Integration → Generic Camera**.
2. Set **Stream Source URL** to:
   ```text
   rtsp://<linux-host>:8554/skybell_doorbell
   ```
3. Leave Still Image URL blank (or point to `http://<linux-host>:1984/api/frame.jpeg?src=skybell_doorbell`), RTSP transport protocol = `TCP`.
4. Leave **"Preload stream"** **UNCHECKED** so the doorbell only streams on demand when viewed! Continuous streaming is technically possible, but likely against ADC policy.

### Option B — Low-Latency WebRTC Card (recommended for live viewing + audio)
If you use Home Assistant's built-in `go2rtc` integration or the HACS `WebRTC Camera` card, point it at:
- `http://<linux-host>:1984/api/webrtc?src=skybell_doorbell_webrtc` (WebRTC H.264 + Opus audio)
- or `rtsp://<linux-host>:8554/skybell_doorbell` (MSE / RTSP H.264 + AAC audio)

---

## Playing Audio Through the Doorbell Speaker

The `skybell_doorbell_speaker` stream accepts any audio source `go2rtc` can read and plays it on
the doorbell speaker. The doorbell only plays audio during a live session, so a viewer must have
`skybell_doorbell` (or `skybell_doorbell_webrtc`) open; with no session the call does nothing.

```bash
# Audio file inside the container (./data on the host is /data in the container)
curl -X POST 'http://<linux-host>:1984/api/streams?dst=skybell_doorbell_speaker&src=ffmpeg:/data/sounds/chime.mp3%23audio=pcml/8000%23input=file'

# Audio file over HTTP
curl -X POST 'http://<linux-host>:1984/api/streams?dst=skybell_doorbell_speaker&src=ffmpeg:http://<server>/chime.mp3%23audio=pcml/8000%23input=file'

# Live audio stream (internet radio, RTSP, ...) - plays until stopped
curl -X POST 'http://<linux-host>:1984/api/streams?dst=skybell_doorbell_speaker&src=ffmpeg:http://<server>/live.mp3%23audio=pcml/8000'

# Stop whatever is playing
curl -X POST 'http://<linux-host>:1984/api/streams?dst=skybell_doorbell_speaker&src='
```

- Write `#` as `%23` inside the `src` value, and keep `#audio=pcml/8000`: it converts the source
  to the 8 kHz mono PCM the doorbell expects.
- Add `#input=file` for files so they are read at playback speed.
- Paths and URLs cannot contain spaces.
- A new call replaces what is playing. A viewer who turns on their microphone takes over the
  speaker.

---

## Instant Doorbell Push Notifications (Home Assistant Sensors)

Run the optional `skybell-events` service to expose doorbell button presses and motion directly as Home Assistant entities (~1–2 s latency, zero MWS polling):

1. Extract both `ALARM_HAIKU` and the Firebase FCM config into `data/state.json` from your Alarm.com `.apkm`/`.apk`:
   ```bash
   python3 -m skybell extract-haiku path/to/com.alarm.alarmmobile.android.apkm --save
   ```
2. Configure **MQTT Discovery**, a **Home Assistant Webhook**, and/or **motion stream pre-warming** in `.env`:
   ```env
   # Option A: MQTT Discovery (auto-creates binary_sensor + event entities)
   SKYBELL_MQTT_URL=mqtt://user:pass@127.0.0.1:1883
   # Option B: Home Assistant Webhook (no MQTT broker needed)
   SKYBELL_WEBHOOK_URL=http://127.0.0.1:8123/api/webhook/skybell_doorbell
   # Optional: Pre-warm & hold live video open while motion/press is active (prevents rapid-churn lockouts)
   SKYBELL_PREWARM_URL=http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell
   ```
3. Start the events sidecar alongside `go2rtc` (pass `--profile events`):
   ```bash
   docker compose -f docker/docker-compose.yml --profile events up -d --build
   ```

The bridge registers itself as a separate named device (`Home Assistant SkyBell`) in Alarm.com—it does **not** disturb your phone's notifications. See **[DEPLOY.md](DEPLOY.md)** for Home Assistant MQTT entity details and Webhook `template:` binary sensor YAML.

---

## CLI Reference

```bash
python3 -m skybell extract-haiku <app.apkm> --save  # Extract ALARM_HAIKU + Firebase FCM config into state.json
python3 -m skybell login                            # Authenticate and save session state
python3 -m skybell list                             # List doorbell cameras and DeviceIds
python3 -m skybell probe                            # Test GetLiveVideoStream + EndLiveStream (redacts keys)
python3 -m skybell stream                           # Stream MPEG-TS (H.264 + AAC) to stdout
python3 -m skybell stream --backchannel-sock /tmp/skybell-talk.sock  # Enable 2-way talkback socket
python3 -m skybell talk --test-tone                 # Send a 2s 440 Hz test tone to the active stream's speaker
python3 -m skybell notifications                    # List Alarm.com push notification rules & subscription state
python3 -m skybell events                           # Listen for instant FCM doorbell pushes (MQTT / Webhook / stdout)
python3 -m skybell keepalive                        # Duty-cycled persistent stream keeper (used by SKYBELL_PERSISTENT_STREAM=true)
python3 -m skybell stream --video-only              # Video-only mode
python3 -m skybell stream --duration 10 -o test.ts  # Capture a 10-second test clip
```

## License

MIT — see [LICENSE](LICENSE).
