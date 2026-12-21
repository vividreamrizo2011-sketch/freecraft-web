#!/usr/bin/env python3
"""freecraft-web world backup + restore helper.

Snapshots live in a free Hugging Face dataset repo:
    <HF_BACKUP_REPO>/<HF_WORLD_PATH>     default: world/latest.zip

commands:
    restore                download the latest snapshot into the server dir
    save [--force]         freeze the world over RCON, zip it, upload to HF
    ping                   exit 0 if RCON answers
    rcon <cmd> [cmd...]    run RCON commands against the local server
    stop                   RCON stop
"""
import hashlib
import os
import re
import shutil
import socket
import struct
import sys
import time
import zipfile
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/data"))
SRV = DATA / "server"
REPO = os.environ.get("HF_BACKUP_REPO", "").strip()
WORLD_PATH = os.environ.get("HF_WORLD_PATH", "world/latest.zip").strip().lstrip("/")
TOKEN = os.environ.get("HF_TOKEN", "").strip() or None
RCON_HOST = os.environ.get("RCON_HOST", "127.0.0.1")
RCON_PORT = int(os.environ.get("RCON_PORT", "25575"))
RCON_PASS = os.environ.get("RCON_PASS", "")

INCLUDE_FILES = ["whitelist.json", "ops.json", "banned-players.json", "banned-ips.json"]
INCLUDE_DIRS = ["world", "world_nether", "world_the_end"]
SKIP_NAMES = {"session.lock"}


def log(*a):
    print("[backup]", *a, flush=True)


class Rcon:
    """Minimal Source RCON client (stdlib only)."""

    def __init__(self, host=RCON_HOST, port=RCON_PORT, password=RCON_PASS, timeout=10):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._rid = 0
        if not self._auth(password):
            self.close()
            raise PermissionError("rcon auth failed")

    def _send(self, ptype, body):
        self._rid += 1
        payload = struct.pack("<ii", self._rid, ptype) + body.encode("utf8") + b"\x00\x00"
        self.sock.sendall(struct.pack("<i", len(payload)) + payload)
        return self._rid

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("rcon connection closed")
            buf += chunk
        return buf

    def _recv(self):
        (length,) = struct.unpack("<i", self._read(4))
        if length < 10 or length > 1 << 20:
            raise ConnectionError(f"bad rcon packet length {length}")
        data = self._read(length)
        rid, ptype = struct.unpack("<ii", data[:8])
        return rid, ptype, data[8:-2].decode("utf8", "replace")

    def _auth(self, password):
        rid = self._send(3, password)
        for _ in range(3):
            got, _, _ = self._recv()
            if got == rid:
                return True
            if got == -1:
                return False
        return False

    def command(self, cmd, idle=0.3, max_wait=30):
        rid = self._send(2, cmd)
        chunks = []
        deadline = time.monotonic() + max_wait
        self.sock.settimeout(idle)
        try:
            while time.monotonic() < deadline:
                try:
                    got, _, body = self._recv()
                except (socket.timeout, TimeoutError):
                    if chunks:
                        break
                    continue
                if got != rid:
                    continue
                chunks.append(body)
        finally:
            self.sock.settimeout(10)
        return "".join(chunks)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def players_online(r):
    try:
        out = r.command("list", idle=0.3, max_wait=10)
    except (OSError, ConnectionError):
        return None
    m = re.search(r"There are (\d+)", out)
    return int(m.group(1)) if m else None


def make_zip(dest):
    tmp = dest.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name in INCLUDE_FILES:
            p = SRV / name
            if p.is_file():
                z.write(p, name)
        for d in INCLUDE_DIRS:
            root = SRV / d
            if not root.is_dir():
                continue
            for f in sorted(root.rglob("*")):
                if f.is_file() and f.name not in SKIP_NAMES:
                    z.write(f, f.relative_to(SRV).as_posix())
    tmp.replace(dest)
    return dest


def upload(zpath, ts):
    if not REPO:
        log("HF_BACKUP_REPO not set; snapshot kept locally only:", zpath.name)
        return False
    if not TOKEN:
        log("HF_TOKEN not set; snapshot kept locally only:", zpath.name)
        return False
    from huggingface_hub import HfApi

    api = HfApi(token=TOKEN)
    api.create_repo(repo_id=REPO, repo_type="dataset", private=True, exist_ok=True)
    api.upload_file(
        path_or_fileobj=str(zpath),
        path_in_repo=WORLD_PATH,
        repo_id=REPO,
        repo_type="dataset",
        commit_message=f"world snapshot {ts} ({zpath.stat().st_size / 1048576:.2f} MB)",
    )
    log(f"uploaded {zpath.name} -> {REPO}/{WORLD_PATH}")
    return True


def prune(bdir, keep):
    snaps = sorted(bdir.glob("world-*.zip"))
    for old in snaps[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass


def cmd_restore():
    if not REPO or not TOKEN:
        log("HF backup not configured (HF_BACKUP_REPO / HF_TOKEN); starting with a fresh world")
        (DATA / "no_backup").write_text("1")
        return 0
    SRV.mkdir(parents=True, exist_ok=True)
    tmp = DATA / "restore"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        from huggingface_hub import hf_hub_download

        p = hf_hub_download(
            repo_id=REPO, filename=WORLD_PATH, repo_type="dataset", token=TOKEN, local_dir=str(tmp)
        )
    except Exception as e:  # noqa: BLE001 - any failure means "no usable backup"
        log(f"no snapshot restored from {REPO}/{WORLD_PATH} ({type(e).__name__}: {str(e)[:160]}); fresh world")
        (DATA / "no_backup").write_text("1")
        shutil.rmtree(tmp, ignore_errors=True)
        return 0
    zpath = Path(p)
    n = 0
    with zipfile.ZipFile(zpath) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            parts = [x for x in name.split("/") if x not in ("", ".")]
            if not parts or ".." in parts or name.startswith("/"):
                continue
            info.filename = "/".join(parts)
            z.extract(info, SRV)
            n += 1
    log(f"restored {n} files from {REPO}/{WORLD_PATH} ({zpath.stat().st_size / 1048576:.2f} MB)")
    shutil.rmtree(tmp, ignore_errors=True)
    (DATA / "no_backup").unlink(missing_ok=True)
    (DATA / "dirty").unlink(missing_ok=True)
    return 0


def cmd_save(force=False):
    bdir = DATA / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    dirty_file = DATA / "dirty"
    no_backup = DATA / "no_backup"
    try:
        r = Rcon()
    except (OSError, PermissionError, ConnectionError) as e:
        log("cannot reach the server over RCON:", e)
        return 1
    try:
        players = players_online(r)
        if not force and REPO and TOKEN:
            if (players or 0) == 0 and not (dirty_file.exists() or no_backup.exists()):
                log("no players online and no unsaved changes; skipping snapshot")
                r.close()
                return 0
            if (players or 0) > 0:
                dirty_file.write_text("1")

        ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        zpath = bdir / f"world-{ts}.zip"
        try:
            try:
                r.command("save-off", idle=0.3, max_wait=10)
                r.command("save-all", idle=0.5, max_wait=60)
                time.sleep(1.5)
            except (OSError, ConnectionError) as e:
                log("warning: RCON save commands failed:", e)
            make_zip(zpath)
        finally:
            try:
                r.command("save-on", idle=0.3, max_wait=10)
            except (OSError, ConnectionError) as e:
                log("warning: could not re-enable saving:", e)
            r.close()

        log(f"local snapshot {zpath.name} ({zpath.stat().st_size / 1048576:.2f} MB)")
        prune(bdir, 5)
        try:
            ok = upload(zpath, ts)
        except Exception as e:  # noqa: BLE001 - keep snapshot locally, retry next tick
            log("upload failed:", type(e).__name__, str(e)[:300])
            ok = False
        if ok:
            if (players or 0) == 0:
                dirty_file.unlink(missing_ok=True)
            no_backup.unlink(missing_ok=True)
            prune(bdir, 3)
            return 0
        if REPO and TOKEN:
            dirty_file.write_text("1")
            return 1
        return 0
    finally:
        r.close()


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "restore":
        return cmd_restore()
    if cmd == "save":
        return cmd_save(force="--force" in argv[2:])
    if cmd == "ping":
        r = Rcon()
        r.command("list", idle=0.3, max_wait=10)
        r.close()
        return 0
    if cmd == "players":
        r = Rcon()
        try:
            n = players_online(r)
        finally:
            r.close()
        if n is None:
            return 1
        print(n)
        return 0
    if cmd == "rcon":
        if len(argv) < 3:
            print(__doc__)
            return 2
        r = Rcon()
        try:
            for c in argv[2:]:
                out = r.command(c, idle=0.3, max_wait=30).strip()
                if out:
                    print(out)
        finally:
            r.close()
        return 0
    if cmd == "stop":
        try:
            r = Rcon()
            r.command("stop", idle=0.3, max_wait=10)
            r.close()
        except (OSError, ConnectionError) as e:
            log("stop failed:", e)
            return 1
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        sys.exit(130)
