from datetime import datetime, time
from unittest.mock import MagicMock, patch

import pytest

from roostr.domain.enums import TerminalApp
from roostr.domain.models import (
    BackgroundTargetConfig,
    HerdrTargetConfig,
    Job,
    SchedulePolicy,
    TerminalTargetConfig,
)
from roostr.infrastructure.targets.background import BackgroundTargetAdapter
from roostr.infrastructure.targets.dispatcher import TargetDispatcher
from roostr.infrastructure.targets.herdr import HerdrTargetAdapter
from roostr.infrastructure.targets.terminal import TerminalTargetAdapter


@pytest.fixture
def terminal_job(tmp_path):
    return Job(
        id="review-pr",
        name="Review PR",
        cwd=str(tmp_path),
        command="claude '/review'",
        schedule=SchedulePolicy((0,), time(9, 0)),
        target=TerminalTargetConfig(app=TerminalApp.TERMINAL, keep_open=True),
    )


@pytest.fixture
def herdr_job(tmp_path):
    return Job(
        id="daily-report",
        name="Daily Report",
        cwd=str(tmp_path),
        command="claude '/daily-report'",
        schedule=SchedulePolicy((0,), time(8, 0)),
        target=HerdrTargetConfig(space="Roostr", tab_template="Daily {DD}/{MM}"),
    )


@pytest.fixture
def background_job(tmp_path):
    return Job(
        id="cleanup",
        name="Git Cleanup",
        cwd=str(tmp_path),
        command="git gc",
        schedule=SchedulePolicy((0,), time(2, 0)),
        target=BackgroundTargetConfig(notify_on_complete=True),
    )


def test_terminal_adapter_generates_runner_script(terminal_job, tmp_path):
    runner_dir = tmp_path / "runners"
    cmd_runner = MagicMock()
    cmd_runner.return_value.returncode = 0

    adapter = TerminalTargetAdapter(runners_dir=runner_dir, cmd_runner=cmd_runner)
    success, msg = adapter.launch(terminal_job, datetime(2026, 11, 9, 9, 0))

    assert success is True
    script_file = runner_dir / f"{terminal_job.id}.command"
    assert script_file.exists()
    content = script_file.read_text()
    assert "#!/bin/zsh -lic" in content
    assert "claude '/review'" in content

    # Assert osascript was called with script path
    assert cmd_runner.call_count == 1
    args = cmd_runner.call_args[0][0]
    assert "osascript" in args


def test_herdr_adapter_offline(herdr_job):
    cmd_runner = MagicMock()
    cmd_runner.return_value.returncode = 1  # hc server status fails
    adapter = HerdrTargetAdapter(cmd_runner=cmd_runner)

    success, msg = adapter.launch(herdr_job, datetime(2026, 11, 9, 8, 0))
    assert success is False
    assert "Herdr is not running" in msg


def test_make_herdr_terminal_name():
    from roostr.infrastructure.targets.herdr import make_herdr_terminal_name

    dt = datetime(2026, 11, 9, 15, 24, 21)
    # Long job id
    long_name = make_herdr_terminal_name("daily-monitor-digest", dt)
    assert len(long_name) <= 32
    assert long_name == "daily-monitor-di-20261109-152421"
    assert long_name[0].isalnum()

    # Extreme length
    extreme_name = make_herdr_terminal_name("a" * 100, dt)
    assert len(extreme_name) <= 32
    assert extreme_name == "aaaaaaaaaaaaaaaa-20261109-152421"

    # Non-alphanumeric start
    sanitized = make_herdr_terminal_name("---!@#$$$", dt)
    assert len(sanitized) <= 32
    assert sanitized[0].isalnum()


def test_herdr_adapter_creates_space_if_missing(herdr_job):
    import json

    calls = []

    def mock_runner(cmd, **kwargs):
        calls.append(cmd)
        mock_res = MagicMock()
        mock_res.returncode = 0
        if cmd == ["hc", "server", "status"]:
            return mock_res
        if cmd == ["herdr-app", "ls"]:
            # If space.new was called, return the newly created space
            if any("space.new" in c for c in calls):
                mock_res.stdout = json.dumps(
                    {
                        "spaces": [
                            {
                                "name": "Roostr",
                                "id": "sp_roostr",
                                "tabs": [{"terminals": [{"name": "daily-report-20261109-080000"}]}],
                            }
                        ]
                    }
                )
            else:
                mock_res.stdout = json.dumps({"spaces": []})
            return mock_res
        if "space.new" in cmd:
            mock_res.returncode = 0
            return mock_res
        if len(cmd) > 1 and cmd[0] == "hc" and cmd[1] == "run":
            mock_res.returncode = 0
            mock_res.stdout = json.dumps({"terminal": "t1"})
            return mock_res
        return mock_res

    adapter = HerdrTargetAdapter(cmd_runner=mock_runner, sleep_fn=lambda _: None)
    success, msg = adapter.launch(herdr_job, datetime(2026, 11, 9, 8, 0, 0))
    assert success is True
    assert any("space.new" in c for c in calls)


def test_herdr_adapter_keep_open_command(herdr_job, monkeypatch):
    import json

    calls = []

    def mock_runner(cmd, **kwargs):
        calls.append(cmd)
        mock_res = MagicMock()
        mock_res.returncode = 0
        if cmd == ["hc", "server", "status"]:
            return mock_res
        if cmd == ["herdr-app", "ls"]:
            mock_res.stdout = json.dumps(
                {
                    "spaces": [
                        {
                            "name": "Roostr",
                            "id": "sp_roostr",
                            "tabs": [{"terminals": [{"name": "daily-report-20261109-080000"}]}],
                        }
                    ]
                }
            )
            return mock_res
        if len(cmd) > 1 and cmd[0] == "hc" and cmd[1] == "run":
            mock_res.stdout = json.dumps({"terminal": "t1"})
            return mock_res
        return mock_res

    adapter = HerdrTargetAdapter(cmd_runner=mock_runner, sleep_fn=lambda _: None)
    monkeypatch.setenv("SHELL", "/bin/zsh")
    _fake_which(monkeypatch, "/bin/zsh")

    # 1. Default keep_open is True: command uses eval "$@"; exec "$0" -li pattern
    herdr_job.target.keep_open = True
    adapter.launch(herdr_job, datetime(2026, 11, 9, 8, 0, 0))
    hc_calls = [c for c in calls if len(c) > 1 and c[0] == "hc" and c[1] == "run"]
    assert len(hc_calls) == 1
    hc_cmd = hc_calls[0]
    expected_tail = [
        "env",
        "TERM=xterm-256color",
        "/bin/zsh",
        "-lic",
        'eval "$@"; exec "$0" -li',
        "/bin/zsh",
        herdr_job.command,
    ]
    assert hc_cmd[-len(expected_tail) :] == expected_tail

    # 2. keep_open is False: command exits directly with job.command
    calls.clear()
    herdr_job.target.keep_open = False
    adapter.launch(herdr_job, datetime(2026, 11, 9, 8, 0, 0))
    hc_calls = [c for c in calls if len(c) > 1 and c[0] == "hc" and c[1] == "run"]
    assert len(hc_calls) == 1
    hc_cmd = hc_calls[0]
    expected_tail_no_keep = ["env", "TERM=xterm-256color", "/bin/zsh", "-lic", herdr_job.command]
    assert hc_cmd[-len(expected_tail_no_keep) :] == expected_tail_no_keep


def _fake_which(monkeypatch, *existing):
    """Patch shutil.which (process-wide, undone by monkeypatch) to find only the given paths/names."""
    paths = {p: p for p in existing}
    monkeypatch.setattr("roostr.infrastructure.targets.herdr.shutil.which", lambda name: paths.get(name))


def _launch_and_get_hc_run(herdr_job, keep_open):
    import json

    calls = []

    def mock_runner(cmd, **kwargs):
        calls.append(cmd)
        res = MagicMock()
        res.returncode = 0
        res.stdout = ""
        if cmd == ["herdr-app", "ls"]:
            res.stdout = json.dumps({"spaces": [{"id": "s1", "name": "Roostr", "tabs": []}]})
        return res

    herdr_job.target.keep_open = keep_open
    adapter = HerdrTargetAdapter(cmd_runner=mock_runner, sleep_fn=lambda _: None)
    adapter.launch(herdr_job, datetime(2026, 11, 9, 8, 0, 0))
    return [c for c in calls if c[:2] == ["hc", "run"]][0]


@pytest.mark.parametrize("shell", ["/bin/bash", "/usr/bin/zsh", "/bin/sh"])
def test_herdr_adapter_uses_user_posix_shell(herdr_job, monkeypatch, shell):
    monkeypatch.setenv("SHELL", shell)
    _fake_which(monkeypatch, shell)

    hc_cmd = _launch_and_get_hc_run(herdr_job, keep_open=True)
    assert hc_cmd[-5:] == [shell, "-lic", 'eval "$@"; exec "$0" -li', shell, herdr_job.command]

    hc_cmd = _launch_and_get_hc_run(herdr_job, keep_open=False)
    assert hc_cmd[-3:] == [shell, "-lic", herdr_job.command]


@pytest.mark.parametrize("shell", ["/usr/bin/fish", "/usr/bin/nu"])
def test_herdr_adapter_falls_back_to_bash_for_non_posix_shell(herdr_job, monkeypatch, shell):
    monkeypatch.setenv("SHELL", shell)
    monkeypatch.setattr(
        "roostr.infrastructure.targets.herdr.shutil.which",
        lambda name: "/usr/bin/bash" if name == "bash" else name,
    )

    hc_cmd = _launch_and_get_hc_run(herdr_job, keep_open=True)
    assert hc_cmd[-5:] == ["/usr/bin/bash", "-lic", 'eval "$@"; exec "$0" -li', "/usr/bin/bash", herdr_job.command]

    hc_cmd = _launch_and_get_hc_run(herdr_job, keep_open=False)
    assert hc_cmd[-3:] == ["/usr/bin/bash", "-lic", herdr_job.command]


def test_herdr_adapter_without_shell_env_uses_login_shell(herdr_job, monkeypatch):
    import pwd

    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: MagicMock(pw_shell="/usr/bin/zsh"))
    monkeypatch.setattr("os.access", lambda path, mode: path == "/usr/bin/zsh")
    _fake_which(monkeypatch, "/usr/bin/zsh")

    hc_cmd = _launch_and_get_hc_run(herdr_job, keep_open=False)
    assert hc_cmd[-3:] == ["/usr/bin/zsh", "-lic", herdr_job.command]


def test_herdr_adapter_without_shell_env_and_login_shell_uses_bash(herdr_job, monkeypatch):
    import pwd

    monkeypatch.delenv("SHELL", raising=False)

    def no_entry(uid):
        raise KeyError("no entry")

    monkeypatch.setattr(pwd, "getpwuid", no_entry)
    monkeypatch.setattr(
        "roostr.infrastructure.targets.herdr.shutil.which",
        lambda name: "/bin/bash" if name == "bash" else None,
    )

    hc_cmd = _launch_and_get_hc_run(herdr_job, keep_open=False)
    assert hc_cmd[-3:] == ["/bin/bash", "-lic", herdr_job.command]


def test_herdr_adapter_falls_back_when_user_shell_binary_is_missing(herdr_job, monkeypatch):
    monkeypatch.setenv("SHELL", "/usr/local/bin/zsh")
    monkeypatch.setattr(
        "roostr.infrastructure.targets.herdr.shutil.which",
        lambda name: "/usr/bin/bash" if name == "bash" else None,
    )

    hc_cmd = _launch_and_get_hc_run(herdr_job, keep_open=True)
    assert hc_cmd[-5:] == ["/usr/bin/bash", "-lic", 'eval "$@"; exec "$0" -li', "/usr/bin/bash", herdr_job.command]


def test_herdr_adapter_falls_back_to_bin_sh_when_no_bash(herdr_job, monkeypatch):
    monkeypatch.setenv("SHELL", "/usr/bin/fish")
    monkeypatch.setattr("roostr.infrastructure.targets.herdr.shutil.which", lambda name: None)

    hc_cmd = _launch_and_get_hc_run(herdr_job, keep_open=False)
    assert hc_cmd[-3:] == ["/bin/sh", "-lic", herdr_job.command]


def test_background_adapter_spawns_process(background_job, tmp_path):
    logs_dir = tmp_path / "logs"
    popen_mock = MagicMock()

    adapter = BackgroundTargetAdapter(logs_dir=logs_dir, popen_fn=popen_mock)
    success, msg = adapter.launch(background_job, datetime(2026, 11, 9, 2, 0))

    assert success is True
    assert popen_mock.call_count == 1
    assert "Background process dispatched" in msg


def test_target_dispatcher(terminal_job, herdr_job, background_job):
    terminal_adapter = MagicMock()
    herdr_adapter = MagicMock()
    background_adapter = MagicMock()

    dispatcher = TargetDispatcher(
        terminal_adapter=terminal_adapter,
        herdr_adapter=herdr_adapter,
        background_adapter=background_adapter,
    )

    dt = datetime(2026, 11, 9, 10, 0)
    dispatcher.dispatch(terminal_job, dt)
    assert terminal_adapter.launch.call_count == 1

    dispatcher.dispatch(herdr_job, dt)
    assert herdr_adapter.launch.call_count == 1

    dispatcher.dispatch(background_job, dt)
    assert background_adapter.launch.call_count == 1


def test_register_herdr_program(tmp_path):
    from roostr.infrastructure.targets.herdr import register_herdr_program

    # 1. Non-existent directory returns False
    assert register_herdr_program(tmp_path / "non_existent") is False

    # 2. Existing herdr directory registers icon and programs.json
    herdr_dir = tmp_path / "herdr-app"
    herdr_dir.mkdir()

    res = register_herdr_program(herdr_dir)
    assert res is True

    icon_file = herdr_dir / "icons" / "roostr.svg"
    assert icon_file.exists()
    assert "<svg" in icon_file.read_text()

    prog_file = herdr_dir / "programs.json"
    assert prog_file.exists()
    import json

    data = json.loads(prog_file.read_text())
    assert "roostr" in data["programs"]
    assert data["programs"]["roostr"]["name"] == "Roostr"

    # 3. Invalid JSON in programs.json resets to valid
    prog_file.write_text("{ invalid json")
    assert register_herdr_program(herdr_dir) is True

    # 4. programs key is not a dict
    prog_file.write_text(json.dumps({"programs": "invalid"}))
    assert register_herdr_program(herdr_dir) is True

    # 5. Permission / write exception
    with patch("pathlib.Path.write_text", side_effect=OSError("Write failed")):
        assert register_herdr_program(herdr_dir) is False


def test_herdr_adapter_error_branches_and_tab_rename(herdr_job, tmp_path):
    import json
    from unittest.mock import patch

    from roostr.infrastructure.targets.herdr import HerdrTargetAdapter

    # 1. is_running exception
    err_runner = MagicMock(side_effect=RuntimeError("hc offline"))
    adapter = HerdrTargetAdapter(cmd_runner=err_runner)
    assert adapter.is_running() is False

    # 2. get_space_id empty stdout / returncode != 0 / json exception
    mock_runner = MagicMock()
    mock_runner.return_value.returncode = 1
    mock_runner.return_value.stdout = ""
    adapter2 = HerdrTargetAdapter(cmd_runner=mock_runner)
    assert adapter2.get_space_id("Roostr") is None

    mock_runner.return_value.returncode = 0
    mock_runner.return_value.stdout = "not json"
    assert adapter2.get_space_id("Roostr") is None

    # 3. get_or_create_space_id fails space.new
    mock_runner.return_value.returncode = 1
    mock_runner.return_value.stdout = json.dumps({"spaces": []})
    mock_runner.return_value.stderr = "Quota exceeded"
    sp_id, err = adapter2.get_or_create_space_id("Roostr", "/tmp")
    assert sp_id is None
    assert "Quota exceeded" in err

    # 4. get_or_create_space_id raises exception
    err_runner2 = MagicMock(side_effect=RuntimeError("Space crash"))
    adapter3 = HerdrTargetAdapter(cmd_runner=err_runner2)
    sp_id, err = adapter3.get_or_create_space_id("Roostr", "/tmp")
    assert sp_id is None
    assert "Space crash" in err

    # 5. launch with non-herdr target
    from roostr.domain.models import TerminalTargetConfig

    herdr_job.target = TerminalTargetConfig()
    ok_runner = MagicMock()
    ok_runner.return_value.returncode = 0
    adapter4 = HerdrTargetAdapter(cmd_runner=ok_runner)
    adapter4.is_running = MagicMock(return_value=True)
    assert adapter4.launch(herdr_job, datetime.now()) == (False, "Job target is not configured for Herdr")

    # 6. launch when get_or_create_space_id fails
    from roostr.domain.models import HerdrTargetConfig

    herdr_job.target = HerdrTargetConfig(space="Roostr")
    adapter4.get_or_create_space_id = MagicMock(return_value=(None, "Space creation error"))
    assert adapter4.launch(herdr_job, datetime.now()) == (False, "Space creation error")

    # 7. launch when hc run fails
    adapter4.get_or_create_space_id = MagicMock(return_value=("sp_123", None))
    fail_hc_res = MagicMock(returncode=1, stderr="hc run failed")
    adapter4._cmd_runner = MagicMock(return_value=fail_hc_res)
    assert adapter4.launch(herdr_job, datetime.now()) == (False, "Failed to execute hc run: hc run failed")

    # 8. launch when hc run raises
    adapter4._cmd_runner = MagicMock(side_effect=RuntimeError("hc crashed"))
    assert "Error spawning hc process" in adapter4.launch(herdr_job, datetime.now())[1]

    # 9. launch with tab rename exception and find_tab_id error
    def multi_runner(cmd, **kwargs):
        res = MagicMock()
        res.returncode = 0
        if cmd == ["hc", "server", "status"]:
            return res
        if "space.select" in cmd or "tab.select" in cmd:
            return res
        if "tab.rename" in cmd:
            raise RuntimeError("tab rename failed")
        if cmd == ["herdr-app", "ls"]:
            res.stdout = json.dumps(
                {
                    "spaces": [
                        {
                            "id": "sp_123",
                            "name": "Roostr",
                            "tabs": [{"id": "tab_456", "terminals": [{"name": "daily-report-20261109-080000"}]}],
                        }
                    ]
                }
            )
            return res
        return res

    adapter5 = HerdrTargetAdapter(cmd_runner=multi_runner, sleep_fn=lambda _: None)
    with patch(
        "roostr.infrastructure.targets.herdr.make_herdr_terminal_name", return_value="daily-report-20261109-080000"
    ):
        ok, msg = adapter5.launch(herdr_job, datetime(2026, 11, 9, 8, 0))
        assert ok is True
        assert "tab_456" in msg

    # 10. find_tab_id_for_terminal returns None when ls throws
    throw_runner = MagicMock(side_effect=RuntimeError("ls error"))
    adapter6 = HerdrTargetAdapter(cmd_runner=throw_runner, sleep_fn=lambda _: None)
    assert adapter6._find_tab_id_for_terminal("term1", retries=1) is None


def test_mac_notifier_adapter():
    from roostr.infrastructure.notifier import MacNotifierAdapter

    cmd_runner = MagicMock()
    notifier = MacNotifierAdapter(cmd_runner=cmd_runner)
    notifier.notify('Title "Quotes"', 'Message "Quotes"')
    assert cmd_runner.call_count == 1
    args = cmd_runner.call_args[0][0]
    assert "osascript" in args
    assert '\\"Quotes\\"' in args[2]

    # Exception handling in notifier
    error_runner = MagicMock(side_effect=RuntimeError("AppleScript error"))
    notifier_err = MacNotifierAdapter(cmd_runner=error_runner)
    # Must not raise
    notifier_err.notify("T", "M")


def test_terminal_target_iterm_ghostty_and_errors(terminal_job, tmp_path):
    from roostr.domain.enums import TerminalApp

    runner_dir = tmp_path / "runners"

    # 1. iTerm2
    terminal_job.target.app = TerminalApp.ITERM2
    cmd_runner = MagicMock()
    cmd_runner.return_value.returncode = 0
    adapter = TerminalTargetAdapter(runners_dir=runner_dir, cmd_runner=cmd_runner)
    success, msg = adapter.launch(terminal_job, datetime(2026, 11, 9, 9, 0))
    assert success is True
    assert "iTerm" in cmd_runner.call_args[0][0][2]

    # 2. Ghostty
    terminal_job.target.app = TerminalApp.GHOSTTY
    cmd_runner.reset_mock()
    success, msg = adapter.launch(terminal_job, datetime(2026, 11, 9, 9, 0))
    assert success is True
    assert "Ghostty" in cmd_runner.call_args[0][0][2]

    # 3. Non-zero returncode error
    cmd_runner.return_value.returncode = 1
    cmd_runner.return_value.stderr = "Permission denied"
    success, msg = adapter.launch(terminal_job, datetime(2026, 11, 9, 9, 0))
    assert success is False
    assert "Permission denied" in msg

    # 4. Exception raised
    cmd_runner.side_effect = RuntimeError("Subprocess exploded")
    success, msg = adapter.launch(terminal_job, datetime(2026, 11, 9, 9, 0))
    assert success is False
    assert "Subprocess exploded" in msg


def test_background_target_exception_handling(background_job, tmp_path):
    error_popen = MagicMock(side_effect=OSError("Fork failed"))
    adapter = BackgroundTargetAdapter(logs_dir=tmp_path / "logs", popen_fn=error_popen)
    success, msg = adapter.launch(background_job, datetime(2026, 11, 9, 9, 0))
    assert success is False
    assert "Failed to dispatch background process" in msg


def test_targets_handle_cwd_with_spaces(tmp_path):
    spaced_cwd = tmp_path / "path with spaces and $pecials"
    job = Job(
        id="spaced-job",
        name="Spaced Job",
        cwd=str(spaced_cwd),
        command="echo hello",
        schedule=SchedulePolicy((0,), time(9, 0)),
        target=TerminalTargetConfig(app=TerminalApp.TERMINAL),
    )

    # 1. Terminal script quotes cwd
    runner_dir = tmp_path / "runners"
    cmd_runner = MagicMock()
    cmd_runner.return_value.returncode = 0
    term_adapter = TerminalTargetAdapter(runners_dir=runner_dir, cmd_runner=cmd_runner)
    script_path = term_adapter.generate_runner_script(job)
    content = script_path.read_text()
    assert "cd 'path with spaces and $pecials'" in content or f"cd '{spaced_cwd}'" in content

    # 2. Background popen quotes cwd
    popen_mock = MagicMock()
    popen_mock.return_value.pid = 9999
    bg_adapter = BackgroundTargetAdapter(logs_dir=tmp_path / "logs", popen_fn=popen_mock)
    success, msg = bg_adapter.launch(job, datetime(2026, 11, 9, 9, 0))
    assert success is True
    call_args = popen_mock.call_args[0][0]
    zsh_cmd = call_args[2]
    assert f"cd '{spaced_cwd}' && echo hello" in zsh_cmd


def _make_reuse_herdr_job(tmp_path, *, reuse: bool = True, action=None):
    from roostr.domain.enums import AIHarness
    from roostr.domain.models import AgentAction

    return Job(
        id="coord-morning",
        name="Coordenador da Manhã",
        cwd=str(tmp_path),
        action=action or AgentAction(harness=AIHarness.CLAUDE, prompt="- Check PRs"),
        schedule=SchedulePolicy((0,), time(8, 0)),
        target=HerdrTargetConfig(
            space="Coordenador CJ",
            tab_template="{job.name} {DD}/{MM}",
            reuse_open_tab=reuse,
        ),
    )


def test_herdr_reuse_open_tab_sends_to_idle_and_done_agent(tmp_path):
    import json

    dt = datetime(2026, 11, 23, 8, 5, 0)
    for agent_state in ("idle", "done"):
        calls = []
        job = _make_reuse_herdr_job(tmp_path, reuse=True)

        def mock_runner(cmd, **kwargs):
            calls.append(cmd)
            res = MagicMock()
            res.returncode = 0
            res.stderr = ""
            if cmd == ["hc", "server", "status"]:
                return res
            if cmd == ["herdr-app", "ls"]:
                res.stdout = json.dumps(
                    {
                        "spaces": [
                            {
                                "id": "sp1",
                                "name": "Coordenador CJ",
                                "tabs": [
                                    {
                                        "id": "tb1",
                                        "name": "Coordenador da Manhã 23/11",
                                        "terminals": [
                                            {"terminal": "t19g", "status": "idle", "app": "claude-code"},
                                            {"terminal": "t20h", "status": "idle", "app": "claude-code"},
                                        ],
                                    }
                                ],
                            }
                        ]
                    }
                )
                return res
            if cmd[:3] == ["hc", "get", "--json"]:
                res.stdout = json.dumps({"address": "t19g", "state": "live", "status": {"state": agent_state}})
                return res
            if cmd[:3] == ["hc", "send", "--json"]:
                res.stdout = json.dumps({"ok": True})
                return res
            return res

        adapter = HerdrTargetAdapter(cmd_runner=mock_runner, sleep_fn=lambda _: None)
        success, msg = adapter.launch(job, dt)

        assert success is True
        assert "Sent to terminal t19g in tab tb1 ('Coordenador da Manhã 23/11')" in msg
        assert "first of 2 terminals" in msg
        assert not any(c[:2] == ["hc", "run"] for c in calls)
        send_calls = [c for c in calls if c[:2] == ["hc", "send"]]
        assert len(send_calls) == 1
        if agent_state == "idle":
            assert send_calls[0] == ["hc", "send", "--json", "--if", "idle", "--", "t19g", "- Check PRs"]
        else:
            assert send_calls[0] == ["hc", "send", "--json", "--", "t19g", "- Check PRs"]


def test_herdr_reuse_open_tab_command_action_and_no_match_cases(tmp_path):
    import json

    from roostr.domain.models import CommandAction

    dt = datetime(2026, 11, 23, 8, 5, 0)

    # 1. CommandAction sends job.command
    calls = []
    cmd_job = _make_reuse_herdr_job(tmp_path, reuse=True, action=CommandAction(command="pytest -q"))

    def mock_runner_cmd(cmd, **kwargs):
        calls.append(cmd)
        res = MagicMock(returncode=0, stderr="", stdout="")
        if cmd == ["herdr-app", "ls"]:
            res.stdout = json.dumps(
                {
                    "spaces": [
                        {
                            "id": "sp1",
                            "name": "Coordenador CJ",
                            "tabs": [
                                {
                                    "id": "tb1",
                                    "name": "Coordenador da Manhã 23/11",
                                    "terminals": [{"terminal": "t19g"}],
                                }
                            ],
                        }
                    ]
                }
            )
        elif cmd[:3] == ["hc", "get", "--json"]:
            res.stdout = json.dumps({"state": "live", "status": {"state": "idle"}})
        elif cmd[:3] == ["hc", "send", "--json"]:
            res.stdout = json.dumps({"ok": True})
        return res

    adapter = HerdrTargetAdapter(cmd_runner=mock_runner_cmd, sleep_fn=lambda _: None)
    success, _ = adapter.launch(cmd_job, dt)
    assert success is True
    send_calls = [c for c in calls if c[:2] == ["hc", "send"]]
    assert send_calls == [["hc", "send", "--json", "--if", "idle", "--", "t19g", "pytest -q"]]

    # 2. Match in another space or different tab name -> opens new tab via hc run
    calls.clear()
    job = _make_reuse_herdr_job(tmp_path, reuse=True)

    def mock_runner_nomatch(cmd, **kwargs):
        calls.append(cmd)
        res = MagicMock(returncode=0, stderr="", stdout="")
        if cmd == ["herdr-app", "ls"]:
            res.stdout = json.dumps(
                {
                    "spaces": [
                        {
                            "id": "sp_other",
                            "name": "Other Space",
                            "tabs": [
                                {
                                    "id": "tb_other",
                                    "name": "Coordenador da Manhã 23/11",
                                    "terminals": [{"terminal": "t1"}],
                                }
                            ],
                        },
                        {
                            "id": "sp1",
                            "name": "Coordenador CJ",
                            "tabs": [
                                {
                                    "id": "tb_old",
                                    "name": "Coordenador da Manhã 22/11",
                                    "terminals": [{"terminal": "t2"}],
                                }
                            ],
                        },
                    ]
                }
            )
        elif cmd[:2] == ["hc", "run"]:
            res.stdout = json.dumps({"terminal": "t_new"})
        return res

    adapter_nomatch = HerdrTargetAdapter(cmd_runner=mock_runner_nomatch, sleep_fn=lambda _: None)
    success, _ = adapter_nomatch.launch(job, dt)
    assert success is True
    assert any(c[:2] == ["hc", "run"] for c in calls)
    assert not any(c[:2] == ["hc", "send"] for c in calls)


def test_herdr_reuse_open_tab_failure_paths_never_open_new_tab(tmp_path):
    import json
    import subprocess

    dt = datetime(2026, 11, 23, 8, 5, 0)
    job = _make_reuse_herdr_job(tmp_path, reuse=True)

    ls_match = json.dumps(
        {
            "spaces": [
                {
                    "id": "sp1",
                    "name": "Coordenador CJ",
                    "tabs": [
                        {
                            "id": "tb1",
                            "name": "Coordenador da Manhã 23/11",
                            "terminals": [{"terminal": "t19g"}],
                        }
                    ],
                }
            ]
        }
    )

    # 1. herdr-app ls fails -> (False, reason), no hc run
    calls = []

    def fail_ls(cmd, **kwargs):
        calls.append(cmd)
        if cmd == ["herdr-app", "ls"]:
            return MagicMock(returncode=1, stderr="app closed", stdout="")
        return MagicMock(returncode=0, stderr="", stdout="")

    ok, msg = HerdrTargetAdapter(cmd_runner=fail_ls, sleep_fn=lambda _: None).launch(job, dt)
    assert ok is False
    assert "Failed to list Herdr spaces" in msg
    assert not any(c[:2] == ["hc", "run"] for c in calls)

    # 2. Agent is working / blocked / plain shell (no status) -> (False, reason), no hc run
    for get_payload, expected in [
        ({"state": "live", "status": {"state": "working"}}, "working"),
        ({"state": "live", "status": {"state": "blocked", "kind": "permission"}}, "blocked (permission)"),
        ({"state": "live", "status": None}, "no active agent status"),
    ]:
        calls.clear()

        def busy_runner(cmd, payload=get_payload, **kwargs):
            calls.append(cmd)
            if cmd == ["herdr-app", "ls"]:
                return MagicMock(returncode=0, stderr="", stdout=ls_match)
            if cmd[:3] == ["hc", "get", "--json"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps(payload))
            return MagicMock(returncode=0, stderr="", stdout="")

        ok, msg = HerdrTargetAdapter(cmd_runner=busy_runner, sleep_fn=lambda _: None).launch(job, dt)
        assert ok is False
        assert expected in msg
        assert not any(c[:2] == ["hc", "run"] for c in calls)
        assert not any(c[:2] == ["hc", "send"] for c in calls)

    # 3. hc send returns JSON error or times out -> (False, reason), no hc run
    calls.clear()

    def send_err_runner(cmd, **kwargs):
        calls.append(cmd)
        if cmd == ["herdr-app", "ls"]:
            return MagicMock(returncode=0, stderr="", stdout=ls_match)
        if cmd[:3] == ["hc", "get", "--json"]:
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"state": "live", "status": {"state": "idle"}}))
        if cmd[:3] == ["hc", "send", "--json"]:
            return MagicMock(
                returncode=10,
                stderr="",
                stdout=json.dumps({"error": {"kind": "status_mismatch", "message": "t19g is working, not idle"}}),
            )
        return MagicMock(returncode=0, stderr="", stdout="")

    ok, msg = HerdrTargetAdapter(cmd_runner=send_err_runner, sleep_fn=lambda _: None).launch(job, dt)
    assert ok is False
    assert "t19g is working, not idle" in msg
    assert not any(c[:2] == ["hc", "run"] for c in calls)

    calls.clear()

    def send_timeout_runner(cmd, **kwargs):
        calls.append(cmd)
        if cmd == ["herdr-app", "ls"]:
            return MagicMock(returncode=0, stderr="", stdout=ls_match)
        if cmd[:3] == ["hc", "get", "--json"]:
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"state": "live", "status": {"state": "idle"}}))
        if cmd[:3] == ["hc", "send", "--json"]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)
        return MagicMock(returncode=0, stderr="", stdout="")

    ok, msg = HerdrTargetAdapter(cmd_runner=send_timeout_runner, sleep_fn=lambda _: None).launch(job, dt)
    assert ok is False
    assert "Timed out waiting to send to terminal t19g" in msg
    assert not any(c[:2] == ["hc", "run"] for c in calls)


def _herdr_ls_runner(calls, spaces):
    import json

    def runner(cmd, **kwargs):
        calls.append(cmd)
        res = MagicMock(returncode=0, stderr="", stdout="")
        if cmd == ["herdr-app", "ls"]:
            res.stdout = json.dumps({"spaces": spaces})
        elif cmd[:2] == ["hc", "run"]:
            res.stdout = json.dumps({"terminal": "t_new"})
        return res

    return runner


def test_herdr_reuse_missing_tab_skips_when_open_tab_if_missing_disabled(tmp_path):
    from roostr.application.ports import TargetUnavailableError

    dt = datetime(2026, 11, 23, 8, 5, 0)
    job = _make_reuse_herdr_job(tmp_path, reuse=True)
    assert isinstance(job.target, HerdrTargetConfig)
    job.target.open_tab_if_missing = False

    # Space exists but only yesterday's tab: no matching tab
    calls: list = []
    spaces = [
        {
            "id": "sp1",
            "name": "Coordenador CJ",
            "tabs": [{"id": "tb_old", "name": "Coordenador da Manhã 22/11", "terminals": [{"terminal": "t2"}]}],
        }
    ]
    adapter = HerdrTargetAdapter(cmd_runner=_herdr_ls_runner(calls, spaces), sleep_fn=lambda _: None)
    with pytest.raises(TargetUnavailableError, match="Coordenador da Manhã 23/11"):
        adapter.launch(job, dt)
    assert not any(c[:2] == ["hc", "run"] for c in calls)
    assert not any(c[:2] == ["hc", "send"] for c in calls)

    # Space does not exist at all: no space is created either
    calls.clear()
    adapter_no_space = HerdrTargetAdapter(cmd_runner=_herdr_ls_runner(calls, []), sleep_fn=lambda _: None)
    with pytest.raises(TargetUnavailableError):
        adapter_no_space.launch(job, dt)
    assert not any(c[:2] == ["hc", "run"] for c in calls)
    assert not any(c[:3] == ["herdr-app", "do", "space.new"] for c in calls)


def test_herdr_reuse_missing_tab_opens_new_tab_by_default(tmp_path):
    dt = datetime(2026, 11, 23, 8, 5, 0)
    job = _make_reuse_herdr_job(tmp_path, reuse=True)
    assert isinstance(job.target, HerdrTargetConfig)
    assert job.target.open_tab_if_missing is True

    calls: list = []
    spaces = [{"id": "sp1", "name": "Coordenador CJ", "tabs": []}]
    adapter = HerdrTargetAdapter(cmd_runner=_herdr_ls_runner(calls, spaces), sleep_fn=lambda _: None)
    success, _ = adapter.launch(job, dt)
    assert success is True
    assert any(c[:2] == ["hc", "run"] for c in calls)


def test_herdr_open_tab_if_missing_ignored_without_reuse(tmp_path):
    dt = datetime(2026, 11, 23, 8, 5, 0)
    job = _make_reuse_herdr_job(tmp_path, reuse=False)
    assert isinstance(job.target, HerdrTargetConfig)
    job.target.open_tab_if_missing = False

    calls: list = []
    spaces = [{"id": "sp1", "name": "Coordenador CJ", "tabs": []}]
    adapter = HerdrTargetAdapter(cmd_runner=_herdr_ls_runner(calls, spaces), sleep_fn=lambda _: None)
    success, _ = adapter.launch(job, dt)
    assert success is True
    assert any(c[:2] == ["hc", "run"] for c in calls)


def test_herdr_reuse_existing_tab_still_sends_when_open_tab_if_missing_disabled(tmp_path):
    import json

    dt = datetime(2026, 11, 23, 8, 5, 0)
    job = _make_reuse_herdr_job(tmp_path, reuse=True)
    assert isinstance(job.target, HerdrTargetConfig)
    job.target.open_tab_if_missing = False

    calls: list = []
    spaces = [
        {
            "id": "sp1",
            "name": "Coordenador CJ",
            "tabs": [{"id": "tb1", "name": "Coordenador da Manhã 23/11", "terminals": [{"terminal": "t19g"}]}],
        }
    ]
    base_runner = _herdr_ls_runner(calls, spaces)

    def runner(cmd, **kwargs):
        res = base_runner(cmd, **kwargs)
        if cmd[:3] == ["hc", "get", "--json"]:
            res.stdout = json.dumps({"state": "live", "status": {"state": "idle"}})
        elif cmd[:3] == ["hc", "send", "--json"]:
            res.stdout = json.dumps({"ok": True})
        return res

    adapter = HerdrTargetAdapter(cmd_runner=runner, sleep_fn=lambda _: None)
    success, msg = adapter.launch(job, dt)
    assert success is True
    assert "Sent to terminal t19g" in msg
    assert not any(c[:2] == ["hc", "run"] for c in calls)


def _make_named_terminal_job(tmp_path, *, terminal="my-agent", reuse=False, action=None):
    from roostr.domain.enums import AIHarness
    from roostr.domain.models import AgentAction

    return Job(
        id="agent-watch",
        name="Agent Watch",
        cwd=str(tmp_path),
        action=action or AgentAction(harness=AIHarness.CLAUDE, prompt="Check open PRs"),
        schedule=SchedulePolicy((0,), time(8, 0)),
        target=HerdrTargetConfig(
            space="Agents",
            tab_template="Agent",
            reuse_open_tab=reuse,
            open_tab_if_missing=False,
            terminal=terminal,
        ),
    )


def _named_terminal_runner(calls, get_result, send_result=None):
    """hc runner for the named-terminal path: `get_result` answers `hc get`, everything else succeeds."""
    import json

    def runner(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["hc", "get", "--json"]:
            if isinstance(get_result, BaseException):
                raise get_result
            return get_result
        if cmd[:3] == ["hc", "send", "--json"]:
            if isinstance(send_result, BaseException):
                raise send_result
            return send_result or MagicMock(returncode=0, stderr="", stdout=json.dumps({"ok": True}))
        return MagicMock(returncode=0, stderr="", stdout="")

    return runner


def _hc_get(payload, returncode=0):
    import json

    return MagicMock(returncode=returncode, stderr="", stdout=json.dumps(payload))


def test_herdr_named_terminal_sends_without_listing_spaces(tmp_path):
    dt = datetime(2026, 12, 7, 8, 5, 0)
    for reuse in (False, True):
        for agent_state in ("idle", "done"):
            calls: list = []
            job = _make_named_terminal_job(tmp_path, reuse=reuse)
            runner = _named_terminal_runner(calls, _hc_get({"state": "live", "status": {"state": agent_state}}))
            ok, msg = HerdrTargetAdapter(cmd_runner=runner, sleep_fn=lambda _: None).launch(job, dt)

            assert ok is True
            assert msg == "Sent to terminal my-agent"
            # No space/tab lookup at all: a renamed tab cannot break the job
            assert not any(c[0] == "herdr-app" for c in calls)
            assert not any(c[:2] == ["hc", "run"] for c in calls)
            assert ["hc", "get", "--json", "--", "my-agent"] in calls
            send_calls = [c for c in calls if c[:2] == ["hc", "send"]]
            if agent_state == "idle":
                assert send_calls == [["hc", "send", "--json", "--if", "idle", "--", "my-agent", "Check open PRs"]]
            else:
                assert send_calls == [["hc", "send", "--json", "--", "my-agent", "Check open PRs"]]


def test_herdr_named_terminal_missing_or_not_live_skips_without_opening(tmp_path):
    import json

    from roostr.application.ports import TargetUnavailableError

    dt = datetime(2026, 12, 7, 8, 5, 0)
    job = _make_named_terminal_job(tmp_path)
    not_found_payload = {
        "error": {"kind": "not_found", "message": 'no terminal "my-agent"', "hint": "see `hc ls --all`"}
    }
    # Real `hc get --json` exits 3 with an empty stdout and the JSON error on stderr
    not_found_stderr = MagicMock(returncode=3, stdout="", stderr=json.dumps(not_found_payload))
    for get_result, expected in [
        (not_found_stderr, "Terminal 'my-agent' not found: no terminal \"my-agent\""),
        (_hc_get(not_found_payload, returncode=3), "Terminal 'my-agent' not found"),
        (_hc_get({"state": "exited", "status": None}), "Terminal 'my-agent' is not live (state: exited)"),
    ]:
        calls: list = []
        adapter = HerdrTargetAdapter(cmd_runner=_named_terminal_runner(calls, get_result), sleep_fn=lambda _: None)
        with pytest.raises(TargetUnavailableError, match=expected.replace("(", r"\(").replace(")", r"\)")):
            adapter.launch(job, dt)
        assert not any(c[0] == "herdr-app" for c in calls)
        assert not any(c[:2] in (["hc", "run"], ["hc", "send"]) for c in calls)


def test_herdr_named_terminal_busy_or_errors_fail(tmp_path):
    import subprocess

    dt = datetime(2026, 12, 7, 8, 5, 0)
    job = _make_named_terminal_job(tmp_path)
    send_err = _hc_get(
        {"error": {"kind": "status_mismatch", "message": "my-agent is working, not idle"}}, returncode=10
    )
    idle = _hc_get({"state": "live", "status": {"state": "idle"}})
    cases = [
        (_hc_get({"state": "live", "status": {"state": "working"}}), None, "is not ready (status: working)"),
        (
            _hc_get({"state": "live", "status": {"state": "blocked", "kind": "permission"}}),
            None,
            "blocked (permission)",
        ),
        (_hc_get({"state": "live", "status": None}), None, "no active agent status"),
        (MagicMock(returncode=1, stderr="server unavailable", stdout=""), None, "server unavailable"),
        # Non-JSON output with a non-zero exit is an hc error, not a missing terminal: FAILED, not skipped
        (MagicMock(returncode=2, stderr="hc: internal error", stdout=""), None, "hc: internal error"),
        # Empty or malformed answers cannot prove the terminal is gone: FAILED, not skipped
        (MagicMock(returncode=0, stderr="", stdout=""), None, "Unexpected hc get response for terminal my-agent"),
        (MagicMock(returncode=0, stderr="", stdout="not json"), None, "Unexpected hc get response"),
        (_hc_get({}), None, "Unexpected hc get response"),
        (_hc_get({"status": {"state": "idle"}}), None, "Unexpected hc get response"),
        (MagicMock(returncode=2, stderr="", stdout="hc: internal error"), None, "hc: internal error"),
        (subprocess.TimeoutExpired(cmd="hc", timeout=5), None, "Timed out checking terminal my-agent status"),
        (idle, send_err, "my-agent is working, not idle"),
        (idle, subprocess.TimeoutExpired(cmd="hc", timeout=10), "Timed out waiting to send to terminal my-agent"),
    ]
    for get_result, send_result, expected in cases:
        calls: list = []
        runner = _named_terminal_runner(calls, get_result, send_result)
        ok, msg = HerdrTargetAdapter(cmd_runner=runner, sleep_fn=lambda _: None).launch(job, dt)
        assert ok is False
        assert expected in msg
        assert not any(c[0] == "herdr-app" for c in calls)
        assert not any(c[:2] == ["hc", "run"] for c in calls)


def test_herdr_named_terminal_still_fails_when_herdr_is_not_running(tmp_path):
    calls: list = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return MagicMock(returncode=1, stderr="", stdout="")

    ok, msg = HerdrTargetAdapter(cmd_runner=runner, sleep_fn=lambda _: None).launch(
        _make_named_terminal_job(tmp_path), datetime(2026, 12, 7, 8, 5, 0)
    )
    assert (ok, msg) == (False, "Herdr is not running")
    assert calls == [["hc", "server", "status"]]


def test_herdr_without_terminal_keeps_tab_lookup_behavior(tmp_path):
    """Without `terminal` (None or blank) the tab-based path is unchanged, messages included."""
    import json

    dt = datetime(2026, 11, 23, 8, 5, 0)
    ls_match = [
        {
            "id": "sp1",
            "name": "Coordenador CJ",
            "tabs": [{"id": "tb1", "name": "Coordenador da Manhã 23/11", "terminals": [{"terminal": "t19g"}]}],
        }
    ]
    for terminal in (None, "", "   "):
        job = _make_reuse_herdr_job(tmp_path, reuse=True)
        assert isinstance(job.target, HerdrTargetConfig)
        job.target.terminal = terminal
        job.target.__post_init__()
        assert job.target.terminal is None

        # Matching tab: same lookup and same success message as before
        calls: list = []
        base = _herdr_ls_runner(calls, ls_match)

        def runner(cmd, base=base, **kwargs):
            if cmd[:3] == ["hc", "get", "--json"]:
                calls.append(cmd)
                return _hc_get({"state": "live", "status": {"state": "idle"}})
            return base(cmd, **kwargs)

        ok, msg = HerdrTargetAdapter(cmd_runner=runner, sleep_fn=lambda _: None).launch(job, dt)
        assert ok is True
        assert msg == "Sent to terminal t19g in tab tb1 ('Coordenador da Manhã 23/11')"
        assert ["herdr-app", "ls"] in calls

        # A terminal that vanished between `ls` and `get` is still a failure (not a skip) in tab mode
        calls.clear()

        def gone_runner(cmd, base=base, **kwargs):
            if cmd[:3] == ["hc", "get", "--json"]:
                calls.append(cmd)
                return _hc_get({"error": {"kind": "not_found", "message": 'no terminal "t19g"'}}, returncode=3)
            return base(cmd, **kwargs)

        ok, msg = HerdrTargetAdapter(cmd_runner=gone_runner, sleep_fn=lambda _: None).launch(job, dt)
        assert (ok, msg) == (False, 'Cannot send to terminal t19g: no terminal "t19g"')

        # Same with the error on stderr (as real hc does): tab mode keeps its command and its message as before
        calls.clear()
        err_json = json.dumps({"error": {"kind": "not_found", "message": 'no terminal "t19g"'}})

        def gone_stderr_runner(cmd, base=base, **kwargs):
            if cmd[:3] == ["hc", "get", "--json"]:
                calls.append(cmd)
                return MagicMock(returncode=3, stdout="", stderr=err_json)
            return base(cmd, **kwargs)

        ok, msg = HerdrTargetAdapter(cmd_runner=gone_stderr_runner, sleep_fn=lambda _: None).launch(job, dt)
        assert (ok, msg) == (False, f"Cannot send to terminal t19g: {err_json}")
        assert ["hc", "get", "--json", "t19g"] in calls

        # No matching tab: still opens a new tab with hc run
        calls.clear()
        empty_space = [{"id": "sp1", "name": "Coordenador CJ", "tabs": []}]
        adapter = HerdrTargetAdapter(cmd_runner=_herdr_ls_runner(calls, empty_space), sleep_fn=lambda _: None)
        ok, _ = adapter.launch(job, dt)
        assert ok is True
        assert any(c[:2] == ["hc", "run"] for c in calls)
