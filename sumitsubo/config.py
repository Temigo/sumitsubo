"""Where Sumitsubo keeps its data, and the handful of settings it has.

Everything lives in one folder (SUMITSUBO_DATA, or ~/.local/share/sumitsubo) so it can be copied
to another machine as it is.

Profiles: one installation can keep several libraries apart, for example one per person or per
reader. The folder itself is the default profile; a named profile (SUMITSUBO_PROFILE, or
`sumitsubo --profile NAME`) has all of its own data in `profiles/NAME` inside it. Only what is
large and the same for everyone is shared: the downloads and the engines (speech, page reading).
"""
import json
import os
import re
from pathlib import Path

PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,19}")      # also part of a reader's network name
BASE_PORT = 8378

VERSION = "0.1.0"
PACK_FORMAT = 2      # 2: a card carries its starting memory state and a list of sentences

DEFAULTS = {
    "level": "3",            # JLPT level assumed known: 5 (N5) .. 1 (N1); 0 = assume nothing
    "daily_budget": "15",    # new items released per day (enforced by the device; kept here as the default)
    "gloss_dict": "jmdict-en",
    "whisper_model": "large-v3",
    "contrast_when": "mixup",  # when a contrast card appears: mixup, all, most, one, never (decided on the device)
    "say_cap": "150",        # "say it" cards being learned at one time (say.py)
    "family_order": "1",     # new words that share a block are introduced close together (families.py)
}


def shared_dir() -> Path:
    """The whole installation's folder: the default profile's data, what all profiles share, and
    the other profiles."""
    d = Path(os.environ.get("SUMITSUBO_DATA") or Path.home() / ".local/share/sumitsubo")
    (d / "downloads").mkdir(parents=True, exist_ok=True)
    return d


def profile() -> str:
    """The profile in use: "" for the default one."""
    return os.environ.get("SUMITSUBO_PROFILE", "").strip()


def data_dir() -> Path:
    name = profile()
    d = shared_dir() / "profiles" / name if name else shared_dir()
    for sub in ("", "glossaries", "media", "clips", "work", "packs", "export"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    return d


def profiles() -> list[dict]:
    """Every profile, the default first: name ("" for the default), the port its pages are served
    on, and its folder."""
    out = [dict(name="", port=BASE_PORT, path=shared_dir())]
    root = shared_dir() / "profiles"
    for d in sorted(root.iterdir()) if root.is_dir() else []:
        if d.is_dir() and PROFILE_NAME.fullmatch(d.name):
            try:
                port = int(json.loads((d / "profile.json").read_text(encoding="utf-8"))["port"])
            except (OSError, ValueError, KeyError, TypeError):
                port = 0
            out.append(dict(name=d.name, port=port, path=d))
    used = {p["port"] for p in out if p["port"]}
    for p in out:                       # a profile folder made by hand has no port yet
        if not p["port"]:
            p["port"] = next(n for n in range(BASE_PORT + 1, BASE_PORT + 200) if n not in used)
            used.add(p["port"])
    return out


def add_profile(name: str) -> dict:
    """Create a profile and give it a port of its own. Returns it."""
    name = name.strip().lower()
    if not PROFILE_NAME.fullmatch(name) or name == "default":
        raise ValueError("A profile name is up to 20 lower-case letters, digits and hyphens, starting with a letter or digit.")
    if any(p["name"] == name for p in profiles()):
        raise ValueError(f"There is already a profile named {name}.")
    d = shared_dir() / "profiles" / name
    port = max(p["port"] for p in profiles()) + 1
    d.mkdir(parents=True)
    (d / "profile.json").write_text(json.dumps(dict(port=port)), encoding="utf-8")
    return dict(name=name, port=port, path=d)


def port() -> int:
    """The port this profile's pages are served on, unless another is asked for."""
    return next((p["port"] for p in profiles() if p["name"] == profile()), BASE_PORT)


def reader_host() -> str:
    """The network name of this profile's reader. The firmware takes the profile from the deck."""
    return "sumitsubo-" + profile() if profile() else "sumitsubo"


def rel(path: Path) -> str:
    """Path as stored in the database: relative to the data folder when inside it."""
    try:
        return str(Path(path).resolve().relative_to(data_dir().resolve()))
    except ValueError:
        return str(path)


def resolve(stored: str | None) -> Path | None:
    if not stored:
        return None
    p = Path(stored)
    return p if p.is_absolute() else data_dir() / p
