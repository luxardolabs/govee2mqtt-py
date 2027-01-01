# govee2mqtt-py

A Python bridge that connects Govee smart devices to Home Assistant via MQTT. Devices appear as native HA entities with auto-discovery, LAN-first control, and real-time state updates via AWS IoT.

This is a Python port of [govee2mqtt](https://github.com/wez/govee2mqtt) by Wez Furlong, originally written in Rust. The upstream Rust project is actively maintained and remains the canonical implementation — if you're comfortable with Rust, use it. This port was built in early 2026 with [Claude Code](https://claude.com/claude-code) to make the project easier to maintain in Python.

## Features

- **Platform API** — Discovers all devices on your Govee account, polls state every 30s, controls via REST
- **LAN API** — UDP multicast discovery and control for supported devices (faster, no cloud dependency)
- **IoT Push State** — Real-time state updates via Govee's AWS IoT MQTT endpoint (optional, replaces polling)
- **LAN-first control cascade** — Commands go to LAN first, fall back to Platform API automatically
- **Web UI** — Dark-mode dashboard on port 8056 for browser-based device control, served entirely by the bridge (no outside scripts or styles)
- **Full HA entity support** — Lights, switches, sensors, buttons, selects, numbers, humidifiers, temperature controls

## How It Works

```
Govee Cloud  ◄──── Platform API (REST, polling) ────►  govee2mqtt  ◄──── MQTT ────►  Home Assistant
                   IoT API (AWS IoT MQTT, push)              │
Govee Devices ◄── LAN API (UDP multicast) ──────────────────┘
```

1. **Discovery** — On startup, the service queries the Govee Platform API for all devices on your account. LAN-capable devices are also discovered via UDP multicast.
1. **HA Registration** — Each device is registered with Home Assistant via MQTT discovery. Entity types (light, switch, sensor, etc.) are created based on the device's capabilities.
1. **Control** — Commands from HA are sent to devices via LAN first (fast, local), falling back to the Platform API if LAN isn't available.
1. **State** — Device state is updated via IoT push (if configured with Govee credentials) or by polling the Platform API every 30 seconds. Home Assistant shows a light as unknown until the bridge has read it, and a device as unavailable while the Govee cloud reports it offline. With IoT configured, a light that stops answering is looked up in the cloud after about 2 minutes, again 5 minutes later, and then every 15 minutes (the "Request Platform API State" button asks at once); without IoT, the cloud is asked at every poll. A light that answers again is available at the next poll. A light's extra switches, such as the gradient toggle, are reported only by the cloud: for a light read over LAN or IoT, the bridge reads them every 30 minutes and after each change. For some models (the H6072, for one) the cloud has no value for them: such a switch shows as unknown until you set it from Home Assistant, and the bridge stops asking. A group made in the Govee app takes commands but reports no state, so it shows as unknown.
1. **Account changes** — The bridge reads your account's device list again every 10 minutes. A new or renamed device appears without a restart. A device missing from three reads in a row is no longer polled or controlled; its Home Assistant entry stays, unavailable, until you delete it.

## Quick Start

### Docker (recommended)

```bash
git clone https://github.com/luxardolabs/govee2mqtt-py.git
cd govee2mqtt-py
cp .env.example .env
# Edit .env: your Govee API key and MQTT broker. REGISTRY and TAG already name the released image.
docker compose up -d
```

The container runs with `network_mode: host` so LAN discovery can reach devices on your local network. It runs on Python 3.14 in the image; nothing is installed on the host.

## Configuration

All settings are configured via environment variables or a `.env` file. Docker secrets are supported via the `_FILE` suffix on any `GOVEE_*` variable (e.g. `GOVEE_API_KEY_FILE=/run/secrets/govee_api_key`). When a `_FILE` variable is set, that file is the value: if it cannot be read, the bridge stops with an error naming the variable instead of falling back to the plain variable.

| Variable                     | Required | Default         | Description                                                                                                             |
| ---------------------------- | -------- | --------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `GOVEE_API_KEY`              | Yes      | —               | Govee Platform API key ([get one here](https://developer.govee.com/))                                                   |
| `GOVEE_MQTT_HOST`            | Yes      | —               | MQTT broker hostname                                                                                                    |
| `GOVEE_MQTT_PORT`            | No       | `1883`          | MQTT broker port                                                                                                        |
| `GOVEE_MQTT_USER`            | No       | —               | MQTT username                                                                                                           |
| `GOVEE_MQTT_PASSWORD`        | No       | —               | MQTT password                                                                                                           |
| `GOVEE_HASS_DISCO_PREFIX`    | No       | `homeassistant` | HA MQTT discovery prefix                                                                                                |
| `GOVEE_CACHE_DIR`            | No       | `/data`         | Directory for the IoT certs and key                                                                                     |
| `GOVEE_LAN_ENABLED`          | No       | `true`          | Enable LAN discovery and control                                                                                        |
| `GOVEE_LAN_BROADCAST_ALL`    | No       | `false`         | Broadcast to all interface addresses (multi-subnet setups)                                                              |
| `GOVEE_LAN_BROADCAST_GLOBAL` | No       | `true`          | Send to 255.255.255.255 global broadcast                                                                                |
| `GOVEE_LAN_DISCO_TIMEOUT`    | No       | `10`            | Seconds to wait for LAN discovery at startup                                                                            |
| `GOVEE_HTTP_PORT`            | No       | `8056`          | Web UI port                                                                                                             |
| `GOVEE_HTTP_ALLOWED_HOSTS`   | No       | —               | Extra host names the web UI answers to, comma-separated (IP addresses, `localhost` and this machine's name always work) |
| `GOVEE_TEMPERATURE_SCALE`    | No       | `C`             | Temperature unit for HA entities: `C` or `F`                                                                            |
| `LOG_LEVEL`                  | No       | `INFO`          | Root log level (`DEBUG`, `INFO`, `WARNING`, ...)                                                                        |
| `LOG_FORMAT`                 | No       | JSON            | Logs are one JSON object per line; `text` gives readable lines for local use                                            |
| `LOG_MODULE_LEVELS`          | No       | —               | Per-logger levels as JSON, e.g. `{"app.lan_api": "DEBUG"}`                                                              |
| `GOVEE_EMAIL`                | No       | —               | Govee account email (enables IoT real-time push state)                                                                  |
| `GOVEE_PASSWORD`             | No       | —               | Govee account password (enables IoT real-time push state)                                                               |

## Entity Types

Entities are created automatically based on each device's reported capabilities:

| Entity         | When Created                                                         | Description                                              |
| -------------- | -------------------------------------------------------------------- | -------------------------------------------------------- |
| **Light**      | Devices with colorRgb, colorTemperatureK, or brightness capabilities | On/off, brightness, RGB color, color temperature, scenes |
| **Switch**     | Devices with Toggle/OnOff capabilities (excluding powerSwitch)       | Nightlight, gradient toggle, and other boolean controls  |
| **Sensor**     | Devices with Property capabilities                                   | Temperature, humidity, and other read-only values        |
| **Number**     | Devices with work mode parameters or range-based controls            | Sliders for fan speed, timer, temperature target, etc.   |
| **Humidifier** | Humidifier/dehumidifier device types                                 | Power, target humidity, mode selection                   |
| **Select**     | Non-light devices with scenes                                        | Scene/mode selector dropdown                             |
| **Button**     | All devices                                                          | "Request Platform API State" diagnostic trigger          |

## Web UI

The built-in web dashboard is available at `http://<host>:8056`. It provides:

- Device list with power state, brightness, and color
- Toggle power, set brightness, change color/temperature
- Scene activation
- Auto-refreshes every 5 seconds

The web UI has no login, so it refuses requests that another web page could make on your behalf. Device-changing calls are `POST` with a JSON body (`curl -X POST -H 'Content-Type: application/json' -d '{}' http://<host>:8056/api/device/<id>/power/on`); the response is the device's last known state, and its state after the command follows on `GET /api/devices` and MQTT once the bridge has read it. A request whose `Host` is an unknown name is refused. That stops a malicious page using DNS rebinding to reach the UI. If you open the UI by a host name other than this machine's (for example a DNS alias), add it to `GOVEE_HTTP_ALLOWED_HOSTS`. Behind a reverse proxy, forward the browser's `Host` with its port (nginx: `proxy_set_header Host $http_host;`, not `$host`, which drops the port) and list the name you browse the proxy by. A proxy that rewrites `Host` to `127.0.0.1` hides that name, and a rebinding page reaching the proxy can then read the device list.

Any device on your network can connect, so the web server limits what one can hold. It closes a connection that goes 10 seconds without a complete request. One address can hold 32 connections at a time, and more are closed at once; it can have 32 device commands and scene lists waiting, and more get a `503`. Visitors who come through a reverse proxy share its limits. A proxy on the bridge's own machine that connects over `127.0.0.1` can hold 256 connections.

Every response carries a Content-Security-Policy that allows script and styles only from the bridge and refuses framing, so another site cannot load the dashboard in a frame. Device names and addresses come from the Govee cloud and from LAN replies any host can send; the page always shows them as text.

## MQTT Broker Access

Any client that can publish to your MQTT broker controls your devices: the bridge acts on every command under `gv2mqtt/#` and on `homeassistant/status`. Such a client can also spend the Govee account's daily API quota, shared by every bridge on the account: each command is a cloud call, and refresh requests are limited to one cloud read per device every 5 seconds (about 17,000 a day). Give broker access only to clients you trust with your devices.

## LAN Control

Govee's LAN API has no authentication, so the bridge treats every LAN reply as a claim to check. Only lights use LAN control: any other device the account lists (heaters, humidifiers, appliances) is always controlled through the cloud. A light's LAN address is one that has answered the bridge's status request; until it does, commands go through the cloud. When a reply names a known light from a new address, the bridge asks both addresses again, and the light moves only when the new address answers as it and the old one no longer does. LAN control of lights trusts the hosts on your LAN: a host that forges LAN replies (spoofed sender addresses included) can redirect or block the bridge's LAN control of a light, which it could already do by sending your lights commands directly. It cannot move a heater, humidifier or appliance off the cloud, make the bridge send it more than one packet per reply, or affect the web UI or Home Assistant beyond that light.

## LAN Scanning

A standalone LAN scanner is included for discovering Govee devices on your network. It has no dependencies; run it in the same Python 3.14 image the service uses (host networking so the UDP broadcast reaches your LAN):

```bash
docker run --rm --network host -v "$PWD/lan_scan.py:/lan_scan.py:ro" python:3.14-slim python /lan_scan.py 10  # scan for 10 seconds
```

## Development

Every check runs in Docker. The test suite needs nothing but Docker: it runs in the image's test stage, against a throwaway MQTT broker.

```bash
docker build --target test -t govee2mqtt-py-test .
docker network create govee2mqtt-test
docker run -d --rm --name govee2mqtt-test-broker --network govee2mqtt-test \
  eclipse-mosquitto:2.0.22 mosquitto -c /mosquitto-no-auth.conf
docker run --rm --network govee2mqtt-test \
  -e TEST_MQTT_HOST=govee2mqtt-test-broker -e TEST_MQTT_PORT=1883 \
  -v "$PWD/test-suite.pytest.ini:/tests.ini:ro" govee2mqtt-py-test \
  python -m pytest -c /tests.ini --rootdir=. -p no:cacheprovider -n auto
docker stop govee2mqtt-test-broker && docker network rm govee2mqtt-test
```

The `make` targets are for the maintainers: they use check images from a private registry, which outside contributors cannot pull. With access to it, copy `Makefile.local.example` to `Makefile.local` and set `REGISTRY`.

```bash
make check    # the full gate: lint, mypy, tests, architecture, dependency CVEs, secret scan
make test     # the suite, in the image's test stage, with the coverage ratchet
make format   # the canonical formatter (never a bare `ruff format`)
```

## Project Structure

```
app/
├── main.py                  # Entry point: startup, polling, MQTT loop
├── config.py                # Env vars with _FILE Docker secret support
├── core/                    # Shared helpers
│   ├── color.py             # The RGB color value
│   ├── logging_config.py    # Log setup (JSON or text)
│   └── log_limit.py         # Limits repeated log lines
├── platform_api/            # Govee Platform API v1 (REST)
│   ├── models.py            # Pydantic v2 models
│   └── client.py            # httpx REST client
├── lan_api/                 # LAN API (UDP multicast)
│   ├── models.py            # LAN protocol messages
│   └── client.py            # UDP scan + control
├── iot_api/                 # AWS IoT API (real-time push)
│   ├── models.py            # Cognito/IoT models
│   └── client.py            # Cognito auth, cert provisioning, MQTT
├── undoc_api/               # Undocumented Govee API (device topics)
│   ├── models.py            # Device list models
│   └── client.py            # HTTP client
├── device/                  # Device model and state
│   ├── device.py            # Device class, state merging
│   ├── state.py             # DeviceColor, DeviceState
│   └── quirks.py            # Per-SKU quirks (color temp ranges, etc.)
├── service/                 # Core service layer
│   ├── state_manager.py     # Device registry, control methods
│   └── coordinator.py       # Per-device semaphore, post-control poll
├── hass/                    # Home Assistant integration
│   ├── mqtt_client.py       # aiomqtt wrapper with reconnect
│   ├── discovery.py         # HA device/origin config builders
│   ├── router.py            # MQTT command dispatch
│   ├── command_queue.py     # Commands in order per device
│   ├── topics.py            # Text that is safe in an MQTT topic
│   ├── light.py             # Light entity
│   ├── switch.py            # Switch entity
│   ├── sensor.py            # Sensor entity
│   ├── button.py            # Button entity
│   ├── select.py            # Select entity
│   ├── number.py            # Number entity
│   ├── humidifier.py        # Humidifier entity
│   ├── temperature.py       # Temperature number entity
│   └── work_mode.py         # Work mode parser
├── health/                  # Container healthcheck
│   ├── heartbeat.py         # Touches /tmp/alive; scripts/healthcheck.py reads it (Dockerfile HEALTHCHECK)
│   └── check.py             # Whether the web API answers (asked before each beat)
└── web/                     # Web UI
    ├── server.py            # aiohttp REST API + static serving
    └── connection_limit.py  # Connections one address can hold
```

## License

MIT License. See [LICENSE.md](LICENSE.md).

This project is a Python port of [govee2mqtt](https://github.com/wez/govee2mqtt) by Wez Furlong (still actively maintained upstream). No Rust source is bundled here. The original is also under the MIT License, and its copyright notice is kept in the license file.
