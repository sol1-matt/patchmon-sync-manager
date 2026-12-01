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

**Each patch run is recorded once.** The journal entry includes the PatchMon run id (`reference.id`). Before writing, the service searches that object's NetBox journal for the id and skips the run if it's already there, so a resent or replayed webhook doesn't add a duplicate. A copy that arrives while the first is still being handled is dropped straight away. If you delete the journal entry in NetBox, a resent webhook will write it again.

## PatchMon setup
1. **API credential:** create one under Settings → Integrations with scope `host:get`, and put the key and secret in `patchmon:`.
2. **Webhook destination:** add one with URL `http://<this-service>:8080/webhook` and a **signing secret**. Put the same secret in `webhook.signing_secret`. Requests are checked against `X-PatchMon-Signature: sha256=<hmac>`. Webhooks are rejected until a secret is set.
3. **Notification route:** add one for `patch_run_completed`, `patch_run_started` and `host_enrolled` to that destination. Other events are accepted and ignored.

## NetBox requirements
- **Version:** NetBox 4.2 or later. 4.3+ service parents are handled. Older versions mostly work, apart from MAC handling.
- **Token permissions:** write access to the following:
  - `virtualization`: virtual machines, interfaces, virtual disks
  - `dcim`: devices, interfaces, MAC addresses
  - `ipam`: IP addresses, services
  - `extras`: journal entries, and custom fields (only needed to create `last_patched` automatically)
- **Update-time custom field (create by hand):** the service records when it last created or changed an object in a custom field named exactly **`patchmon_sync_manager_update_time`**. The service never creates this field, so set it up in NetBox under Customization → Custom Fields:
  - **Name:** `patchmon_sync_manager_update_time`
  - **Type:** Date & time
  - **Object types:** all of Virtualization › Virtual machine, DCIM › Device, Virtualization › Interface, DCIM › Interface, DCIM › MAC address, IPAM › IP address, Virtualization › Virtual disk, IPAM › Service

  It's only set on the object types you assign it to. Objects of any type you leave out are still synced, just without the timestamp, and the status page shows the field as **Not configured** (red). Without the field, nothing is stamped and a warning is logged. Changes to the field in NetBox are picked up at the next full sync. The service doesn't put its own text in any object's `description`.

  The status page's NetBox card has a **Custom fields** panel for `last_patched` and this field. It shows whether each one exists, whether it's Date & time, and which object types it is and isn't assigned to. Re-check reads them from NetBox again.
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
State is kept in `./state`, which is mounted at `/app/state`. The container starts as root, gives `./state` to uid 1000, then runs the service as that unprivileged user.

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

## Configuration
The config is a YAML file (`-c/--config`, default `config.yaml`, or env `PATCHMON_SYNC_MANAGER_CONFIG`). [`config.example.yaml`](config.example.yaml) has every option. Only `patchmon.url`, `patchmon.token_key` and `netbox.url` are required; everything else has the default shown. Unknown keys are ignored, so check spelling.

Secrets can come from environment variables instead of the file. These override the file: `PATCHMON_URL`, `PATCHMON_TOKEN_KEY`, `PATCHMON_TOKEN_SECRET`, `NETBOX_URL`, `NETBOX_TOKEN`, `WEBHOOK_SIGNING_SECRET`.

**`listen`**
| Option | Default | Description |
|---|---|---|
| `host` | `0.0.0.0` | Address to listen on. |
| `port` | `8080` | Port to listen on. |

**`patchmon`**
| Option | Default | Description |
|---|---|---|
| `url` | required | PatchMon base URL. |
| `token_key` | required | API credential key (Settings → Integrations → API credentials, scope `host:get`). |
| `token_secret` | `""` | API credential secret. |
| `verify_ssl` | `true` | Verify PatchMon's TLS certificate. |
| `timeout` | `30` | Request timeout in seconds. |

**`netbox`**
| Option | Default | Description |
|---|---|---|
| `url` | required | NetBox base URL. |
| `token` | `""` | API token with write access (see [NetBox requirements](#netbox-requirements)). |
| `verify_ssl` | `true` | Verify NetBox's TLS certificate. |

**`webhook`**
| Option | Default | Description |
|---|---|---|
| `signing_secret` | `""` | Must match the signing secret on the PatchMon webhook destination. Each request's `X-PatchMon-Signature` (HMAC-SHA256 of the body) is checked. **Required**: while it's empty, webhooks are rejected (503). |
| `allow_unsigned` | `false` | Accept webhooks without a signature when `signing_secret` is empty. Anyone who can reach `/webhook` could then write NetBox journal entries, so only use it for testing. |
| `max_body_bytes` | `10485760` | Webhook bodies larger than this (10 MB) are rejected with 413. |
| `post_run_delay` | `120` | Seconds to wait after `patch_run_completed` (`patch_all` runs) before re-reading pending packages to work out what was updated. |
| `enrol_sync_delay` | `300` | Seconds to wait after `host_enrolled` before syncing that host, so the agent has time to report. |

**`status`**
| Option | Default | Description |
|---|---|---|
| `check_ttl` | `60` | Seconds to cache the NetBox/PatchMon connectivity checks shown on the status page. |
| `basic_auth` | unset | `username` + `password` for browsers. |
| `api_token` | `""` | Token for scripts and monitoring: `Authorization: Bearer <token>`. |

When either is set, `/`, `/status`, `/report`, `/log`, `/log/stream` and `/sync` need the login or the token. With neither set they are open to anyone, and a warning is logged at startup. `/health` and `/webhook` never need them.

**`log`** (see [Logging](#logging))
| Option | Default | Description |
|---|---|---|
| `level` | `INFO` | `DEBUG` or `TRACE` turns on debug mode. Overridden by `--log-level`, `--debug`, `LOG_LEVEL`, `DEBUG=1`. |
| `file` | unset | Log file path; console only when unset. Overridden by `--log-file` / `LOG_FILE`. |
| `rotation` | `"10 MB"` | Start a new file at this size (`"10 MB"`) or time (`"00:00"`, `"1 week"`). |
| `retention` | `5` | Rotated files to keep, or a maximum age such as `"14 days"`. |
| `compression` | unset | Compress rotated files, e.g. `gz`. |
| `serialize` | `false` | Write the file as JSON lines. |
| `buffer_lines` | `1000` | Recent lines kept in memory and replayed when `/log` is opened. |

**Top level**
| Option | Default | Description |
|---|---|---|
| `state_dir` | `state` | Where pending-package snapshots, the last report and stats are saved. Relative to the working directory. |
| `sync_interval_minutes` | `60` | Minutes between full syncs (decimals allowed). A sync also runs at startup. The old `sync_interval` (seconds) key is rejected. |
| `last_patched_field` | `last_patched` | Name of the datetime custom field set on patch runs. Created on VMs and devices if missing. |
| `update_time_field` | `patchmon_sync_manager_update_time` | Datetime custom field set to the time of every create or update this service makes. Create it by hand (see [NetBox requirements](#netbox-requirements)). Empty disables it. |

**`sync`**
| Option | Default | Description |
|---|---|---|
| `dry_run` | `false` | Log every NetBox change as `[dry-run]` without writing it. Webhook journal entries are not written either. |
| `platform` | `true` | Set the platform from `platform_map`. |
| `resources` | `true` | Set vCPUs and memory (VMs only). |
| `virtual_disks` | `false` | Create/update virtual disks from mountpoints (VMs only). The agent reports partitions, not disks, so it's off by default. |
| `interfaces` | `true` | Interfaces, MAC addresses, IP addresses and the primary IPv4. |
| `services` | `true` | Services from `service_map`. |
| `flush_every_hosts` | `25` | Send queued NetBox writes after this many hosts (and at the end of the sync). |

**`virtual_disks`**
| Option | Default | Description |
|---|---|---|
| `ignore_mountpoints` | `["/boot*"]` | Glob patterns for mountpoints that never become disks. |
| `remove_stale` | `false` | Delete disks named after a mountpoint that's no longer reported. Other disks are never touched. |

**`interfaces`**
| Option | Default | Description |
|---|---|---|
| `ignore` | `["lo", "docker*", "br-*", "veth*", "virbr*", "cali*", "flannel*", "cni*"]` | Glob patterns for interface names to skip. |

**`platform_map`** (list, default empty) maps PatchMon OS to a NetBox platform. Entries are checked in order and the first match wins. Matching is case-insensitive globbing. The platform must already exist in NetBox; if it doesn't, a warning is logged and the platform isn't changed.
| Field | Default | Description |
|---|---|---|
| `os_type` | `*` | Glob against PatchMon's OS type, e.g. `"Debian*"`. |
| `os_version` | `*` | Glob against PatchMon's OS version, e.g. `"13*"`. |
| `platform` | required | NetBox platform slug. |

**`service_map`** (list, default empty) creates a service from a NetBox service template when any installed package matches. The service is removed when no package matches any more. Services for templates not listed here are never touched. The template must already exist in NetBox.
| Field | Description |
|---|---|
| `service_template` | NetBox service template name. |
| `packages` | Glob patterns against installed package names (case-sensitive), e.g. `["nginx", "nginx-*"]`. |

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
| `GET /health` | liveness check, no auth: last sync time and counts, next sync, counters and NetBox change totals (no host names) |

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
