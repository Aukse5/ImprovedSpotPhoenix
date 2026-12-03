import logging
import time

from celery import Celery

log = logging.getLogger(__name__)

# Užduočių pavadinimai, kurie turi sutapti su tais Core modulyje
TASK_EVICTION = "tasks.spot_eviction_workflow"
TASK_RESTORE_REPORT = "tasks.listener_restore_report"

# Celery klientas skirtas pranešimų siuntimui į Core modulį
def create_app(broker_url: str) -> Celery:
    app = Celery("spot_phoenix_listener", broker=broker_url)
    app.conf.update(
        broker_connection_timeout=3, # Trumpas laukimas nes išjungimo turime mažai laiko
        broker_transport_options={"confirm_publish": True},
    )
    return app

# Siunčia pranešimą, naudojamas pranešimui apie priverstinį išjungimą
def send(app: Celery, task_name: str, payload: dict) -> bool:
    try:
        app.send_task(
            task_name,
            args=[payload],
            retry=True,
            retry_policy={"max_retries": 5, "interval_start": 0,
                          "interval_step": 0.5, "interval_max": 2},
        )
        log.info("Pranešimas %s išsiųstas", task_name)
        return True
    except Exception as e:
        log.error("Nepavyko išsiųsti %s: %s", task_name, e)
        return False
    
# Kartoja siuntimą, kol pavyksta arba baigiasi laikas, naudojamas atkūrimo ataskaitai
def send_until_delivered(app: Celery, task_name: str, payload: dict, max_wait: float = 600, delay: float = 5) -> bool:
    deadline = time.monotonic() + max_wait
    attempt = 1
    while True:
        if send(app, task_name, payload):
            return True
        if time.monotonic() + delay > deadline:
            log.error("Pranešimas %s neišsiųstas per %.0f s, atsisakoma", task_name, max_wait)
            return False
        log.info("Bandymas %d nepavyko, kartojama po %.0f s", attempt, delay)
        attempt += 1
        time.sleep(delay)
