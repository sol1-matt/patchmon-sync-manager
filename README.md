# patchmon-sync-manager

A small service that connects [PatchMon](https://patchmon.net) to NetBox.

- **Webhook listener.** On `patch_run_completed`, it writes a NetBox journal entry listing the packages that were updated, with their from and to versions. It also sets the `last_patched` datetime custom field on the host.
- **Periodic sync.** Every `sync_interval_minutes` minutes it reads all PatchMon hosts and updates the matching NetBox VM or device: platform, vCPUs and memory, virtual disks, interfaces, MAC addresses, IP addresses and services.
- **Enrolment sync.** A `host_enrolled` webhook triggers a sync of that one host after `enrol_sync_delay`.
- **Status page.** `GET /` shows connectivity to NetBox and PatchMon, the PatchMon host count, activity statistics, unmatched hosts and name mismatches, and recent events.

## Matching
A PatchMon host matches a NetBox object when its **`friendly_name`** exactly equals the NetBox name. Virtual machines are checked first, then devices.

When there is no match, the service looks up the host's IP in NetBox. If that IP belongs to a VM or device, the host is reported as a **name mismatch**. The service never updates a mismatched object. Mismatches are logged and shown on `/` and `/report`.

## How the "packages updated" list is built
| Run type | Source |
|---|---|
| `patch_package` | the package list in the webhook metadata, with versions taken from the last pending-update snapshot |
| `patch_all` | the pending updates in the snapshot, minus the updates still pending `post_run_delay` seconds after the run |

Every sync refreshes the snapshot. Route **`patch_run_started`** to this service as well: it then takes a fresh snapshot right before each run, which gives the most accurate list. If no snapshot exists, the journal entry says the individual packages could not be determined.

## PatchMon setup
1. **API credential:** create one under Settings → Integrations with scope `host:get`, and put the key and secret in `patchmon:`.
2. **Webhook destination:** add one with URL `http://<this-service>:8080/webhook` and a **signing secret**. Put the same secret in `webhook.signing_secret`. Requests are checked against `X-PatchMon-Signature: sha256=<hmac>`.
3. **Notification route:** add one for `patch_run_completed`, `patch_run_started` and `host_enrolled` to that destination. Other events are accepted and ignored.

## NetBox requirements
- **Version:** NetBox 4.2 or later. 4.3+ service parents are handled. Older versions mostly work, apart from MAC handling.
- **Token permissions:** write access to the following:
  - `virtualization`: virtual machines, interfaces, virtual disks
  - `dcim`: devices, interfaces, MAC addresses
  - `ipam`: IP addresses, services
  - `extras`: journal entries, and custom fields (only needed to create `last_patched` automatically)
- **Platforms and service templates:** the ones named in `platform_map` and `service_map` must already exist. The service warns at startup about any that are missing.

## Running
Copy the example config, then edit it. Keep `sync.dry_run: true` for the first run.
```bash
cp config.example.yaml config.yaml
```

The service listens on port 8080 by default (change it with `listen.port`).
- Status page: `http://<host>:8080/`
- Point PatchMon's webhook destination at `http://<host>:8080/webhook`.

### With Docker
```bash
docker compose up -d --build
```

### Running without Docker
This needs Python 3.11 or newer.
```bash
python3 -m venv .venv && .venv/bin/pip install .
.venv/bin/patchmon-sync-manager -c config.yaml
```
`state_dir` is relative to the directory the service is started from.

To run it as a systemd service, use [`patchmon-sync-manager.service`](patchmon-sync-manager.service). It expects:
- the install at `/opt/patchmon-sync-manager`
- the config at `/etc/patchmon-sync-manager/config.yaml`
- a `patchmon-sync` user

State is kept in `/var/lib/patchmon-sync-manager`. Adjust these to suit, then:
```bash
sudo cp patchmon-sync-manager.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now patchmon-sync-manager
```

## Endpoints
| Path | Purpose |
|---|---|
| `POST /webhook` | PatchMon webhook receiver (HMAC verified) |
| `GET /` | HTML status page |
| `GET /status` | status data as JSON (`?refresh=true` re-checks connectivity) |
| `GET /report` | last sync report: counts, unmatched and mismatched hosts, issues |
| `POST /sync` | trigger a full sync now |
| `GET /log` | live log viewer: level filter, text filter, pause |
| `GET /log/stream` | the live log as Server-Sent Events (`curl -N`) |
| `GET /health` | liveness check, no auth |

`/`, `/status`, `/report`, `/sync` and `/log` can be protected with `status.basic_auth`.

## Logging
Logging uses [loguru](https://github.com/Delgan/loguru).
- **Console:** logs always go to stdout. Under systemd that ends up in `journalctl -u patchmon-sync-manager`, and under Docker in `docker logs`.
- **File:** set `log.file` (or `--log-file` / `LOG_FILE`) to also write a rotating log file. Control it with `rotation`, `retention`, `compression`, and `serialize` (JSON lines).
- **Live view:** `/log` shows the most recent `log.buffer_lines` lines, then new lines as they're logged.

**Debug mode** is on when the level is `DEBUG`. Turn it on with any of:
- `log.level: DEBUG` in the config
- `--debug` or `DEBUG=1`
- `--log-level DEBUG`

In debug mode:
- every line includes the source file, line, module and function
- every PatchMon and NetBox API call is logged with its timing
- matching decisions, per-host sync detail, webhook payloads and journal text are logged too
- exceptions show full tracebacks with variable values

Variable values can include secrets, so don't leave debug mode on in production.

## How NetBox writes are made
- **Plan, then write:** the sync reads everything it needs, then queues its changes. It sends them as **bulk** create, update and delete calls, grouped per endpoint, in chunks of 400. Queued writes go out every `sync.flush_every_hosts` hosts and at the end of the sync.
- **One bad object doesn't block the rest:** NetBox runs each bulk call as a single transaction. If a bulk call fails, it is split in half and each half retried, halving again until only the bad objects fail. Each failure logs the full queued object and what was sent.
- **Dependencies:** a new interface's MAC and IP addresses wait for the interface; the primary MAC waits for its MAC; the primary IP waits for its IP. If a parent write fails, its dependents are **skipped** rather than sent.
- **Reporting:** failed and skipped writes are logged, listed on the status page, and included in `/report` under `write_failures`.
- **Changelog:** on NetBox 4.4+, every write is tagged `patchmon-sync-manager` in the changelog.

## What gets changed in NetBox
Each area can be switched on or off under `sync:`. With `dry_run: true`, every write, including journal entries, is logged and counted but not sent.

- **platform:** the first `platform_map` entry whose globs match `os_type` and `os_version`.
- **resources (VMs only):** `vcpus = cpu_cores`, `memory = ram_installed` in MB.
- **virtual_disks (VMs only, off by default):**
  - One disk per mountpoint, apart from those matching `ignore_mountpoints`.
  - PatchMon reports filesystems, not block devices, so check this suits you before enabling it.
- **interfaces:**
  - Interfaces are created or updated (MTU, enabled) and get a primary MAC address. Names in `interfaces.ignore` are skipped.
  - IP addresses are handled like this:
    - **Already on the right interface:** left alone.
    - **On another interface of the same host:** moved to the right interface.
    - **Unassigned:** assigned to the interface.
    - **On a different host, or on something that isn't a host interface (such as an FHRP group):** not moved. It's reported as an **IP mismatch** in the log, on the status page and in `/report`.
    - **Not in NetBox:** created.
  - `primary_ip4` is set from the PatchMon IP when the object has none.
- **services:**
  - A service is created from its template when an installed package matches the map.
  - It is removed when no package matches any more.
  - Services not named in `service_map` are never touched.

## Tests
```bash
.venv/bin/pip install -e '.[test]' && .venv/bin/pytest
```
