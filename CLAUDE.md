# govee2mqtt-py

<!-- luxarch:claude-pointer asset v19 - DO NOT edit this marker line; it is how repo.claude_pointer_present knows your copy is current. Re-emit with `luxarch --emit claude-pointer`. -->

## How to work here (fleet conduct — read the standard, not just this block)

**`luxarch --doc FLEET-AGENT-CONDUCT-STANDARD` — read it in full before your first change.** It is the one home for *how* agents work in this fleet. This block is a pointer plus the handful of rules that get broken most; it is not a summary and does not replace reading it.

**`luxarch …` is a Docker image, not a host command.** Run `luxarch --doc X` as `docker run --rm -v <checkout>:/repo -w /repo <image> --doc X`, where `<checkout>` is the absolute path of the checkout you are in, written out (your issue's worktree when you are in one: inside a worktree Claude Code refuses a mount computed at run time, such as `"$PWD"`), and `<image>` is the Makefile's pinned `LUXARCH` image (set from `LUXARCH_VERSION`). There is no host install, and the pinned version is the one this repo's rules and docs match. `luxlint …` and `luxaudit …` are the same, with `LUXLINT` and `LUXAUDIT`.

**Which agent are you?** In a repo that hosts a luxios app (a nested `apps/ios/` with its own `CLAUDE.md`, beside the backend), there are two agents. If this machine has no Docker (`command -v docker` prints nothing), you are that app's agent: read its `CLAUDE.md` first, follow the iOS reading below, and leave the root guard gates (`make check`, the luxarch, luxlint and luxaudit images) to the backend agent. Never look for a Docker binary to install.

**Run `/fleet-start` at the start of every session and after every compact.** It rehydrates from LuxPM and restates the session rules.

**Report the result, not the mountain.** No "heavy", "multi-hour", "the big one", no narrating difficulty. Done + next in one line, with numbers.

**Decide; do not hand back a menu.** Whether to ask the owner is decided by the **class of action**, never by how confident you feel:

- **Ask** — deleting anything; changing scope; a deferral/allowlist/exemption; publishing outward (pushing another repo, a force-push, a history rewrite); a genuine product fork where the choice is taste, not correctness.
- **Do it** — aligning code to a ratified standard or a guard red; anything you have evidence for that is reversible in one commit. The standard already decided; say what you did.
- **Work what you find.** A finding you can fix is fixed in that change, with its test; the only other routes are `/escalate` for another repo's guard or emitted asset and, when it is the owner's call, its own issue filed at once `on_hold` with `waiting_on: "owner: <the question?>"`; never filed `todo` for later, `dropped`, a stated limit, a self-parked `on_hold` or left in chat (the conduct standard, "Work what you find; never defer it").

**Your mandate is one objective unless the owner, or this repo's orchestrator session for them, delegates a queue.** It ends delivered (through `/wrap-up`), blocked, or with a decision needed: report it, then stop. "Continue", "do it" and "yes" grant nothing new (the conduct standard, "Mandate and completion").

**Under a queue mandate, work the guard reds in `luxarch --plan` order. Never ask which family or sweep is next.** The order is decided. An escalation covers ONE site: its family keeps going.

**Check one rule or one file with a targeted run, never a filtered full scan.** `luxarch --rule <id>` runs only the matching rules (exact or substring, repeatable). `luxarch --path <file>` (repeatable: name every file you touched in one run) runs only the per-file rules, on those files alone, in seconds, and says how many whole-tree rules it left out; `--rule <id> --path <file>` shows one rule's sites in that file. The whole repo's per-rule counts are in `.luxarch-status.json` (`make status`). A full scan piped into `grep`, `head` or `tail` is denied by the emitted `targeted-guard-run` hook.

**An owner hold is exactly as wide as the owner said.** "Hold off on X" excludes X and nothing else. It is not permission to pause, ask, or check in about anything outside X. Skip the held family, say so in one line, and keep burning down the rest.

**Under a queue mandate, end every turn that worked guard reds with `reds: N (was M)`**, plus the held families by name. A queue turn that ends on a question while N > 0, outside an ask-class, is the failure this block exists to stop.

When you do ask: **one decision per message**, the evidence that makes it answerable, your recommendation stated as one, and a question answerable in one word. **A recommendation that ends in a menu is not a recommendation** — if you rejected the alternatives, re-offering them asks the owner to redo your analysis.

**Use the fleet skills; don't improvise the procedure.** `/fleet-start` to open a session. `/wrap-up` before you call anything done (tests you saw fail before the fix, every red in touched files, docs, gate, LuxPM closed out, all with evidence). `/adversarial` to have an independent agent attack a change touching auth, tenancy, data, money, secrets or deploys. `/pin-bump` to upgrade the guards. `/escalate` when a guard is wrong. `/release` to cut a release.

**You touched it, you own it.** Edit a file for any reason and it has a mypy, ruff or luxarch red: fix every one in that file, not just yours. Never spend time proving a red predates you; fix it. Test what you changed first. **Before fixing any mypy red, read `luxlint --playbook mypy-sweep` in full.**

**Align or escalate; never route around.** A guard red is fixed by changing the code, or escalated to the guard maintainer as genuinely wrong. Never by an exemption, a `# noqa`, a deferral, or a local config. Verification is not authorization: proving something is unreferenced does not license deleting it.

**Search LuxPM for a file before you change it to clear a red.** `luxpm_list_issues(path="<path>", project=<this repo's project>, sort_by="sequence_id", sort_order="asc", limit=100)` (the `edit-history` hook reads its result and names the next page's call when there is one; on a LuxPM without `path`, `search="<path>"` with every hit read), then `git log -- <file>`. A site that is on hold for someone else (the owner, another agent, a maintainer), in another agent's work, or under an open escalation is skipped and named, never changed. A red moved to another file, or out of a rule's sight, is not fixed: `/wrap-up` compares the whole repo's per-rule counts.

**Escalations go in THIS repo's LuxPM project** — label `fleet-escalation`, title `[<guard> ESCALATION] …`, self-contained enough to forward whole. **Search LuxPM for an existing issue first** (and comment on it if found); filing a new one is pre-authorized. **Never a GitHub issue** — there is no fallback. The maintainer sweeps the label across every project and picks it up where you filed it.

**A red stays RED while its escalation is open.** The fleet does not gate CI on red. A lit red is honest; a silenced one is a lie you will inherit.

**Commit as `luxardolabs`** using the global git config, and never `git -c user.email=…`. No AI attribution in commit messages.

## Overview

Python bridge connecting Govee smart devices to Home Assistant via MQTT. Three APIs for device communication:

- **Platform API** (`platform_api/`) — REST client for Govee Cloud. Device discovery, state polling (30s), control.
- **LAN API** (`lan_api/`) — UDP multicast for local devices. Faster, no cloud. Port 4001 (scan), 4002 (responses), 4003 (control).
- **IoT API** (`iot_api/`) — AWS IoT MQTT for real-time push state. Cognito auth → cert provisioning → mTLS MQTT. Optional.

Control cascade: LAN first → Platform API fallback (per-device).

## Architecture

### HA Entity Pattern

Each entity type follows the same pattern in `app/hass/`:

```
<entity>.py:
  build_<entity>_discovery_config(device, ...) → dict   # HA MQTT discovery JSON
  build_<entity>_state_payload(device, ...)    → dict   # HA state JSON
```

Registration in `router.py`, subscription in `main.py`.

### Key Files

| File                       | Purpose                                                        |
| -------------------------- | -------------------------------------------------------------- |
| `main.py`                  | Entry point: startup, polling loops, MQTT message dispatch     |
| `config.py`                | Env vars with `_FILE` Docker secret support                    |
| `service/state_manager.py` | Device registry, per-device locks, control dispatch            |
| `service/coordinator.py`   | Per-device semaphore, post-control state poll                  |
| `hass/router.py`           | MQTT command routing, HA status handling, entity registration  |
| `hass/command_queue.py`    | MQTT commands: in order per device, devices at the same time   |
| `hass/discovery.py`        | Shared HA device_info/origin builders, kelvin/mired conversion |
| `device/device.py`         | Device model, state merging, scene tracking                    |
| `device/quirks.py`         | Per-SKU overrides (color temp ranges, etc.)                    |
| `web/server.py`            | aiohttp REST API + static file serving (port 8056)             |

### MQTT Topics

- `gv2mqtt/light/{id}/command` — Light commands from HA
- `gv2mqtt/light/{id}/state` — Light state to HA
- `gv2mqtt/switch/{id}/command/{instance}` — Switch commands
- `gv2mqtt/{id}/request-platform-data` — Button trigger
- `gv2mqtt/{id}/set-mode-scene` — Scene select
- `gv2mqtt/availability` — Online/offline (last-will)
- `gv2mqtt/availability/{id}` — Whether one device can be reached (retained); its entities need both, except the status sensor and the request button

### Light Command Processing Order

Matches the original Rust implementation: OFF → brightness → effect (return early) → color → color_temp → power on

## Development

Everything runs in Docker — no local `.venv` (fleet guards: luxarch / luxlint / luxaudit).

```bash
make check          # THE gate: lint, mypy, test, arch, audit, gitleaks
make test           # suite in the Dockerfile `test` stage + coverage ratchet
make format         # luxlint --format (never a bare ruff format)
make plan           # luxarch burn-down worklist
make onboard-check  # wiring + honesty
```

Burn-down tracker: this repo's LuxPM project. Never put tracker keys in commit messages or committed files (public repo; the commit-msg hook refuses them). Guard docs: read from the image (`--doc`, `--playbook`).

## Key Gotchas

- `EnumOption.name` must default to `""` — Array segment options have no name field
- LAN and Platform API brightness are both 0-100 (`build_brightness_command` clamps)
- LAN replies are untrusted (any LAN host can send them): a scan reply is addressed at its UDP source, never its `ip` field; the id must be a MAC; a devStatus is coerced to clamped ints
- Only lights take a LAN address, set once it answers a status request (`on_device_discovered` in `main.py`); a known light moves only when the new address answers a unicast scan as it and the old one does not (`LanClient._handle_scan_response`)
- Platform API state reads go through one queued read per device (`StateManager._read_platform_state`); MQTT refreshes run in the background so dispatch never waits on one
- LAN status responses come back on port 4002, not the sender's ephemeral port
- Kelvin/mired roundtrip has ~35K error at 6500K (integer division)
- Assets path: checks `Path("assets")` relative to CWD first (Docker), falls back to source-relative (dev)
- Only the cloud reports a light's extra switches: `StateManager.read_due_switches` reads them, with `switches_only` so the cloud's older power and color never replace what LAN or IoT said. An online light whose answer has no value for any of them (H6072: `""`) is not asked again
- A `GeneralGroup` takes commands, but the cloud refuses its state queries: it is never read, and its state is published as `null`, without which Home Assistant keeps an old one (`COMMAND_ONLY_SKUS`)
- Only the cloud says a light is offline: one that LAN and IoT have not heard for 2 minutes is looked up there when IoT is in use (`StateManager._silent_light_is_due`), after 2 and 7 minutes and then every 15; the first answer leaves the light's own state alone, and so does any that is older or empty (`Device.outranks`). Reachability (`Device.is_online`) is kept apart from state
- A device missing from 3 account re-reads is dropped (`_count_missing_devices`), and its LAN replies are refused until the account lists it again
- An unread light or switch publishes nothing: its payload builder returns None
- Scene tracking: active scene cleared when color/kelvin changes (Govee doesn't report active scene)
- `LIGHT_HANDLED_INSTANCES` in `platform_api/models.py` prevents creating switch entities for powerSwitch/brightness/etc.
