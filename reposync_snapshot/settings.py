"""Where this deployment's values come from.

Site-specific values belong with the deployment, not in this repository, so they
live in a TOML file in whatever directory `-c` names.  That directory is ROOT, and
everything else is derived from it or stated in the file.

A single mutable `settings` object rather than module constants, because `ROOT` is
not known until arguments are parsed.  `from . import GROUP` binds the value at
import time, so no amount of reassigning would reach the modules that did it --
the old test fixtures patching the same name in three places were the symptom.
Importing the *object* and reading `settings.group` resolves at call time instead.

The cost is global mutable state.  For a command that loads configuration once at
startup and never changes it, that is the proportionate trade against threading a
parameter through fifteen signatures.
"""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

CONFIG_NAME = "reposync.conf"

DEFAULT_GROUP = "csgdev"
DEFAULT_UMASK = "0002"
DEFAULT_BLOB_STORE = "nersc-sdr"
DEFAULT_NEXUS_USER = "admin"
DEFAULT_ARCHES = ["x86_64", "noarch"]


class ConfigError(Exception):
    """The config file exists but could not be used."""


@dataclass
class Settings:
    root: Path
    conf: Path                      # the dnf config
    snaproot: Path
    config_file: Optional[Path] = None      # None when none was found
    group: str = DEFAULT_GROUP
    umask: str = DEFAULT_UMASK
    nexus_blob_store: str = DEFAULT_BLOB_STORE
    nexus_user: str = DEFAULT_NEXUS_USER
    arches: list[str] = field(default_factory=lambda: list(DEFAULT_ARCHES))

    def umask_value(self) -> int:
        """The umask as the octal int os.umask wants.

        Kept apart from the string because the string is what --dry-run prints
        and what run.env records, where "0002" must stay "0002".
        """
        return int(self.umask, 8)


# Mutated in place by load(), never rebound -- importers do `from .settings import
# settings`, which copies the reference, so assigning a new object to this name
# would leave every one of them holding the placeholder.
settings = Settings(root=Path("."), conf=Path("."), snaproot=Path("."))


def find_config(given: Optional[str], fallback_root: Path) -> tuple[Path, Optional[Path]]:
    """Resolve -c into (root, config file or None).

    `-c` takes either the file or the directory holding it, because the two carry
    identical information and insisting on one of them only makes the common case
    longer to type.  A directory is searched for reposync.conf; a file is used as
    given and its parent becomes ROOT.

    With nothing given, ROOT is the fallback -- the script's own directory -- and
    the file is used if it happens to be there.  A deployment with the
    conventional layout therefore needs no configuration at all.
    """
    if given is None:
        candidate = fallback_root / CONFIG_NAME
        return fallback_root, candidate if candidate.is_file() else None

    path = Path(given)
    if path.is_dir():
        candidate = path / CONFIG_NAME
        return path, candidate if candidate.is_file() else None
    if path.is_file():
        return path.parent, path
    raise ConfigError(f"no such config file or directory: {given}")


def read(path: Path) -> dict[str, Any]:
    """Parse the file, or say which file and why rather than raising a traceback."""
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}")
    except OSError as exc:
        raise ConfigError(f"{path}: {exc.strerror}")


def _pick(env: str, table: dict, key: str, default: Any) -> Any:
    """Environment, then the file, then the built-in default.

    Command-line flags are applied by the caller, above all of these, since only
    the caller knows which were actually given.  An empty environment variable
    counts as unset, matching how GROUP and UMASK already behaved.
    """
    from_env = os.environ.get(env, "").strip()
    if from_env:
        return from_env
    if key in table:
        return table[key]
    return default


def load(
    config_arg: Optional[str] = None,
    snapshot_root_arg: Optional[str] = None,
    script_dir: Optional[Path] = None,
) -> Settings:
    """Resolve everything and install it as the module-level `settings`.

    Called once per run by each entry point, which is also what collapses the
    root and snapshot-root resolution that used to be copy-pasted three times.
    """
    from .snapshot import abspath

    fallback = Path(script_dir) if script_dir else Path(".")
    root, config_file = find_config(config_arg, fallback)
    root = Path(abspath(str(root)))

    data = read(config_file) if config_file else {}
    site = data.get("site", {}) or {}
    nexus = data.get("nexus", {}) or {}

    # A relative --snapshot-root resolves against the cwd, because that is what
    # anyone typing a path at a shell means.  A relative value in the file
    # resolves against ROOT instead: the file has no cwd, and writing
    # "snapshots" beside it should mean the directory beside it.
    if snapshot_root_arg:
        snaproot = Path(abspath(snapshot_root_arg))
    else:
        raw = str(site.get("snapshot-root") or "snapshots")
        snaproot = Path(abspath(raw if raw.startswith("/") else str(root / raw)))

    conf_raw = site.get("dnf-conf") or str(root / "dnf" / "dnf.conf")
    conf = Path(conf_raw if str(conf_raw).startswith("/") else str(root / conf_raw))

    arches = _pick("ARCHES", site, "arches", DEFAULT_ARCHES)
    if isinstance(arches, str):                 # from the environment
        arches = arches.split()

    # Mutated in place, never replaced.  Modules do `from .settings import
    # settings`, which binds the object; rebinding this name here would leave
    # every one of them holding the old one -- the same trap that made module
    # constants unworkable in the first place.
    settings.root = root
    settings.conf = conf
    settings.snaproot = snaproot
    settings.config_file = config_file
    settings.group = _pick("GROUP", site, "group", DEFAULT_GROUP)
    settings.umask = _pick("UMASK", site, "umask", DEFAULT_UMASK)
    settings.nexus_blob_store = _pick(
        "NEXUS_BLOB_STORE", nexus, "blob-store", DEFAULT_BLOB_STORE
    )
    settings.nexus_user = _pick("NEXUS_USER", nexus, "user", DEFAULT_NEXUS_USER)
    settings.arches = list(arches)

    # Unknown keys are ignored rather than rejected, so a config written for a
    # newer version does not stop an older one running.
    return settings
