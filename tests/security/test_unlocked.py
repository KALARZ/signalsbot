"""After ``ksb unlock``: one file per process in RAM, with only what that process needs."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from ksb.security import unlocked
from ksb.security.vault import SecretsError

VALUES = {
    "KSB_DATABASE_URL": "postgresql+psycopg://ksb:db-password@127.0.0.1:5432/ksb",
    "KSB_TELEGRAM_BOT_TOKEN": "123456:telegram-token",
    "KSB_BINANCE_TESTNET_API_KEY": "testnet-key",
    "KSB_BINANCE_TESTNET_API_SECRET": "testnet-secret",
    "KSB_BINANCE_API_KEY": "live-key",
    "KSB_BINANCE_API_SECRET": "live-secret",
    "KSB_TRADINGVIEW_WEBHOOK_SECRET": "webhook-secret",
    "KSB_PROVIDER_MYSIGNALS_SECRET": "provider-secret",
}
EXCHANGE = {
    "KSB_BINANCE_TESTNET_API_KEY",
    "KSB_BINANCE_TESTNET_API_SECRET",
    "KSB_BINANCE_API_KEY",
    "KSB_BINANCE_API_SECRET",
}


def _mounts(ram: Path) -> str:
    return (
        "overlay / overlay rw,relatime 0 0\n"
        "proc /proc proc rw,nosuid 0 0\n"
        f"tmpfs {ram} tmpfs rw,nosuid,nodev,mode=755 0 0\n"
    )


@pytest.fixture
def ram(tmp_path: Path) -> Path:
    folder = tmp_path / "run" / "ksb"
    folder.mkdir(parents=True)
    return folder


def test_each_process_gets_only_the_secrets_it_uses() -> None:
    files = unlocked.split_by_process(VALUES)

    assert set(files) == {"engine", "guardian", "telegram", "api", "cli"}
    assert set(files["engine"]) == {"KSB_DATABASE_URL", *EXCHANGE}
    assert set(files["guardian"]) == {"KSB_DATABASE_URL", "KSB_TELEGRAM_BOT_TOKEN", *EXCHANGE}
    assert set(files["telegram"]) == {"KSB_DATABASE_URL", "KSB_TELEGRAM_BOT_TOKEN"}
    assert set(files["api"]) == {
        "KSB_DATABASE_URL",
        "KSB_TRADINGVIEW_WEBHOOK_SECRET",
        "KSB_PROVIDER_MYSIGNALS_SECRET",
    }
    assert files["cli"] == VALUES


def test_unlock_writes_one_private_file_per_process(ram: Path) -> None:
    written = unlocked.write_unlocked(ram, VALUES, mounts=_mounts(ram))

    assert written == ["engine", "guardian", "telegram", "api", "cli"]
    for process in written:
        path = ram / process / "secrets.json"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert json.loads(path.read_text()) == unlocked.split_by_process(VALUES)[process]
    assert not [p for p in ram.rglob("*") if p.name.endswith(".tmp")]


def test_a_second_unlock_replaces_the_files(ram: Path) -> None:
    unlocked.write_unlocked(ram, VALUES, mounts=_mounts(ram))
    changed = {**VALUES, "KSB_TELEGRAM_BOT_TOKEN": "999:new-token"}

    unlocked.write_unlocked(ram, changed, mounts=_mounts(ram))

    assert unlocked.read_unlocked(ram, "telegram") == {
        "KSB_DATABASE_URL": VALUES["KSB_DATABASE_URL"],
        "KSB_TELEGRAM_BOT_TOKEN": "999:new-token",
    }


@pytest.mark.parametrize("filesystem", ["ext4", "overlay", "xfs"])
def test_unlock_refuses_a_folder_on_disk(ram: Path, filesystem: str) -> None:
    mounts = f"/dev/sda1 / {filesystem} rw 0 0\n"

    with pytest.raises(SecretsError, match="non è in RAM"):
        unlocked.write_unlocked(ram, VALUES, mounts=mounts)

    assert not list(ram.iterdir())


def test_the_deepest_mount_decides_where_the_folder_is(tmp_path: Path) -> None:
    disk = tmp_path / "run" / "ksb" / "disk"
    mounts = f"tmpfs {tmp_path} tmpfs rw 0 0\n/dev/sdb1 {disk} ext4 rw 0 0\n"

    assert unlocked.filesystem_of(tmp_path / "run" / "ksb", mounts) == "tmpfs"
    assert unlocked.filesystem_of(disk / "engine", mounts) == "ext4"


def test_mount_points_with_spaces_are_decoded(tmp_path: Path) -> None:
    folder = tmp_path / "with space"
    mounts = f"tmpfs {str(folder).replace(' ', chr(92) + '040')} tmpfs rw 0 0\n"

    assert unlocked.filesystem_of(folder / "ksb", mounts) == "tmpfs"


def test_unlock_needs_the_database_url(ram: Path) -> None:
    values = {k: v for k, v in VALUES.items() if k != "KSB_DATABASE_URL"}

    with pytest.raises(SecretsError, match="KSB_DATABASE_URL"):
        unlocked.write_unlocked(ram, values, mounts=_mounts(ram))


def test_a_folder_that_cannot_be_written_is_explained(ram: Path) -> None:
    (ram / "engine").write_text("")  # a file where the folder should be: mkdir fails

    with pytest.raises(SecretsError, match="tmpfiles"):
        unlocked.write_unlocked(ram, VALUES, mounts=_mounts(ram))


def test_a_process_reads_its_own_file_or_nothing_before_unlock(ram: Path) -> None:
    assert unlocked.read_unlocked(ram, "engine") is None

    unlocked.write_unlocked(ram, VALUES, mounts=_mounts(ram))

    assert unlocked.read_unlocked(ram, "engine") == unlocked.split_by_process(VALUES)["engine"]


def test_a_file_with_secrets_of_another_process_is_refused(ram: Path) -> None:
    (ram / "telegram").mkdir()
    (ram / "telegram" / "secrets.json").write_text(json.dumps(VALUES))

    with pytest.raises(SecretsError, match="KSB_BINANCE_API_KEY"):
        unlocked.read_unlocked(ram, "telegram")


# ---------------------------------------------------------------------- loading


def test_without_an_unlock_folder_the_secrets_come_from_the_environment() -> None:
    env = {"KSB_DATABASE_URL": "sqlite://", "KSB_TELEGRAM_BOT_TOKEN": "123:env-token"}

    secrets = unlocked.load_secrets("telegram", environ=env)

    assert secrets is not None
    assert secrets.telegram_bot_token is not None
    assert secrets.telegram_bot_token.get_secret_value() == "123:env-token"


def test_the_keys_of_the_real_account_are_never_read_from_the_environment() -> None:
    env = {
        "KSB_DATABASE_URL": "sqlite://",
        "KSB_BINANCE_API_KEY": "live-key",
        "KSB_BINANCE_API_SECRET": "live-secret",
        "KSB_BINANCE_TESTNET_API_KEY": "testnet-key",
    }

    secrets = unlocked.load_secrets("engine", environ=env)

    assert secrets is not None
    assert secrets.binance_api_key is None and secrets.binance_api_secret is None
    assert secrets.binance_testnet_api_key is not None


def test_with_an_unlock_folder_the_environment_is_ignored(ram: Path) -> None:
    unlocked.write_unlocked(ram, VALUES, mounts=_mounts(ram))
    env = {"KSB_UNLOCK_DIR": str(ram), "KSB_DATABASE_URL": "sqlite://", "KSB_BINANCE_API_KEY": "x"}

    secrets = unlocked.load_secrets("engine", environ=env)

    assert secrets is not None
    assert secrets.database_url.get_secret_value() == VALUES["KSB_DATABASE_URL"]
    assert secrets.binance_api_key is not None  # from the encrypted file: allowed
    assert secrets.binance_api_key.get_secret_value() == "live-key"
    assert secrets.telegram_bot_token is None  # the engine's file has no token


def test_a_command_refuses_while_the_secrets_are_locked(ram: Path) -> None:
    with pytest.raises(SecretsError, match="ksb unlock"):
        unlocked.load_secrets("cli", environ={"KSB_UNLOCK_DIR": str(ram)})


def test_a_process_waits_for_the_unlock(ram: Path) -> None:
    waits: list[int] = []

    def wait() -> bool:
        waits.append(1)
        if len(waits) == 3:
            unlocked.write_unlocked(ram, VALUES, mounts=_mounts(ram))
        return True

    secrets = unlocked.load_secrets("guardian", environ={"KSB_UNLOCK_DIR": str(ram)}, wait=wait)

    assert len(waits) == 3
    assert secrets is not None and secrets.telegram_bot_token is not None


def test_a_process_asked_to_stop_while_waiting_returns_nothing(ram: Path) -> None:
    secrets = unlocked.load_secrets(
        "engine", environ={"KSB_UNLOCK_DIR": str(ram)}, wait=lambda: False
    )

    assert secrets is None


def test_a_tool_reads_some_secrets_by_name_without_a_database(ram: Path) -> None:
    env = {"KSB_BINANCE_TESTNET_API_KEY": "t", "KSB_BINANCE_API_KEY": "live", "HOME": "/root"}
    assert unlocked.raw_values("cli", environ=env) == {"KSB_BINANCE_TESTNET_API_KEY": "t"}

    with pytest.raises(SecretsError, match="ksb unlock"):
        unlocked.raw_values("cli", environ={"KSB_UNLOCK_DIR": str(ram)})

    unlocked.write_unlocked(ram, VALUES, mounts=_mounts(ram))
    assert unlocked.raw_values("cli", environ={"KSB_UNLOCK_DIR": str(ram)}) == VALUES
