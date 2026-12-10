"""The encrypted secrets file: AES-256-GCM, key from the passphrase with scrypt."""

from __future__ import annotations

import json

import pytest

from ksb.config.settings import Secrets
from ksb.security import vault
from ksb.security.vault import SecretsError

FAST = 2**10  # scrypt cost for the tests; the real files use vault.SCRYPT_N
PASSPHRASE = "correct horse battery"
VALUES = {
    "KSB_DATABASE_URL": "postgresql+psycopg://ksb:db-password-123@127.0.0.1:5432/ksb",
    "KSB_TELEGRAM_BOT_TOKEN": "123456:telegram-token-abc",
    "KSB_BINANCE_API_KEY": "live-key-xyz",
}


def test_what_is_encrypted_comes_back_with_the_same_passphrase() -> None:
    blob = vault.encrypt(VALUES, PASSPHRASE, n=FAST)

    assert vault.decrypt(blob, PASSPHRASE) == VALUES


def test_the_file_holds_no_value_in_clear() -> None:
    blob = vault.encrypt(VALUES, PASSPHRASE, n=FAST)

    for value in VALUES.values():
        assert value.encode() not in blob
    assert b"db-password-123" not in blob
    header = json.loads(blob)
    assert (header["format"], header["version"], header["kdf"]) == ("ksb-secrets", 1, "scrypt")


def test_a_wrong_passphrase_is_refused() -> None:
    blob = vault.encrypt(VALUES, PASSPHRASE, n=FAST)

    with pytest.raises(SecretsError, match="passphrase sbagliata"):
        vault.decrypt(blob, "correct horse battery!")


@pytest.mark.parametrize(
    ("field", "value"),
    [("n", 2**11), ("salt", "AAAAAAAAAAAAAAAAAAAAAA=="), ("ciphertext", None), ("nonce", None)],
)
def test_a_file_changed_after_encryption_is_refused(field: str, value: object) -> None:
    data = json.loads(vault.encrypt(VALUES, PASSPHRASE, n=FAST))
    if value is None:  # flip one character of the base64 text
        text = data[field]
        value = ("B" if text[0] == "A" else "A") + text[1:]
    data[field] = value

    with pytest.raises(SecretsError):
        vault.decrypt(json.dumps(data).encode(), PASSPHRASE)


@pytest.mark.parametrize("blob", [b"", b"not json", b"[]", b'{"format": "other"}'])
def test_a_file_that_is_not_a_secrets_file_is_refused(blob: bytes) -> None:
    with pytest.raises(SecretsError, match="non è un file dei segreti valido"):
        vault.decrypt(blob, PASSPHRASE)


def test_the_cost_of_scrypt_is_bounded() -> None:
    data = json.loads(vault.encrypt(VALUES, PASSPHRASE, n=FAST))
    data["n"] = 2**30  # gigabytes of memory to try a passphrase

    with pytest.raises(SecretsError, match="non è un file dei segreti valido"):
        vault.decrypt(json.dumps(data).encode(), PASSPHRASE)


def test_each_encryption_is_different() -> None:
    first = json.loads(vault.encrypt(VALUES, PASSPHRASE, n=FAST))
    second = json.loads(vault.encrypt(VALUES, PASSPHRASE, n=FAST))

    assert first["salt"] != second["salt"] and first["nonce"] != second["nonce"]
    assert first["ciphertext"] != second["ciphertext"]


def test_the_real_cost_is_the_documented_one() -> None:
    assert (vault.SCRYPT_N, vault.SCRYPT_R, vault.SCRYPT_P) == (2**17, 8, 1)


@pytest.mark.parametrize(
    "name", ["KSB_CONFIG", "PATH", "ksb_database_url", "KSB_PROVIDER__SECRET", "KSB_BINANCE"]
)
def test_only_the_names_of_secrets_are_accepted(name: str) -> None:
    with pytest.raises(SecretsError, match=name):
        vault.encrypt({**VALUES, name: "x"}, PASSPHRASE, n=FAST)


def test_the_secrets_of_webhook_providers_are_accepted() -> None:
    values = {**VALUES, "KSB_PROVIDER_MYSIGNALS_SECRET": "provider-secret"}

    assert vault.decrypt(vault.encrypt(values, PASSPHRASE, n=FAST), PASSPHRASE) == values


def test_every_name_of_the_file_is_read_by_the_processes() -> None:
    values = {name: f"value-of-{name}" for name in vault.NAMES}

    secrets = Secrets.from_mapping(values, live_keys=True)

    read = {item for item in secrets.secret_values()} | {secrets.database_url.get_secret_value()}
    assert read == set(values.values())


@pytest.mark.parametrize("value", ["", "   ", "two\nlines"])
def test_empty_or_multiline_values_are_refused(value: str) -> None:
    with pytest.raises(SecretsError, match="KSB_TELEGRAM_BOT_TOKEN"):
        vault.encrypt({**VALUES, "KSB_TELEGRAM_BOT_TOKEN": value}, PASSPHRASE, n=FAST)


@pytest.mark.parametrize(
    ("passphrase", "error"),
    [("short", "almeno 12 caratteri"), ("            ", "almeno 12 caratteri")],
)
def test_a_new_passphrase_must_be_long_enough(passphrase: str, error: str) -> None:
    with pytest.raises(SecretsError, match=error):
        vault.check_new_passphrase(passphrase)


def test_the_passphrase_is_compared_after_unicode_normalization() -> None:
    composed, decomposed = "perché la mia passphrase", "perché la mia passphrase"
    blob = vault.encrypt(VALUES, composed, n=FAST)

    assert vault.decrypt(blob, decomposed) == VALUES


# ---------------------------------------------------------------------- .env import


def test_an_env_file_is_read_as_the_shell_would() -> None:
    text = "\n".join(
        [
            "# comment",
            "",
            "KSB_DATABASE_URL=postgresql+psycopg://ksb:pw@127.0.0.1:5432/ksb",
            "export KSB_TELEGRAM_BOT_TOKEN='123:abc'",
            'KSB_BINANCE_TESTNET_API_KEY="test key"',
            "KSB_BINANCE_TESTNET_API_SECRET=secret # a note",
            "KSB_BINANCE_API_KEY=",
            "KSB_CONFIG=config/settings.yaml",
        ]
    )

    assert vault.parse_env_file(text) == {
        "KSB_DATABASE_URL": "postgresql+psycopg://ksb:pw@127.0.0.1:5432/ksb",
        "KSB_TELEGRAM_BOT_TOKEN": "123:abc",
        "KSB_BINANCE_TESTNET_API_KEY": "test key",
        "KSB_BINANCE_TESTNET_API_SECRET": "secret",
        "KSB_BINANCE_API_KEY": "",
        "KSB_CONFIG": "config/settings.yaml",
    }


def test_a_line_of_an_env_file_without_equal_sign_is_refused_without_echoing_it() -> None:
    with pytest.raises(SecretsError, match="riga 2") as caught:
        vault.parse_env_file("KSB_CONFIG=x\nsome-pasted-secret\n")

    assert "some-pasted-secret" not in str(caught.value)


def test_from_an_env_file_only_the_secrets_with_a_value_are_imported() -> None:
    parsed = {
        "KSB_DATABASE_URL": "sqlite:///data/ksb.db",
        "KSB_BINANCE_API_KEY": "",
        "KSB_CONFIG": "config/settings.yaml",
        "HOME": "/root",
    }

    imported, ignored = vault.secrets_in(parsed)

    assert imported == {"KSB_DATABASE_URL": "sqlite:///data/ksb.db"}
    assert ignored == ["KSB_CONFIG"]
