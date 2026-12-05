import base64
import io
import logging
import tarfile

import yaml

from . import azure_ops, settings
from .celery_app import app
from .shared import DEPLOYMENT_TAG, STATE_RUNNING, STATE_TAG
from .notifier import notify

log = logging.getLogger("spotphoenix.deployer")

LISTENER_SRC = "/app/listener_bundle"  # Listener vieta Core konteineryje
LISTENER_DIR = "/opt/spotphoenix/listener" # Listener vieta kuriamoje Spot VM 
# Žymė, kad pradinis diegimas atliktas, kad nekartotų cloud-init diegimo ir darbo krūvio paleidimo naujoje VM
PROVISIONED_MARKER = "/var/lib/spotphoenix/.provisioned"

def exclude(ti: tarfile.TarInfo): # Neperkeliame aplinkos kintamųjų failo ir python sukurtų cache failų
    parts = ti.name.split("/")
    return None if parts[-1] == ".env" or "__pycache__" in parts else ti

# Listener dalies archyvavimas
def listener_archive() -> str: 
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(LISTENER_SRC, arcname=".", filter=exclude)
    return base64.b64encode(buf.getvalue()).decode()

def cloud_init(cfg: settings.Settings) -> str:
    # Listener aplinkos kintamųjų failas
    env = (f"CELERY_BROKER_URL={cfg.listener_broker_url}\n"
           f"CHECKPOINT_PROCESSES={','.join(cfg.checkpoints.processes)}\n"
           f"CHECKPOINT_INTERVAL={cfg.checkpoints.interval}\n"
           f"CHECKPOINT_KEEP={cfg.checkpoints.keep}\n")
    doc = {
        "write_files": [
            {"path": f"{LISTENER_DIR}.tar.gz", "encoding": "b64",
             "content": listener_archive(), "permissions": "0600"},
            {"path": f"{LISTENER_DIR}/.env", "content": env, "permissions": "0600"},
        ],
        "runcmd": [
            f"if [ -f {PROVISIONED_MARKER} ]; then exit 0; fi",
            # Automatiniai atnaujinimai išjungiami, nes pakeitus sistemos failus CRIU nebegali atkurti procesų
            "apt-get remove -y unattended-upgrades",
            f"tar -xzf {LISTENER_DIR}.tar.gz -C {LISTENER_DIR}",
            "curl -fsSL https://get.docker.com | sh",
            "add-apt-repository -y ppa:criu/ppa",
            "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y criu",
            f"cd {LISTENER_DIR} && docker compose up -d --build",
            *cfg.vm.startup_commands,
            f"mkdir -p /var/lib/spotphoenix && touch {PROVISIONED_MARKER}",
        ],
    }
    return base64.b64encode(("#cloud-config\n" + yaml.safe_dump(doc)).encode()).decode()

# VM kūrimas
@app.task(name="tasks.deploy_vm")
def deploy_vm() -> None:
    cfg = settings.get()
    rg, name = cfg.vm.resource_group, cfg.vm.name

    azure_ops.ensure_resource_group(rg, cfg.regions.primary)
    if azure_ops.find_managed_vms(rg, name): # Tikrinama ar dar nėra tokios VM
        log.info("Valdoma VM jau egzistuoja, kūrimas praleidžiamas")
        return
    azure_ops.check_traffic_manager_profile()

    custom_data = cloud_init(cfg)
    tags = {DEPLOYMENT_TAG: name, STATE_TAG: STATE_RUNNING}
    for region in (cfg.regions.primary, *cfg.regions.fallback):
        log.info("Kuriama „Spot“ VM %s regione %s", name, region)
        try:
            subnet_id = azure_ops.ensure_network(region)
            nic_id, fqdn = azure_ops.create_nic(name, region, subnet_id)
            azure_ops.create_vm(name, region, nic_id, tags, custom_data=custom_data)
        except Exception as e:
            log.warning("VM sukurti regione %s nepavyko: %s", region, e)
            azure_ops.delete_vm(rg, name)
            if azure_ops.capacity_error(e):
                continue
            notify("deploy_failed", name, region, {"Klaida": str(e)})
            raise

        azure_ops.tm_create(name, fqdn, region)                     
        log.info("VM %s sukurta (%s), „Listener“ diegiamas per cloud-init", name, fqdn)
        notify("vm_deployed", name, region, {"Adresas": fqdn})
        return

    notify("deploy_failed", name, cfg.regions.primary,
           {"Priežastis": "Nė viename konfigūracijos regione nėra laisvų resursų"})
