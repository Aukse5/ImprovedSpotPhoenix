import logging
from threading import Thread

from azure.core.exceptions import ResourceNotFoundError

from . import azure_ops, settings
from .celery_app import app
from .shared import (EVENT_TAG, SILENCE_TAG, START_TAG, STATE_RECOVERING, STATE_TAG, safe_call, utc_now)
from .notifier import notify

log = logging.getLogger("spotphoenix.worker")

# Inicijuoja pradinius veiksmus VM priverstinio išjungimo atveju
@app.task(name="tasks.spot_eviction_workflow")
def spot_eviction_workflow(payload: dict) -> None:
    cfg = settings.get()
    rg, name, region = payload["resource_group"], payload["vm_name"], payload["region"]
    event_id = payload.get("event_id") or ""

    # Dublikatų patikra
    try:
        tags = azure_ops.get_tags(rg, name)
    except ResourceNotFoundError:
        log.error("VM %s nerasta, pranešimas ignoruojamas", name)
        return
    except Exception as e:
        log.warning("VM žymų nuskaityti nepavyko (%s), dublikatų patikra praleidžiama", e)
        tags = {}
    if event_id and tags.get(EVENT_TAG) == event_id:
        log.info("Įvykis %s jau apdorojamas, dublikatas praleidžiamas", event_id)
        return

    log.warning("Priverstinis išjungimas: VM %s (%s), įvykis %s", name, region, event_id)
    recovery_start = utc_now()

    safe_call("VM pažymėjimas kaip atkuriamos", azure_ops.merge_tags, rg, name, {
        STATE_TAG: STATE_RECOVERING, EVENT_TAG: event_id,
        START_TAG: recovery_start, SILENCE_TAG: azure_ops.silence_rule_name(name),
    })

    # Atkūrimo užduotis perduodama Resurrector submoduliui
    app.send_task("tasks.recover_vm", args=[{
        "vm_name": name, "resource_group": rg, "region": region, "event_id": event_id,
        "recovery_start": recovery_start, "not_before": payload.get("not_before"),
    }])

    notify("eviction", name, region, {"Įvykio ID": event_id or "-", "VM veiks iki": payload.get("not_before") or "-"}, payload["timestamp"])

    # Lygiagrečiai atliekami prevenciniai veiksmai
    threads = [
        Thread(target=safe_call, args=("„Traffic Manager“ galutinio taško išjungimas", azure_ops.tm_set_status, name, "Disabled")),
        Thread(target=safe_call, args=("„Azure Monitor“ įspėjimų nutildymas", azure_ops.create_silence_rule, rg, name, cfg.recovery.silence_minutes)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    log.info("Prevenciniai veiksmai VM %s baigti", name)
