import logging
import os
import signal
import threading
from datetime import datetime, timezone

import requests

from . import config, imds, messaging
from .checkpoint import Checkpointer

log = logging.getLogger("spotphoenix.listener")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Listener:
    def __init__(self, cfg: config.Config):
        self.cfg = cfg
        self.instance = imds.wait_for_instance()
        self.app = messaging.create_app(cfg.broker_url)
        self.checkpointer = Checkpointer(cfg)
        self.stop_event = threading.Event()  # Listener stabdymo signalas
        self.evicting = threading.Event() # Nustatoma gavus išjungimo įspėjimą
        self.handled_events: set[str] = set() # Jau apdoroti įvykiai

    # VM duomenys, siunčiami kiekviename pranešime Core moduliui
    def base_payload(self) -> dict:
        i = self.instance
        return {k: i[k] for k in ("vm_name", "resource_group", "subscription_id", "region")}

    # Paleidus VM atkuria procesus, jei VM pažymėta kaip atkuriama
    def restore_if_needed(self) -> None:
        state = self.instance["tags"].get(config.STATE_TAG)
        if state != config.STATE_RECOVERING:
            log.info("VM būsena „%s“, procesai neatkuriami", state)
            return
        log.info("VM pažymėta kaip atkuriama, atkuriami procesai")
        result = self.checkpointer.restore_latest()
        payload = self.base_payload() | {"restore": result, "timestamp": utc_now()}
        threading.Thread(
            target=messaging.send_until_delivered,
            args=(self.app, messaging.TASK_RESTORE_REPORT, payload),
            daemon=True,
        ).start()

    # Periodiniai kontroliniai taškai
    def periodic_checkpoints(self) -> None:
        while not self.stop_event.wait(self.cfg.checkpoint_interval):
            if self.evicting.is_set():
                break
            self.checkpointer.dump(leave_running=True)

    # Priverstinis išjungimas
    def handle_eviction(self, event: dict) -> None:
        self.evicting.set() # Sustabdomi periodiniai kontroliniai taškai
        deadline = imds.not_before(event) # Laikas, iki kurio VM dar veiks
        log.warning("Gautas priverstinio išjungimo įspėjimas %s, VM veiks iki %s", event.get("EventId"), deadline.isoformat())

        payload = self.base_payload() | {
            "event_id": event.get("EventId"),
            "event_type": event.get("EventType"),
            "not_before": deadline.isoformat(),
            "timestamp": utc_now(),
        }
        # Pranešimas siunčiamas lygiagrečiai, atskiroje gijoje
        sender = threading.Thread(
            target=messaging.send, args=(self.app, messaging.TASK_EVICTION, payload), daemon=True
        )
        sender.start()

        # Galutinis kontrolinis taškas (be --leave-running) 
        timeleft = (deadline - datetime.now(timezone.utc)).total_seconds() - self.cfg.eviction_safety
        if timeleft > 1:
            self.checkpointer.dump(leave_running=False, timeout=timeleft)
        else:
            log.error("Galutiniam kontroliniam taškui laiko neliko")

        os.sync() # Buferyje esančių duomenų įrašymas į diską
        remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
        sender.join(timeout=max(remaining, 0)) # Laukiama pranešimo išsiuntimo
        log.info("Pasiruošimas išjungimui baigtas")

    # Tikrina IMDS įvykius, atkuria procesus ir pradeda kontrolinius taškus
    def run(self) -> None:
        i = self.instance
        log.info("Listener paleistas: VM %s, regionas %s", i["vm_name"], i["region"])

        self.restore_if_needed()
        threading.Thread(target=self.periodic_checkpoints, daemon=True).start()

        try:
            imds.get_scheduled_events(timeout=120) # Pirma užklausa aktyvuoja Scheduled Events tarnybą ir gali užtrukti
        except Exception as e:
            log.warning("Scheduled Events aktyvavimas nepavyko: %s", e)

        while not self.stop_event.is_set():
            try:
                for ev in imds.get_scheduled_events():
                    eid = ev.get("EventId")
                    if ev.get("EventType") == "Preempt" and eid not in self.handled_events: # Spot VM išjungimas
                        self.handled_events.add(eid)
                        self.handle_eviction(ev)
            except requests.Timeout:
                pass
            except Exception as e:
                log.warning("IMDS klaida: %s", e)
            self.stop_event.wait(self.cfg.imds_poll_interval)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    listener = Listener(config.load())

    def stop(signum, _frame):
        log.info("Gautas signalas %s, Listener stabdomas", signum)
        listener.stop_event.set()

    # Docker siunčiamas stabdymo signalas
    signal.signal(signal.SIGTERM, stop)
    # Ctrl+C stabdymas
    signal.signal(signal.SIGINT, stop)
    listener.run()


if __name__ == "__main__":
    main()
