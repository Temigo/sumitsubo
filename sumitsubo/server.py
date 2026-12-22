"""Stopping and restarting the browser interface (`sumitsubo stop`, `sumitsubo restart`).

The running servers are found among this user's processes (Linux: /proc), so nothing has to be
written down when one starts, and a server started before this existed is found too. A restart
runs each again with the arguments, folder and environment it had, apart from the terminal it was
started in: its output goes to serve.log in the data folder, and `sumitsubo stop` ends it.
"""
from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import time
from pathlib import Path

from . import config


def _read(pid: int, name: str) -> list[str]:
    try:
        return [x.decode("utf-8", "replace") for x in Path(f"/proc/{pid}/{name}").read_bytes().split(b"\0") if x]
    except OSError:
        return []


def servers() -> list[dict]:
    """This installation's running `sumitsubo serve` processes: pid, parent, argv, cwd, env,
    profile ("" the default; None for the parent that `serve --all` keeps)."""
    if not Path("/proc/self/cmdline").exists():
        raise RuntimeError("Finding the running interface needs /proc, which this system does not have. Stop it with Ctrl+C where it was started.")
    here = str(config.shared_dir().resolve())
    out = []
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) == os.getpid():
            continue
        pid = int(d.name)
        argv = _read(pid, "cmdline")
        if "serve" not in argv or not any(a == "sumitsubo" or a.endswith(("/sumitsubo", "sumitsubo/__main__.py")) for a in argv[:4]):
            continue
        try:
            if d.stat().st_uid != os.getuid():
                continue
            env = dict(x.split("=", 1) for x in _read(pid, "environ") if "=" in x)
            cwd = os.readlink(d / "cwd")
            parent = int((d / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        if str(Path(env.get("SUMITSUBO_DATA") or Path.home() / ".local/share/sumitsubo").resolve()) != here:
            continue                               # another installation's
        rest = argv[argv.index("serve") + 1:]
        before = argv[:argv.index("serve")]
        name = before[before.index("--profile") + 1] if "--profile" in before[:-1] else env.get("SUMITSUBO_PROFILE", "")
        out.append(dict(pid=pid, parent=parent, argv=argv, cwd=cwd, env=env, profile=None if "--all" in rest else ("" if name == "default" else name.strip().lower())))
    return out


def busy(path: Path) -> list[str]:
    """The sources a profile is reading at this moment."""
    db = path / "sumitsubo.sqlite"
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            return [r[0] or "?" for r in con.execute("SELECT title FROM sources WHERE status='processing'")]
        finally:
            con.close()
    except sqlite3.Error:
        return []


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:                                           # ended, and not yet collected by its parent
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def stop(everything: bool = False, force: bool = False, say=print) -> list[dict]:
    """Stop the interface of this profile, or of every profile. Returns what was stopped, the
    ones to start again first (a `serve --all`, or a server started by itself)."""
    found = servers()
    mine = found if everything else [s for s in found if s["profile"] == config.profile()]
    if not everything:                             # the last profile of a `serve --all` takes its parent with it
        for s in found:
            if s["profile"] is None and all(c in mine for c in found if c["parent"] == s["pid"]):
                mine.append(s)
    if not mine:
        return []
    paths = {p["name"]: p["path"] for p in config.profiles()}
    reading = [(s["profile"], t) for s in mine if s["profile"] is not None for t in busy(paths.get(s["profile"], Path("/nonexistent")))]
    if reading and not force:
        raise RuntimeError("A source is being read: " + ", ".join(f"{t} ({n or 'default'})" for n, t in reading)
                           + ". Stopping now would leave it half read (it can be read again with \"Read again\"). Wait for it, or add --force.")
    pids = {s["pid"] for s in mine}
    for s in sorted(mine, key=lambda s: s["profile"] is not None):        # the parent first, so that it does not report its children
        try:
            os.kill(s["pid"], signal.SIGTERM)
        except OSError:
            pass
    until = time.time() + 15
    while time.time() < until and any(_alive(p) for p in pids):
        time.sleep(0.2)
    for p in pids:
        if _alive(p):
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
    for s in mine:
        if s["profile"] is not None:
            say(f"Stopped the interface of {s['profile'] or 'default'} (process {s['pid']}).")
    tops = [s for s in mine if s["parent"] not in pids]
    return tops + [s for s in mine if s not in tops]


def start(server: dict, say=print) -> int:
    """Run a stopped server again as it was, in the background."""
    log = config.shared_dir() / "serve.log"
    with open(log, "ab") as out:
        proc = subprocess.Popen(server["argv"], cwd=server["cwd"] if Path(server["cwd"]).is_dir() else None, env=server["env"] or None,   # noqa: S603
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    time.sleep(2.0)
    if proc.poll() is not None:
        raise RuntimeError(f"The interface did not start again (see {log}). Start it by hand: sumitsubo serve")
    return proc.pid


def restart(everything: bool = False, force: bool = False, say=print) -> int:
    stopped = stop(everything, force, say)
    if not stopped:
        return 0
    pids = {s["pid"] for s in stopped}
    again = [s for s in stopped if s["parent"] not in pids]
    for s in again:
        start(s, say)
    ports = {p["name"]: p["port"] for p in config.profiles()}
    for s in stopped:
        if s["profile"] is not None:
            a = s["argv"]
            port = a[a.index("--port") + 1] if "--port" in a[:-1] else ports.get(s["profile"], config.BASE_PORT)
            say(f"Started again: {s['profile'] or 'default'} at http://127.0.0.1:{port}")
    say(f"It now runs in the background: its messages go to {config.shared_dir() / 'serve.log'}, and `sumitsubo stop` ends it.")
    return len(again)
