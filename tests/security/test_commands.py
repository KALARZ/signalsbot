"""ksb secrets set | import, ksb unlock, and processes that start only once unlocked."""

from __future__ import annotations

import stat
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ksb import cli
from ksb.config.settings import Secrets
from ksb.security import unlocked, vault

PASSPHRASE = "a long enough passphrase"
DB_URL = "sqlite:///data/ksb.db"
TOKEN = "123456:telegram-token-value"


class Keyboard:
    """What the user types at the hidden prompts, in order; records the prompts."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"unexpected prompt {prompt!r}")
        return self.answers.pop(0)


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, Path]]:
    store = tmp_path / "secrets" / "ksb.secrets"
    ram = tmp_path / "run" / "ksb"
    ram.mkdir(parents=True)
    mounts = tmp_path / "mounts"
    mounts.write_text(f"/dev/sda1 / ext4 rw 0 0\ntmpfs {ram} tmpfs rw 0 0\n")
    monkeypatch.setenv("KSB_SECRETS_FILE", str(store))
    monkeypatch.delenv("KSB_UNLOCK_DIR", raising=False)
    monkeypatch.setattr(unlocked, "MOUNTS_FILE", mounts)
    monkeypatch.setattr(vault, "SCRYPT_N", 2**10)
    monkeypatch.setattr(cli, "configure_logging", lambda **_: None)
    yield store, ram


def _type(monkeypatch: pytest.MonkeyPatch, *answers: str) -> Keyboard:
    keyboard = Keyboard(*answers)
    monkeypatch.setattr("getpass.getpass", keyboard)
    return keyboard


def _store(values: dict[str, str], store: Path) -> None:
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_bytes(vault.encrypt(values, PASSPHRASE))


def _answers_for_every_name(**values: str) -> list[str]:
    return [values.get(name, "") for name in vault.NAMES]


# ---------------------------------------------------------------------- secrets set


def test_set_creates_the_encrypted_file(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, _ = paths
    answers = _answers_for_every_name(KSB_DATABASE_URL=DB_URL, KSB_TELEGRAM_BOT_TOKEN=TOKEN)
    keyboard = _type(monkeypatch, PASSPHRASE, PASSPHRASE, *answers)

    assert cli.main(["secrets", "set"]) == 0

    assert vault.decrypt(store.read_bytes(), PASSPHRASE) == {
        "KSB_DATABASE_URL": DB_URL,
        "KSB_TELEGRAM_BOT_TOKEN": TOKEN,
    }
    assert stat.S_IMODE(store.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.parent.stat().st_mode) == 0o700
    assert keyboard.prompts[2].startswith("KSB_DATABASE_URL (non impostato)")
    out = capsys.readouterr().out
    assert "KSB_DATABASE_URL" in out and "KSB_TELEGRAM_BOT_TOKEN" in out
    assert TOKEN not in out and DB_URL not in out


def test_set_refuses_two_different_new_passphrases(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, _ = paths
    _type(monkeypatch, PASSPHRASE, PASSPHRASE + "!")

    assert cli.main(["secrets", "set"]) == cli.EXIT_REFUSED

    assert not store.exists()
    assert "non coincidono" in capsys.readouterr().err


def test_set_refuses_a_short_new_passphrase(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _type(monkeypatch, "short", "short")

    assert cli.main(["secrets", "set"]) == cli.EXIT_REFUSED

    assert "almeno 12 caratteri" in capsys.readouterr().err


def test_set_keeps_replaces_and_removes(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = paths
    _store(
        {"KSB_DATABASE_URL": DB_URL, "KSB_TELEGRAM_BOT_TOKEN": TOKEN, "KSB_BINANCE_API_KEY": "k"},
        store,
    )
    answers = _answers_for_every_name(KSB_TELEGRAM_BOT_TOKEN="999:new", KSB_BINANCE_API_KEY="-")
    keyboard = _type(monkeypatch, PASSPHRASE, *answers)

    assert cli.main(["secrets", "set"]) == 0

    assert vault.decrypt(store.read_bytes(), PASSPHRASE) == {
        "KSB_DATABASE_URL": DB_URL,
        "KSB_TELEGRAM_BOT_TOKEN": "999:new",
    }
    assert keyboard.prompts[1].startswith("KSB_DATABASE_URL (impostato)")


def test_set_with_a_wrong_passphrase_changes_nothing(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, _ = paths
    _store({"KSB_DATABASE_URL": DB_URL}, store)
    before = store.read_bytes()
    _type(monkeypatch, "not the passphrase at all")

    assert cli.main(["secrets", "set"]) == cli.EXIT_REFUSED

    assert store.read_bytes() == before
    assert "passphrase sbagliata" in capsys.readouterr().err


def test_set_with_names_asks_only_for_them(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = paths
    _store({"KSB_DATABASE_URL": DB_URL}, store)
    keyboard = _type(monkeypatch, PASSPHRASE, "provider-secret")

    assert cli.main(["secrets", "set", "KSB_PROVIDER_MYSIGNALS_SECRET"]) == 0

    assert len(keyboard.prompts) == 2
    assert vault.decrypt(store.read_bytes(), PASSPHRASE) == {
        "KSB_DATABASE_URL": DB_URL,
        "KSB_PROVIDER_MYSIGNALS_SECRET": "provider-secret",
    }


def test_set_refuses_a_name_that_is_not_a_secret(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _type(monkeypatch)

    assert cli.main(["secrets", "set", "KSB_CONFIG"]) == cli.EXIT_REFUSED

    assert "KSB_CONFIG" in capsys.readouterr().err


# ---------------------------------------------------------------------- secrets import


def test_import_moves_the_secrets_of_an_env_file(
    paths: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store, _ = paths
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"KSB_DATABASE_URL={DB_URL}\nKSB_CONFIG=config/settings.yaml\n"
        f"KSB_TELEGRAM_BOT_TOKEN={TOKEN}\nKSB_BINANCE_API_KEY=\n"
    )
    _type(monkeypatch, PASSPHRASE, PASSPHRASE)

    assert cli.main(["secrets", "import", str(env_file)]) == 0

    assert vault.decrypt(store.read_bytes(), PASSPHRASE) == {
        "KSB_DATABASE_URL": DB_URL,
        "KSB_TELEGRAM_BOT_TOKEN": TOKEN,
    }
    out = capsys.readouterr().out
    assert "KSB_DATABASE_URL" in out and "KSB_CONFIG" in out and "shred" in out
    assert TOKEN not in out and DB_URL not in out
    assert env_file.exists()  # deleting it is the user's step, after checking


def test_import_into_an_existing_file_adds_and_replaces(
    paths: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = paths
    _store({"KSB_DATABASE_URL": "sqlite://old", "KSB_BINANCE_API_KEY": "live"}, store)
    env_file = tmp_path / ".env"
    env_file.write_text(f"KSB_DATABASE_URL={DB_URL}\n")
    _type(monkeypatch, PASSPHRASE)

    assert cli.main(["secrets", "import", str(env_file)]) == 0

    assert vault.decrypt(store.read_bytes(), PASSPHRASE) == {
        "KSB_DATABASE_URL": DB_URL,
        "KSB_BINANCE_API_KEY": "live",
    }


def test_import_of_a_missing_file_is_refused(
    paths: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _type(monkeypatch)

    assert cli.main(["secrets", "import", str(tmp_path / "missing.env")]) == cli.EXIT_REFUSED


# ---------------------------------------------------------------------- unlock


def test_unlock_writes_the_files_of_the_processes(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, ram = paths
    monkeypatch.setenv("KSB_UNLOCK_DIR", str(ram))
    _store({"KSB_DATABASE_URL": DB_URL, "KSB_TELEGRAM_BOT_TOKEN": TOKEN}, store)
    _type(monkeypatch, PASSPHRASE)

    assert cli.main(["unlock"]) == 0

    assert unlocked.read_unlocked(ram, "telegram") == {
        "KSB_DATABASE_URL": DB_URL,
        "KSB_TELEGRAM_BOT_TOKEN": TOKEN,
    }
    assert unlocked.read_unlocked(ram, "engine") == {"KSB_DATABASE_URL": DB_URL}
    out = capsys.readouterr().out
    assert "Sbloccato" in out and TOKEN not in out


def test_unlock_without_a_secrets_file_says_how_to_create_it(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, ram = paths
    monkeypatch.setenv("KSB_UNLOCK_DIR", str(ram))
    _type(monkeypatch)

    assert cli.main(["unlock"]) == cli.EXIT_REFUSED

    assert "ksb secrets set" in capsys.readouterr().err


def test_unlock_with_a_wrong_passphrase_writes_nothing(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ram = paths
    monkeypatch.setenv("KSB_UNLOCK_DIR", str(ram))
    _store({"KSB_DATABASE_URL": DB_URL}, store)
    _type(monkeypatch, "not the passphrase at all")

    assert cli.main(["unlock"]) == cli.EXIT_REFUSED

    assert not list(ram.iterdir())


def test_unlock_refuses_a_folder_on_disk(
    paths: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store, _ = paths
    disk = tmp_path / "on-disk"
    monkeypatch.setenv("KSB_UNLOCK_DIR", str(disk))
    _store({"KSB_DATABASE_URL": DB_URL}, store)
    _type(monkeypatch, PASSPHRASE)

    assert cli.main(["unlock"]) == cli.EXIT_REFUSED

    assert "non è in RAM" in capsys.readouterr().err


# ---------------------------------------------------------------------- processes


def test_a_command_refuses_while_the_secrets_are_locked(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, ram = paths
    monkeypatch.setenv("KSB_UNLOCK_DIR", str(ram))

    assert cli.main(["status"]) == cli.EXIT_REFUSED

    assert "ksb unlock" in capsys.readouterr().err


def test_a_process_starts_once_unlocked_with_its_own_secrets(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ram = paths
    monkeypatch.setenv("KSB_UNLOCK_DIR", str(ram))
    monkeypatch.setattr(cli, "UNLOCK_POLL_SECONDS", 0.01)
    started: list[Secrets] = []

    def fake_engine(_args: Any, secrets: Secrets) -> int:
        started.append(secrets)
        return 0

    monkeypatch.setattr(cli, "cmd_engine", fake_engine)
    result: list[int] = []
    thread = threading.Thread(target=lambda: result.append(cli.main(["engine"])))
    thread.start()
    time.sleep(0.1)
    assert not started  # still waiting for the unlock

    unlocked.write_unlocked(
        ram,
        {"KSB_DATABASE_URL": DB_URL, "KSB_TELEGRAM_BOT_TOKEN": TOKEN, "KSB_BINANCE_API_KEY": "k"},
        mounts=unlocked.MOUNTS_FILE.read_text(),
    )
    thread.join(timeout=5)

    assert result == [0]
    assert started[0].database_url.get_secret_value() == DB_URL
    assert started[0].telegram_bot_token is None  # not in the engine's file
    assert started[0].binance_api_key is not None
