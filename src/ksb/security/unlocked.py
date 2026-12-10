"""The unlocked secrets: one file per process, in a folder in RAM.

``ksb unlock`` decrypts the secrets file and writes ``<folder>/<process>/secrets.json``
for each process, with only what that process uses: the Telegram bot and the
webhook API never see the exchange keys. In Docker each service mounts only its
own subfolder. The folder must be in RAM (tmpfs), so the decrypted secrets are
gone at the next reboot and never reach the disk.

A process finds the folder in ``KSB_UNLOCK_DIR``. Without it (development) the
secrets come from the environment, except the keys of the real account, which
are read only from the encrypted file.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path

from ksb.config.settings import Secrets
from ksb.security import vault
from ksb.security.vault import SecretsError

UNLOCK_DIR_ENV = "KSB_UNLOCK_DIR"
SECRETS_FILE_ENV = "KSB_SECRETS_FILE"
DEFAULT_UNLOCK_DIR = "/run/ksb"
DEFAULT_SECRETS_FILE = "secrets/ksb.secrets"
FILE_NAME = "secrets.json"
MOUNTS_FILE = Path("/proc/mounts")
RAM_FILESYSTEMS = ("tmpfs", "ramfs")
INSTALL_HINT = "le cartelle si creano con /etc/tmpfiles.d/ksb.conf (docs/INSTALL.md)"
LOCKED = "i segreti sono bloccati: esegui prima 'ksb unlock'"

EXCHANGE_KEYS = frozenset(
    {
        vault.BINANCE_TESTNET_API_KEY,
        vault.BINANCE_TESTNET_API_SECRET,
        vault.BINANCE_API_KEY,
        vault.BINANCE_API_SECRET,
    }
)
WEBHOOK = frozenset({vault.TRADINGVIEW_WEBHOOK_SECRET})
LIVE_KEYS = frozenset({vault.BINANCE_API_KEY, vault.BINANCE_API_SECRET})
#: What each process reads: the exchange keys only where orders are placed or cancelled,
#: the bot token where Telegram is used, the webhook secrets in the API alone. ``None``:
#: everything (the operator's commands, ``ksb ...``).
PROCESS_SECRETS: dict[str, frozenset[str] | None] = {
    "engine": frozenset({vault.DATABASE_URL}) | EXCHANGE_KEYS,
    "guardian": frozenset({vault.DATABASE_URL, vault.TELEGRAM_BOT_TOKEN}) | EXCHANGE_KEYS,
    "telegram": frozenset({vault.DATABASE_URL, vault.TELEGRAM_BOT_TOKEN}),
    "api": frozenset({vault.DATABASE_URL}) | WEBHOOK,
    "cli": None,
}


def uses(process: str, name: str) -> bool:
    names = PROCESS_SECRETS[process]
    if names is None:
        return True
    return name in names or (process == "api" and vault.PROVIDER.match(name) is not None)


def split_by_process(values: Mapping[str, str]) -> dict[str, dict[str, str]]:
    return {
        process: {name: value for name, value in values.items() if uses(process, name)}
        for process in PROCESS_SECRETS
    }


def unlock_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get(UNLOCK_DIR_ENV) or DEFAULT_UNLOCK_DIR)


def secrets_file(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get(SECRETS_FILE_ENV) or DEFAULT_SECRETS_FILE)


# ---------------------------------------------------------------------- writing


def filesystem_of(path: Path, mounts: str) -> str | None:
    """The filesystem type of ``path``: that of the deepest mount point containing it."""
    target = path.resolve()
    best: tuple[int, str] | None = None
    for line in mounts.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        point = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[1]))
        if (point == target or point in target.parents) and (
            best is None or len(point.parts) > best[0]
        ):
            best = (len(point.parts), fields[2])
    return None if best is None else best[1]


def write_unlocked(directory: Path, values: Mapping[str, str], *, mounts: str) -> list[str]:
    """Write each process's file in ``directory``, which must be in RAM. Returns the processes."""
    vault.check_values(values)
    if vault.DATABASE_URL not in values:
        raise SecretsError(
            f"manca {vault.DATABASE_URL}: ogni processo ne ha bisogno. "
            "Aggiungilo con 'ksb secrets set'"
        )
    filesystem = filesystem_of(directory, mounts)
    if filesystem not in RAM_FILESYSTEMS:
        raise SecretsError(
            f"{directory} non è in RAM (filesystem {filesystem or 'sconosciuto'}): i segreti "
            "decifrati non devono finire sul disco"
        )
    files = split_by_process(values)
    for process, subset in files.items():
        folder = directory / process
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            _write_private(folder / FILE_NAME, json.dumps(subset, sort_keys=True))
        except OSError as exc:
            raise SecretsError(
                f"non posso scrivere in {folder} ({exc.strerror}): {INSTALL_HINT}"
            ) from None
    return list(files)


def read_mounts() -> str:
    try:
        return MOUNTS_FILE.read_text(encoding="utf-8")
    except OSError:
        return ""  # not Linux: no folder counts as RAM, and unlock refuses


def _write_private(path: Path, text: str) -> None:
    """Replace ``path`` with ``text``, readable by its owner only, in one step."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def write_secrets_file(path: Path, blob: bytes) -> None:
    """Save the encrypted file, readable by its owner only, in a private folder."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(blob)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


# ---------------------------------------------------------------------- reading


def read_unlocked(directory: Path, process: str) -> dict[str, str] | None:
    """The secrets of ``process``, or None before ``ksb unlock``."""
    path = directory / process / FILE_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SecretsError(f"non posso leggere {path} ({exc.strerror})") from None
    try:
        values = json.loads(text)
    except ValueError:
        raise SecretsError(f"{path} non è valido: ripeti 'ksb unlock'") from None
    if not isinstance(values, dict):
        raise SecretsError(f"{path} non è valido: ripeti 'ksb unlock'")
    vault.check_values(values)
    foreign = sorted(name for name in values if not uses(process, name))
    if foreign:
        raise SecretsError(f"{path} contiene segreti non destinati a {process}: {foreign}")
    return values


def raw_values(process: str, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The secrets of ``process`` by name, for a tool that needs a few of them and no
    database. Raises ``SecretsError`` while locked. From the environment as
    ``load_secrets``: without the keys of the real account."""
    env = os.environ if environ is None else environ
    if not env.get(UNLOCK_DIR_ENV):
        return {
            name: value
            for name, value in env.items()
            if vault.is_secret_name(name) and value and name not in LIVE_KEYS
        }
    values = read_unlocked(unlock_dir(env), process)
    if values is None:
        raise SecretsError(LOCKED)
    return values


def load_secrets(
    process: str,
    *,
    environ: Mapping[str, str] | None = None,
    wait: Callable[[], bool] | None = None,
) -> Secrets | None:
    """The secrets of ``process``: from its unlocked file, or from the environment.

    With an unlock folder and no file yet: ``wait`` is called until the file
    appears (it returns False to give up: None is returned); without ``wait``
    the secrets are locked and ``SecretsError`` says to run ``ksb unlock``.
    """
    env = os.environ if environ is None else environ
    if not env.get(UNLOCK_DIR_ENV):
        try:
            return Secrets.from_env(env)
        except ValueError as exc:
            raise SecretsError(str(exc)) from None
    directory = unlock_dir(env)
    while True:
        values = read_unlocked(directory, process)
        if values is not None:
            return Secrets.from_mapping(values, live_keys=True)
        if wait is None:
            raise SecretsError(LOCKED)
        if not wait():
            return None
