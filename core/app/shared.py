import logging
from datetime import datetime, timezone

log = logging.getLogger("spotphoenix")

# VM žymų pavadinimai ir būsenų reikšmės
STATE_TAG = "spotphoenix-state"
STATE_RUNNING = "running"
STATE_RECOVERING = "recovering"
STATE_FAILED = "failed"
EVENT_TAG = "spotphoenix-event-id"
START_TAG = "spotphoenix-recovery-start"
SILENCE_TAG = "spotphoenix-silence-rule"
DEPLOYMENT_TAG = "spotphoenix-deployment"

# Grąžina UTC laiką kaip tekstą (string formatą)
def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

# Paverčia laiko tekstą į datetime objektą
def parse_time(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

# Skaičiuoja prastovos trukmę
def duration_since(start: datetime) -> str:
    seconds = int((datetime.now(timezone.utc) - start).total_seconds())
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h} val. {m} min. {s} s"

# What naudojamas aprašyti, kokia funkcija buvo daroma žurnale, fn yra kviečiama funkcija
# Naudojama nekritinėms funkcijoms, jei nepavyksta sėkmingai jų įvykdyti, sistema gali toliau tęsti darbą
def safe_call(what: str, fn, *args, **kwargs) -> None:
    try:
        fn(*args, **kwargs)
        log.info("%s atlikta", what)
    except Exception as e:
        log.error("%s nepavyko: %s", what, e)
