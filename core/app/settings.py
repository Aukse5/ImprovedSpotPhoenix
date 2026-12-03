import logging
import os
from dataclasses import dataclass
from functools import lru_cache

import yaml

log = logging.getLogger("spotphoenix.settings")

CONFIG_PATH = "/app/config.yaml"

@dataclass(frozen=True)
class VMConfig:
    name: str
    resource_group: str
    size: str
    admin_username: str
    ssh_public_key: str
    image: dict
    os_disk_size_gb: int = 30
    os_disk_type: str = "StandardSSD_LRS"
    open_ports: tuple = (22,)
    startup_commands: tuple = ()

@dataclass(frozen=True)
class RegionsConfig:
    primary: str
    fallback: tuple = ()

    # Atsarginiai regionai konfigūracijos tvarka, išskyrus dabartinį
    def candidates(self, current: str) -> list[str]:
        return [r for r in (self.primary, *self.fallback) if r.lower() != current.lower()]

@dataclass(frozen=True)
class RecoveryConfig:
    start_retry_interval: int = 300
    max_wait: int = 3600
    silence_minutes: int = 180
    deallocation_timeout: int = 1800
    snapshot_copy_timeout: int = 3600
    restore_report_timeout: int = 900

@dataclass(frozen=True)
class CheckpointConfig:
    interval: int = 300
    processes: tuple = ()
    keep: int = 2


@dataclass(frozen=True)
class TrafficManagerConfig:
    profile: str
    resource_group: str

@dataclass(frozen=True)
class Settings:
    subscription_id: str
    listener_broker_url: str
    vm: VMConfig
    regions: RegionsConfig
    recovery: RecoveryConfig
    checkpoints: CheckpointConfig
    traffic_manager: TrafficManagerConfig

# Nuskaito konfigūracijos skiltį į atitinkamą klasę (YAML sąrašas paverčiamas į tuple)
def section(raw: dict, key: str, cls):
    data = {k: tuple(v) if isinstance(v, list) else v for k, v in (raw.get(key) or {}).items()}
    try:
        return cls(**data)
    except TypeError as e:
        raise RuntimeError(f"Klaidinga konfigūracijos skiltis „{key}“: {e}") from e

@lru_cache(maxsize=1)
def get() -> Settings:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    s = Settings(
        subscription_id=os.environ["AZURE_SUBSCRIPTION_ID"],
        listener_broker_url=os.environ["LISTENER_BROKER_URL"],
        vm=section(raw, "vm", VMConfig),
        regions=section(raw, "regions", RegionsConfig),
        recovery=section(raw, "recovery", RecoveryConfig),
        checkpoints=section(raw, "checkpoints", CheckpointConfig),
        traffic_manager=section(raw, "traffic_manager", TrafficManagerConfig),
    )
    # Jei Azure Monitor taisyklės nutildymas trumpesnis už laukimą, įspėjimai gali atsinaujinti dar nebaigus atkūrimo
    if s.recovery.silence_minutes * 60 < s.recovery.max_wait:
        log.warning("silence_minutes trumpesnis už max_wait, įspėjimai gali atsinaujinti atkūrimo metu")
    return s
