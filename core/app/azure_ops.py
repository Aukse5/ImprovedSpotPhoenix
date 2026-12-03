import logging
import re
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.mgmt.compute import ComputeManagementClient
from azure.mgmt.network import NetworkManagementClient
from azure.mgmt.resource import ResourceManagementClient
from azure.mgmt.trafficmanager import TrafficManagerManagementClient

from . import settings
from .shared import DEPLOYMENT_TAG

# Pranešimų žurnalas
log = logging.getLogger("spotphoenix.azure")

TM_ENDPOINT_TYPE = "ExternalEndpoints"
ALERT_RULE_API = "2021-08-08"
# Galimos klaidos, dėl kurių negalima sukurti VM nurodytame regione 
CAPACITY_ERRORS = (
    "AllocationFailed", "ZonalAllocationFailed", "OverconstrainedAllocationRequest",
    "OverconstrainedZonalAllocationRequest", "SkuNotAvailable", "QuotaExceeded",
    "RequestDisallowedByAzure", "NotAvailableForSubscription",
)


# Azure klientai 
@lru_cache(maxsize=1)
def _credential():
    return DefaultAzureCredential()


@lru_cache(maxsize=None)
def _client(cls):
    return cls(_credential(), settings.get().subscription_id)


def compute() -> ComputeManagementClient:
    return _client(ComputeManagementClient)


def net() -> NetworkManagementClient:
    return _client(NetworkManagementClient)


def resources() -> ResourceManagementClient:
    return _client(ResourceManagementClient)


def traffic() -> TrafficManagerManagementClient:
    return _client(TrafficManagerManagementClient)


# Pagalbinės funkcijos
def rgroup() -> str:
    return settings.get().vm.resource_group


def resource_id(rg: str, path: str) -> str:
    return f"/subscriptions/{settings.get().subscription_id}/resourceGroups/{rg}/providers/{path}"


def capacity_error(e: Exception) -> bool:
    return any(c in str(e) for c in CAPACITY_ERRORS)


# Šalina išteklius
def delete(begin_delete, *args, attempts: int = 1, **kwargs) -> bool:
    for i in range(1, attempts + 1):
        try:
            begin_delete(*args, **kwargs).result()
            return True
        except ResourceNotFoundError:
            return True
        except Exception as e:
            if i == attempts:
                log.warning("Ištekliaus %s pašalinti nepavyko: %s", args[-1], e)
                return False
            time.sleep(30)


def dns_label(vm_name: str) -> str: # DNS vardas turi būti unikalus tame regione, todėl pridedama prenumeratos ID dalis
    sub = settings.get().subscription_id.replace("-", "")[:6]
    return re.sub(r"[^a-z0-9-]", "-", f"{vm_name.lower()}-{sub}")[:63].strip("-")


# VM informacija ir žymos
def get_vm(rg: str, name: str, instance_view: bool = False):
    return compute().virtual_machines.get(rg, name, expand="instanceView" if instance_view else None)


def get_tags(rg: str, name: str) -> dict:
    return dict(get_vm(rg, name).tags or {})


def merge_tags(rg: str, name: str, tags: dict) -> None:
    scope = resource_id(rg, f"Microsoft.Compute/virtualMachines/{name}")
    resources().tags.begin_update_at_scope(
        scope, {"operation": "Merge", "properties": {"tags": tags}}).result()


def power_state(rg: str, name: str) -> str | None:
    statuses = get_vm(rg, name, instance_view=True).instance_view.statuses or []
    return next((s.code.split("/", 1)[1] for s in statuses
                 if (s.code or "").startswith("PowerState/")), None)


def find_managed_vms(rg: str, deployment: str) -> list[str]:
    return [vm.name for vm in compute().virtual_machines.list(rg)
            if (vm.tags or {}).get(DEPLOYMENT_TAG) == deployment]


def ensure_resource_group(rg: str, region: str) -> None:
    if not resources().resource_groups.check_existence(rg):
        resources().resource_groups.create_or_update(rg, {"location": region})


# Traffic Manager funkcijos

def tm() -> tuple[str, str]:
    tm = settings.get().traffic_manager
    return tm.resource_group, tm.profile


def check_traffic_manager_profile() -> None:
    traffic().profiles.get(*tm())  


def tm_create(endpoint_name: str, target: str, region: str) -> None:
    traffic().endpoints.create_or_update(*tm(), TM_ENDPOINT_TYPE, endpoint_name, {
        "target": target, "endpoint_status": "Enabled", "endpoint_location": region})


def tm_set_status(endpoint_name: str, status: str) -> None:
    traffic().endpoints.update(*tm(), TM_ENDPOINT_TYPE, endpoint_name, {"endpoint_status": status})


def tm_delete(endpoint_name: str) -> None:
    try:
        traffic().endpoints.delete(*tm(), TM_ENDPOINT_TYPE, endpoint_name)
    except ResourceNotFoundError:
        pass


# Azure Monitor įspėjimų nutildymas
def silence_rule_name(vm_name: str) -> str:
    return f"spotphoenix-silence-{vm_name}"


def rule_id(rg: str, rule: str) -> str:
    return resource_id(rg, f"Microsoft.AlertsManagement/actionRules/{rule}")


def create_silence_rule(rg: str, vm_name: str, minutes: int) -> None:
    start = datetime.now(timezone.utc)
    fmt = "%Y-%m-%dT%H:%M:%S"
    body = {
        "location": "Global",
        "properties": {
            "scopes": [resource_id(rg, f"Microsoft.Compute/virtualMachines/{vm_name}")],
            "actions": [{"actionType": "RemoveAllActionGroups"}],
            "schedule": {
                "effectiveFrom": start.strftime(fmt),
                "effectiveUntil": (start + timedelta(minutes=minutes)).strftime(fmt),
                "timeZone": "UTC",
            },
            "enabled": True,
            "description": f"SpotPhoenix: įspėjimų nutildymas atkuriant {vm_name}",
        },
    }
    resources().resources.begin_create_or_update_by_id(
        rule_id(rg, silence_rule_name(vm_name)), ALERT_RULE_API, body).result()


def delete_silence_rule(rg: str, rule: str) -> None:
    delete(resources().resources.begin_delete_by_id, rule_id(rg, rule), api_version=ALERT_RULE_API)


# Tinklo funkcijos
def ensure_network(region: str) -> str:
    cfg = settings.get().vm
    rg, prefix = cfg.resource_group, cfg.name
    vnet_name = f"{prefix}-vnet-{region}"
    try:
        return net().virtual_networks.get(rg, vnet_name).subnets[0].id
    except ResourceNotFoundError:
        pass

    rules = [{
        "name": f"allow-tcp-{port}", "protocol": "Tcp", "access": "Allow", "direction": "Inbound",
        "priority": 1000 + i, "source_address_prefix": "*", "source_port_range": "*",
        "destination_address_prefix": "*", "destination_port_range": str(port),
    } 

    for i, port in enumerate(cfg.open_ports)]
    nsg = net().network_security_groups.begin_create_or_update(
        rg, f"{prefix}-nsg-{region}", {"location": region, "security_rules": rules}).result()

    vnet = net().virtual_networks.begin_create_or_update(rg, vnet_name, {
        "location": region,
        "address_space": {"address_prefixes": ["10.20.0.0/16"]},
        "subnets": [{"name": "default", "address_prefix": "10.20.0.0/24",
                     "network_security_group": {"id": nsg.id}}],
    }).result()
    return vnet.subnets[0].id


def create_nic(vm_name: str, region: str, subnet_id: str) -> tuple[str, str]:
    rg = rgroup()
    pip = net().public_ip_addresses.begin_create_or_update(rg, f"{vm_name}-pip", {
        "location": region,
        "sku": {"name": "Standard"},
        "public_ip_allocation_method": "Static", # Statinis IP, kad nesikeistų sustabdžius VM 
        "dns_settings": {"domain_name_label": dns_label(vm_name)},
    }).result()
    nic = net().network_interfaces.begin_create_or_update(rg, f"{vm_name}-nic", {
        "location": region,
        "ip_configurations": [{"name": "ipconfig1", "subnet": {"id": subnet_id},
                               "public_ip_address": {"id": pip.id}}],
    }).result()
    return nic.id, pip.dns_settings.fqdn


# VM kūrimas
def create_vm(name: str, region: str, nic_id: str, tags: dict, *,
              custom_data: str | None = None, os_disk_id: str | None = None,
              security_profile: dict | None = None):
    cfg = settings.get().vm
    body = {
        "location": region,
        "tags": tags,
        "priority": "Spot",
        "eviction_policy": "Deallocate",
        "billing_profile": {"max_price": -1}, # VM bus išjungiama tik dėl resursų trūkumo, ne dėl kainos
        "hardware_profile": {"vm_size": cfg.size},
        "network_profile": {"network_interfaces": [{"id": nic_id}]},
    }
    if os_disk_id:  # VM atkūrimui
        body["storage_profile"] = {"os_disk": {
            "os_type": "Linux", "create_option": "Attach", "managed_disk": {"id": os_disk_id}}}
    else:           # Pirmosios VM diegimui
        body["storage_profile"] = {
            "image_reference": dict(cfg.image),
            "os_disk": {"name": f"{name}-osdisk", "create_option": "FromImage",
                        "disk_size_gb": cfg.os_disk_size_gb, "delete_option": "Delete",
                        "managed_disk": {"storage_account_type": cfg.os_disk_type}},
        }
        body["os_profile"] = {
            "computer_name": name,
            "admin_username": cfg.admin_username,
            "custom_data": custom_data,
            "linux_configuration": {
                "disable_password_authentication": True,
                "ssh": {"public_keys": [{
                    "path": f"/home/{cfg.admin_username}/.ssh/authorized_keys",
                    "key_data": cfg.ssh_public_key,
                }]},
            },
        }
    if security_profile: # Naujos VM saugos nustatymai turi sutapti su perkelto disko nustatymais
        body["security_profile"] = security_profile
    return compute().virtual_machines.begin_create_or_update(cfg.resource_group, name, body).result()

# VM ir jos išteklių ištrinimui
def delete_vm(rg: str, name: str, snapshots: list[str] = ()) -> None:
    for s in snapshots:
        delete_snapshot(rg, s)
    if not delete(compute().virtual_machines.begin_delete, rg, name, attempts=3):
        return
    # Kai nepavyksta sukurti VM, Azure jo NIC laiko rezervuotu apie 180 s, todėl bandome atlikti 8 kartus su 30 sekundžiu pertrauka tarp bandymų 
    delete(net().network_interfaces.begin_delete, rg, f"{name}-nic", attempts=8)
    delete(net().public_ip_addresses.begin_delete, rg, f"{name}-pip")
    delete(compute().disks.begin_delete, rg, f"{name}-osdisk")


# Diskų ir jų momentinių kopijų funkcijos
def get_disk(disk_id: str):
    parts = disk_id.split("/")
    return compute().disks.get(parts[4], parts[-1])


def _snapshot(name: str, region: str, source_id: str, option: str):
    return compute().snapshots.begin_create_or_update(rgroup(), name, {
        "location": region,
        "incremental": True,
        "creation_data": {"create_option": option, "source_resource_id": source_id},
    }).result()


def snapshot_disk(disk, name: str):
    return _snapshot(name, disk.location, disk.id, "Copy")


def copy_snapshot(source, region: str, name: str, timeout: float):
    started = time.monotonic()
    snap = _snapshot(name, region, source.id, "CopyStart")
    while (snap.completion_percent or 0) < 100:
        if time.monotonic() - started > timeout:
            raise TimeoutError(f"Kopijos perkėlimas į {region} neužbaigtas per {timeout:.0f} s")
        time.sleep(15)
        snap = compute().snapshots.get(rgroup(), name)
    log.info("Disko kopija perkelta į %s per %.0f s", region, time.monotonic() - started)
    return snap


def disk_from_snapshot(name: str, region: str, snapshot, source_disk):
    body = {
        "location": region,
        "sku": {"name": source_disk.sku.name},
        "creation_data": {"create_option": "Copy", "source_resource_id": snapshot.id},
    }
    # Perkeliama ir disko karta, kad veiktų jei naudojama Gen2 (Nenurodžius, Azure automatiškai priskiria V1) 
    if source_disk.hyper_v_generation: 
        body["hyper_v_generation"] = source_disk.hyper_v_generation
    if source_disk.security_profile:
        body["security_profile"] = source_disk.security_profile.as_dict()
    return compute().disks.begin_create_or_update(rgroup(), name, body).result()


def delete_snapshot(rg: str, name: str) -> None:
    delete(compute().snapshots.begin_delete, rg, name)
