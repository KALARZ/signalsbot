"""The operator's commands for the secrets: ``ksb secrets set|import`` and ``ksb unlock``.

They ask for the passphrase and the values with hidden prompts, and print only
the names of the secrets, never their values.
"""

from __future__ import annotations

import argparse
import getpass
from collections.abc import Mapping
from pathlib import Path

from ksb.observability.logging import REDACTOR
from ksb.security import unlocked, vault
from ksb.security.vault import SecretsError

MIN_MASKED = 4  # shorter values would mask unrelated text in the logs


def cmd_secrets_set(args: argparse.Namespace) -> int:
    path = unlocked.secrets_file()
    names = list(args.names or vault.NAMES)
    unknown = [name for name in names if not vault.is_secret_name(name)]
    if unknown:
        raise SecretsError(
            f"{', '.join(unknown)}: non è il nome di un segreto. Nomi validi: "
            f"{', '.join(vault.NAMES)} e KSB_PROVIDER_<NOME>_SECRET"
        )
    values, passphrase = _open_or_create(path)
    print(
        "Per ogni segreto incolla il valore e premi Invio (non si vede mentre scrivi). "
        "Solo Invio: resta com'è. Un trattino (-): lo togli."
    )
    for name in names:
        state = "impostato" if name in values else "non impostato"
        answer = getpass.getpass(f"{name} ({state}): ").strip()
        if answer == "-":
            values.pop(name, None)
        elif answer:
            values[name] = answer
            _mask({name: answer})
    _save(path, values, passphrase)
    print(f"Salvato in {path}: {_names(values)}.")
    print("Perché i processi li usino: 'ksb unlock', poi riavvia i processi già accesi.")
    return 0


def cmd_secrets_import(args: argparse.Namespace) -> int:
    source = Path(args.file)
    try:
        text = source.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SecretsError(f"file non trovato: {source}") from None
    imported, ignored = vault.secrets_in(vault.parse_env_file(text))
    if not imported:
        raise SecretsError(f"{source}: nessun segreto con un valore da importare")
    _mask(imported)
    path = unlocked.secrets_file()
    values, passphrase = _open_or_create(path)
    values.update(imported)
    _save(path, values, passphrase)
    print(f"Importati in {path}: {', '.join(sorted(imported))}.")
    if ignored:
        print(f"Ignorati perché non sono segreti: {', '.join(ignored)}.")
    print(f"Nel file ora ci sono: {_names(values)}.")
    print(
        f"Dopo aver controllato che il bot parta con 'ksb unlock', cancella {source}: "
        f"shred -u {source}"
    )
    return 0


def cmd_unlock(_args: argparse.Namespace) -> int:
    path = unlocked.secrets_file()
    if not path.exists():
        raise SecretsError(
            f"nessun file dei segreti in {path}: crealo con 'ksb secrets set' "
            "(o 'ksb secrets import' da un file .env)"
        )
    blob = path.read_bytes()
    values = vault.decrypt(blob, getpass.getpass("Passphrase: "))
    _mask(values)
    directory = unlocked.unlock_dir()
    processes = unlocked.write_unlocked(directory, values, mounts=unlocked.read_mounts())
    print(
        f"Sbloccato: segreti pronti in {directory} per {', '.join(processes)}. I processi in "
        "attesa partono entro pochi secondi; quelli già accesi tengono i segreti di prima "
        "finché non li riavvii."
    )
    return 0


def _open_or_create(path: Path) -> tuple[dict[str, str], str]:
    """The secrets in the file and its passphrase; for a new file, a new passphrase."""
    if path.exists():
        passphrase = getpass.getpass("Passphrase: ")
        values = vault.decrypt(path.read_bytes(), passphrase)
        _mask(values)
        return values, passphrase
    print(
        f"Nuovo file dei segreti: {path}. Scegli una passphrase di almeno "
        f"{vault.MIN_PASSPHRASE} caratteri e conservala in un posto sicuro (un password "
        "manager): senza di lei i segreti non si recuperano."
    )
    first = getpass.getpass("Nuova passphrase: ")
    vault.check_new_passphrase(first)
    if getpass.getpass("Ripeti la passphrase: ") != first:
        raise SecretsError("le due passphrase non coincidono: nulla è stato salvato")
    return {}, first


def _save(path: Path, values: Mapping[str, str], passphrase: str) -> None:
    unlocked.write_secrets_file(path, vault.encrypt(values, passphrase))


def _mask(values: Mapping[str, str]) -> None:
    for value in values.values():
        if len(value) >= MIN_MASKED:
            REDACTOR.add(value)


def _names(values: Mapping[str, str]) -> str:
    return ", ".join(sorted(values)) or "nessun segreto"
