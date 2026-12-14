from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import base64
import hashlib
import hmac
import io
from http.client import HTTPException
import json
import lzma
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

SOURCE = Path(os.environ.get("SOURCE_DIR", "/data"))
WORK = Path(os.environ.get("WORK_DIR", "/temp"))
CONFIG = Path(os.environ.get("CONFIG_DIR", "/config"))
RECOVERY_DIR = Path(os.environ.get("RECOVERY_DIR", "/recovery"))
DEVICE = os.environ.get("DISC_DEVICE", "/dev/sr0")
PORT = int(os.environ.get("PORT", "3000"))
PAGE = Path(__file__).with_name("index.html").read_bytes()
FAVICON = Path(__file__).with_name("favicon.ico").read_bytes()
CAPACITIES = {"25": 25_000_000_000, "50": 50_000_000_000, "100": 100_000_000_000}
COMPRESSION_LEVELS = tuple(str(level) for level in range(10)) + ("9e",)
DEFAULT_COMPRESSION_LEVEL = "9e"
ENCRYPTION_ALGORITHMS = ("AES128", "AES192", "AES256")
DEFAULT_ENCRYPTION_ALGORITHM = "AES256"
BURN_HEADROOM = 1024 * 1024
ISO_OVERHEAD_RESERVE = 32 * 1024 * 1024
TELEGRAM_EVENTS = ("backup_complete", "backup_failed", "recovery_complete", "recovery_failed",
                   "backup_disc_needed", "recovery_disc_needed")
lock = threading.RLock()
settings_lock = threading.RLock()
CHAIN_PASSWORD_ITERATIONS = 600_000
disc_ready = threading.Event()
cancel_requested = threading.Event()
REMINDER_INTERVAL = 15 * 60
state = {"running": False, "phase": "Idle", "message": "Ready to create a backup.",
         "discs_written": 0, "discs_total": None, "disc_capacity": None,
         "backup_set_id": None, "current_disc": None, "waiting_for_disc": False,
         "job_type": None, "recovery_path": None, "notification_status": "off",
         "notification_message": "", "history_error": "", "drive_warning": "",
         "cancel_requested": False, "phase_started": time.time(),
         "progress_done": None, "progress_total": None, "job_log": []}


def default_set_id():
    today = date.today()
    return f"{today.day}-{today.month}-{today.year}"


def disc_volume_label(set_id, number, total):
    return f"{set_id}_D{number:06d}T{total:06d}"


def update(**changes):
    with lock:
        if "phase" in changes and changes["phase"] != state["phase"]:
            state.update(phase_started=time.time(), progress_done=None, progress_total=None)
        if state["running"] and ("phase" in changes or "message" in changes):
            entry = {"time": history_time(), "phase": changes.get("phase", state["phase"]),
                     "message": changes.get("message", state["message"])}
            state["job_log"] = (state["job_log"] + [entry])[-500:]
        state.update(changes)


class JobCancelled(Exception):
    pass


def check_cancelled():
    if cancel_requested.is_set():
        raise JobCancelled()


@contextmanager
def history_database():
    connection = None
    try:
        connection = sqlite3.connect(CONFIG / "backup-history.sqlite3", timeout=10)
        os.chmod(CONFIG / "backup-history.sqlite3", 0o600)
        with connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS backups ("
                "id INTEGER PRIMARY KEY, set_id TEXT NOT NULL, started_at TEXT NOT NULL, "
                "finished_at TEXT, discs_total INTEGER, discs_verified INTEGER NOT NULL, "
                "outcome TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS catalog ("
                "backup_id INTEGER NOT NULL, archive_hash TEXT NOT NULL, path BLOB NOT NULL, "
                "kind TEXT NOT NULL, PRIMARY KEY (backup_id, path))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS incremental_snapshots ("
                "backup_id INTEGER PRIMARY KEY, snapshot BLOB NOT NULL, chain TEXT NOT NULL, "
                "salt BLOB NOT NULL, passcheck BLOB NOT NULL, hashes TEXT NOT NULL)"
            )
            yield connection
    except (OSError, sqlite3.Error) as exc:
        raise RuntimeError("Could not access backup history. Check the config directory and database.") from exc
    finally:
        if connection is not None:
            connection.close()


def history_time():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def interrupt_running_backups():
    with history_database() as db:
        db.execute("UPDATE backups SET outcome = 'Interrupted', finished_at = ? WHERE outcome = 'Running'",
                   (history_time(),))


def start_backup_history(set_id):
    with history_database() as db:
        cursor = db.execute(
            "INSERT INTO backups (set_id, started_at, discs_verified, outcome) VALUES (?, ?, 0, 'Running')",
            (set_id, history_time()),
        )
        return cursor.lastrowid


def update_backup_history(history_id, total, verified, outcome="Running"):
    with history_database() as db:
        cursor = db.execute(
            "UPDATE backups SET discs_total = ?, discs_verified = ?, outcome = ?, finished_at = ? WHERE id = ?",
            (total, verified, outcome, history_time() if outcome != "Running" else None, history_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Could not update backup history: the backup record is missing.")


def list_backup_history():
    with history_database() as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT b.id, b.set_id, b.started_at, b.finished_at, b.discs_total, b.discs_verified, b.outcome, "
            "(s.backup_id IS NOT NULL AND b.outcome = 'Complete') AS chain_eligible "
            "FROM backups b LEFT JOIN incremental_snapshots s ON s.backup_id = b.id ORDER BY b.id DESC"
        )]


def passphrase_check(passphrase, salt):
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, CHAIN_PASSWORD_ITERATIONS)


def load_incremental_base(backup_id, passphrase):
    if type(backup_id) is not int:
        raise ValueError("Select a completed incremental-chain backup.")
    with history_database() as db:
        row = db.execute(
            "SELECT s.snapshot, s.chain, s.salt, s.passcheck, s.hashes, b.set_id, "
            "b.discs_total, b.discs_verified FROM incremental_snapshots s "
            "JOIN backups b ON b.id = s.backup_id WHERE b.id = ? AND b.outcome = 'Complete'",
            (backup_id,),
        ).fetchone()
    if row is None:
        raise ValueError("The selected incremental base is missing or incomplete.")
    snapshot, encoded, salt, expected, encoded_hashes, set_id, total, verified = row
    if (not isinstance(snapshot, bytes) or not snapshot or not isinstance(salt, bytes) or len(salt) != 16
            or not isinstance(expected, bytes) or len(expected) != 32):
        raise RuntimeError("The saved incremental snapshot is invalid.")
    if not hmac.compare_digest(passphrase_check(passphrase, salt), expected):
        raise ValueError("The incremental base passphrase does not match.")
    try:
        chain = validate_chain(json.loads(encoded))
        hashes = json.loads(encoded_hashes)
        if not isinstance(hashes, dict) or any(
                not isinstance(name, str) or not isinstance(info, list) or len(info) != 7
                or not isinstance(info[0], str) or not re.fullmatch(r"[0-9a-f]{64}", info[0])
                or any(type(value) is not int for value in info[1:]) for name, info in hashes.items()):
            raise ValueError()
    except (ValueError, TypeError) as exc:
        raise RuntimeError("The saved incremental chain is invalid.") from exc
    if (not chain or chain[-1]["set_id"] != set_id or chain[-1]["discs"] != total
            or verified != total or chain[-1]["name"].endswith(".gpg") != bool(passphrase)):
        raise RuntimeError("The saved incremental snapshot does not match its completed backup.")
    return snapshot, chain, salt, expected, hashes


def save_incremental_snapshot(history_id, snapshot, chain, salt, passcheck, hashes, total):
    with history_database() as db:
        db.execute("INSERT INTO incremental_snapshots (backup_id, snapshot, chain, salt, passcheck, hashes) "
                   "VALUES (?, ?, ?, ?, ?, ?)",
                   (history_id, snapshot, json.dumps(chain, separators=(",", ":")), salt, passcheck,
                    json.dumps(hashes, separators=(",", ":"))))
        cursor = db.execute(
            "UPDATE backups SET discs_total = ?, discs_verified = ?, outcome = 'Complete', finished_at = ? "
            "WHERE id = ? AND outcome = 'Running'", (total, total, history_time(), history_id))
        if cursor.rowcount != 1:
            raise RuntimeError("Could not commit the incremental snapshot and backup history.")


def normalized_archive_path(name):
    while name.startswith("./"):
        name = name[2:]
    name = name.rstrip("/")
    if not name or name == ".":
        return None
    if name.startswith("/") or any(part in ("", ".", "..") for part in name.split("/")):
        raise RuntimeError("The archive contains an unsafe path.")
    return name


def reject_incremental_member(member):
    if member.type == b"D" or "GNU.dumpdir" in member.pax_headers:
        raise RuntimeError("Incremental tar archives are not supported; recovery would be incomplete.")


CHAIN_MEMBER = "../.bluray-incremental-chain"
CHAIN_NAME = "backup.incremental.tar.xz"


def validate_chain(chain):
    if not isinstance(chain, list) or len(chain) > 1000:
        raise RuntimeError("Invalid incremental backup chain.")
    ids = set()
    for item in chain:
        if (not isinstance(item, dict) or set(item) != {"set_id", "sha256", "discs", "name"}
                or not isinstance(item["set_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", item["set_id"])
                or item["set_id"] in ids
                or not isinstance(item["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
                or type(item["discs"]) is not int or not 1 <= item["discs"] <= 999999
                or item["name"] not in (CHAIN_NAME, CHAIN_NAME + ".gpg")):
            raise RuntimeError("Invalid incremental backup chain.")
        ids.add(item["set_id"])
    return chain


def source_inventory(hashes=None):
    entries = {}
    def scan(directory, prefix=""):
        with os.scandir(directory) as children:
            for child in children:
                check_cancelled()
                name = child.name
                try:
                    name.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise RuntimeError("Incremental backups do not support non-UTF-8 filenames.") from exc
                path = f"{prefix}/{name}" if prefix else name
                info = child.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    entries[path] = "directory"
                    scan(child.path, path)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    entries[path] = "file"
                    if hashes is not None:
                        fd = os.open(child.path, os.O_RDONLY | os.O_NOFOLLOW)
                        with os.fdopen(fd, "rb") as stream:
                            opened = os.fstat(stream.fileno())
                            identity = lambda value: (value.st_dev, value.st_ino, value.st_size,
                                                      value.st_mtime_ns, value.st_ctime_ns, value.st_nlink,
                                                      value.st_mode, value.st_uid, value.st_gid)
                            if identity(opened) != identity(info) or not stat.S_ISREG(opened.st_mode):
                                raise RuntimeError("Source changed during incremental backup.")
                            digest = hashlib.sha256()
                            while True:
                                check_cancelled()
                                block = stream.read(1024 * 1024)
                                if not block:
                                    break
                                digest.update(block)
                            if identity(os.fstat(stream.fileno())) != identity(opened):
                                raise RuntimeError("Source changed during incremental backup.")
                        if identity(child.stat(follow_symlinks=False)) != identity(opened):
                            raise RuntimeError("Source changed during incremental backup.")
                        hashes[path] = [digest.hexdigest(), stat.S_IMODE(opened.st_mode),
                                        opened.st_mtime_ns, opened.st_ctime_ns, opened.st_size,
                                        opened.st_uid, opened.st_gid]
                else:
                    raise RuntimeError("Incremental backups do not support links or special files: " + path)
    scan(SOURCE)
    return entries


def dumpdir_entries(value):
    if not isinstance(value, str) or not value.endswith("\0"):
        raise RuntimeError("Invalid GNU incremental directory metadata.")
    parts = value.split("\0")
    while parts and not parts[-1]:
        parts.pop()
    result = {}
    for part in parts:
        if not part or part[0] not in "DNY":
            raise RuntimeError("Unsupported GNU incremental directory rename or opcode.")
        name = part[1:]
        try:
            name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise RuntimeError("Incremental backups do not support non-UTF-8 filenames.") from exc
        if not name or name in (".", "..") or "/" in name or name in result:
            raise RuntimeError("Invalid GNU incremental directory entry.")
        result[name] = part[0]
    return result


def chain_header(set_id, predecessors):
    payload = json.dumps({"version": 1, "set_id": set_id, "predecessors": predecessors},
                         ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if len(payload) > 1024 * 1024:
        raise RuntimeError("Incremental chain metadata is too large.")
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        member = tarfile.TarInfo(CHAIN_MEMBER)
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))
    return output.getvalue()[:512 + ((len(payload) + 511) // 512) * 512]


def read_chain_header(archive, expected_set=None, expected_chain=None):
    member = archive.next()
    if member is None or member.name != CHAIN_MEMBER or not member.isfile() or member.size > 1024 * 1024:
        raise RuntimeError("Missing or invalid incremental chain metadata.")
    try:
        header = json.loads(archive.extractfile(member).read().decode("ascii"))
        if (not isinstance(header, dict) or set(header) != {"version", "set_id", "predecessors"}
                or type(header["version"]) is not int or header["version"] != 1
                or not isinstance(header["set_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", header["set_id"])):
            raise ValueError()
        chain = validate_chain(header["predecessors"])
        if header["set_id"] in {item["set_id"] for item in chain}:
            raise ValueError()
        if expected_set is not None and (header["set_id"] != expected_set or chain != expected_chain):
            raise RuntimeError("Wrong incremental base or chain metadata.")
        return header
    except (ValueError, UnicodeError, KeyError, TypeError) as exc:
        raise RuntimeError("Invalid incremental chain metadata.") from exc


def incremental_members(archive, inventory=None, codes=None):
    directories = {}
    files = set()
    while (member := archive.next()) is not None:
        check_cancelled()
        name = normalized_archive_path(member.name)
        if member.isdir():
            path = name or ""
            if path in directories or "GNU.dumpdir" not in member.pax_headers:
                raise RuntimeError("Invalid incremental directory metadata.")
            directories[path] = dumpdir_entries(member.pax_headers["GNU.dumpdir"])
        elif member.isfile() and name:
            if name in files or member.issym() or member.islnk():
                raise RuntimeError("Invalid incremental file entry.")
            files.add(name)
        else:
            raise RuntimeError("Incremental backups do not support links or special files.")
        yield member
    if "" not in directories:
        raise RuntimeError("Incremental archive has no root directory metadata.")
    expected_dirs = {""}
    expected_files = {}
    changed = set()
    for directory, entries in directories.items():
        for name, code in entries.items():
            path = f"{directory}/{name}" if directory else name
            if code == "D":
                expected_dirs.add(path)
            else:
                expected_files[path] = "file"
                if code == "Y":
                    changed.add(path)
    if set(directories) != expected_dirs or files != changed:
        raise RuntimeError("Incomplete or inconsistent incremental archive metadata.")
    if inventory is not None:
        inventory.update({path: "directory" for path in expected_dirs if path})
        inventory.update(expected_files)
    if codes is not None:
        for directory, entries in directories.items():
            for name, code in entries.items():
                if code != "D":
                    codes[f"{directory}/{name}" if directory else name] = code


@contextmanager
def open_catalog_archive(path, passphrase):
    if not passphrase:
        with tarfile.open(path, "r|xz") as archive:
            yield archive
        return
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(
            ["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase-fd", "0",
             "--decrypt", str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
        )
        try:
            process.stdin.write((passphrase + "\n").encode("utf-8"))
            process.stdin.close()
            with tarfile.open(fileobj=process.stdout, mode="r|xz") as archive:
                yield archive
            while process.stdout.read(1024 * 1024):
                check_cancelled()
            if process.wait():
                raise RuntimeError("Could not decrypt the archive for the catalog.")
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.terminate()
                process.wait()


def catalog_archive(history_id, archive_path, passphrase, archive_hash, chain=None, set_id=None,
                    source_entries=None, source_hashes=None, previous_hashes=None):
    update(phase="Cataloging", message="Indexing files from the completed archive.")
    with history_database() as db:
        db.execute("DELETE FROM catalog WHERE backup_id = ?", (history_id,))
        with open_catalog_archive(archive_path, passphrase) as archive:
            if chain is not None:
                read_chain_header(archive, set_id, chain)
                inventory = {}
                codes = {}
                for member in incremental_members(archive, inventory, codes):
                    if member.isfile():
                        digest = hashlib.sha256()
                        stream = archive.extractfile(member)
                        while True:
                            check_cancelled()
                            block = stream.read(1024 * 1024)
                            if not block:
                                break
                            digest.update(block)
                        info = source_hashes.get(normalized_archive_path(member.name))
                        try:
                            timestamp = int(Decimal(str(member.pax_headers.get("mtime", member.mtime)))
                                            * 1_000_000_000)
                        except (InvalidOperation, ValueError, OverflowError) as exc:
                            raise RuntimeError("Invalid incremental file timestamp.") from exc
                        if (info is None or digest.hexdigest() != info[0]
                                or member.mode != info[1] or timestamp != info[2]
                                or member.size != info[4] or member.uid != info[5] or member.gid != info[6]):
                            raise RuntimeError("Source changed while incremental archive was created.")
                if (inventory != source_entries
                        or any(code == "N" and previous_hashes.get(name) != source_hashes[name]
                               for name, code in codes.items())):
                    raise RuntimeError("Incremental snapshot omitted a changed or missing file.")
                final_hashes = {}
                if inventory != source_inventory(final_hashes) or final_hashes != source_hashes:
                    raise RuntimeError("Source changed during incremental backup; use a stable filesystem snapshot.")
                rows = inventory.items()
            else:
                def ordinary_rows():
                    for member in archive:
                        check_cancelled()
                        reject_incremental_member(member)
                        name = normalized_archive_path(member.name)
                        if name is not None:
                            kind = "directory" if member.isdir() else "file" if member.isfile() else "link" if member.islnk() or member.issym() else "other"
                            yield name, kind
                rows = ordinary_rows()
            for name, kind in rows:
                db.execute("INSERT OR REPLACE INTO catalog (backup_id, archive_hash, path, kind) VALUES (?, ?, ?, ?)",
                           (history_id, archive_hash, os.fsencode(name), kind))


def search_catalog(query):
    results = []
    with history_database() as db:
        rows = db.execute(
            "SELECT b.id, b.set_id, b.started_at, c.archive_hash, c.path, c.kind "
            "FROM catalog c JOIN backups b ON b.id = c.backup_id "
            "WHERE b.outcome = 'Complete' ORDER BY b.id DESC, c.path"
        )
        for backup_id, set_id, started, archive_hash, path, kind in rows:
            name = os.fsdecode(path)
            if query.casefold() not in name.casefold():
                continue
            results.append({"backup_id": backup_id, "set_id": set_id, "started_at": started,
                            "archive_hash": archive_hash, "path": name,
                            "path_id": base64.urlsafe_b64encode(path).decode("ascii"), "kind": kind})
            if len(results) > 200:
                break
    return {"results": results[:200], "truncated": len(results) > 200}


def browse_catalog(backup_id, directory):
    if type(backup_id) is not int:
        raise ValueError("Choose a completed backup to browse.")
    prefix = os.fsencode(directory.strip("/"))
    prefix = prefix + b"/" if prefix else b""
    children = {}
    with history_database() as db:
        info = db.execute("SELECT set_id, started_at FROM backups WHERE id = ? AND outcome = 'Complete'",
                          (backup_id,)).fetchone()
        if info is None:
            raise ValueError("Completed backup not found.")
        for path, archive_hash, kind in db.execute(
                "SELECT path, archive_hash, kind FROM catalog WHERE backup_id = ?", (backup_id,)):
            if not path.startswith(prefix) or path == prefix:
                continue
            name, separator, _ = path[len(prefix):].partition(b"/")
            exact = not separator
            entry = children.setdefault(name, {"path": prefix + name, "kind": "directory", "listed": False})
            if exact:
                entry.update(kind=kind, listed=True)
    entries = []
    for name, entry in sorted(children.items(), key=lambda item: (item[1]["kind"] != "directory", item[0])):
        entries.append({"name": os.fsdecode(name), "path": os.fsdecode(entry["path"]), "kind": entry["kind"],
                        "path_id": base64.urlsafe_b64encode(entry["path"]).decode("ascii") if entry["listed"] else None})
    return {"backup_id": backup_id, "set_id": info[0], "started_at": info[1],
            "directory": os.fsdecode(prefix.rstrip(b"/")), "entries": entries[:2000], "truncated": len(entries) > 2000}


def selected_catalog_paths(backup_id, path_ids):
    if (type(backup_id) is not int or not isinstance(path_ids, list) or not path_ids
            or len(path_ids) > 500 or any(not isinstance(item, str) or len(item) > 8192 for item in path_ids)):
        raise ValueError("Select up to 500 catalog entries from one backup.")
    try:
        paths = {base64.b64decode(item, altchars=b"-_", validate=True) for item in path_ids}
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError("Invalid catalog selection.") from exc
    with history_database() as db:
        entries = db.execute(
            "SELECT c.path, c.archive_hash FROM catalog c JOIN backups b ON b.id = c.backup_id "
            "WHERE b.id = ? AND b.outcome = 'Complete'", (backup_id,)
        )
        matches = {path: archive_hash for path, archive_hash in entries if path in paths}
    if set(matches) != paths or len(set(matches.values())) != 1:
        raise ValueError("Catalog selection not found in the completed backup.")
    return {os.fsdecode(path) for path in paths}, next(iter(matches.values()))


def valid_telegram_credentials(token, chat_id):
    return bool(re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token)
                and re.fullmatch(r"(?:-?[0-9]+|@[A-Za-z0-9_]+)", chat_id))


def read_telegram_settings(path):
    try:
        with path.open(encoding="utf-8") as file:
            config = json.load(file)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise RuntimeError("Could not read the saved Telegram settings.") from exc
    if (not isinstance(config, dict) or not isinstance(config.get("token"), str)
            or not isinstance(config.get("chat_id"), str) or not isinstance(config.get("enabled"), bool)
            or not isinstance(config.get("events"), dict)
            or not set(config["events"]).issubset(TELEGRAM_EVENTS)
            or not set(TELEGRAM_EVENTS[:4]).issubset(config["events"])
            or any(not isinstance(value, bool) for value in config["events"].values())
            or (config["enabled"] and not valid_telegram_credentials(config["token"], config["chat_id"]))):
        raise RuntimeError("Saved Telegram settings are invalid.")
    for event in TELEGRAM_EVENTS[4:]:
        config["events"].setdefault(event, True)
    return config


def write_private_json(path, config, prefix, error_message, exclusive=False):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=prefix, delete=False) as file:
            temporary = Path(file.name)
            json.dump(config, file)
            file.flush()
            os.fsync(file.fileno())
        if exclusive:
            os.link(temporary, path)
            temporary.unlink()
        else:
            os.replace(temporary, path)
        temporary = None
    except FileExistsError as exc:
        if exclusive:
            return False
        raise RuntimeError(error_message) from exc
    except OSError as exc:
        raise RuntimeError(error_message) from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True


def write_telegram_settings(config, exclusive=False):
    return write_private_json(
        CONFIG / "telegram-settings.json", config, ".telegram-settings-",
        "Could not save Telegram settings. Check the config directory permissions.",
        exclusive=exclusive,
    )


def load_telegram_settings():
    with settings_lock:
        try:
            config = read_telegram_settings(CONFIG / "telegram-settings.json")
        except FileNotFoundError:
            try:
                config = read_telegram_settings(WORK / "telegram-settings.json")
            except FileNotFoundError:
                token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
                chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
                return {"token": token, "chat_id": chat_id,
                        "enabled": valid_telegram_credentials(token, chat_id),
                        "events": {event: True for event in TELEGRAM_EVENTS}, "saved": False}
            if not write_telegram_settings(config, exclusive=True):
                config = read_telegram_settings(CONFIG / "telegram-settings.json")
        config["saved"] = True
        return config


def telegram_configured(config=None):
    config = load_telegram_settings() if config is None else config
    return config["enabled"] and valid_telegram_credentials(config["token"], config["chat_id"])


def save_telegram_settings(data):
    with settings_lock:
        current = load_telegram_settings()
        token = data.get("token", "")
        chat_id = data.get("chat_id")
        enabled = data.get("enabled")
        events = data.get("events")
        clear_token = data.get("clear_token", False)
        if (not isinstance(token, str) or not isinstance(chat_id, str)
                or not isinstance(enabled, bool) or not isinstance(clear_token, bool)
                or not isinstance(events, dict) or set(events) != set(TELEGRAM_EVENTS)
                or any(not isinstance(value, bool) for value in events.values())):
            raise ValueError("Invalid Telegram settings.")
        if token and clear_token:
            raise ValueError("Enter a new token or remove the saved token, not both.")
        token = "" if clear_token else token or current["token"]
        if token and not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("Invalid Telegram bot token.")
        if chat_id and not re.fullmatch(r"(?:-?[0-9]+|@[A-Za-z0-9_]+)", chat_id):
            raise ValueError("Invalid Telegram chat ID.")
        if enabled and not valid_telegram_credentials(token, chat_id):
            raise ValueError("A valid bot token and chat ID are required to enable notifications.")
        config = {"token": token, "chat_id": chat_id, "enabled": enabled, "events": events}
        write_telegram_settings(config)


def public_telegram_settings(config):
    return {"enabled": config["enabled"], "chat_id": config["chat_id"],
            "has_token": bool(config["token"]), "events": config["events"]}


def read_backup_settings(path):
    try:
        with path.open(encoding="utf-8") as file:
            config = json.load(file)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise RuntimeError("Could not read the saved backup settings.") from exc
    if not isinstance(config, dict):
        raise RuntimeError("Saved backup settings are invalid.")
    compression_level = config.get("compression_level", DEFAULT_COMPRESSION_LEVEL)
    encryption_algorithm = config.get("encryption_algorithm", DEFAULT_ENCRYPTION_ALGORITHM)
    encryption_mode = config.get("encryption_mode", "passphrase")
    if (not isinstance(config.get("passphrase"), str)
            or not isinstance(config.get("auto_eject"), bool)
            or not isinstance(compression_level, str) or compression_level not in COMPRESSION_LEVELS
            or not isinstance(encryption_algorithm, str)
            or encryption_algorithm not in ENCRYPTION_ALGORITHMS
            or not isinstance(encryption_mode, str) or encryption_mode not in ("passphrase", "openpgp")
            or any(char in config["passphrase"] for char in ("\n", "\r", "\x00"))):
        raise RuntimeError("Saved backup settings are invalid.")
    return {"passphrase": config["passphrase"], "auto_eject": config["auto_eject"],
            "compression_level": compression_level, "encryption_algorithm": encryption_algorithm,
            "requires_encryption_reconfiguration": encryption_mode == "openpgp"}


def write_backup_settings(config):
    return write_private_json(
        CONFIG / "backup-settings.json", config, ".backup-settings-",
        "Could not save backup settings. Check the config directory permissions.",
    )


def load_backup_settings():
    with settings_lock:
        try:
            config = read_backup_settings(CONFIG / "backup-settings.json")
        except FileNotFoundError:
            return {"passphrase": "", "auto_eject": True,
                    "compression_level": DEFAULT_COMPRESSION_LEVEL,
                    "encryption_algorithm": DEFAULT_ENCRYPTION_ALGORITHM,
                    "requires_encryption_reconfiguration": False, "saved": False}
        config["saved"] = True
        return config


def save_backup_settings(data):
    with settings_lock:
        current = load_backup_settings()
        passphrase = data.get("passphrase")
        clear_passphrase = data.get("clear_passphrase")
        auto_eject = data.get("auto_eject")
        compression_level = data.get("compression_level", current["compression_level"])
        encryption_algorithm = data.get("encryption_algorithm", current["encryption_algorithm"])
        if (not isinstance(passphrase, str) or not isinstance(clear_passphrase, bool)
                or not isinstance(auto_eject, bool)
                or not isinstance(compression_level, str) or compression_level not in COMPRESSION_LEVELS
                or not isinstance(encryption_algorithm, str)
                or encryption_algorithm not in ENCRYPTION_ALGORITHMS
                or data.get("encryption_mode", "passphrase") != "passphrase"
                or (current["requires_encryption_reconfiguration"]
                    and data.get("confirm_encryption_change") is not True)
                or any(char in passphrase for char in ("\n", "\r", "\x00"))):
            raise ValueError("Invalid backup settings.")
        if passphrase and clear_passphrase:
            raise ValueError("Enter a new passphrase or remove the saved passphrase, not both.")
        passphrase = "" if clear_passphrase else passphrase or current["passphrase"]
        write_backup_settings({"passphrase": passphrase, "auto_eject": auto_eject,
                               "compression_level": compression_level,
                               "encryption_algorithm": encryption_algorithm})


def public_backup_settings(config):
    return {"auto_eject": config["auto_eject"], "has_passphrase": bool(config["passphrase"]),
            "compression_level": config["compression_level"],
            "encryption_algorithm": config["encryption_algorithm"],
            "requires_encryption_reconfiguration": config["requires_encryption_reconfiguration"]}


def xz_compression_command(compression_level):
    if not isinstance(compression_level, str) or compression_level not in COMPRESSION_LEVELS:
        raise ValueError("Invalid xz compression level.")
    return ["xz", f"-{compression_level}", "--threads=1", "--stdout"]


def gpg_symmetric_encryption_command(encryption_algorithm):
    if not isinstance(encryption_algorithm, str) or encryption_algorithm not in ENCRYPTION_ALGORITHMS:
        raise ValueError("Invalid encryption algorithm.")
    return [
        "gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
        "--passphrase-fd", "3", "--symmetric", "--cipher-algo", encryption_algorithm,
        "--compress-algo", "none", "--output", "-",
    ]


def send_telegram_message(config, text):
    if not valid_telegram_credentials(config["token"], config["chat_id"]):
        raise RuntimeError("Telegram is not configured correctly. Save a valid bot token and chat ID.")
    token = config["token"]
    chat_id = config["chat_id"]
    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=10) as response:
            result = json.loads(response.read(65537))
    except HTTPError as exc:
        code = exc.code
        exc.close()
        raise RuntimeError(f"Telegram returned HTTP {code}.") from None
    except (URLError, OSError, HTTPException):
        raise RuntimeError("Could not reach Telegram; check network access and configuration.") from None
    except (ValueError, UnicodeError):
        raise RuntimeError("Telegram returned an invalid response.") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("Telegram rejected the notification; check the bot token and chat ID.")


def send_telegram_notification(job_type, outcome, config=None):
    config = load_telegram_settings() if config is None else config
    if not telegram_configured(config):
        raise RuntimeError("Telegram is not configured correctly.")
    send_telegram_message(config, f"Blu-ray Backup: {job_type} {outcome}.")


def finish_job(job_type, notify):
    if notify:
        with lock:
            outcome = state["phase"]
        if outcome in ("Complete", "Failed"):
            try:
                config = load_telegram_settings()
                event = f"{job_type}_{outcome.lower()}"
                if not config["enabled"] or not config["events"][event]:
                    update(notification_status="off", notification_message="Telegram notification disabled for this event.")
                else:
                    update(notification_status="sending", notification_message="Sending Telegram notification.")
                    send_telegram_notification(job_type, "completed" if outcome == "Complete" else "failed", config)
                    update(notification_status="sent", notification_message="Telegram notification sent.")
            except RuntimeError as exc:
                text = f"Telegram notification failed: {exc}"
                print(text, file=sys.stderr, flush=True)
                update(notification_status="failed", notification_message=text)
        elif outcome == "Cancelled":
            update(notification_status="off", notification_message="Job cancelled; no completion notification sent.")
        else:
            update(notification_status="failed", notification_message="Telegram notification not sent: job ended unexpectedly.")
    update(running=False, waiting_for_disc=False)


def run(args):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed:\n{result.stdout[-4000:]}")
    return result.stdout


def check_device():
    if not re.fullmatch(r"/dev/sr[0-9]+", DEVICE):
        raise RuntimeError("The configured device must be a Linux optical drive (/dev/srN).")
    try:
        info = os.stat(DEVICE)
    except OSError as exc:
        raise RuntimeError(f"Cannot access optical drive {DEVICE}: {exc}") from exc
    if not stat.S_ISBLK(info.st_mode) or os.major(info.st_rdev) != 11:
        raise RuntimeError(f"{DEVICE} is not a Linux optical drive.")


overwrite_ok = False


def media_space(output, allow_overwrite=None):
    if not re.search(r"Media current\s*:\s*BD-(?:R|RE)\b", output, re.I):
        raise RuntimeError("A writable Blu-ray disc is required.\n" + output[-2000:])
    if not re.search(r"Media status\s*:\s*is blank\b", output, re.I):
        # Only rewritable BD-RE media may be overwritten, and only for a confirmed backup.
        if not (overwrite_ok if allow_overwrite is None else allow_overwrite) \
                or not re.search(r"Media current\s*:\s*BD-RE\b", output, re.I):
            raise RuntimeError("The disc is not reported as blank; refusing to write.\n" + output[-2000:])
        if allow_overwrite is None:
            update(drive_warning="Warning: the BD-RE in the drive contains data, which is being overwritten.")
    match = re.search(r"Media space\s*:\s*(\d+)\s*s\b", output, re.I)
    if not match:
        raise RuntimeError("Could not determine the available disc capacity.\n" + output[-2000:])
    return int(match.group(1)) * 2048


def read_disc_info():
    check_device()
    output = run(["xorriso", "-outdev", DEVICE, "-toc", "-tell_media_space"])
    available = media_space(output, allow_overwrite=True)
    media = re.search(r"Media current\s*:\s*(.+)", output, re.I)
    if not media:
        raise RuntimeError("Could not identify the Blu-ray media.")
    overwrite = not re.search(r"Media status\s*:\s*is blank\b", output, re.I)
    return {"available_bytes": available, "media": media.group(1).strip(), "overwrite": overwrite}


def create_archive(destination, passphrase, snapshot=None, chain=None, set_id=None,
                   compression_level=DEFAULT_COMPRESSION_LEVEL,
                   encryption_algorithm=DEFAULT_ENCRYPTION_ALGORITHM):
    use_passphrase = bool(passphrase)
    # Keep intermediate plaintext out of the work directory when encryption is enabled.
    commands = [
        ["tar", "--create", "--file=-", "--acls", "--xattrs", "--numeric-owner", "-C", str(SOURCE), "."],
        xz_compression_command(compression_level),
    ]
    if snapshot is not None:
        commands[0][1:1] = ["--format=pax", f"--listed-incremental={snapshot}"]
    if use_passphrase:
        commands.append(gpg_symmetric_encryption_command(encryption_algorithm))
    processes = []
    with tempfile.TemporaryFile() as errors, open(destination, "wb") as output:
        read_fd = write_fd = None
        try:
            if use_passphrase:
                read_fd, write_fd = os.pipe()
            previous = None
            for index, command in enumerate(commands):
                last = index == len(commands) - 1
                # gpg reads the passphrase through a separate inherited descriptor.
                if last and use_passphrase:
                    command[command.index("3")] = str(read_fd)
                proc = subprocess.Popen(
                    command, stdin=(subprocess.PIPE if snapshot is not None and index == 1
                                    else previous.stdout if previous else subprocess.DEVNULL),
                    stdout=output if last else subprocess.PIPE, stderr=errors,
                    pass_fds=(read_fd,) if last and use_passphrase else (),
                )
                processes.append(proc)
                if previous and not (snapshot is not None and index == 1):
                    previous.stdout.close()
                previous = proc
            if use_passphrase:
                os.close(read_fd)
                read_fd = None
                with os.fdopen(write_fd, "wb") as secret:
                    write_fd = None
                    secret.write(passphrase.encode("utf-8") + b"\n")
            if snapshot is not None:
                with processes[1].stdin as compressed_input, processes[0].stdout as tar_output:
                    compressed_input.write(chain_header(set_id, chain))
                    while True:
                        check_cancelled()
                        block = tar_output.read(1024 * 1024)
                        if not block:
                            break
                        compressed_input.write(block)
            statuses = []
            for proc in processes:
                while True:
                    check_cancelled()
                    try:
                        statuses.append(proc.wait(timeout=0.25))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            if any(statuses):
                errors.seek(0)
                details = errors.read().decode("utf-8", "replace")[-4000:]
                raise RuntimeError(f"Archive creation failed (exit codes {statuses}):\n{details}")
        finally:
            if read_fd is not None:
                os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait()


def digest_file(path, length=None, progress=False, cancellable=False):
    digest = hashlib.sha256()
    total = length if length is not None else os.stat(path).st_size
    done = 0
    with open(path, "rb", buffering=0) as stream:
        while length is None or length > 0:
            if cancellable:
                check_cancelled()
            block = stream.read(min(1024 * 1024, length) if length is not None else 1024 * 1024)
            if not block:
                if length:
                    raise RuntimeError("Disc verification failed: unexpected end of data.")
                break
            digest.update(block)
            done += len(block)
            if progress:
                update(progress_done=done, progress_total=total)
            if length is not None:
                length -= len(block)
    return digest.hexdigest()


def source_size():
    if not SOURCE.is_dir():
        raise RuntimeError(f"Source directory {SOURCE} is not available.")

    def raise_error(error):
        raise error

    total = 0
    for root, dirs, files in os.walk(SOURCE, onerror=raise_error, followlinks=False):
        for name in dirs + files:
            info = os.lstat(os.path.join(root, name))
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def preflight(job_type, capacity=None):
    result = {"work_free_bytes": None, "work_error": "", "drive_ready": False,
              "drive_error": "", "source_bytes": None, "source_error": "",
              "estimated_work_bytes": None}
    try:
        if not WORK.is_dir():
            raise RuntimeError(f"Work directory {WORK} is not available.")
        result["work_free_bytes"] = shutil.disk_usage(WORK).free
    except (OSError, RuntimeError) as exc:
        result["work_error"] = f"Could not check work space: {exc}"
    if job_type == "backup":
        try:
            result["source_bytes"] = source_size()
        except (OSError, RuntimeError) as exc:
            result["source_error"] = f"Could not measure source data: {exc}"
    with lock:
        if state["running"]:
            raise RuntimeError("The drive is in use by a backup or recovery.")
        try:
            if job_type == "backup":
                disc = read_disc_info()
                available = disc["available_bytes"]
                if min(CAPACITIES[capacity], available - BURN_HEADROOM) <= ISO_OVERHEAD_RESERVE:
                    raise RuntimeError("The selected capacity or blank disc is too small for image overhead.")
            else:
                check_device()
                run(["xorriso", "-indev", DEVICE, "-toc"])
            result["drive_ready"] = True
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            result["drive_error"] = f"Drive check failed: {exc}"
    if job_type == "backup" and result["source_bytes"] is not None:
        part_limit = min(CAPACITIES[capacity], available) if result["drive_ready"] else CAPACITIES[capacity]
        result["estimated_work_bytes"] = (
            result["source_bytes"] + 2 * min(result["source_bytes"] + ISO_OVERHEAD_RESERVE, part_limit)
        )
    return result


def remind_disc(job_type, number, total, set_id):
    try:
        config = load_telegram_settings()
        if config["enabled"] and config["events"][f"{job_type}_disc_needed"]:
            send_telegram_message(config, f"Blu-ray Backup: {job_type} needs disc {number} of {total}"
                                  + (f" for set {set_id}." if set_id else "."))
    except RuntimeError as exc:
        text = f"Disc reminder failed: {exc}"
        print(text, file=sys.stderr, flush=True)
        update(notification_status="failed", notification_message=text)


def wait_for_disc_signal(job_type, number, total, set_id):
    check_cancelled()
    remind_disc(job_type, number, total, set_id)
    while not disc_ready.wait(REMINDER_INTERVAL):
        check_cancelled()
        remind_disc(job_type, number, total, set_id)
    check_cancelled()


def wait_for_disc(number, total, image_size, reason=""):
    while True:
        with lock:
            check_cancelled()
            disc_ready.clear()
            state.update(
                waiting_for_disc=True,
                message=(f"{reason}\n" if reason else "") +
                        f"Insert blank disc {number} of {total}, then select Continue.",
            )
            set_id = state["backup_set_id"]
        update(phase="Waiting for disc", message=state["message"])
        wait_for_disc_signal("backup", number, total, set_id)
        try:
            check_device()
            available = media_space(run(["xorriso", "-outdev", DEVICE, "-toc", "-tell_media_space"]))
            if image_size + BURN_HEADROOM > available:
                raise RuntimeError(f"This disc has {available:,} bytes available; "
                                   f"at least {image_size + BURN_HEADROOM:,} bytes are required.")
            return
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            reason = str(exc)


def backup(capacity, passphrase, set_id=None, notify=False, history_id=None, auto_eject=False,
           incremental_mode="full", base_id=None, compression_level=DEFAULT_COMPRESSION_LEVEL,
           encryption_algorithm=DEFAULT_ENCRYPTION_ALGORITHM):
    global overwrite_ok
    set_id = set_id or default_set_id()
    overwrite_ok = True
    try:
        if not SOURCE.is_dir():
            raise RuntimeError(f"Source directory {SOURCE} is not available.")
        if not WORK.is_dir():
            raise RuntimeError(f"Work directory {WORK} is not available.")
        check_cancelled()
        check_device()
        update(phase="Checking disc", message="Checking that the Blu-ray disc is blank and writable.")
        available = media_space(run(["xorriso", "-outdev", DEVICE, "-toc", "-tell_media_space"]))
        chunk_size = min(CAPACITIES[capacity], available - BURN_HEADROOM) - ISO_OVERHEAD_RESERVE
        if chunk_size <= 0:
            raise RuntimeError("The selected capacity or available disc space is too small for the image overhead.")
        with tempfile.TemporaryDirectory(prefix="bluray-backup-", dir=WORK) as tmp:
            root = Path(tmp)
            chain = snapshot = salt = passcheck = None
            if incremental_mode != "full":
                if history_id is None:
                    raise RuntimeError("Incremental backups require persistent backup history.")
                snapshot = root / "snapshot.snar"
                if incremental_mode == "base":
                    chain = []
                    previous_hashes = {}
                    salt = secrets.token_bytes(16)
                    passcheck = passphrase_check(passphrase, salt)
                elif incremental_mode == "incremental":
                    saved, chain, salt, passcheck, previous_hashes = load_incremental_base(base_id, passphrase)
                    if len(chain) >= 1000:
                        raise RuntimeError("The incremental chain is too long; start a new base.")
                    if set_id in {item["set_id"] for item in chain}:
                        raise RuntimeError("Choose a set ID that is different from every predecessor.")
                    snapshot.write_bytes(saved)
                else:
                    raise RuntimeError("Invalid incremental backup mode.")
                update(phase="Scanning source", message="Checking file types and hashing the source for incremental backup.")
                source_hashes = {}
                source_entries = source_inventory(source_hashes)
            encrypted = bool(passphrase)
            name = (CHAIN_NAME if chain is not None else "backup.tar.xz") + (".gpg" if encrypted else "")
            archive = root / name
            update(phase="Compressing",
                   message=f"Creating the archive with xz compression level {compression_level}.")
            if chain is None:
                create_archive(archive, passphrase, compression_level=compression_level,
                               encryption_algorithm=encryption_algorithm)
            else:
                create_archive(archive, passphrase, snapshot, chain, set_id, compression_level,
                               encryption_algorithm)
            update(phase="Checking archive", message="Calculating the archive SHA-256.")
            archive_hash = digest_file(archive, progress=True, cancellable=True)
            archive_size = archive.stat().st_size
            if history_id is not None:
                if chain is None:
                    catalog_archive(history_id, archive, passphrase, archive_hash)
                else:
                    catalog_archive(history_id, archive, passphrase, archive_hash, chain, set_id,
                                    source_entries, source_hashes, previous_hashes)
            total = max(1, (archive_size + chunk_size - 1) // chunk_size)
            if total > 999999:
                raise RuntimeError("Backup requires more than 999,999 discs.")
            update(discs_total=total)
            if history_id is not None:
                update_backup_history(history_id, total, 0)
            with open(archive, "rb") as source:
                for number in range(1, total + 1):
                    check_cancelled()
                    update(current_disc=number)
                    with tempfile.TemporaryDirectory(prefix="disc-", dir=root) as disc_tmp:
                        disc_root = Path(disc_tmp)
                        content = disc_root / "content"
                        content.mkdir()
                        part_name = f"backup.part{number:06d}"
                        remaining = min(chunk_size, archive_size - (number - 1) * chunk_size)
                        part_size = remaining
                        update(phase="Preparing disc", message=f"Preparing archive part {number} of {total}.",
                               progress_done=0, progress_total=part_size)
                        part_hash = hashlib.sha256()
                        with open(content / part_name, "wb") as part:
                            while remaining:
                                check_cancelled()
                                block = source.read(min(1024 * 1024, remaining))
                                if not block:
                                    raise RuntimeError("Archive ended unexpectedly while splitting it.")
                                part.write(block)
                                part_hash.update(block)
                                remaining -= len(block)
                                update(progress_done=part_size - remaining)
                        (content / f"SHA256SUMS.{number:06d}").write_text(
                            f"{part_hash.hexdigest()}  {part_name}\n", encoding="ascii")
                        (content / "ARCHIVE.SHA256").write_text(f"{archive_hash}  {name}\n", encoding="ascii")
                        volume_label = disc_volume_label(set_id, number, total)
                        (content / "DISC-ID.txt").write_text(
                            f"Backup set: {set_id}\nDisc: {number} out of {total}\n"
                            f"Volume label: {volume_label}\n",
                            encoding="ascii",
                        )
                        ordinary_restore = (
                            f"Backup set {set_id}, disc {number} out of {total}. "
                            "Copy all backup.part files and "
                            "SHA256SUMS files from every disc, plus ARCHIVE.SHA256, into a new empty directory.\n"
                            "In that directory run the following; stop if a verification fails:\n"
                            "sha256sum -c SHA256SUMS.*\n"
                            f"cat backup.part* > {name}\n"
                            "sha256sum -c ARCHIVE.SHA256\n"
                            + ("gpg --output backup.tar.xz --decrypt backup.tar.xz.gpg\n" if passphrase else "")
                            + "mkdir restored && tar --extract --xz --file backup.tar.xz --directory restored\n"
                        )
                        if chain is not None:
                            ancestors = "".join(
                                f"{entry['set_id']}: {entry['discs']} disc(s), SHA-256 {entry['sha256']}\n"
                                for entry in chain
                            )
                            ordinary_restore = (
                                f"INCREMENTAL CHAIN: {set_id}, disc {number} of {total}.\n"
                                "This archive is NOT a standalone full backup. Do not extract it alone.\n"
                                "Use a chain-aware Blu-ray Backup recovery version. Insert disc 1 of this set first; "
                                "then supply every predecessor below in order when prompted:\n"
                                + (ancestors or "(none; this is the chain base)\n")
                                + "Verify every archive SHA-256. All encrypted sets require the original passphrase.\n"
                            )
                        (content / "RESTORE.txt").write_text(ordinary_restore, encoding="ascii")
                        image = disc_root / "backup.iso"
                        update(phase="Creating image", message=f"Building image for disc {number} of {total}.")
                        run(["xorriso", "-as", "mkisofs", "-iso-level", "3", "-R", "-J",
                             "-V", volume_label, "-o", str(image), str(content)])
                        size = image.stat().st_size
                        if size > CAPACITIES[capacity]:
                            raise RuntimeError(f"Disc {number} image is {size:,} bytes, exceeding "
                                               f"the selected {capacity} GB limit.")
                        check_cancelled()
                        if number > 1:
                            wait_for_disc(number, total, size)
                        while True:
                            try:
                                available = media_space(run(["xorriso", "-outdev", DEVICE, "-toc", "-tell_media_space"]))
                                if size + BURN_HEADROOM > available:
                                    raise RuntimeError(f"Disc {number} needs {size + BURN_HEADROOM:,} bytes "
                                                       f"but the drive reports {available:,} bytes available.")
                                break
                            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                                wait_for_disc(number, total, size, str(exc))
                        update(phase="Checking image", message=f"Calculating the checksum for disc {number} of {total}.")
                        expected = digest_file(image, progress=True, cancellable=True)
                        with lock:
                            check_cancelled()
                            update(phase="Burning", message=f"Writing disc {number} of {total} ({size:,} bytes). Do not remove it.")
                        run(["xorriso", "-as", "cdrecord", "-v", f"dev={DEVICE}", "-nopad", str(image)])
                        update(phase="Verifying", message=f"Reading disc {number} of {total} back and checking its SHA-256 against the image. Do not remove it.")
                        if digest_file(DEVICE, size, progress=True) != expected:
                            raise RuntimeError(f"Disc {number} verification failed: the read-back SHA-256 does not match the image.")
                        update(discs_written=number)
                        if history_id is not None:
                            update_backup_history(history_id, total, number)
                        if auto_eject:
                            try:
                                run(["xorriso", "-indev", DEVICE, "-eject", "in"])
                            except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError, tarfile.TarError, EOFError) as exc:
                                text = f"Disc {number} was verified, but could not be ejected: {exc}"
                                print(text, file=sys.stderr, flush=True)
                                update(drive_warning=text)
                        check_cancelled()
            with lock:
                check_cancelled()
                if chain is not None:
                    final_chain = chain + [{"set_id": set_id, "sha256": archive_hash,
                                            "discs": total, "name": name}]
                    save_incremental_snapshot(history_id, snapshot.read_bytes(), final_chain,
                                              salt, passcheck, source_hashes, total)
                update(phase="Complete", message=f"Backup written and verified on {total} disc(s). Archive SHA-256: {archive_hash}")
    except JobCancelled:
        update(phase="Cancelled", message="Backup cancelled. Temporary files were removed. "
               "A disc being written may be unusable; verified discs may not be a complete set.")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, tarfile.TarError, EOFError) as exc:
        update(phase="Failed", message=str(exc))
    finally:
        if history_id is not None:
            with lock:
                total = state["discs_total"]
                verified = state["discs_written"]
                outcome = state["phase"] if state["phase"] in ("Complete", "Cancelled") else "Failed"
            try:
                update_backup_history(history_id, total, verified, outcome)
            except RuntimeError as exc:
                text = f"Backup history could not be saved: {exc}"
                print(text, file=sys.stderr, flush=True)
                update(history_error=text)
        overwrite_ok = False
        finish_job("backup", notify)


def read_recovery_disc(root, number, expected_set=None, expected_total=None, expected_archive=None):
    check_device()
    disc_id = root / "DISC-ID.txt"
    run(["xorriso", "-osirrox", "on", "-indev", DEVICE,
         "-extract", "/DISC-ID.txt", str(disc_id)])
    if not disc_id.is_file() or disc_id.is_symlink() or disc_id.stat().st_size > 1024:
        raise RuntimeError("Invalid disc identifier.")
    identifier = disc_id.read_text(encoding="ascii")
    match = re.fullmatch(
        r"Backup set: ([A-Za-z0-9_-]{1,16})\nDisc: ([0-9]+) out of ([0-9]+)\n"
        r"Volume label: ([A-Za-z0-9_-]+)\n", identifier,
    )
    if not match:
        raise RuntimeError("Invalid disc identifier; this recovery page requires a disc with DISC-ID.txt.")
    set_id, disc_number, total, label = match.groups()
    disc_number, total = int(disc_number), int(total)
    if not 1 <= disc_number <= total <= 999999 or label != disc_volume_label(set_id, disc_number, total):
        raise RuntimeError("Invalid disc number or volume label in disc identifier.")
    if disc_number != number or (expected_set is not None and
                                  (set_id != expected_set or total != expected_total)):
        raise RuntimeError(f"Wrong disc or backup set. Insert disc {number}" +
                           (f" of {expected_total} from set {expected_set}." if expected_set else "."))

    part_name = f"backup.part{number:06d}"
    checksum_name = f"SHA256SUMS.{number:06d}"
    paths = ["ARCHIVE.SHA256", checksum_name, part_name]
    command = ["xorriso", "-osirrox", "on", "-indev", DEVICE]
    for name in paths:
        command.extend(["-extract", "/" + name, str(root / name)])
    run(command)
    for name in paths:
        path = root / name
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f"Missing or invalid {name} on disc {number}.")
    for name in paths[:2]:
        if (root / name).stat().st_size > 1024:
            raise RuntimeError(f"Invalid checksum file {name}.")
    archive_manifest = (root / "ARCHIVE.SHA256").read_text(encoding="ascii")
    archive_match = re.fullmatch(
        r"([0-9a-f]{64})  (backup(?:\.incremental)?\.tar\.xz(?:\.gpg)?)\n", archive_manifest)
    part_manifest = (root / checksum_name).read_text(encoding="ascii")
    part_match = re.fullmatch(r"([0-9a-f]{64})  " + re.escape(part_name) + r"\n", part_manifest)
    if not archive_match or not part_match:
        raise RuntimeError(f"Invalid checksum manifest on disc {number}.")
    if expected_archive is not None and archive_manifest != expected_archive:
        raise RuntimeError("This disc belongs to a different archive.")
    check_cancelled()
    if digest_file(root / part_name, progress=True, cancellable=True) != part_match.group(1):
        raise RuntimeError(f"Checksum verification failed for disc {number}.")
    return set_id, total, archive_manifest, archive_match.group(1), archive_match.group(2), root / part_name


def decrypt_recovery_archive(archive, archive_name, passphrase, root, index):
    if not archive_name.endswith(".gpg"):
        return archive
    if not passphrase:
        raise RuntimeError(
            "This archive is encrypted. Symmetric backups require their original passphrase; "
            "OpenPGP recipient backups must be decrypted with GnuPG and the matching private key "
            "(for example, on a host with the YubiKey connected)."
        )
    update(phase="Decrypting", message="Decrypting the verified archive.")
    plain = root / f"decrypted-{index}.tar.xz"
    with open(plain, "wb") as output:
        result = subprocess.run(
            ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
             "--passphrase-fd", "0", "--decrypt", str(archive)],
            input=(passphrase + "\n").encode("utf-8"), stdout=output, stderr=subprocess.PIPE,
        )
    if result.returncode and b"No secret key" in result.stderr:
        raise RuntimeError(
            "No matching OpenPGP private key is available in the app container. "
            "Decrypt this archive with GnuPG on a host that can access the private key."
        )
    if result.returncode:
        raise RuntimeError("Decryption failed. Check the passphrase and try again.")
    check_cancelled()
    return plain


def remove_recovery_path(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


RECOVERY_HEADER_LIMIT = 8 * 1024 * 1024
RECOVERY_METADATA_LIMIT = 64 * 1024 * 1024
RECOVERY_MEMORY_LIMIT = 512 * 1024 * 1024
RECOVERY_REPLY_LIMIT = 1024 * 1024


class RecoveryTarInfo(tarfile.TarInfo):
    def _proc_member(self, archive):
        # CPython calls this before reading the payload, including for headers
        # consumed recursively before the first member is returned.
        if self.type in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE,
                         tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK):
            if not 0 <= self.size <= RECOVERY_HEADER_LIMIT:
                raise RuntimeError("A recovery archive extended header exceeds the size limit.")
            archive.recovery_metadata = getattr(archive, "recovery_metadata", 0) + (
                tarfile.BLOCKSIZE + self._block(self.size))
            if archive.recovery_metadata > RECOVERY_METADATA_LIMIT:
                raise RuntimeError("The recovery archive exceeds the extended metadata limit.")
            archive.recovery_extensions = getattr(archive, "recovery_extensions", 0) + 1
            if archive.recovery_extensions > 32:
                raise RuntimeError("The recovery archive has too many consecutive extended headers.")
        else:
            archive.recovery_extensions = 0
        return super()._proc_member(archive)


@contextmanager
def open_recovery_archive(path):
    # LZMAFile bounds decompressed output per read. The worker's address space
    # limit also covers the decoder dictionary, sparse maps and retained members.
    with lzma.open(path) as stream, tarfile.open(
            fileobj=stream, mode="r|", tarinfo=RecoveryTarInfo) as archive:
        yield archive


def apply_incremental_archive(path, extracted, set_id, predecessors, restore_directories=False):
    with open_recovery_archive(path) as archive:
        read_chain_header(archive, set_id, predecessors)
        listings = {}
        directories = []
        for member in incremental_members(archive):
            name = normalized_archive_path(member.name)
            target = extracted / (name or "")
            if member.isdir():
                filtered = tarfile.data_filter(member, str(extracted))
                if filtered is None:
                    raise RuntimeError("Incremental directory was rejected by the extraction filter.")
                if target.is_symlink() or (target.exists() and not target.is_dir()):
                    remove_recovery_path(target)
                target.mkdir(parents=True, exist_ok=True)
                directories.append((filtered, target, member.mode))
                entries = dumpdir_entries(member.pax_headers["GNU.dumpdir"])
                listings[name or ""] = entries
                for child in target.iterdir():
                    if child.name not in entries:
                        remove_recovery_path(child)
            else:
                if not target.parent.is_dir() or target.parent.is_symlink():
                    raise RuntimeError("Incremental archive has a missing parent directory.")
                remove_recovery_path(target)
                archive.extract(member, extracted, filter="data")
        for directory, entries in listings.items():
            path = extracted / directory
            actual = {child.name: child for child in path.iterdir()}
            if set(actual) != set(entries):
                raise RuntimeError("Incremental base is missing files required by this archive.")
            for name, code in entries.items():
                child = actual[name]
                if child.is_symlink() or (code == "D" and not child.is_dir()) or (
                        code != "D" and not child.is_file()):
                    raise RuntimeError("Incremental base has an unexpected file type.")
        if restore_directories:
            for member, target, mode in reversed(directories):
                if mode is not None:
                    os.chmod(target, (mode & 0o755) | 0o700)
                archive.utime(member, str(target))


def select_recovered_paths(extracted, selected, root):
    destination = root / "selected"
    destination.mkdir()
    def copy_file(source, target):
        with open(source, "rb") as src, open(target, "wb") as dst:
            while True:
                check_cancelled()
                block = src.read(1024 * 1024)
                if not block:
                    break
                dst.write(block)
        shutil.copystat(source, target)
        return target
    for name in sorted(selected, key=lambda value: (value.count("/"), value)):
        check_cancelled()
        if normalized_archive_path(name) != name:
            raise RuntimeError("Invalid selected recovery path.")
        source = extracted / name
        if not source.exists() or source.is_symlink():
            raise RuntimeError("Some selected files were not found in the reconstructed backup.")
        if any(name.startswith(other + "/") for other in selected):
            continue
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target, dirs_exist_ok=True, copy_function=copy_file)
        else:
            copy_file(source, target)
    return destination


def extract_full_archive(path, extracted, selected_paths):
    matched = set()
    with open_recovery_archive(path) as archive:
        def members():
            for member in archive:
                reject_incremental_member(member)
                if selected_paths is not None:
                    name = normalized_archive_path(member.name)
                    if name is None:
                        continue
                    selected = {path for path in selected_paths if name == path or name.startswith(path + "/")}
                    if not selected:
                        continue
                    matched.update(selected)
                yield member
        archive.extractall(extracted, members=members(), filter="data")
    if selected_paths is not None and matched != selected_paths:
        raise RuntimeError("Some selected files were not found in the archive.")


def recovery_worker():
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = min(value for value in (RECOVERY_MEMORY_LIMIT, soft, hard) if value != resource.RLIM_INFINITY)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    operation, path, *args = json.load(sys.stdin)
    try:
        result = None
        if operation == "header":
            with open_recovery_archive(path) as archive:
                result = read_chain_header(archive)
        elif operation == "layer":
            destination, *layer = args
            apply_incremental_archive(path, Path(destination), *layer)
        elif operation == "full":
            destination, selected = args
            extract_full_archive(path, destination, None if selected is None else set(selected))
        else:
            raise RuntimeError("Unknown recovery operation.")
        json.dump({"result": result}, sys.stdout)
    except MemoryError:
        print('{"error":"Recovery archive exceeded the worker memory limit."}')
    except (OSError, RuntimeError, ValueError, tarfile.TarError, EOFError, lzma.LZMAError) as exc:
        json.dump({"error": str(exc)[:4000] or "Invalid recovery archive."}, sys.stdout)


def run_recovery_worker(operation, path, *args):
    check_cancelled()
    # Use files so waiting for the worker cannot deadlock on a full pipe.
    with tempfile.TemporaryFile(mode="w+") as request, tempfile.TemporaryFile() as reply:
        json.dump([operation, str(path), *args], request)
        request.seek(0)
        with subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--recovery-worker"],
                              stdin=request, stdout=reply) as worker:
            try:
                while True:
                    check_cancelled()
                    try:
                        status = worker.wait(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if worker.poll() is None:
                    worker.kill()
            check_cancelled()
        reply.seek(0)
        data = reply.read(RECOVERY_REPLY_LIMIT + 1)
    if status or len(data) > RECOVERY_REPLY_LIMIT:
        raise RuntimeError("Recovery archive worker failed or exceeded its resource limit.")
    try:
        response = json.loads(data)
    except ValueError as exc:
        raise RuntimeError("Recovery archive worker returned an invalid response.") from exc
    if "error" in response:
        raise RuntimeError(response["error"])
    return response["result"]


def recover(passphrase, notify=False, selected_paths=None, expected_hash=None):
    recovery_staging = None
    try:
        if not WORK.is_dir():
            raise RuntimeError(f"Work directory {WORK} is not available.")
        if not RECOVERY_DIR.is_dir():
            raise RuntimeError(f"Recovery directory {RECOVERY_DIR} is not available.")
        check_cancelled()
        with tempfile.TemporaryDirectory(prefix="bluray-recovery-", dir=WORK) as tmp:
            root = Path(tmp)
            def read_set(index, expected=None):
                archive = root / f"archive-{index}"
                number = 1
                total = expected["discs"] if expected else None
                set_id = expected["set_id"] if expected else None
                archive_manifest = archive_hash = archive_name = None
                with open(archive, "wb") as assembled:
                    while total is None or number <= total:
                        reason = ""
                        while True:
                            if number > 1 or expected is not None:
                                with lock:
                                    check_cancelled()
                                    disc_ready.clear()
                                    state.update(
                                        waiting_for_disc=True, current_disc=number,
                                        backup_set_id=set_id, discs_total=total, discs_written=number - 1,
                                        message=(f"{reason}\n" if reason else "") +
                                                ("A required incremental predecessor is missing. " if expected else "") +
                                                f"Insert disc {number} of {total} from set {set_id}, then select Continue.",
                                    )
                                update(phase="Waiting for disc", message=state["message"])
                                wait_for_disc_signal("recovery", number, total, set_id)
                            check_cancelled()
                            update(phase="Reading disc", current_disc=number,
                                   message=f"Reading and verifying disc {number}. Do not remove it.")
                            with tempfile.TemporaryDirectory(prefix="disc-", dir=root) as disc_tmp:
                                try:
                                    details = read_recovery_disc(Path(disc_tmp), number, set_id, total, archive_manifest)
                                    new_set, new_total, new_manifest, new_hash, new_name, part = details
                                    if expected is not None and (new_set != expected["set_id"]
                                            or new_total != expected["discs"] or new_hash != expected["sha256"]
                                            or new_name != expected["name"]):
                                        raise RuntimeError("Wrong incremental base: set ID or archive checksum does not match.")
                                    if expected is None and expected_hash is not None and new_hash != expected_hash:
                                        raise RuntimeError("The inserted disc does not match the selected catalog backup.")
                                except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
                                    if number == 1 and expected is None:
                                        raise
                                    reason = str(exc)
                                    continue
                                update(phase="Assembling archive", message=f"Copying disc {number} of {new_total} into the archive.",
                                       progress_done=0, progress_total=part.stat().st_size)
                                copied = 0
                                with open(part, "rb") as stream:
                                    while True:
                                        check_cancelled()
                                        block = stream.read(1024 * 1024)
                                        if not block:
                                            break
                                        assembled.write(block)
                                        copied += len(block)
                                        update(progress_done=copied)
                            set_id, total = new_set, new_total
                            archive_manifest, archive_hash, archive_name = new_manifest, new_hash, new_name
                            update(backup_set_id=set_id, discs_total=total, discs_written=number)
                            number += 1
                            break
                update(phase="Verifying archive", message="Checking the complete archive checksum.")
                if digest_file(archive, progress=True, cancellable=True) != archive_hash:
                    raise RuntimeError("Archive checksum verification failed.")
                plain = decrypt_recovery_archive(archive, archive_name, passphrase, root, index)
                return plain, set_id, archive_name

            plain, set_id, archive_name = read_set(0)
            update(phase="Restoring", message="Extracting the archive into a new recovery directory.")
            recovery_staging = Path(tempfile.mkdtemp(prefix=".recovery-in-progress-", dir=RECOVERY_DIR))
            extracted = recovery_staging / "files"
            extracted.mkdir()
            if archive_name.startswith(CHAIN_NAME):
                header = run_recovery_worker("header", plain)
                if header["set_id"] != set_id:
                    raise RuntimeError("Incremental set ID does not match its chain metadata.")
                chain = header["predecessors"]
                layers = []
                for index, ancestor in enumerate(chain):
                    previous, previous_set, previous_name = read_set(index + 1, ancestor)
                    layers.append((previous, previous_set, chain[:index]))
                layers.append((plain, set_id, chain))
                for index, (layer, layer_set, predecessors) in enumerate(layers):
                    update(phase="Restoring", message=f"Applying verified incremental set {layer_set}.")
                    run_recovery_worker("layer", layer, str(extracted), layer_set, predecessors,
                                        index == len(layers) - 1)
                if selected_paths is not None:
                    selected = select_recovered_paths(extracted, selected_paths, recovery_staging)
                    remove_recovery_path(extracted)
                    selected.rename(extracted)
            else:
                run_recovery_worker("full", plain, str(extracted),
                                    sorted(selected_paths) if selected_paths is not None else None)
            with lock:
                check_cancelled()
                destination = Path(tempfile.mkdtemp(prefix="recovered-", dir=RECOVERY_DIR))
                destination.rmdir()
                try:
                    recovery_staging.rename(destination)
                except OSError:
                    destination.rmdir()
                    raise
                recovery_staging = None
                update(phase="Complete", recovery_path=str(destination / "files"),
                       message=f"Recovery complete. Files are in {destination / 'files'}.")
    except JobCancelled:
        update(phase="Cancelled", message="Recovery cancelled. Temporary recovery files were removed.")
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError, tarfile.TarError, EOFError) as exc:
        update(phase="Failed", message=str(exc))
    finally:
        if recovery_staging is not None:
            remove_recovery_path(recovery_staging)
        finish_job("recovery", notify)


class RequestReader(io.RawIOBase):
    def __init__(self, connection, timeout):
        super().__init__()
        self.connection = connection
        self.timeout = timeout
        self.start_deadline()

    def start_deadline(self):
        self.deadline = time.monotonic() + self.timeout

    def readable(self):
        return True

    def readinto(self, buffer):
        # Buffered reads can refill repeatedly. Bound each refill by the time
        # left for this phase, so incoming bytes never extend the deadline.
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Request read deadline exceeded")
        self.connection.settimeout(remaining)
        try:
            return self.connection.recv_into(buffer)
        finally:
            self.connection.settimeout(self.timeout)


class BoundedHTTPServer(ThreadingHTTPServer):
    max_handlers = 32

    def __init__(self, *args, **kwargs):
        self.handler_slots = threading.BoundedSemaphore(self.max_handlers)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self.handler_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.handler_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.handler_slots.release()


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def setup(self):
        super().setup()
        self.rfile.close()
        self.request_reader = RequestReader(self.connection, self.timeout)
        self.rfile = io.BufferedReader(self.request_reader)

    def log_message(self, format, *args):
        # Do not log request bodies or secrets.
        super().log_message(format, *args)

    def log_request(self, code="-", size="-"):
        if self.command == "GET" and urlsplit(self.path).path == "/api/catalog":
            self.log_message('"%s %s %s" %s %s',
                             self.command, "/api/catalog", self.request_version, str(code), str(size))
        else:
            super().log_request(code, size)

    def respond(self, status, data, content_type="application/json", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def json_response(self, status, data, headers=None):
        self.respond(status, json.dumps(data).encode(), headers=headers)

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        if path == "/":
            self.respond(200, PAGE, "text/html; charset=utf-8")
        elif path == "/favicon.ico":
            self.respond(200, FAVICON, "image/x-icon")
        elif path in ("/recover", "/settings"):
            self.respond(200, PAGE, "text/html; charset=utf-8")
        elif path == "/api/status":
            with lock:
                snapshot = state.copy()
            elapsed = max(0, time.time() - snapshot["phase_started"])
            snapshot["phase_elapsed_seconds"] = int(elapsed)
            done, total = snapshot["progress_done"], snapshot["progress_total"]
            snapshot["phase_eta_seconds"] = (
                round(elapsed * (total - done) / done) if done and total and done < total else None
            )
            try:
                config = load_telegram_settings()
                snapshot["telegram_configured"] = telegram_configured(config)
                snapshot["telegram_saved"] = config["saved"]
                snapshot["telegram_settings_error"] = ""
            except RuntimeError as exc:
                snapshot["telegram_configured"] = False
                snapshot["telegram_saved"] = False
                snapshot["telegram_settings_error"] = str(exc)
            self.json_response(200, snapshot)
        elif path == "/api/telegram-settings":
            try:
                self.json_response(200, public_telegram_settings(load_telegram_settings()))
            except RuntimeError as exc:
                self.json_response(500, {"error": str(exc)})
        elif path == "/api/backup-settings":
            try:
                self.json_response(200, public_backup_settings(load_backup_settings()))
            except RuntimeError as exc:
                self.json_response(500, {"error": str(exc)})
        elif path == "/api/backup-history":
            try:
                self.json_response(200, {"backups": list_backup_history()})
            except RuntimeError as exc:
                self.json_response(500, {"error": str(exc)})
        elif path == "/api/catalog" and "backup_id" in parse_qs(url.query):
            params = parse_qs(url.query)
            directory = params.get("dir", [""])[0]
            try:
                if len(directory) > 4096 or "\0" in directory or ".." in directory.split("/"):
                    raise ValueError("Invalid folder.")
                self.json_response(200, browse_catalog(int(params["backup_id"][0]), directory))
            except ValueError as exc:
                self.json_response(400, {"error": str(exc)})
            except RuntimeError as exc:
                self.json_response(500, {"error": str(exc)})
        elif path == "/api/catalog":
            query = parse_qs(url.query).get("search", [""])[0]
            if len(query) > 256:
                self.json_response(400, {"error": "Search text is too long."})
                return
            try:
                self.json_response(200, search_catalog(query))
            except RuntimeError as exc:
                self.json_response(500, {"error": str(exc)})
        elif path == "/api/preflight":
            query = parse_qs(url.query)
            job_type = query.get("job", [""])[0]
            capacity = query.get("capacity", [""])[0]
            if job_type not in ("backup", "recovery") or (job_type == "backup" and capacity not in CAPACITIES):
                self.json_response(400, {"error": "Invalid preflight job type or capacity."})
                return
            try:
                self.json_response(200, preflight(job_type, capacity))
            except RuntimeError as exc:
                self.json_response(409, {"error": str(exc)})
        elif path == "/api/source-size":
            try:
                self.json_response(200, {"bytes": source_size()})
            except (OSError, RuntimeError) as exc:
                self.json_response(500, {"error": f"Could not measure source data: {exc}"})
        elif path == "/api/disc-info":
            try:
                with lock:
                    if state["running"]:
                        self.json_response(409, {"error": "The drive is in use by a backup or recovery."})
                        return
                    info = read_disc_info()
                self.json_response(200, info)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                self.json_response(503, {"error": f"Could not read blank disc capacity: {exc}"})
        else:
            self.json_response(404, {"error": "Not found"})

    def do_POST(self):
        if self.path not in ("/api/backup", "/api/recover", "/api/next-disc",
                             "/api/telegram-settings", "/api/backup-settings", "/api/telegram-test",
                             "/api/cancel", "/api/eject-disc"):
            self.json_response(404, {"error": "Not found"})
            return
        # Browsers cannot issue this JSON request cross-origin without a successful preflight.
        if self.headers.get_content_type() != "application/json":
            self.json_response(415, {"error": "JSON required"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("Invalid request size")
            self.request_reader.start_deadline()
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request body")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("Invalid request")
            if self.path == "/api/eject-disc":
                try:
                    with lock:
                        if state["running"]:
                            self.json_response(409, {"error": "The drive is in use by a backup or recovery."})
                            return
                        check_device()
                        run(["xorriso", "-indev", DEVICE, "-eject", "in"])
                except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError) as exc:
                    self.json_response(503, {"error": f"Could not eject disc: {exc}"})
                    return
                self.json_response(200, {"message": "Disc ejected."})
                return
            if self.path == "/api/telegram-test":
                try:
                    config = load_telegram_settings()
                    if not valid_telegram_credentials(config["token"], config["chat_id"]):
                        self.json_response(400, {"error": "Save a valid bot token and chat ID before testing."})
                        return
                    send_telegram_message(config, "Blu-ray Backup: This is a test notification.")
                except RuntimeError as exc:
                    self.json_response(502, {"error": str(exc)})
                    return
                self.json_response(200, {"message": "Test notification sent."})
                return
            if self.path == "/api/telegram-settings":
                try:
                    save_telegram_settings(data)
                except ValueError as exc:
                    self.json_response(400, {"error": str(exc)})
                    return
                except RuntimeError as exc:
                    self.json_response(500, {"error": str(exc)})
                    return
                self.json_response(200, {"message": "Telegram settings saved."})
                return
            if self.path == "/api/backup-settings":
                try:
                    save_backup_settings(data)
                except ValueError as exc:
                    self.json_response(400, {"error": str(exc)})
                    return
                except RuntimeError as exc:
                    self.json_response(500, {"error": str(exc)})
                    return
                self.json_response(200, {"message": "Backup settings saved."})
                return
            if self.path == "/api/next-disc":
                if data.get("confirmed") is not True:
                    raise ValueError("Confirm that a blank disc was inserted")
                with lock:
                    if not state["running"] or not state["waiting_for_disc"] or state["cancel_requested"]:
                        self.json_response(409, {"error": "The backup is not waiting for a disc."})
                        return
                    update(waiting_for_disc=False, phase="Checking disc",
                           message="Checking the inserted disc.")
                    disc_ready.set()
                self.json_response(202, {"message": "Checking disc."})
                return
            if self.path == "/api/cancel":
                if data.get("confirmed") is not True:
                    raise ValueError("Confirm cancellation")
                with lock:
                    if (not state["running"] or state["cancel_requested"]
                            or state["phase"] in ("Complete", "Failed", "Cancelled")):
                        self.json_response(409, {"error": "No cancellable job is running."})
                        return
                    cancel_requested.set()
                    state["cancel_requested"] = True
                    disc_ready.set()
                self.json_response(202, {"message": "Cancellation requested; the current disc operation may need to finish."})
                return
            capacity = data.get("capacity")
            set_id = data.get("set_id", default_set_id())
            notify = data.get("notify_telegram", True)
            if self.path == "/api/backup":
                backup_settings = load_backup_settings()
                if backup_settings["requires_encryption_reconfiguration"]:
                    self.json_response(409, {"error": "Public-key encryption was removed. Review and save your backup encryption settings before starting a backup."})
                    return
                passphrase = backup_settings["passphrase"]
                auto_eject = backup_settings["auto_eject"]
                compression_level = backup_settings["compression_level"]
                encryption_algorithm = backup_settings["encryption_algorithm"]
            else:
                passphrase = data.get("passphrase", "")
                auto_eject = data.get("auto_eject", True)
                compression_level = DEFAULT_COMPRESSION_LEVEL
                encryption_algorithm = DEFAULT_ENCRYPTION_ALGORITHM
            incremental_mode = data.get("incremental_mode", "full")
            base_id = data.get("incremental_base_id")
            selected_paths = expected_hash = None
            if self.path == "/api/recover" and "selected_paths" in data:
                try:
                    selected_paths, expected_hash = selected_catalog_paths(
                        data.get("catalog_backup_id"), data["selected_paths"])
                except ValueError as exc:
                    self.json_response(400, {"error": str(exc)})
                    return
            if not isinstance(notify, bool) or not isinstance(auto_eject, bool):
                raise ValueError("Invalid notification setting")
            if "notify_telegram" in data and notify and not telegram_configured():
                self.json_response(400, {"error": "Telegram notifications are not configured. Check the bot token and chat ID."})
                return
            if ((self.path == "/api/backup" and capacity not in CAPACITIES) or not isinstance(passphrase, str)
                    or "\n" in passphrase or "\r" in passphrase or "\x00" in passphrase
                    or not isinstance(set_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", set_id)):
                raise ValueError("Invalid capacity, set identifier, or passphrase")
            if self.path == "/api/backup" and (
                    incremental_mode not in ("full", "base", "incremental")
                    or (incremental_mode == "incremental" and type(base_id) is not int)):
                raise ValueError("Invalid incremental backup mode or base.")
            if data.get("confirmed") is not True:
                raise ValueError("Confirm that the disc may be written")
        except RuntimeError as exc:
            self.json_response(500, {"error": str(exc)})
            return
        except (ValueError, TypeError, json.JSONDecodeError):
            self.json_response(400, {"error": "Invalid request. Check the capacity, set identifier, and passphrase."})
            return
        with lock:
            if state["running"]:
                self.json_response(409, {"error": "A backup or recovery is already running."})
                return
            job_type = "backup" if self.path == "/api/backup" else "recovery"
            cancel_requested.clear()
            history_id = None
            if job_type == "backup":
                try:
                    history_id = start_backup_history(set_id)
                except RuntimeError as exc:
                    self.json_response(500, {"error": str(exc)})
                    return
            state.update(running=True, phase="Starting", message=f"Starting {job_type}.", discs_written=0,
                         discs_total=None, disc_capacity=capacity,
                         backup_set_id=set_id if job_type == "backup" else None,
                         current_disc=None, waiting_for_disc=False, job_type=job_type, recovery_path=None,
                         notification_status="pending" if notify else "off", notification_message="",
                         history_error="", drive_warning="", cancel_requested=False,
                         phase_started=time.time(), progress_done=None, progress_total=None,
                         job_log=[{"time": history_time(), "phase": "Starting",
                                   "message": f"Starting {job_type}."}])
        try:
            target, args = ((backup, ((capacity, passphrase, set_id, notify, history_id, auto_eject,
                                      "full", None, compression_level, encryption_algorithm)
                                     if incremental_mode == "full" else
                                     (capacity, passphrase, set_id, notify, history_id, auto_eject,
                                     incremental_mode, base_id, compression_level,
                                     encryption_algorithm))) if job_type == "backup"
                            else (recover, (passphrase, notify, selected_paths, expected_hash)
                                  if selected_paths is not None else (passphrase, notify)))
            threading.Thread(target=target, args=args, daemon=True).start()
        except RuntimeError as exc:
            if history_id is not None:
                try:
                    update_backup_history(history_id, None, 0, "Failed")
                except RuntimeError as history_exc:
                    print(f"Backup history could not be saved: {history_exc}", file=sys.stderr, flush=True)
                    update(history_error=str(history_exc))
            update(running=False, phase="Failed", message=str(exc),
                   notification_status="failed" if notify else "off",
                   notification_message="Telegram notification not sent: the job could not start." if notify else "")
            self.json_response(500, {"error": f"Could not start the {job_type}."})
            return
        self.json_response(202, {"message": f"{job_type.capitalize()} started."})


if __name__ == "__main__":
    if sys.argv[1:] == ["--recovery-worker"]:
        recovery_worker()
    else:
        interrupt_running_backups()
        BoundedHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
