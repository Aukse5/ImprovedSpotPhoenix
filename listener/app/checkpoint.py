import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone

log = logging.getLogger(__name__)

PARTIAL_SUFFIX = ".partial"

# Grąžina proceso pavadinimą ir proceso, kuris jį paleido, numerį
def stat(pid: int) -> tuple[str, int]:
    with open(f"/proc/{pid}/stat") as f:
        data = f.read()
    l, r = data.find("("), data.rfind(")")
    comm = data[l + 1:r]
    ppid = int(data[r + 2:].split()[1])
    return comm, ppid

# Grąžina komandą, kuria paleistas procesas
def cmdline(pid: int) -> list[str]:
    with open(f"/proc/{pid}/cmdline", "rb") as f:
        return [a.decode(errors="replace") for a in f.read().split(b"\0") if a]


# Grąžina proceso grupę, pagal kurią atskiriami Listener procesai
def cgroup(pid) -> str:
    with open(f"/proc/{pid}/cgroup") as f:
        return f.read()

# Paverčia proceso pavadinimą tinkamu katalogo pavadinimu
def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)

# Įrašo katalogo pakeitimus į diską, kad jie nedingtų išjungus VM
def fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

class Checkpointer:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = cfg.checkpoint_root
        self.snapshots = os.path.join(self.root, "snapshots") 
        self.current = os.path.join(self.root, "current") 
        self.lock = threading.Lock() 
        self.own_cgroup = cgroup("self")
        os.makedirs(self.snapshots, exist_ok=True)
        self.remove_partials() 

    # Randa proesus pagal pavadinimą ir grąžina tik jų medžių šaknis
    def find_root_pids(self, name: str) -> list[int]:
        matches: dict[int, int] = {}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            try:
                comm, ppid = stat(pid)
                argv = cmdline(pid)
                if comm != name and not any(os.path.basename(a) == name for a in argv):
                    continue
                if cgroup(pid) == self.own_cgroup: # Praleidžiami pačio Listener procesai
                    continue 
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue 
            matches[pid] = ppid
        return sorted(pid for pid, ppid in matches.items() if ppid not in matches)

    # Kontrolinių taškų kūrimas (periodinių ir galutinio)
    def dump(self, leave_running: bool = True, timeout: float | None = None) -> bool:
        if not self.cfg.checkpoint_processes:
            return False

        started = time.monotonic()
        lock_timeout = -1 if timeout is None else max(timeout, 0)
        if not self.lock.acquire(timeout=lock_timeout):
            log.warning("Kitas kontrolinis taškas dar kuriamas, šis praleidžiamas")
            return False

        partial = None
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            partial = os.path.join(self.snapshots, stamp + PARTIAL_SUFFIX) # Laikinas katalogas
            os.makedirs(partial)
            meta = {
                "created": datetime.now(timezone.utc).isoformat(),
                "final": not leave_running,
                "processes": [],
            }

            for name in self.cfg.checkpoint_processes:
                for pid in self.find_root_pids(name):
                    images = os.path.join(partial, f"{safe(name)}-{pid}")
                    os.makedirs(images)
                    args = ["dump", "-t", str(pid), "-D", images, "-o", "dump.log", *self.cfg.criu_dump_args]
                    if leave_running:
                        args.append("--leave-running")

                    remaining = None
                    if timeout is not None:
                        remaining = timeout - (time.monotonic() - started)
                        if remaining <= 0:
                            raise TimeoutError("Baigėsi kontrolinio taško laikas")

                    self.criu(args, remaining)
                    meta["processes"].append(
                        {"name": name, "pid": pid, "dir": os.path.basename(images)}
                    )

            if not meta["processes"]:
                log.info("Stebimų procesų nerasta, kontrolinis taškas nekuriamas")
                shutil.rmtree(partial, ignore_errors=True)
                return False

            with open(os.path.join(partial, "meta.json"), "w") as f:
                json.dump(meta, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.sync() # Buferyje esantys duomenys įrašomi į diską

            final = partial[: -len(PARTIAL_SUFFIX)]
            os.rename(partial, final) # Taškas laikomas sėkmingu tik po pervadinimo
            self.switch_current(final)
            self.prune()

            log.info("Kontrolinis taškas sukurtas (%s, %.1f s, procesų: %d)",
                     "galutinis" if not leave_running else "periodinis",
                     time.monotonic() - started, len(meta["processes"]))
            return True

        except Exception as e:
            log.error("Kontrolinio taško sukurti nepavyko: %s", e)
            if partial:
                shutil.rmtree(partial, ignore_errors=True)
            return False
        finally:
            self.lock.release()

    # Procesų atkūrimas iš paskutinio sėkmingo kontrolinio taško
    def restore_latest(self) -> dict:
        if not os.path.exists(self.current):
            log.warning("Kontrolinių taškų nėra, nėra ką atkurti")
            return {"status": "no_checkpoint", "processes": []}

        snapshot = os.path.realpath(self.current)
        with open(os.path.join(snapshot, "meta.json")) as f:
            meta = json.load(f)

        results = []
        for p in meta["processes"]:
            images = os.path.join(snapshot, p["dir"])
            try:
                self.criu(["restore", "-D", images, "-o", "restore.log",
                            "--restore-detached", *self.cfg.criu_restore_args], timeout=120)
                results.append({"name": p["name"], "pid": p["pid"], "ok": True})
                log.info("Procesas %s (PID %s) atkurtas", p["name"], p["pid"])
            except Exception as e:
                results.append({"name": p["name"], "pid": p["pid"], "ok": False, "error": str(e)})
                log.error("Proceso %s atkurti nepavyko: %s", p["name"], e)

        ok = sum(r["ok"] for r in results)
        status = "restored" if ok == len(results) else ("partial" if ok else "failed")
        return {
            "status": status,
            "snapshot": os.path.basename(snapshot),
            "created": meta["created"],
            "final": meta["final"],
            "processes": results,
        }

    # CRIU vykdomas VM (PID 1) vardų erdvėse, kad procesas būtų atkurtas toje pačioje failų sistemoje ir cgroup, kurioje veikė
    HOST_NSENTER = [
        "nsenter", "--target", "1", "--mount", "--uts", "--ipc", "--net", "--pid", "--cgroup", "--",
    ]

    # Paleidžia CRIU komandą (dump arba restore)
    def criu(self, args: list[str], timeout: float | None) -> None:
        cmd = self.HOST_NSENTER + [self.cfg.criu_bin, *args]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            detail = res.stderr.strip() or self.log_tail(args)
            raise RuntimeError(f"criu {args[0]} grąžino {res.returncode}: {detail}")

    @staticmethod
    def log_tail(args: list[str], lines: int = 5) -> str: # Grąžina paskutinės klaidas iš CRIU žurnalo
        try:
            directory = args[args.index("-D") + 1]
            log_name = args[args.index("-o") + 1]
            with open(os.path.join(directory, log_name), errors="replace") as f:
                errors = [l.strip() for l in f if "Error" in l]
            return " | ".join(errors[-lines:]) or "(žurnale klaidų nerasta)"
        except Exception:
            return "(CRIU žurnalo nuskaityti nepavyko)"

   # Pakeičia current nuorodą į nauja kontrolinį tašką     
    def switch_current(self, target: str) -> None:
        tmp = self.current + ".tmp"
        if os.path.lexists(tmp):
            os.remove(tmp)
        os.symlink(target, tmp)
        os.replace(tmp, self.current)  
        fsync_dir(self.root)

    # Ištrina senus kontrolinius taškus
    def prune(self) -> None:
        keep_target = os.path.realpath(self.current)
        done = sorted(d for d in os.listdir(self.snapshots) if not d.endswith(PARTIAL_SUFFIX))
        for d in done[: -self.cfg.keep_snapshots]:
            path = os.path.join(self.snapshots, d)
            if path != keep_target:
                shutil.rmtree(path, ignore_errors=True)

    # Ištrina nebaigtus taškus, likusius po priverstinio išjungimo
    def remove_partials(self) -> None:
        for d in os.listdir(self.snapshots):
            if d.endswith(PARTIAL_SUFFIX):
                shutil.rmtree(os.path.join(self.snapshots, d), ignore_errors=True)
