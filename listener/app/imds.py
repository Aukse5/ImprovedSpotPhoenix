import logging
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

log = logging.getLogger(__name__)

_BASE = "http://169.254.169.254/metadata" # IMDS adresas, pasiekiamas tik iš VM
_HEADERS = {"Metadata": "true"} # Azure nustatyta privaloma IMDS antraštė

_session = requests.Session()
_session.trust_env = False # IMDS užklausos siunčiamos tiesiogiai 

# Grąžina VM informaciją ir žymas
def get_instance(timeout: float = 2) -> dict:
    r = _session.get(
        f"{_BASE}/instance/compute",
        params={"api-version": "2021-02-01"},
        headers=_HEADERS,
        timeout=timeout,
    )
    r.raise_for_status()
    c = r.json()
    return {
        "vm_name": c["name"],
        "resource_group": c["resourceGroupName"],
        "subscription_id": c["subscriptionId"],
        "region": c["location"],
        "tags": {t["name"]: t["value"] for t in c.get("tagsList", [])},
    }

# Laukia, kol IMDS taps pasiekiama (kai VM įjungiama)
def wait_for_instance(retry_delay: float = 5) -> dict:
    while True:
        try:
            return get_instance()
        except Exception as e:
            log.warning("IMDS dar nepasiekiama (%s), kartojama po %s s", e, retry_delay)
            time.sleep(retry_delay)

# Grąžina suplanuotus VM įvykius
def get_scheduled_events(timeout: float = 1) -> list[dict]:
    r = _session.get(
        f"{_BASE}/scheduledevents",
        params={"api-version": "2020-07-01"},
        headers=_HEADERS,
        timeout=timeout,
    )
    r.raise_for_status()
    return r.json().get("Events", [])

# Laikas, iki kurio VM dar veiks
def not_before(event: dict, default_seconds: float = 30) -> datetime:
    raw = event.get("NotBefore")
    if raw:
        try:
            return parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            pass
    return datetime.now(timezone.utc) + timedelta(seconds=default_seconds)
