import io
import json
import subprocess
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from click.testing import CliRunner
from textual.widgets import Label, Static

from roostr.application.use_cases.check_updates import (
    NO_UPDATE_CHECK_ENV,
    CheckUpdatesUseCase,
)
from roostr.cli import main as cli_main
from roostr.domain.enums import InstallMethod
from roostr.domain.models import InstallInfo, ReleaseInfo, is_newer_version, parse_semver
from roostr.infrastructure.launchd import LaunchdServiceAdapter
from roostr.infrastructure.storage import SQLiteStorage
from roostr.infrastructure.systemd import SystemdUserServiceAdapter
from roostr.infrastructure.updater import GitHubReleaseAdapter, PackageInstallerAdapter
from roostr.ui.app import RoostrApp
from roostr.ui.screens.update_modal import UpdateModal


class _FakeReleaseLookup:
    def __init__(self, release: ReleaseInfo | None):
        self.release = release
        self.calls = 0

    def fetch_latest_release(self) -> ReleaseInfo | None:
        self.calls += 1
        return self.release


class _FakeInstaller:
    def __init__(self, install_info: InstallInfo, upgrade_result: tuple[bool, str] = (True, "ok")):
        self.install_info = install_info
        self.upgrade_result = upgrade_result
        self.upgrade_calls = 0

    def detect_install(self) -> InstallInfo:
        return self.install_info

    def upgrade(self) -> tuple[bool, str]:
        self.upgrade_calls += 1
        return self.upgrade_result


class _FakeDaemonService:
    def __init__(self, running: bool = True, fail_restart: bool = False):
        self.running = running
        self.fail_restart = fail_restart
        self.restart_calls = 0

    def install(self) -> Path:
        return Path("/tmp/fake.plist")

    def uninstall(self) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def restart(self) -> None:
        self.restart_calls += 1
        if self.fail_restart:
            raise RuntimeError("launchctl load failed")

    def is_running(self) -> bool:
        return self.running


def _sample_release(version: str = "v0.8.0") -> ReleaseInfo:
    return ReleaseInfo(
        version=version,
        title=f"{version} — Update Notifications",
        url=f"https://github.com/tiagoornelas/roostr/releases/tag/{version}",
        notes="## What's Changed\n- Adds update check and roostr update.",
    )


def _auto_install_info() -> InstallInfo:
    return InstallInfo(
        method=InstallMethod.UV_TOOL_PYPI,
        upgrade_command="uv tool upgrade roostr",
        can_auto_upgrade=True,
    )


def test_semver_parsing_and_comparison():
    assert parse_semver("v0.8.0") == ((0, 8, 0), 1, "")
    assert parse_semver("0.8.0-rc.1") == ((0, 8, 0), 0, "rc.1")
    assert parse_semver("not-a-version") is None

    assert is_newer_version("v0.8.0", "0.7.0") is True
    assert is_newer_version("0.7.0", "0.7.0") is False
    assert is_newer_version("0.6.9", "0.7.0") is False
    assert is_newer_version("0.8.0", "0.8.0-rc.1") is True
    assert is_newer_version("0.8.0-rc.1", "0.8.0") is False
    assert is_newer_version("invalid", "0.7.0") is False


def test_check_updates_cache_ttl_failure_cooldown_and_pre_spawn_stamp(tmp_path: Path):
    storage = SQLiteStorage(tmp_path / "cache.db")
    lookup = _FakeReleaseLookup(_sample_release("v0.8.0"))
    installer = _FakeInstaller(_auto_install_info())
    uc = CheckUpdatesUseCase(storage=storage, release_lookup=lookup, installer=installer, current_version="0.7.0")

    t0 = datetime(2026, 12, 5, 10, 0)
    assert uc.is_cache_stale(t0) is True
    assert uc.get_cached_update() is None

    info = uc.check(now=t0)
    assert info is not None
    assert info.update_available is True
    assert info.latest_version == "0.8.0"
    assert lookup.calls == 1
    assert uc.is_cache_stale(t0 + timedelta(hours=23)) is False
    assert uc.check(now=t0 + timedelta(hours=12)) is not None
    assert lookup.calls == 1

    t1 = t0 + timedelta(hours=25)
    assert uc.is_cache_stale(t1) is True
    uc.mark_refresh_started(t1)
    assert uc.is_cache_stale(t1 + timedelta(minutes=10)) is False
    assert uc.get_cached_update() is not None

    lookup.release = None
    t2 = t1 + timedelta(hours=2)
    assert uc.check(now=t2) is None
    assert uc.is_cache_stale(t2 + timedelta(minutes=30)) is False
    assert uc.is_cache_stale(t2 + timedelta(hours=1, minutes=1)) is True
    assert uc.get_cached_update() is not None


def test_perform_update_success_daemon_states_and_failures(tmp_path: Path):
    storage = SQLiteStorage(tmp_path / "upgrade.db")
    lookup = _FakeReleaseLookup(_sample_release("v0.8.0"))
    installer = _FakeInstaller(_auto_install_info())
    daemon = _FakeDaemonService(running=True)
    uc = CheckUpdatesUseCase(
        storage=storage,
        release_lookup=lookup,
        installer=installer,
        daemon_service=daemon,
        current_version="0.7.0",
    )

    res = uc.perform_update()
    assert res.success is True
    assert res.upgraded is True
    assert res.daemon_restarted is True
    assert installer.upgrade_calls == 1
    assert daemon.restart_calls == 1

    daemon_stopped = _FakeDaemonService(running=False)
    uc_stopped = CheckUpdatesUseCase(
        storage=storage,
        release_lookup=lookup,
        installer=_FakeInstaller(_auto_install_info()),
        daemon_service=daemon_stopped,
        current_version="0.7.0",
    )
    res_stopped = uc_stopped.perform_update()
    assert res_stopped.success is True
    assert res_stopped.upgraded is True
    assert res_stopped.daemon_restarted is False
    assert daemon_stopped.restart_calls == 0

    daemon_fail = _FakeDaemonService(running=True, fail_restart=True)
    uc_partial = CheckUpdatesUseCase(
        storage=storage,
        release_lookup=lookup,
        installer=_FakeInstaller(_auto_install_info()),
        daemon_service=daemon_fail,
        current_version="0.7.0",
    )
    res_partial = uc_partial.perform_update()
    assert res_partial.success is False
    assert res_partial.upgraded is True
    assert res_partial.daemon_restarted is False
    assert res_partial.daemon_error == "launchctl load failed"

    uc_current = CheckUpdatesUseCase(
        storage=storage,
        release_lookup=_FakeReleaseLookup(_sample_release("v0.7.0")),
        installer=_FakeInstaller(_auto_install_info()),
        daemon_service=daemon,
        current_version="0.7.0",
    )
    res_current = uc_current.perform_update()
    assert res_current.success is True
    assert res_current.already_up_to_date is True
    assert res_current.upgraded is False

    manual_installer = _FakeInstaller(
        InstallInfo(
            method=InstallMethod.UV_TOOL_LOCAL,
            upgrade_command="git -C /repo pull && uv tool install --force /repo",
            can_auto_upgrade=False,
        )
    )
    uc_manual = CheckUpdatesUseCase(
        storage=storage,
        release_lookup=lookup,
        installer=manual_installer,
        current_version="0.7.0",
    )
    res_manual = uc_manual.perform_update()
    assert res_manual.success is False
    assert manual_installer.upgrade_calls == 0


def test_github_release_adapter_parses_handles_network_error_and_preserves_host_leak():
    payload = json.dumps(
        {
            "tag_name": "v0.8.0",
            "name": "v0.8.0 — Updates",
            "html_url": "https://github.com/tiagoornelas/roostr/releases/tag/v0.8.0",
            "body": "Release notes",
        }
    ).encode("utf-8")

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    adapter = GitHubReleaseAdapter(opener=lambda req, timeout: _FakeResp(payload))
    rel = adapter.fetch_latest_release()
    assert rel is not None
    assert rel.version == "v0.8.0"
    assert rel.title == "v0.8.0 — Updates"

    def _raise_url_error(req, timeout):
        raise urllib.error.URLError("offline")

    assert GitHubReleaseAdapter(opener=_raise_url_error).fetch_latest_release() is None

    with pytest.raises(AssertionError, match="unmocked network request"):
        GitHubReleaseAdapter().fetch_latest_release()


def test_package_installer_adapter_detects_all_install_methods_and_runs_upgrade():
    pypi = PackageInstallerAdapter(
        direct_url_reader=lambda: None,
        sys_prefix="/Users/me/.local/share/uv/tools/roostr",
        which_fn=lambda name: f"/usr/local/bin/{name}",
        cmd_runner=lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "upgraded", ""),
    )
    info = pypi.detect_install()
    assert info.method == InstallMethod.UV_TOOL_PYPI
    assert info.can_auto_upgrade is True
    assert pypi.upgrade() == (True, "upgraded")

    git_uv = PackageInstallerAdapter(
        direct_url_reader=lambda: {
            "url": "https://github.com/tiagoornelas/roostr.git",
            "vcs_info": {"vcs": "git"},
        },
        sys_prefix="/Users/me/.local/share/uv/tools/roostr",
    )
    assert git_uv.detect_install().method == InstallMethod.UV_TOOL_GIT
    assert git_uv.detect_install().can_auto_upgrade is True

    local = PackageInstallerAdapter(
        direct_url_reader=lambda: {"url": "file:///Users/me/dev/roostr"},
        sys_prefix="/Users/me/.local/share/uv/tools/roostr",
    )
    assert local.detect_install().method == InstallMethod.UV_TOOL_LOCAL
    assert local.detect_install().can_auto_upgrade is False

    pipx = PackageInstallerAdapter(
        direct_url_reader=lambda: None,
        sys_prefix="/Users/me/.local/pipx/venvs/roostr",
    )
    assert pipx.detect_install().method == InstallMethod.PIPX
    assert pipx.detect_install().can_auto_upgrade is True

    unknown = PackageInstallerAdapter(direct_url_reader=lambda: None, sys_prefix="/opt/custom")
    assert unknown.detect_install().method == InstallMethod.UNKNOWN
    assert unknown.detect_install().can_auto_upgrade is False


def test_daemon_restart_raises_on_nonzero_exit(tmp_path: Path):
    def _fail_runner(cmd, **kw):
        if "load" in cmd or "restart" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "permission denied")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    launchd = LaunchdServiceAdapter(
        agents_dir=tmp_path / "agents",
        logs_dir=tmp_path / "logs",
        binary_path="/usr/local/bin/roostr",
        cmd_runner=_fail_runner,
    )
    with pytest.raises(RuntimeError, match="permission denied"):
        launchd.restart()

    systemd = SystemdUserServiceAdapter(
        unit_dir=tmp_path / "systemd",
        binary_path="/usr/local/bin/roostr",
        cmd_runner=_fail_runner,
    )
    with pytest.raises(RuntimeError, match="permission denied"):
        systemd.restart()


def test_cli_emits_stderr_notice_without_corrupting_json_and_respects_suppression(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "cli_update.db"
    storage = SQLiteStorage(db_path)
    uc = CheckUpdatesUseCase(
        storage=storage,
        release_lookup=_FakeReleaseLookup(_sample_release("v9.9.0")),
        installer=_FakeInstaller(_auto_install_info()),
        current_version="0.7.0",
    )
    uc.check()

    runner = CliRunner()
    res = runner.invoke(cli_main, ["--db", str(db_path), "job", "list", "--json"])
    assert res.exit_code == 0
    assert json.loads(res.stdout) == []
    assert "Update available:" in res.stderr
    assert "roostr update" in res.stderr

    monkeypatch.setenv(NO_UPDATE_CHECK_ENV, "1")
    res_optout = runner.invoke(cli_main, ["--db", str(db_path), "job", "list", "--json"])
    assert res_optout.exit_code == 0
    assert res_optout.stderr == ""
    monkeypatch.delenv(NO_UPDATE_CHECK_ENV)

    res_tick = runner.invoke(cli_main, ["--db", str(db_path), "daemon", "tick"])
    assert res_tick.exit_code == 0
    assert "Update available:" not in res_tick.stderr


def test_cli_update_command_check_and_upgrade_json_parity(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "cli_cmd.db"
    fake_lookup = _FakeReleaseLookup(_sample_release("v9.9.0"))
    fake_installer = _FakeInstaller(_auto_install_info())
    fake_daemon = _FakeDaemonService(running=True)

    def _factory(storage, daemon_service=None, current_version="0.7.0"):
        return CheckUpdatesUseCase(
            storage=storage,
            release_lookup=fake_lookup,
            installer=fake_installer,
            daemon_service=fake_daemon,
            current_version=current_version,
        )

    monkeypatch.setattr("roostr.infrastructure.updater.default_check_updates_use_case", _factory)
    runner = CliRunner()

    res_check = runner.invoke(cli_main, ["--db", str(db_path), "update", "--check", "--json"])
    assert res_check.exit_code == 0, res_check.output
    data = json.loads(res_check.stdout)
    assert data["update_available"] is True
    assert data["latest_version"] == "9.9.0"
    assert res_check.stderr == ""

    res_upgrade = runner.invoke(cli_main, ["--db", str(db_path), "update", "--json"])
    assert res_upgrade.exit_code == 0, res_upgrade.output
    up_data = json.loads(res_upgrade.stdout)
    assert up_data["success"] is True
    assert up_data["upgraded"] is True
    assert up_data["daemon_restarted"] is True


@pytest.mark.asyncio
async def test_tui_shows_footer_update_badge_and_opens_modal(tmp_path: Path):
    storage = SQLiteStorage(tmp_path / "tui_update.db")
    uc = CheckUpdatesUseCase(
        storage=storage,
        release_lookup=_FakeReleaseLookup(_sample_release("v9.9.0")),
        installer=_FakeInstaller(_auto_install_info()),
        current_version="0.7.0",
    )

    app = RoostrApp(storage=storage, locale="en", check_updates_use_case=uc)
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        badge = app.dashboard_screen.query_one("#footer-update", Label)
        assert badge.has_class("-visible")

        await pilot.press("u")
        await pilot.pause()
        assert isinstance(app.screen, UpdateModal)
        cmd_widget = app.screen.query_one("#update-command", Static)
        assert cmd_widget.render().plain == "roostr update"

        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, UpdateModal)
