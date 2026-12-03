import os
import logging

from celery import Celery

for name in ("azure.core.pipeline.policies.http_logging_policy", "azure.identity"):
    logging.getLogger(name).setLevel(logging.WARNING) # Azure SDK į žurnalą prideda tik pranešimus apie klaidas ir įspėjimus

app = Celery(
    "spot_phoenix",
    broker=os.environ["CELERY_BROKER_URL"],
    include=["app.notifier", "app.deployer", "app.worker", "app.resurrector"], # Submodulių užduotys
)

app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_ignore_result=True,    # Užduočių rezultatai nesaugomi, atskira rezultatų saugykla nereikalinga
    # „At least once“ principas: pranešimas patvirtinamas tik įvykdžius užduotį, o nutrūkus darbininkui grąžinamas į eilę
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1, # Darbininkas iš eilės paima tik vieną užduotį
    broker_connection_retry_on_startup=True,
    broker_transport_options={"confirm_publish": True}, # Brokeris patvirtina gavęs pranešimą
)
