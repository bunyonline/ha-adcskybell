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
python3 -m skybell extract-haiku path/to/com.alarm.alarmmobile.android.apkm --save
```

`--save` writes both `ALARM_HAIKU` and Alarm.com's Firebase FCM config directly into `data/state.json` (required if you also want instant doorbell push notifications in Section 8). If you only want `ALARM_HAIKU` printed for `.env`, omit `--save`. You can delete the `.apkm` file afterward.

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
- `SKYBELL_PERSISTENT_STREAM` — optional (`false` by default); set to `true` to hold `skybell_doorbell` open 24/7 inside `skybell-go2rtc` (see [Persistent 24/7 Stream Mode](#option-d--persistent-247-stream-mode-opt-in)).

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

## 8. Instant Doorbell Push Notifications → Home Assistant Sensors (Optional)

The optional `skybell-events` sidecar gives you real-time Home Assistant `binary_sensor` and `event` entities for **doorbell button presses** and **doorbell motion** (~0.25–1 s latency, zero MWS polling).

How it works:
- Uses Alarm.com’s Firebase config (extracted from your `.apkm`/`.apk`) to register a separate headless Android FCM device (`Home Assistant SkyBell`) via Alarm.com MWS (`UberSubscribeToPushNotifications`).
- Holds open a lightweight persistent TLS connection to Google’s Mobile Connection Server (`mtalk.google.com:5228`) using Python’s standard library only.
- Publishes incoming pushes to Home Assistant via **MQTT Discovery**, a **Home Assistant Webhook**, or **both** simultaneously.
- Because the bridge registers under its own `MobileDeviceUid` and name, it appears as an additional recipient in Alarm.com and **does not disturb your phone’s notifications**.

### Prerequisites
1. **Alarm.com / Telus notification rule enabled:** In the Alarm.com or Telus SmartHome app under **Notifications**, make sure you have a **Doorbell Call** (button push) notification rule—and optionally a **Doorbell Motion** rule—enabled on your account.
2. **Session logged in:** Make sure you have already run `python3 -m skybell login` so `data/state.json` contains a valid Alarm.com session.
3. **Only run one `skybell-events` instance per `state.json`:** Running two listeners with the same `android_id` simultaneously will cause Google MCS to disconnect them in a loop.

---

### Step 1 — Extract Firebase FCM Config into `data/state.json`

If you didn’t pass `--save` in Section 3, run it once against your `.apkm`/`.apk` bundle:

```bash
python3 -m skybell extract-haiku path/to/com.alarm.alarmmobile.android.apkm --save
```

This writes both `ALARM_HAIKU` and the Firebase config (`api_key`, `app_id`, `gcm_sender_id`, `project_id`, `cert_sha1`) into `data/state.json` with `0600` permissions.

---

### Step 2 — Configure MQTT Discovery and/or Webhook in `.env`

Edit `.env` and enable whichever delivery method(s) you want:

```env
# Friendly device name shown in Alarm.com's push recipients list
SKYBELL_PUSH_DEVICE_NAME=Home Assistant SkyBell

# Auto-subscribe rule mode: doorbell (default), all, or none
SKYBELL_PUSH_SUBSCRIBE=doorbell

# Option A — MQTT Discovery (recommended if you already run Mosquitto / MQTT in HA)
SKYBELL_MQTT_URL=mqtt://127.0.0.1:1883
SKYBELL_MQTT_USERNAME=your_mqtt_user
SKYBELL_MQTT_PASSWORD=your_mqtt_pass
# Optional overrides:
# SKYBELL_MQTT_DISCOVERY_PREFIX=homeassistant
# SKYBELL_MQTT_BASE_TOPIC=skybell
# SKYBELL_BUTTON_RESET_SECONDS=5
# SKYBELL_MOTION_RESET_SECONDS=65

# Option B — Home Assistant Webhook (no MQTT broker required)
# Replace the last segment with a random secret string of your choice!
SKYBELL_WEBHOOK_URL=http://127.0.0.1:8123/api/webhook/skybell_replace_with_random_secret

# Option C — Motion/press stream pre-warming (optional)
# Keeps go2rtc's `skybell_doorbell` stream warm until 65s after the last motion/press.
# Thermal protection is enabled by default (180s cap + 120s cooldown); comment out if unstable.
# SKYBELL_PREWARM_URL=http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell
# SKYBELL_PREWARM_SECONDS=65
# SKYBELL_PREWARM_MAX_SECONDS=180
# SKYBELL_PREWARM_COOLDOWN_SECONDS=120
# SKYBELL_PREWARM_EVENTS=motion,press
```

> **Networking tip:** `skybell-events` uses `network_mode: host`. If Home Assistant or Mosquitto runs on another host (or is bound to your host's LAN IP rather than loopback), use that host's LAN IP instead of `127.0.0.1`. For TLS MQTT brokers, use `mqtts://host:8883`.

---

### Step 3 — Start & Verify `skybell-events`

Build and start the sidecar (pass `--profile events` whenever starting or updating with `skybell-events`, since `docker compose -f docker/docker-compose.yml` defaults its project `.env` lookup to `docker/.env` rather than the repo-root `.env`):

```bash
docker compose -f docker/docker-compose.yml --profile events up -d --build
docker logs -f skybell-events
```

On first launch you should see:
```text
INFO skybell.cli: Registering new headless Android FCM device with Google...
INFO skybell.cli: Registered FCM device cleanly (state saved to /data/state.json)
INFO skybell.cli: Registering push device 'Home Assistant SkyBell' with Alarm.com...
INFO skybell.cli: Subscribing bridge push device to Alarm.com rule(s): Doorbell Call Notification
INFO skybell.fcm: Connected to Google MCS (mtalk.google.com:5228, ver=41); waiting for Alarm.com pushes...
```

Verify your Alarm.com push subscriptions at any time:

```bash
docker exec skybell-events python3 -m skybell notifications
```

Confirm `Push enabled for this bridge device: True` and that your Doorbell Call rule (`type=43`) is marked `[x]`.

*(If you want to inspect raw FCM payloads while pressing your doorbell, stop `skybell-events` briefly and run `docker compose -f docker/docker-compose.yml run --rm --entrypoint "python3 -m skybell -v events --print-raw" skybell-events`.)*

---

### Option A — Home Assistant Setup with MQTT Discovery

No Home Assistant YAML is required—as soon as `skybell-events` connects to your MQTT broker, Home Assistant’s built-in **MQTT** integration automatically discovers your doorbell under **Settings → Devices & Services → MQTT → Devices**.

#### Entities created per doorbell
| Entity | Type / Class | Behavior |
|---|---|---|
| `binary_sensor.<doorbell>_doorbell` | `binary_sensor` (`mdi:doorbell`) | Turns `ON` immediately on button press; auto-resets to `OFF` after `SKYBELL_BUTTON_RESET_SECONDS` (default `5` s). Includes `event`, `device_id`, `subject`, `body`, `event_date`, `received_at` attributes. |
| `binary_sensor.<doorbell>_motion` | `binary_sensor` (`device_class: motion`) | Turns `ON` immediately on doorbell motion push; auto-resets to `OFF` after `SKYBELL_MOTION_RESET_SECONDS` (default `65` s to bridge SkyBell's ~50 s re-trigger cooldown). |
| `event.<doorbell>_doorbell_event` | `event` (`device_class: doorbell`) | Fires native HA event types `press`, `motion`, or `other` with full event payload attributes. |

#### MQTT topics published (default `SKYBELL_MQTT_BASE_TOPIC=skybell`)
- `homeassistant/binary_sensor/adc_skybell_<device_id>/button/config` (retained)
- `homeassistant/binary_sensor/adc_skybell_<device_id>/motion/config` (retained)
- `homeassistant/event/adc_skybell_<device_id>/doorbell/config` (retained)
- `skybell/status` — `online` / `offline` (LWT retained)
- `skybell/<device_id>/button/state` & `skybell/<device_id>/button/attributes`
- `skybell/<device_id>/motion/state` & `skybell/<device_id>/motion/attributes`
- `skybell/<device_id>/event` — JSON event payload

---

### Option B — Home Assistant Setup with Webhook (No MQTT Broker)

When `SKYBELL_WEBHOOK_URL` is set, `skybell-events` sends an HTTP `POST` with JSON like:

```json
{
  "event": "press",
  "device_id": 2050,
  "device_type": 11,
  "device_name": "Doorbell",
  "event_type_id": 136,
  "event_sub_type_id": -1,
  "push_type": 1,
  "doorbell_call_id": "",
  "subject": "Doorbell Button Push",
  "body": "Home: The button on Doorbell was pushed.",
  "event_date": "2026-12-18T17:43:36.292Z",
  "event_guid": "",
  "image_url": "",
  "received_at": "2026-12-18T17:43:36.542339+00:00"
}
```

#### 1. Add trigger-based `binary_sensor` entities to Home Assistant's `configuration.yaml`

Make sure `webhook_id` matches the last path segment of `SKYBELL_WEBHOOK_URL` in `.env`, then restart Home Assistant:

Each sensor has its own block with a condition on the event type. Do not merge them into one block: every webhook event would then re-evaluate both sensors, so a button press would switch the motion sensor off early (and the reverse).

```yaml
template:
  # One block per sensor, both listening on the same webhook. The condition makes each
  # block ignore the other event, so a press does not reset the motion sensor (or vice versa).
  - triggers:
      - trigger: webhook
        webhook_id: skybell_replace_with_random_secret
        allowed_methods:
          - POST
        local_only: true
    conditions:
      - condition: template
        value_template: "{{ trigger.json.event == 'press' }}"
    binary_sensor:
      - name: "Front Doorbell Button"
        unique_id: skybell_doorbell_button_webhook
        icon: mdi:doorbell
        auto_off: "00:00:05"
        state: "on"
        attributes:
          device_id: "{{ trigger.json.device_id }}"
          device_name: "{{ trigger.json.device_name }}"
          doorbell_call_id: "{{ trigger.json.doorbell_call_id }}"
          subject: "{{ trigger.json.subject }}"
          body: "{{ trigger.json.body }}"
          event_date: "{{ trigger.json.event_date }}"
          received_at: "{{ trigger.json.received_at }}"

  - triggers:
      - trigger: webhook
        webhook_id: skybell_replace_with_random_secret
        allowed_methods:
          - POST
        local_only: true
    conditions:
      - condition: template
        value_template: "{{ trigger.json.event == 'motion' }}"
    binary_sensor:
      - name: "Front Doorbell Motion"
        unique_id: skybell_doorbell_motion_webhook
        device_class: motion
        auto_off: "00:01:05"
        state: "on"
        attributes:
          device_id: "{{ trigger.json.device_id }}"
          device_name: "{{ trigger.json.device_name }}"
          subject: "{{ trigger.json.subject }}"
          body: "{{ trigger.json.body }}"
          event_date: "{{ trigger.json.event_date }}"
          received_at: "{{ trigger.json.received_at }}"
```

#### 2. Test your webhook without walking outside

```bash
curl -X POST http://127.0.0.1:8123/api/webhook/skybell_replace_with_random_secret \
  -H "Content-Type: application/json" \
  -d '{"event":"press","device_id":2050,"device_name":"Doorbell","subject":"Test","body":"Test press","received_at":"now"}'
```

Verify `binary_sensor.front_doorbell_button` turns `on` in Home Assistant **Developer Tools → States** and resets to `off` after 5 seconds.

---

### Option C — Motion/Press Stream Pre-Warming (Prevent Rapid-Churn Lockouts)

Legacy SkyBell doorbells need a couple seconds to settle after closing a cloud SRTP session before accepting a new one. `skybell stream` automatically serializes opens/closes with a cross-process per-device lock (`SKYBELL_REOPEN_COOLDOWN_SECONDS=2.0`) and enforces a **3-minute thermal safety cap** (`SKYBELL_MAX_SESSION_SECONDS=180`). Enabling stream pre-warming in `skybell-events` additionally keeps a single shared `go2rtc` stream open for the duration of a motion/press window (and does **not** block Alarm.com cloud clip recordings):

> **Hardware Thermal Warning (`ADC-VDB105`):** The SkyBell `ADC-VDB105` has an internal Li-Po battery for temporary power, so crashes under sustained video streaming are primarily caused by **poor thermal design / overheating** rather than transformer power alone. Streaming continuously past ~4–5 minutes (faster in hot summer weather) can cause the doorbell to **overheat, drop off Wi-Fi, restart, or occasionally factory/pairing-mode reset itself**.
> - **Keep streams short:** thermal protection is **enabled by default** (`SKYBELL_THERMAL_PROTECTION=true`, capping sessions at `180 s` with a `120 s` automated cooldown). Set `SKYBELL_THERMAL_PROTECTION=false` in `.env` if you want to turn all thermal caps and cooldowns off (e.g. on a doorbell model that doesn't overheat), or tune individual timers below.
> - **Reduce extra heat:** **turn off Alarm.com cloud recording rules on the doorbell if you can** so motion/button events aren't continuously encoding and uploading clips on top of live streams.

1. Add `SKYBELL_PREWARM_URL` to `.env` (update `:1984` if you changed `go2rtc`'s `api.listen` port in Section 4):
   ```env
   SKYBELL_PREWARM_URL=http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell
   # Optional overrides:
   # SKYBELL_PREWARM_SECONDS=65          # Hold duration after last event (defaults to SKYBELL_MOTION_RESET_SECONDS = 65s)
   # SKYBELL_PREWARM_MAX_SECONDS=180     # Max continuous session cap in seconds (default: 180; 0 disables)
   # SKYBELL_PREWARM_COOLDOWN_SECONDS=120 # Thermal cooldown after hitting max cap (motion paused; press bypasses)
   # SKYBELL_PREWARM_EVENTS=motion,press
   ```
2. Rebuild and restart both containers:
   ```bash
   docker compose -f docker/docker-compose.yml --profile events up -d --build
   docker logs -f skybell-events
   ```

#### How it behaves
- **Immediate wake:** On `motion` or `press`, `skybell-events` opens a lightweight background HTTP consumer to `go2rtc`’s `/api/stream.mp4?src=skybell_doorbell` (zero video/audio transcoding; keeps `skybell stream --talk-keepalive-silence` alive).
- **Sliding 65 s clear window:** Every new motion/press re-trigger extends the hold timer by `SKYBELL_PREWARM_SECONDS` (default `65` s to bridge SkyBell’s ~50 s re-trigger cooldown) on the **same single connection** with zero teardown/restart churn.
- **Thermal cap & automatic cooldown:** Once 65 s pass with no new motion/press — or `SKYBELL_PREWARM_MAX_SECONDS` (default **`180` s**) is reached — `skybell-events` closes its background consumer. If the session hit the 180 s cap (e.g. non-stop motion), **motion pre-warming automatically pauses for `SKYBELL_PREWARM_COOLDOWN_SECONDS` (default `120` s)** so the doorbell cools down, while a real **doorbell button `press`** or **manual Home Assistant live view** still opens immediately.
- **Seamless handoff:** If a human viewer is still watching when pre-warm releases, `go2rtc` keeps the stream alive seamlessly until either the viewer disconnects or `SKYBELL_MAX_SESSION_SECONDS` (`180` s) closes it cleanly.
- **Settling retry:** If the doorbell was still settling from an earlier close, `skybell-events` waits `5` s before retrying instead of hammering Alarm.com.
- **Bonus:** Tapping a doorbell notification opens live video nearly instantaneously, and `skybell_doorbell_speaker` automations work immediately on motion/press without needing a live viewer open.

#### Expected logs in `docker logs -f skybell-events`
```text
INFO skybell.cli: Stream pre-warming enabled -> http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell (events=motion,press, hold=65s, max=180s, cooldown=120s)
INFO skybell.prewarm: Pre-warming go2rtc stream on motion event (holding for 65s)
INFO skybell.prewarm: Pre-warm connected to go2rtc (http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell)
INFO skybell.prewarm: Extended go2rtc pre-warm window on motion event (65s remaining)
INFO skybell.prewarm: Motion/press pre-warm window cleared after 115s; released go2rtc stream
```

---

### Option D — Persistent Stream Mode (Opt-In, Duty-Cycled)

> **Warning — Thermal Hardware Limit (`ADC-VDB105`):** Soak testing confirms the `ADC-VDB105` has poor thermal dissipation and **will overheat, disconnect from Wi-Fi, restart, and sometimes reset itself** when streamed continuously (~5 minutes in calm weather, longer in cold wind, shorter in summer heat; ~9 minutes at ~85% duty cycle). Because the doorbell uses an internal Li-Po battery for temporary power, this is primarily a **thermal** limitation, not just transformer power. Continuous cloud relay streaming is also likely against Alarm.com's terms of service. **Keep streams short, disable Alarm.com doorbell recording rules if you can, and use on-demand viewing or Option C (Motion/Press Pre-Warming) instead.**

If you still opt in (`SKYBELL_PERSISTENT_STREAM=true`), the bridge protects the doorbell with an automatic thermal duty cycle: `skybell stream` cleanly closes each session at `SKYBELL_MAX_SESSION_SECONDS` (default **`180` s**), and `keepalive` waits `SKYBELL_PERSISTENT_COOLDOWN_SECONDS` (default **`120` s**) before reopening:

1. Add to `.env`:
   ```env
   SKYBELL_PERSISTENT_STREAM=true
   # Optional overrides:
   # SKYBELL_PERSISTENT_STREAM_URL=http://127.0.0.1:1984/api/stream.mp4?src=skybell_doorbell
   # SKYBELL_PERSISTENT_COOLDOWN_SECONDS=120
   # SKYBELL_PERSISTENT_RETRY_SECONDS=10
   # SKYBELL_PERSISTENT_MAX_RETRY_SECONDS=60
   ```
2. Rebuild and restart `skybell-go2rtc`:
   ```bash
   docker compose -f docker/docker-compose.yml up -d --build
   docker logs -f skybell-go2rtc
   ```

How it works:
- When `SKYBELL_PERSISTENT_STREAM=true`, the container entrypoint launches `python3 -m skybell keepalive` alongside `go2rtc` to hold a lightweight HTTP consumer open on `skybell_doorbell` (zero video/audio transcoding).
- After a healthy session closes at the `180 s` cap, `keepalive` waits `SKYBELL_PERSISTENT_COOLDOWN_SECONDS` (`120 s`) so the doorbell cools down before reconnecting.
- If the doorbell or Alarm.com's relay drops quickly (`<60 s` error), it falls back to exponential backoff (`10 s → 20 s → 40 s → 60 s`) so it never hammers an offline doorbell.
- On `docker stop` / container shutdown, it disconnects cleanly so `go2rtc` sends `EndLiveStream`.
- If you also run `skybell-events`, it automatically skips redundant motion pre-warming while `SKYBELL_PERSISTENT_STREAM=true`.
- To return to on-demand streaming, set `SKYBELL_PERSISTENT_STREAM=false` (or remove the line) and restart the container.

---

### Example Home Assistant Automation (Mobile Notification + Camera Jump)

Works identically whether your `binary_sensor` came from MQTT Discovery or the Webhook template:

```yaml
alias: "Front Doorbell Pressed Notification"
trigger:
  - platform: state
    entity_id: binary_sensor.doorbell_doorbell   # or binary_sensor.front_doorbell_button
    to: "on"
action:
  - action: notify.mobile_app_your_phone
    data:
      title: "Doorbell"
      message: "Someone is at the front door."
      data:
        tag: skybell_doorbell
        push:
          interruption-level: time-sensitive
        # Opens your dedicated doorbell camera view when tapped:
        url: /lovelace/doorbell
        clickAction: /lovelace/doorbell
mode: single
```

*(You can also add a `media_player.play_media` or TTS action in the same automation to ring indoor smart speakers when the button is pressed.)*

---

## 9. Multiple SkyBell Doorbells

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

## 10. Updating

```bash
cd ~/alarm-skybell-bridge
git pull
docker compose -f docker/docker-compose.yml build --pull
docker compose -f docker/docker-compose.yml up -d
```

*(If you also run `skybell-events`, include `--profile events` on both commands: `docker compose -f docker/docker-compose.yml --profile events build --pull && docker compose -f docker/docker-compose.yml --profile events up -d`.)*

Your `.env` and `data/state.json` are preserved across rebuilds.

---

## 11. Troubleshooting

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
| Stream closes cleanly after 3 minutes | Intentional thermal protection (`SKYBELL_THERMAL_PROTECTION=true`, `SKYBELL_MAX_SESSION_SECONDS=180`) to keep `ADC-VDB105` from overheating/rebooting. Reopen the stream if needed, raise `SKYBELL_MAX_SESSION_SECONDS`, or set `SKYBELL_THERMAL_PROTECTION=false` in `.env` to disable all thermal caps/cooldowns (not recommended for `ADC-VDB105`). |
| Doorbell speaker is silent during talkback / `--test-tone` | 1) Check `docker logs skybell-go2rtc` for `Enabled 2-way SRTP audio TX` and `Backchannel talker connected`. 2) Ensure `--talk-keepalive-silence` is enabled in `docker/go2rtc.yaml`. 3) Try `--talk-gain 2.0` if output is just very quiet. |
| Echo / feedback while talking | The `ADC-VDB105` is half-duplex (`sfd=false`). Use press-and-hold (`type: moment`) on Advanced Camera Card, and optionally add `--duck-on-talk` to the `skybell stream` command in `docker/go2rtc.yaml` to mute listen-in audio while speaking. |
| Port `1984` / `8554` already in use | Change the listen ports in `docker/go2rtc.yaml` (see Section 4) and restart the container. |
| Need verbose logs | Temporarily change the `exec:` command in `docker/go2rtc.yaml` to `exec:python3 -m skybell -v stream ...` and inspect `docker compose -f docker/docker-compose.yml logs -f`. |
| `Firebase FCM config is not in state.json yet` | Re-run `python3 -m skybell extract-haiku <alarm.apkm> --save` so both `ALARM_HAIKU` and the Firebase config are saved into `data/state.json`. |
| `skybell events` connects to Google MCS but no press events arrive | 1) Run `docker exec skybell-events python3 -m skybell notifications` to verify `Push enabled: True` and that your Doorbell Call (`type=43`) rule has `[x]`. 2) In the Alarm.com / Telus app under **Notifications**, confirm a Doorbell Call / Button Push notification rule exists and includes `Home Assistant SkyBell`. 3) Run `skybell -v events --print-raw` while pressing the doorbell to inspect raw FCM fields. |
| `skybell-events` keeps reconnecting to Google MCS every few seconds | Ensure only **one** `skybell events` process is running with the same `data/state.json` (`android_id`). If you previously ran a manual test on another machine using the same `state.json`, stop it or run once with `--force-reregister`. |
| `MQTT broker refused connection (CONNACK rc=4/5)` | Wrong MQTT username/password (`SKYBELL_MQTT_USERNAME` / `SKYBELL_MQTT_PASSWORD`) or ACL restriction on your Mosquitto broker. |
| Webhook `POST` fails or HA sensor stays `unknown` | 1) Confirm Home Assistant was restarted after adding the `template:` block. 2) Ensure `webhook_id` in `configuration.yaml` matches `SKYBELL_WEBHOOK_URL` exactly. 3) If HA runs in bridge Docker networking, use your host LAN IP instead of `127.0.0.1` and ensure `local_only: true` accepts the Docker subnet (or omit `local_only` if behind a local proxy). |
| `Pre-warm stream interrupted` in `skybell-events` logs | 1) Verify `skybell-go2rtc` is running and reachable at `SKYBELL_PREWARM_URL` (update `:1984` if you changed `go2rtc`'s API port). 2) A single transient failure right after a prior viewer closed the stream is normal while the SkyBell settles; `skybell-events` retries automatically after 5 s. |
| Doorbell overheats, drops Wi-Fi, restarts, or resets into pairing mode | The `ADC-VDB105` has poor thermal dissipation and can overheat/restart (and occasionally factory-reset) under sustained streaming, especially in warm weather. Keep `SKYBELL_THERMAL_PROTECTION=true` (default `180 s` cap + `120 s` cooldown), disable Alarm.com cloud recording rules on the doorbell if you can, and turn off `SKYBELL_PERSISTENT_STREAM` / `SKYBELL_PREWARM_URL` if instability persists — instant motion and button-press notifications will continue working unchanged. |
