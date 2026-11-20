# Release actions: the untrusted-input hardening

Heads-ups for operators upgrading to the release that carries this work. No setting or script is required; each line is a behaviour change to announce.

- **`*_FILE` secrets are strict.** When a `VAR_FILE` variable is set and the file cannot be read (a typo, an unmounted secret, a directory where Docker created one), the bridge stops at startup with an error naming the variable. It no longer falls back to `VAR` or the default. Check every `*_FILE` path before upgrading.
- **An error exits 1.** A failure at startup (broker unreachable after its retries, the web port in use) or at runtime now exits non-zero after cleanup, so `restart: on-failure` policies restart the bridge. `unless-stopped` is unaffected.
- **Only lights use LAN control.** Heaters, humidifiers and other non-light devices the account lists are always controlled through the cloud, even if a LAN reply names them. LAN control of lights trusts hosts on the LAN (README, "LAN Control").
- **Heater targets are sent as `{temperature, unit}`.** Setting a heater's target from Home Assistant now sends the struct the Govee API requires, in the unit the Home Assistant entity shows.
- **The web UI loads nothing from outside the bridge** (no Tailwind CDN) and is served with a strict Content-Security-Policy that refuses framing. A reverse proxy that injects scripts or frames the UI will be blocked by the browser.
- **A web control's response is the device's last known state**; its new state follows on `GET /api/devices` and MQTT once the bridge has read it.
