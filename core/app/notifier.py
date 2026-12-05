import logging
import os

import requests

from .celery_app import app
from .shared import utc_now

log = logging.getLogger("spotphoenix.notifier")

# Įvykių pranešimai su šešioliktainiais spalvos kodais
EVENTS = {
    "vm_deployed":           ("VM sukurta", 0x5865F2),
    "deploy_failed":         ("VM sukurti nepavyko", 0xE74C3C),
    "eviction":              ("Priverstinis išjungimas", 0xE67E22),
    "restored_same_region":  ("VM atkurta tame pačiame regione", 0x2ECC71),
    "restored_other_region": ("VM atkurta kitame regione", 0x3498DB),
    "processes_restored":    ("Procesų atkūrimas iš kontrolinio taško", 0x1ABC9C),
    "processes_restored_failed":  ("Procesų atkurti nepavyko", 0xE74C3C),
    "recovery_failed":       ("Atkūrimas nepavyko", 0xE74C3C),
    "warning":               ("Įspėjimas", 0xF1C40F),
}


def notify(event: str, vm_name: str, region: str | None, details: dict | None = None, timestamp: str | None = None) -> None:
    try:
        send_notification.delay(event, vm_name, region or "-", details or {}, timestamp or utc_now())
    except Exception as e:
        log.error("Pranešimo %s perduoti nepavyko: %s", event, e) # Jei nepavyksta perduoti pranešimo, tai nelaikoma kritine klaida

# Pranešimų siuntimo funkcija
@app.task(name="tasks.notify", autoretry_for=(requests.RequestException,), retry_backoff=5, max_retries=5)
def send_notification(event: str, vm_name: str, region: str, details: dict, timestamp: str):
    url = os.getenv("DISCORD_WEBHOOK_URL")
    if not url:
        log.warning("DISCORD_WEBHOOK_URL nenurodytas, pranešimas %s nesiunčiamas", event)
        return

    title, color = EVENTS.get(event, (event, 0x95A5A6))
    fields = [
        {"name": "VM", "value": vm_name, "inline": True},
        {"name": "Regionas", "value": region, "inline": True},
        {"name": "Laikas", "value": timestamp},
    ]
    # "Discord" turi 1024 simbolių lauko limitą 
    fields += [{"name": k, "value": (str(v) or "-")[:1024]} for k, v in details.items()] 
    r = requests.post(url, timeout=10, json={
        "username": "SpotPhoenix",
        "embeds": [{"title": title, "color": color, "fields": fields}],
    })
    # Klaidos kodai kurie yra nuo 400 iki 499 (išskyrus 429) gaunami kai yra neteisinga užklausa, todėl gavus vieną iš jų siuntimas nebekartojamas
    if 400 <= r.status_code < 500 and r.status_code != 429:
        log.error("Discord atmetė pranešimą (HTTP %s): %s", r.status_code, r.text[:200])
        return
    r.raise_for_status() # Jei klaidos kodas yra nuo 500 arba 429, siuntimas kartojamas
    log.info("Pranešimas „%s“ išsiųstas (VM %s)", title, vm_name)
