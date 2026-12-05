import logging
import time
from datetime import datetime, timedelta, timezone

from azure.core.exceptions import ResourceNotFoundError

from . import azure_ops, settings
from .celery_app import app
from .shared import (EVENT_TAG, SILENCE_TAG, START_TAG, STATE_FAILED, STATE_RECOVERING, STATE_RUNNING, STATE_TAG, duration_since, parse_time, safe_call)
from .notifier import notify

log = logging.getLogger("spotphoenix.resurrector")

# Išjungtos VM atkūrimas
@app.task(name="tasks.recover_vm")
def recover_vm(ctx: dict) -> None:
    cfg = settings.get()
    rg, name, event_id = ctx["resource_group"], ctx["vm_name"], ctx.get("event_id") or ""

    try:
        vm = azure_ops.get_vm(rg, name)
    except ResourceNotFoundError:
        log.warning("VM %s nebeegzistuoja, atkūrimas nutraukiamas", name)
        return
    tags = dict(vm.tags or {})
    if tags.get(EVENT_TAG) == event_id and tags.get(STATE_TAG) in (STATE_RUNNING, STATE_FAILED):
        log.info("Įvykis %s jau apdorotas, užduotis praleidžiama", event_id)
        return

    started = parse_time(tags.get(START_TAG) or ctx["recovery_start"])
    deadline = started + timedelta(seconds=cfg.recovery.max_wait)
    log.info("Atkuriama VM %s, maksimalus laukimas iki %s", name, deadline.isoformat())

    if start_in_same_region(rg, name, ctx, deadline):
        safe_call("„Traffic Manager“ galutinio taško įjungimas", azure_ops.tm_set_status, name, "Enabled")
        notify("restored_same_region", name, vm.location, {"Prastovos trukmė": duration_since(started)})
        finish(rg, name, name, vm.location, tags, event_id)
    else:
        log.warning("Viršytas maksimalus laukimo laikas, bandomas kitas regionas")  
        recover_in_other_region(rg, vm, tags, event_id, started)


# VM būsenos nuskaitymas 
def state(rg: str, name: str) -> str | None:
    try:
        return azure_ops.power_state(rg, name)
    except Exception as e:
        log.warning("VM būsenos nuskaityti nepavyko: %s", e)
        return None

# Atkūrimas tame pačiame regione
def start_in_same_region(rg: str, name: str, ctx: dict, deadline: datetime) -> bool:
    rec = settings.get().recovery
    # Laikas, po kurio tikimės. kad VM bus sustabdyta po priverstinio išjungimo 
    expected_stop = parse_time(ctx.get("not_before") or ctx["recovery_start"]) + timedelta(minutes=5)
    # Kiek ilgiausiai laukiama VM išsijungimo 
    stop_deadline = time.monotonic() + rec.deallocation_timeout
    attempt = 0 # Skaitiklis VM paleidimo bandymams skaičiuoti

    while (now := datetime.now(timezone.utc)) < deadline:
        current_state = state(rg, name)
        if current_state == "running" and now > expected_stop:
            return True
        if current_state not in ("deallocated", "stopped") and time.monotonic() < stop_deadline:
            log.info("VM %s būsena: %s, laukiama sustabdymo", name, current_state)
            time.sleep(15)
            continue

        attempt += 1
        log.info("VM %s paleidimo bandymas #%d", name, attempt)
        try:
            azure_ops.compute().virtual_machines.begin_start(rg, name).result()
            return True
        except Exception as e:
            reason = "trūksta „Spot“ resursų" if azure_ops.capacity_error(e) else "klaida"
            log.info("Paleisti nepavyko (%s): %s", reason, e)
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        time.sleep(max(0, min(rec.start_retry_interval, remaining)))
    return False

# Prieš disko kopijos daryma, patikrina ar VM sustabdyta (atkūrimui kitame regione)
def wait_until_stopped(rg: str, name: str, timeout: int) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if state(rg, name) in ("deallocated", "stopped"):
            return True
        time.sleep(15)
    return False

# Atkūrimas kitame regione
def recover_in_other_region(rg, old, tags, event_id, started) -> None:
    cfg = settings.get()

    if not wait_until_stopped(rg, old.name, cfg.recovery.deallocation_timeout):
        fail(rg, old, "VM nebuvo sustabdyta, disko kopija nekuriama")
        return

    stamp = datetime.now(timezone.utc).strftime("%m%d%H%M")
    snap_name = f"{cfg.vm.name}-snap-{stamp}" # Momentinės disko kopijos pavadinimas

    try:
        src_disk = azure_ops.get_disk(old.storage_profile.os_disk.managed_disk.id)
        src_snap = azure_ops.snapshot_disk(src_disk, snap_name)
    except Exception as e:
        fail(rg, old, f"Momentinės kopijos sukurti nepavyko: {e}")
        return

    new_tags = tags | {STATE_TAG: STATE_RECOVERING}  # VM būsena nustatoma į recovering, kad Listener žinotų, kad reikia atkurti procesus
    security = old.security_profile.as_dict() if old.security_profile else None
    regions = cfg.regions.candidates(old.location)  

    for region in regions:
        new_name = f"{cfg.vm.name}-{region}-{stamp}"
        copy_name = f"{snap_name}-{region}"
        log.info("Bandoma kurti VM %s regione %s", new_name, region)
        try:
            copy = azure_ops.copy_snapshot(src_snap, region, copy_name, cfg.recovery.snapshot_copy_timeout)
            disk = azure_ops.disk_from_snapshot(f"{new_name}-osdisk", region, copy, src_disk)
            subnet_id = azure_ops.ensure_network(region)
            nic_id, fqdn = azure_ops.create_nic(new_name, region, subnet_id)
            azure_ops.create_vm(new_name, region, nic_id, new_tags, os_disk_id=disk.id, security_profile=security)
        except Exception as e:
            log.warning("Regione %s VM sukurti nepavyko: %s", region, e)
            azure_ops.delete_vm(rg, new_name, [copy_name]) 
            continue

        safe_call("Naujo „Traffic Manager“ galutinio taško kūrimas", azure_ops.tm_create, new_name, fqdn, region)
        notify("restored_other_region", new_name, region, {
            "Ankstesnė VM": old.name,
            "Ankstesnis regionas": old.location,
            "Adresas": fqdn,
            "Prastovos trukmė": duration_since(started),
        })
        safe_call("Senojo „Traffic Manager“ galutinio taško šalinimas", azure_ops.tm_delete, old.name)
        safe_call("Senosios VM ir momentinių kopijų šalinimas", azure_ops.delete_vm, rg, old.name, [copy_name, snap_name])
        finish(rg, old.name, new_name, region, tags, event_id)
        return

    azure_ops.delete_snapshot(rg, snap_name)
    fail(rg, old, "Nė viename konfigūracijos regione nepavyko sukurti VM",
          {"Bandyti regionai": ", ".join(regions) or "-"})


# Galutiniai veiksmai po VM atkūrimo
def finish(rg: str, old_name: str, name: str, region: str, tags: dict, event_id: str) -> None:
    rule = tags.get(SILENCE_TAG) or azure_ops.silence_rule_name(old_name)
    safe_call("Nutildymo taisyklės šalinimas", azure_ops.delete_silence_rule, rg, rule)
    safe_call("Žymų atnaujinimas", azure_ops.merge_tags, rg, name, {SILENCE_TAG: ""})
    # Jei Listener neatsiųs ataskaitos, VM bus pažymėta kaip veikianti po nustatyto laiko
    finalize_recovery.apply_async(
        args=[{"resource_group": rg, "vm_name": name, "region": region, "event_id": event_id}],
        countdown=settings.get().recovery.restore_report_timeout,
    )

# Kai nepavyksta atkurti VM 
def fail(rg, old, reason: str, details: dict | None = None) -> None:
    log.error("VM %s atkurti nepavyko: %s", old.name, reason)
    safe_call("VM pažymėjimas kaip nepavykusios", azure_ops.merge_tags, rg, old.name, {STATE_TAG: STATE_FAILED})
    notify("recovery_failed", old.name, old.location, {"Priežastis": reason, **(details or {})})


# Būsenos running nustatymas
@app.task(name="tasks.listener_restore_report")
def listener_restore_report(payload: dict) -> None:
    name, region = payload["vm_name"], payload.get("region")
    restore = payload.get("restore") or {}

    safe_call("VM pažymėjimas kaip veikiančios", azure_ops.merge_tags, payload["resource_group"], name, {STATE_TAG: STATE_RUNNING})
    procs = ", ".join(f"{p['name']} ({'atkurtas' if p.get('ok') else 'klaida'})" 
                      for p in restore.get("processes", [])) or "-"
    # Tikrinama ar pavyko sėkmingai atkurti procesus iš kontrolinio taško
    status = restore.get("status", "-")
    event = "processes_restored" if status == "restored" else "processes_restored_failed"
    notify(event, name, region, {
        "Būsena": status,
        "Kontrolinis taškas": restore.get("snapshot", "-"),
        "Sukurtas": restore.get("created", "-"),
        "Procesai": procs,
    }, payload.get("timestamp"))


# Jei per nustatytą laiką negauta Listener ataskaita, VM pažymima kaip veikianti
@app.task(name="tasks.finalize_recovery")
def finalize_recovery(ctx: dict) -> None:
    rg, name = ctx["resource_group"], ctx["vm_name"]
    try:
        tags = azure_ops.get_tags(rg, name)
    except ResourceNotFoundError:
        return
    # Ataskaita gauta arba prasidėjo naujas išjungimo įvykis
    if tags.get(STATE_TAG) != STATE_RECOVERING or tags.get(EVENT_TAG, "") != ctx["event_id"]:
        return 
    safe_call("VM pažymėjimas kaip veikiančios", azure_ops.merge_tags, rg, name, {STATE_TAG: STATE_RUNNING})
    notify("warning", name, ctx.get("region"), {"Pranešimas": "„Listener“ nepateikė procesų atkūrimo ataskaitos, VM pažymėta kaip veikianti"})
