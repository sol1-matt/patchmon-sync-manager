"""Configuration loading: YAML file plus environment overrides for secrets."""
from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, model_validator


class ListenConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080


class PatchMonConfig(BaseModel):
    url: str
    token_key: str
    token_secret: str = ""
    verify_ssl: bool = True
    timeout: float = 30.0


class NetBoxConfig(BaseModel):
    url: str
    token: str = ""
    verify_ssl: bool = True


class WebhookConfig(BaseModel):
    signing_secret: str = ""
    allow_unsigned: bool = False     # accept webhooks without a signature when no secret is set (not advised)
    max_body_bytes: int = Field(10 * 1024 * 1024, gt=0)  # larger webhook bodies are rejected with 413
    post_run_delay: int = 120
    enrol_sync_delay: int = 300


class BasicAuth(BaseModel):
    username: str
    password: str


class StatusConfig(BaseModel):
    check_ttl: int = 60
    basic_auth: BasicAuth | None = None  # browser login for the status pages
    api_token: str = ""                  # "Authorization: Bearer <token>" for scripts/monitoring


class LogConfig(BaseModel):
    level: str = "INFO"
    file: str | None = None          # e.g. /var/log/patchmon-sync-manager/app.log; console only when unset
    rotation: str = "10 MB"          # loguru rotation: size ("10 MB") or time ("00:00", "1 week")
    retention: int | str = 5         # rotated files to keep, or an age such as "14 days"
    compression: str | None = None   # e.g. "gz" to compress rotated files
    serialize: bool = False          # write the file as JSON lines
    buffer_lines: int = 1000         # recent lines kept in memory for /log


class SyncToggles(BaseModel):
    dry_run: bool = False
    platform: bool = True
    resources: bool = True
    virtual_disks: bool = False
    interfaces: bool = True
    services: bool = True
    flush_every_hosts: int = 25  # send queued NetBox writes (in bulk) after this many hosts


class VirtualDiskConfig(BaseModel):
    ignore_mountpoints: list[str] = Field(default_factory=lambda: ["/boot*"])
    remove_stale: bool = False


class InterfaceConfig(BaseModel):
    ignore: list[str] = Field(
        default_factory=lambda: ["lo", "docker*", "br-*", "veth*", "virbr*", "cali*", "flannel*", "cni*"]
    )


class PlatformMapEntry(BaseModel):
    os_type: str = "*"
    os_version: str = "*"
    platform: str  # NetBox platform slug


class ServiceMapEntry(BaseModel):
    service_template: str  # NetBox service template name
    packages: list[str]


class Config(BaseModel):
    listen: ListenConfig = Field(default_factory=ListenConfig)
    patchmon: PatchMonConfig
    netbox: NetBoxConfig
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    status: StatusConfig = Field(default_factory=StatusConfig)
    log: LogConfig = Field(default_factory=LogConfig)
    state_dir: str = "state"
    sync_interval_minutes: float = Field(60, gt=0)  # minutes between full syncs
    last_patched_field: str = "last_patched"
    # Datetime custom field stamped on every object this tool creates or updates. Create it in NetBox by hand;
    # it is only written on the object types it is assigned to. Empty disables it.
    update_time_field: str = "patchmon_sync_manager_update_time"
    sync: SyncToggles = Field(default_factory=SyncToggles)
    virtual_disks: VirtualDiskConfig = Field(default_factory=VirtualDiskConfig)
    interfaces: InterfaceConfig = Field(default_factory=InterfaceConfig)
    platform_map: list[PlatformMapEntry] = Field(default_factory=list)
    service_map: list[ServiceMapEntry] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _renamed_keys(cls, data):
        if isinstance(data, dict) and "sync_interval" in data:
            raise ValueError("sync_interval (seconds) was renamed to sync_interval_minutes (minutes)")
        return data

    @property
    def sync_interval_seconds(self) -> float:
        return self.sync_interval_minutes * 60


ENV_OVERRIDES = {
    "PATCHMON_URL": ("patchmon", "url"),
    "PATCHMON_TOKEN_KEY": ("patchmon", "token_key"),
    "PATCHMON_TOKEN_SECRET": ("patchmon", "token_secret"),
    "NETBOX_URL": ("netbox", "url"),
    "NETBOX_TOKEN": ("netbox", "token"),
    "WEBHOOK_SIGNING_SECRET": ("webhook", "signing_secret"),
}


def load_config(path: str | os.PathLike) -> Config:
    raw = yaml.safe_load(Path(path).read_text()) or {}
    for env, (section, key) in ENV_OVERRIDES.items():
        if os.environ.get(env):
            raw.setdefault(section, {})[key] = os.environ[env]
    return Config.model_validate(raw)
