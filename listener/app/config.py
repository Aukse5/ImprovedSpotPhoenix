import os
from dataclasses import dataclass

# VM žymos, kurias naudoja ir Core modulis
STATE_TAG = "spotphoenix-state"
STATE_RECOVERING = "recovering"

# Kableliais atskirtą tekstą paverčia sąrašu
def split(value: str) -> list[str]:
    return [x.strip() for x in value.split(",") if x.strip()]


@dataclass(frozen=True)
class Config:
    broker_url: str
    imds_poll_interval: float
    checkpoint_interval: int
    checkpoint_processes: list[str]
    checkpoint_root: str
    criu_bin: str
    criu_dump_args: list[str]
    criu_restore_args: list[str]
    keep_snapshots: int
    eviction_safety: float

# Nuskaito nustatymus iš aplinkos kintamųjų 
def load() -> Config:
    broker_url = os.environ["CELERY_BROKER_URL"]
    if not broker_url:
        raise RuntimeError("Nenurodytas CELERY_BROKER_URL")

    return Config(
        broker_url=broker_url,
        imds_poll_interval=float(os.getenv("IMDS_POLL_INTERVAL", "1")),
        checkpoint_interval=int(os.getenv("CHECKPOINT_INTERVAL", "300")),
        checkpoint_processes=split(os.getenv("CHECKPOINT_PROCESSES", "")),
        checkpoint_root=os.getenv("CHECKPOINT_ROOT", "/var/lib/spotphoenix/checkpoints"),
        criu_bin=os.getenv("CRIU_BIN", "/usr/sbin/criu"),
        # Uždaro atkurtas TCP jungtis, nes po išjungimo jos nebegalioja
        criu_dump_args=os.getenv("CRIU_DUMP_ARGS", "--tcp-established --file-locks").split(),
        criu_restore_args=os.getenv(
            "CRIU_RESTORE_ARGS", "--tcp-established --tcp-close --file-locks"
        ).split(),
        keep_snapshots=int(os.getenv("CHECKPOINT_KEEP", "2")),
        # Kiek sekundžių iki išjungimo turi būti baigtas galutinis kontrolinis taškas
        eviction_safety=float(os.getenv("EVICTION_SAFETY", "3")),
    )
