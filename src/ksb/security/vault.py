"""The secrets file: AES-256-GCM, with the key derived from a passphrase by scrypt.

The file is JSON: the scrypt parameters, the salt and the nonce in clear, and the
ciphertext of the secrets (themselves a JSON object of name → value). The clear
part is authenticated with the ciphertext, so a file changed after encryption, or
encrypted with another passphrase, is refused as a whole.

The names are those of the environment variables used in development
(``.env.example``). Only those names are accepted: a typo would otherwise create a
secret that nothing reads.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FORMAT = "ksb-secrets"
VERSION = 1
SCRYPT_N = 2**17  # 128 MiB and a fraction of a second per attempt
SCRYPT_R = 8
SCRYPT_P = 1
N_RANGE = (2**10, 2**18)  # what a file may ask for: the tests' cost up to 256 MiB
SALT_BYTES = 16
NONCE_BYTES = 12
KEY_BYTES = 32
MIN_PASSPHRASE = 12

# The names of the secrets (S105: names, not values).
DATABASE_URL = "KSB_DATABASE_URL"
TELEGRAM_BOT_TOKEN = "KSB_TELEGRAM_BOT_TOKEN"  # noqa: S105
BINANCE_TESTNET_API_KEY = "KSB_BINANCE_TESTNET_API_KEY"
BINANCE_TESTNET_API_SECRET = "KSB_BINANCE_TESTNET_API_SECRET"  # noqa: S105
BINANCE_API_KEY = "KSB_BINANCE_API_KEY"
BINANCE_API_SECRET = "KSB_BINANCE_API_SECRET"  # noqa: S105
TRADINGVIEW_WEBHOOK_SECRET = "KSB_TRADINGVIEW_WEBHOOK_SECRET"  # noqa: S105
#: The secrets in the order ``ksb secrets set`` asks for them.
NAMES = (
    DATABASE_URL,
    TELEGRAM_BOT_TOKEN,
    BINANCE_TESTNET_API_KEY,
    BINANCE_TESTNET_API_SECRET,
    BINANCE_API_KEY,
    BINANCE_API_SECRET,
    TRADINGVIEW_WEBHOOK_SECRET,
)
PROVIDER = re.compile(r"^KSB_PROVIDER_[A-Z0-9][A-Z0-9_]{0,39}_SECRET$")
INVALID = "non è un file dei segreti valido"


class SecretsError(Exception):
    """The secrets cannot be read or written as asked. The message says why (in Italian)."""


def is_secret_name(name: str) -> bool:
    return name in NAMES or PROVIDER.match(name) is not None


def check_new_passphrase(passphrase: str) -> None:
    if len(passphrase.strip()) < MIN_PASSPHRASE:
        raise SecretsError(f"la passphrase deve avere almeno {MIN_PASSPHRASE} caratteri")


def check_values(values: Mapping[str, str]) -> None:
    for name, value in values.items():
        if not is_secret_name(name):
            raise SecretsError(f"{name} non è il nome di un segreto")
        if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
            raise SecretsError(f"{name}: valore vuoto o su più righe")


def encrypt(values: Mapping[str, str], passphrase: str, *, n: int | None = None) -> bytes:
    """The file's bytes for ``values``, encrypted with ``passphrase``."""
    check_values(values)
    salt, nonce = os.urandom(SALT_BYTES), os.urandom(NONCE_BYTES)
    header: dict[str, Any] = {
        "format": FORMAT,
        "version": VERSION,
        "kdf": "scrypt",
        "n": SCRYPT_N if n is None else n,
        "r": SCRYPT_R,
        "p": SCRYPT_P,
        "salt": _b64(salt),
    }
    key = _derive(passphrase, salt, header["n"], header["r"], header["p"])
    plaintext = json.dumps(dict(values), sort_keys=True).encode()
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, _canonical(header))
    document = {**header, "nonce": _b64(nonce), "ciphertext": _b64(ciphertext)}
    return (json.dumps(document, indent=1) + "\n").encode()


def decrypt(blob: bytes, passphrase: str) -> dict[str, str]:
    """The secrets in the file. ``SecretsError`` for a wrong passphrase or a changed file."""
    try:
        document = json.loads(blob)
        header = {key: document[key] for key in ("format", "version", "kdf", "n", "r", "p", "salt")}
        valid = (
            header["format"] == FORMAT
            and header["version"] == VERSION
            and header["kdf"] == "scrypt"
            and all(type(header[key]) is int for key in ("n", "r", "p"))
            and N_RANGE[0] <= header["n"] <= N_RANGE[1]
            and header["n"] & (header["n"] - 1) == 0
            and (header["r"], header["p"]) == (SCRYPT_R, SCRYPT_P)
        )
        if not valid:
            raise SecretsError(INVALID)
        salt = _unb64(header["salt"])
        nonce, ciphertext = _unb64(document["nonce"]), _unb64(document["ciphertext"])
        if len(salt) != SALT_BYTES or len(nonce) != NONCE_BYTES:
            raise SecretsError(INVALID)
    except (ValueError, TypeError, KeyError, binascii.Error):  # JSONDecodeError is a ValueError
        raise SecretsError(INVALID) from None
    key = _derive(passphrase, salt, header["n"], header["r"], header["p"])
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, _canonical(header))
    except InvalidTag:
        raise SecretsError("passphrase sbagliata, oppure file dei segreti modificato") from None
    values = json.loads(plaintext)
    if not isinstance(values, dict):
        raise SecretsError(INVALID)
    check_values(values)
    return values


# ---------------------------------------------------------------------- .env files


def parse_env_file(text: str) -> dict[str, str]:
    """``NAME=value`` lines as the shell reads them: comments, ``export`` and quotes.

    An error names the line, never its text: it may hold a secret.
    """
    result: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        name, sep, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise SecretsError(f"riga {number}: non è nella forma NOME=valore")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        result[name] = value
    return result


def secrets_in(parsed: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """The secrets with a value, and the other ``KSB_`` names, which are not secrets."""
    imported = {name: value for name, value in parsed.items() if is_secret_name(name) and value}
    ignored = sorted(
        name for name in parsed if name.startswith("KSB_") and not is_secret_name(name)
    )
    return imported, ignored


# ---------------------------------------------------------------------- helpers


def _derive(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    text = unicodedata.normalize("NFC", passphrase).encode("utf-8")
    memory = 128 * r * (n + p + 2) + 2**20
    return hashlib.scrypt(text, salt=salt, n=n, r=r, p=p, maxmem=memory, dklen=KEY_BYTES)


def _canonical(header: Mapping[str, Any]) -> bytes:
    return json.dumps(dict(header), sort_keys=True, separators=(",", ":")).encode()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: Any) -> bytes:
    if not isinstance(text, str):
        raise TypeError("not base64 text")
    return base64.b64decode(text, validate=True)
