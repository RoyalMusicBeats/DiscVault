"""Shared state for the fake optical drive used by the test environment.

Discs are image files in DISCS_DIR; state.json records the disc properties and which
disc is inserted. /dev/sr0 (DEVICE) is a symlink to the inserted disc's image file.
"""
import contextlib
import fcntl
import json
import os
import re
from pathlib import Path

DISCS = Path(os.environ.get("DISCS_DIR", "/discs"))
DEVICE = os.environ.get("DISC_DEVICE", "/dev/sr0")
STATE = DISCS / "state.json"
MB = 1024 * 1024
NAME = re.compile(r"disc-[0-9]+")


@contextlib.contextmanager
def locked():
    DISCS.mkdir(parents=True, exist_ok=True)
    with open(DISCS / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(STATE.read_text()) if STATE.exists() else {"discs": {}, "inserted": None}
        yield state
        STATE.write_text(json.dumps(state, indent=1))
        sync_device(state)


def image(name):
    return DISCS / f"{name}.img"


def sync_device(state):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(DEVICE)
    if state["inserted"]:
        os.symlink(image(state["inserted"]), DEVICE)


def used(name):
    path = image(name)
    return path.stat().st_size if path.exists() else 0


def create_disc(state, kind, capacity_mb):
    if kind not in ("BD-R", "BD-RE") or not 40 <= capacity_mb <= 2048:
        raise ValueError("Choose BD-R or BD-RE and a capacity of 40-2048 MB.")
    number = 1 + max([int(name.split("-")[1]) for name in state["discs"]] or [0])
    name = f"disc-{number}"
    state["discs"][name] = {"type": kind, "capacity": capacity_mb * MB}
    image(name).write_bytes(b"")
    return name


def seed(state):
    if state["discs"]:
        return
    for kind, size in (("BD-R", 64),) * 4 + (("BD-RE", 64),) * 2 + (("BD-R", 128),) * 2:
        create_disc(state, kind, size)
    state["inserted"] = "disc-1"
