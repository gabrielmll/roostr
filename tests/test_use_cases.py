from datetime import datetime, time
from unittest.mock import MagicMock

import pytest

from roostr.application.use_cases.execute_job import ExecuteJobUseCase
from roostr.application.use_cases.manage_jobs import ManageJobsUseCase
from roostr.domain.enums import ExecutionStatus, TerminalApp, ToleranceMode, TriggerType
from roostr.domain.models import (
    ExecutionRecord,
    Job,
    SchedulePolicy,
    TerminalTargetConfig,
)
from roostr.infrastructure.storage import SQLiteStorage


@pytest.fixture
def storage(tmp_path):
    return SQLiteStorage(tmp_path / "use_case_test.db")


@pytest.fixture
def terminal_job():
    return Job(
        id="review-pr",
        name="Review PR",
        cwd="/path/to/project",
        command="claude '/review'",
        schedule=SchedulePolicy(
            days_of_week=(0, 1, 2, 3, 4),  # Mon-Fri
            time_of_day=time(9, 0),
            tolerance_mode=ToleranceMode.UNTIL_HOUR,
            tolerance_value=12,
        ),
        target=TerminalTargetConfig(app=TerminalApp.AUTO),
    )


def test_execute_job_skips_on_weekend(storage, terminal_job):
    storage.save_job(terminal_job)
    dispatcher_mock = MagicMock()
    notifier_mock = MagicMock()

    use_case = ExecuteJobUseCase(storage=storage, dispatcher=dispatcher_mock, notifier=notifier_mock)

    # 2026-11-08 is Sunday (weekday=6)
    dt = datetime(2026, 11, 8, 9, 30)
    status, msg = use_case.execute("review-pr", now=dt)

    assert status == ExecutionStatus.SKIPPED_OUTSIDE_WINDOW
    assert "weekday" in msg.lower() or "active days" in msg.lower()
    assert dispatcher_mock.dispatch.call_count == 0


def test_execute_job_skips_when_already_succeeded_today(storage, terminal_job):
    storage.save_job(terminal_job)
    storage.record_execution(
        ExecutionRecord(
            id=None,
            job_id="review-pr",
            timestamp=datetime(2026, 11, 9, 9, 1),
            trigger_type=TriggerType.SCHEDULED,
            status=ExecutionStatus.SUCCESS,
            details="Earlier run",
        )
    )

    dispatcher_mock = MagicMock()
    notifier_mock = MagicMock()
    use_case = ExecuteJobUseCase(storage=storage, dispatcher=dispatcher_mock, notifier=notifier_mock)

    dt = datetime(2026, 11, 9, 9, 30)
    status, msg = use_case.execute("review-pr", now=dt)

    assert status == ExecutionStatus.SKIPPED_ALREADY_RAN
    assert dispatcher_mock.dispatch.call_count == 0


def test_execute_job_success(storage, terminal_job):
    storage.save_job(terminal_job)
    dispatcher_mock = MagicMock()
    dispatcher_mock.dispatch.return_value = (True, "Terminal opened")
    notifier_mock = MagicMock()

    use_case = ExecuteJobUseCase(storage=storage, dispatcher=dispatcher_mock, notifier=notifier_mock)

    dt = datetime(2026, 11, 9, 9, 15)
    status, msg = use_case.execute("review-pr", now=dt)

    assert status == ExecutionStatus.SUCCESS
    assert dispatcher_mock.dispatch.call_count == 1
    assert storage.has_succeeded_on_date("review-pr", dt.date()) is True
    assert storage.count_executions("review-pr") == 1


def test_execute_job_force_run_now(storage, terminal_job):
    terminal_job.is_paused = True
    storage.save_job(terminal_job)

    dispatcher_mock = MagicMock()
    dispatcher_mock.dispatch.return_value = (True, "Terminal opened")
    notifier_mock = MagicMock()

    use_case = ExecuteJobUseCase(storage=storage, dispatcher=dispatcher_mock, notifier=notifier_mock)

    # Sunday outside window, paused, but force=True
    dt = datetime(2026, 11, 8, 23, 0)
    status, msg = use_case.execute("review-pr", now=dt, force=True)

    assert status == ExecutionStatus.SUCCESS
    last = storage.get_last_execution("review-pr")
    assert last is not None
    assert last.trigger_type == TriggerType.MANUAL


def test_manage_jobs_lifecycle(storage, terminal_job):
    scheduler_mock = MagicMock()
    use_case = ManageJobsUseCase(storage=storage, scheduler=scheduler_mock)

    use_case.create_job(terminal_job)
    assert storage.get_job("review-pr") is not None
    assert scheduler_mock.install.call_count == 1

    # Toggle pause
    use_case.toggle_pause("review-pr")
    assert storage.get_job("review-pr").is_paused is True
    assert scheduler_mock.pause.call_count == 1

    use_case.toggle_pause("review-pr")
    assert storage.get_job("review-pr").is_paused is False
    assert scheduler_mock.resume.call_count == 1

    # Delete job
    use_case.delete_job("review-pr")
    assert storage.get_job("review-pr") is None
    assert scheduler_mock.uninstall.call_count == 1


def test_manage_jobs_pure_storage_without_scheduler(storage, terminal_job):
    use_case = ManageJobsUseCase(storage=storage)
    use_case.create_job(terminal_job)
    assert storage.get_job("review-pr") is not None

    use_case.toggle_pause("review-pr")
    assert storage.get_job("review-pr").is_paused is True

    use_case.delete_job("review-pr")
    assert storage.get_job("review-pr") is None


def test_execute_job_multi_times_of_day_idempotency(storage):
    job = Job(
        id="multi-exec-test",
        name="Multi Exec Test",
        cwd="/tmp",
        command="echo ok",
        schedule=SchedulePolicy(
            days_of_week=(0,),
            times_of_day=(time(7, 0), time(14, 30)),
            tolerance_mode=ToleranceMode.EXACT,
        ),
        target=TerminalTargetConfig(app=TerminalApp.AUTO),
    )
    storage.save_job(job)

    dispatcher_mock = MagicMock()
    dispatcher_mock.dispatch.return_value = (True, "Dispatched")
    notifier_mock = MagicMock()
    use_case = ExecuteJobUseCase(storage=storage, dispatcher=dispatcher_mock, notifier=notifier_mock)

    # 1. Run at 07:00 -> SUCCESS
    status1, _ = use_case.execute("multi-exec-test", now=datetime(2026, 11, 9, 7, 0))
    assert status1 == ExecutionStatus.SUCCESS

    # 2. Run at 07:01 -> SKIPPED_ALREADY_RAN
    status2, _ = use_case.execute("multi-exec-test", now=datetime(2026, 11, 9, 7, 1))
    assert status2 == ExecutionStatus.SKIPPED_ALREADY_RAN

    # 3. Run at 14:30 -> SUCCESS (different slot!)
    status3, _ = use_case.execute("multi-exec-test", now=datetime(2026, 11, 9, 14, 30))
    assert status3 == ExecutionStatus.SUCCESS

    # 4. Run at 14:31 -> SKIPPED_ALREADY_RAN
    status4, _ = use_case.execute("multi-exec-test", now=datetime(2026, 11, 9, 14, 31))
    assert status4 == ExecutionStatus.SKIPPED_ALREADY_RAN


def test_manage_jobs_update_job(storage, terminal_job):
    scheduler_mock = MagicMock()
    use_case = ManageJobsUseCase(storage=storage, scheduler=scheduler_mock)
    use_case.create_job(terminal_job)
    assert scheduler_mock.install.call_count == 1

    # Update job with new name and cwd
    updated_job = Job(
        id=terminal_job.id,
        name="Review PR (Updated)",
        cwd="/new/path",
        command=terminal_job.command,
        schedule=terminal_job.schedule,
        target=terminal_job.target,
        is_paused=False,
        created_at=terminal_job.created_at,
    )
    use_case.update_job(updated_job)

    # Storage should reflect updated attributes
    stored = storage.get_job("review-pr")
    assert stored is not None
    assert stored.name == "Review PR (Updated)"
    assert stored.cwd == "/new/path"
    assert scheduler_mock.install.call_count == 2

    # Update paused job -> should pause scheduler
    updated_job.is_paused = True
    use_case.update_job(updated_job)
    assert scheduler_mock.pause.call_count == 1
    assert scheduler_mock.pause.call_args[0][0] == "review-pr"


def test_execute_job_missing_job(storage):
    use_case = ExecuteJobUseCase(storage=storage)
    status, msg = use_case.execute("non-existent")
    assert status == ExecutionStatus.FAILED
    assert "not found" in msg


def test_execute_job_paused_not_forced(storage, terminal_job):
    terminal_job.is_paused = True
    storage.save_job(terminal_job)
    use_case = ExecuteJobUseCase(storage=storage)
    status, msg = use_case.execute(terminal_job.id, force=False)
    assert status == ExecutionStatus.SKIPPED_ALREADY_RAN
    assert "paused" in msg


def test_execute_job_interval_skips_when_ran_recently(storage):
    from roostr.domain.enums import ScheduleFrequency

    interval_job = Job(
        id="interval-skip",
        name="Interval Skip",
        cwd="/tmp",
        command="echo 1",
        schedule=SchedulePolicy(
            days_of_week=(0, 1, 2, 3, 4, 5, 6),
            frequency=ScheduleFrequency.INTERVAL_MINUTES,
            interval_value=30,
        ),
        target=TerminalTargetConfig(),
    )
    storage.save_job(interval_job)
    now = datetime(2026, 11, 9, 10, 0)
    # Recorded execution 5 minutes ago
    storage.record_execution(
        ExecutionRecord(
            id=None,
            job_id=interval_job.id,
            timestamp=datetime(2026, 11, 9, 9, 55),
            trigger_type=TriggerType.SCHEDULED,
            status=ExecutionStatus.SUCCESS,
        )
    )

    use_case = ExecuteJobUseCase(storage=storage)
    status, msg = use_case.execute(interval_job.id, now=now)
    assert status == ExecutionStatus.SKIPPED_ALREADY_RAN
    assert "Already ran recently" in msg


def test_execute_job_background_notifier_on_failure(storage):
    from roostr.domain.models import BackgroundTargetConfig

    bg_job = Job(
        id="bg-notify",
        name="BG Notify",
        cwd="/tmp",
        command="echo 1",
        schedule=SchedulePolicy((0, 1, 2, 3, 4, 5, 6), time(9, 0)),
        target=BackgroundTargetConfig(notify_on_complete=True),
    )
    storage.save_job(bg_job)
    dispatcher_mock = MagicMock()
    dispatcher_mock.dispatch.return_value = (False, "Command exited with 1")
    notifier_mock = MagicMock()

    use_case = ExecuteJobUseCase(storage=storage, dispatcher=dispatcher_mock, notifier=notifier_mock)
    status, msg = use_case.execute(bg_job.id, now=datetime(2026, 11, 9, 9, 0))
    assert status == ExecutionStatus.FAILED
    assert notifier_mock.notify.call_count == 1
    assert "Roostr — BG Notify" in notifier_mock.notify.call_args[1]["title"] or "Roostr — BG Notify" in str(
        notifier_mock.notify.call_args
    )

    # Consecutive scheduled failure on the same day suppresses duplicate notifications
    status2, _ = use_case.execute(bg_job.id, now=datetime(2026, 11, 9, 9, 1))
    assert status2 == ExecutionStatus.FAILED
    assert notifier_mock.notify.call_count == 1


def test_manage_jobs_toggle_pause_nonexistent_and_delete_folder(storage):
    use_case = ManageJobsUseCase(storage=storage)
    # Nonexistent job toggle_pause returns False
    assert use_case.toggle_pause("nonexistent") is False

    # Folder operations
    use_case.create_folder("TestFolder")
    assert "TestFolder" in use_case.list_folders()
    use_case.rename_folder("TestFolder", "RenamedFolder")
    assert "RenamedFolder" in use_case.list_folders()
    assert "TestFolder" not in use_case.list_folders()
    use_case.delete_folder("RenamedFolder")
    assert "RenamedFolder" not in use_case.list_folders()


def test_manage_jobs_delete_folder_with_scheduler_uninstall(storage, terminal_job):
    scheduler_mock = MagicMock()
    terminal_job.folder = "ProjectA"
    storage.save_job(terminal_job)

    use_case = ManageJobsUseCase(storage=storage, scheduler=scheduler_mock)
    assert any(j.id == terminal_job.id for j in use_case.list_jobs(folder="ProjectA"))

    # Delete with delete_jobs=True should uninstall from scheduler and remove job
    use_case.delete_folder("ProjectA", force=True, delete_jobs=True)
    assert scheduler_mock.uninstall.call_count == 1
    assert scheduler_mock.uninstall.call_args[0][0] == terminal_job.id
    assert use_case.get_job(terminal_job.id) is None
    assert "ProjectA" not in use_case.list_folders()


def test_execute_job_outside_window_skips(storage, terminal_job):
    # Active day Monday, time 09:00, exact tolerance
    terminal_job.schedule = SchedulePolicy((0,), time(9, 0), tolerance_mode=ToleranceMode.EXACT)
    storage.save_job(terminal_job)
    use_case = ExecuteJobUseCase(storage=storage)
    # Executed Monday at 11:00 -> outside window
    status, msg = use_case.execute(terminal_job.id, now=datetime(2026, 11, 9, 11, 0))
    assert status == ExecutionStatus.SKIPPED_OUTSIDE_WINDOW
    assert "Outside of scheduled window" in msg


def test_execute_job_interval_hours_skips_when_ran_recently(storage):
    from roostr.domain.enums import ScheduleFrequency

    interval_job = Job(
        id="interval-hours-skip",
        name="Interval Hours Skip",
        cwd="/tmp",
        command="echo 1",
        schedule=SchedulePolicy(
            days_of_week=(0, 1, 2, 3, 4, 5, 6),
            frequency=ScheduleFrequency.INTERVAL_HOURS,
            interval_value=2,
        ),
        target=TerminalTargetConfig(),
    )
    storage.save_job(interval_job)
    now = datetime(2026, 11, 9, 10, 0)
    # Ran 30 minutes ago
    storage.record_execution(
        ExecutionRecord(
            id=None,
            job_id=interval_job.id,
            timestamp=datetime(2026, 11, 9, 9, 30),
            trigger_type=TriggerType.SCHEDULED,
            status=ExecutionStatus.SUCCESS,
        )
    )

    use_case = ExecuteJobUseCase(storage=storage)
    status, msg = use_case.execute(interval_job.id, now=now)
    assert status == ExecutionStatus.SKIPPED_ALREADY_RAN
    assert "Already ran recently" in msg


def test_execute_job_target_unavailable_records_skip_without_notification(storage):
    from roostr.application.ports import TargetUnavailableError
    from roostr.application.use_cases.daemon import DaemonSchedulerUseCase
    from roostr.domain.enums import ScheduleFrequency
    from roostr.domain.models import HerdrTargetConfig

    herdr_target = HerdrTargetConfig(space="Agents", tab_template="Main", reuse_open_tab=True)
    herdr_target.open_tab_if_missing = False
    daily_job = Job(
        id="watch-daily",
        name="Watch Daily",
        cwd="/tmp",
        command="claude '/watch'",
        schedule=SchedulePolicy((0, 1, 2, 3, 4, 5, 6), time(9, 0)),
        target=herdr_target,
    )
    interval_job = Job(
        id="watch-interval",
        name="Watch Interval",
        cwd="/tmp",
        command="claude '/watch'",
        schedule=SchedulePolicy(
            (0, 1, 2, 3, 4, 5, 6),
            frequency=ScheduleFrequency.INTERVAL_MINUTES,
            interval_value=15,
        ),
        target=herdr_target,
    )
    once_job = Job(
        id="watch-once",
        name="Watch Once",
        cwd="/tmp",
        command="claude '/watch'",
        schedule=SchedulePolicy(
            (0, 1, 2, 3, 4, 5, 6),
            frequency=ScheduleFrequency.ONCE,
            run_at=datetime(2026, 11, 9, 9, 0),
        ),
        target=herdr_target,
    )
    storage.save_job(daily_job)
    storage.save_job(interval_job)
    storage.save_job(once_job)

    dispatcher_mock = MagicMock()
    dispatcher_mock.dispatch.side_effect = TargetUnavailableError("No open tab 'Main' in space 'Agents'")
    notifier_mock = MagicMock()
    use_case = ExecuteJobUseCase(storage=storage, dispatcher=dispatcher_mock, notifier=notifier_mock)
    daemon_uc = DaemonSchedulerUseCase(storage=storage, execute_job_use_case=use_case)

    now = datetime(2026, 11, 9, 9, 0)
    for job in (daily_job, interval_job, once_job):
        status, msg = use_case.execute(job.id, now=now)
        assert status == ExecutionStatus.SKIPPED_TARGET_OFFLINE
        assert "No open tab" in msg

        last = storage.get_last_execution(job.id)
        assert last is not None
        assert last.status == ExecutionStatus.SKIPPED_TARGET_OFFLINE
        assert last.details == msg

        # A skipped run is not a success, so the scheduler retries on the next tick
        assert daemon_uc.is_job_due(job, datetime(2026, 11, 9, 9, 1)) is True

    # Manual (forced) runs are skipped the same way
    status_forced, _ = use_case.execute(daily_job.id, now=now, force=True)
    assert status_forced == ExecutionStatus.SKIPPED_TARGET_OFFLINE

    notifier_mock.notify.assert_not_called()
    # Skips never consume a one-time job
    assert storage.has_terminal_execution(once_job.id) is False
    assert storage.has_terminal_execution(daily_job.id) is False


# --- Alert when a job stops delivering (alert_after_minutes) ---


def _stall_job(alert_after_minutes=None):
    from roostr.domain.enums import ScheduleFrequency

    return Job(
        id="watcher",
        name="Watcher",
        cwd="/tmp",
        command="echo ping",
        schedule=SchedulePolicy(
            days_of_week=(0, 1, 2, 3, 4, 5, 6),
            frequency=ScheduleFrequency.INTERVAL_MINUTES,
            interval_value=1,
        ),
        target=TerminalTargetConfig(app=TerminalApp.AUTO),
        alert_after_minutes=alert_after_minutes,
    )


def _stall_use_case(storage):
    from roostr.application.ports import TargetUnavailableError

    outcomes: dict[datetime, str] = {}

    def dispatch(job, dt):
        outcome = outcomes[dt]
        if outcome == "skip":
            raise TargetUnavailableError("No open tab 'Main' in space 'Agents'")
        if outcome == "fail":
            return False, "Herdr is not running"
        return True, "Sent prompt"

    dispatcher_mock = MagicMock()
    dispatcher_mock.dispatch.side_effect = dispatch
    notifier_mock = MagicMock()
    use_case = ExecuteJobUseCase(storage=storage, dispatcher=dispatcher_mock, notifier=notifier_mock)

    def run(dt: datetime, outcome: str, force: bool = False):
        outcomes[dt] = outcome
        return use_case.execute("watcher", now=dt, force=force)

    return run, notifier_mock


def _stall_alerts(notifier_mock):
    return [
        c.kwargs["message"]
        for c in notifier_mock.notify.call_args_list
        if "has not delivered" in c.kwargs["message"] or "failing since" in c.kwargs["message"]
    ]


def _every(start: datetime, minutes: int, count: int):
    from datetime import timedelta

    return [start + timedelta(minutes=minutes * i) for i in range(count)]


def test_stall_alert_off_by_default_keeps_current_notifications(storage):
    storage.save_job(_stall_job())
    run, notifier_mock = _stall_use_case(storage)

    # Three hours of skipped runs: no notification at all, as before.
    for dt in _every(datetime(2026, 12, 7, 10, 0), 15, 13):
        assert run(dt, "skip")[0] == ExecutionStatus.SKIPPED_TARGET_OFFLINE
    notifier_mock.notify.assert_not_called()

    # Then failures: only the existing once-a-day failure notification.
    for dt in _every(datetime(2026, 12, 7, 13, 15), 15, 8):
        assert run(dt, "fail")[0] == ExecutionStatus.FAILED
    assert notifier_mock.notify.call_count == 1
    assert notifier_mock.notify.call_args.kwargs["message"].startswith("Execution failed:")
    assert storage.get_job("watcher").alert_after_minutes is None


def test_stall_alert_fires_once_when_skips_cross_threshold(storage):
    storage.save_job(_stall_job(alert_after_minutes=60))
    run, notifier_mock = _stall_use_case(storage)

    for dt in _every(datetime(2026, 12, 7, 10, 0), 15, 4):  # 10:00 .. 10:45
        run(dt, "skip")
    assert _stall_alerts(notifier_mock) == []

    run(datetime(2026, 12, 7, 11, 0), "skip")
    assert _stall_alerts(notifier_mock) == ["Watcher failing since 10:00: No open tab 'Main' in space 'Agents'"]
    assert notifier_mock.notify.call_args.kwargs["title"] == "Roostr — Watcher"

    # The streak goes on: no repeated alert.
    for dt in _every(datetime(2026, 12, 7, 11, 15), 15, 8):
        run(dt, "skip")
    assert len(_stall_alerts(notifier_mock)) == 1
    assert notifier_mock.notify.call_count == 1


def test_stall_alert_resets_after_success(storage):
    storage.save_job(_stall_job(alert_after_minutes=60))
    run, notifier_mock = _stall_use_case(storage)

    for dt in _every(datetime(2026, 12, 7, 10, 0), 15, 6):  # 10:00 .. 11:15
        run(dt, "skip")
    assert len(_stall_alerts(notifier_mock)) == 1

    assert run(datetime(2026, 12, 7, 11, 30), "ok")[0] == ExecutionStatus.SUCCESS

    for dt in _every(datetime(2026, 12, 7, 12, 0), 15, 4):  # 12:00 .. 12:45
        run(dt, "skip")
    assert len(_stall_alerts(notifier_mock)) == 1

    run(datetime(2026, 12, 7, 13, 0), "skip")
    alerts = _stall_alerts(notifier_mock)
    assert len(alerts) == 2
    assert alerts[1].startswith("Watcher has not delivered since 11:30:")  # last success of the day


def test_stall_alert_counts_failures_and_skips_together(storage):
    storage.save_job(_stall_job(alert_after_minutes=60))
    run, notifier_mock = _stall_use_case(storage)

    run(datetime(2026, 12, 7, 10, 0), "fail")
    run(datetime(2026, 12, 7, 10, 30), "skip")
    run(datetime(2026, 12, 7, 10, 45), "fail")
    assert _stall_alerts(notifier_mock) == []

    run(datetime(2026, 12, 7, 11, 0), "skip")
    assert _stall_alerts(notifier_mock) == ["Watcher failing since 10:00: No open tab 'Main' in space 'Agents'"]
    # Both notifications coexist: the existing failure alert (10:00 and again at 10:45,
    # since the previous run was a skip) and the single stall alert.
    messages = [c.kwargs["message"] for c in notifier_mock.notify.call_args_list]
    assert messages[0] == "Execution failed: Herdr is not running"
    assert len(messages) == 3


def test_stall_alert_streak_does_not_carry_over_to_next_day(storage):
    storage.save_job(_stall_job(alert_after_minutes=60))
    run, notifier_mock = _stall_use_case(storage)

    for dt in _every(datetime(2026, 12, 7, 23, 15), 15, 3):  # 23:15 .. 23:45
        run(dt, "skip")
    run(datetime(2026, 12, 8, 0, 0), "skip")
    run(datetime(2026, 12, 8, 0, 30), "skip")
    assert _stall_alerts(notifier_mock) == []

    run(datetime(2026, 12, 8, 1, 0), "skip")
    alerts = _stall_alerts(notifier_mock)
    assert len(alerts) == 1
    assert alerts[0].startswith("Watcher failing since 00:00:")


def test_stall_alert_ignores_manual_runs_but_still_fires_on_next_scheduled_run(storage):
    storage.save_job(_stall_job(alert_after_minutes=60))
    run, notifier_mock = _stall_use_case(storage)

    run(datetime(2026, 12, 7, 10, 0), "skip")
    run(datetime(2026, 12, 7, 10, 30), "skip")
    run(datetime(2026, 12, 7, 11, 0), "skip", force=True)  # manual run crosses the limit
    assert _stall_alerts(notifier_mock) == []

    run(datetime(2026, 12, 7, 11, 5), "skip")
    assert len(_stall_alerts(notifier_mock)) == 1


def test_stall_alert_resets_after_manual_success(storage):
    storage.save_job(_stall_job(alert_after_minutes=60))
    run, notifier_mock = _stall_use_case(storage)

    run(datetime(2026, 12, 7, 10, 0), "skip")
    run(datetime(2026, 12, 7, 10, 30), "skip")
    assert run(datetime(2026, 12, 7, 10, 40), "ok", force=True)[0] == ExecutionStatus.SUCCESS

    # Without the manual success the streak would date from 10:00 and alert at 11:00.
    run(datetime(2026, 12, 7, 11, 0), "skip")
    run(datetime(2026, 12, 7, 11, 30), "skip")
    assert _stall_alerts(notifier_mock) == []

    run(datetime(2026, 12, 7, 12, 0), "skip")
    alerts = _stall_alerts(notifier_mock)
    assert len(alerts) == 1
    assert alerts[0].startswith("Watcher has not delivered since 10:40:")  # the manual success


def test_stall_alert_through_daemon_ticks_with_backoff(storage):
    from datetime import timedelta

    from roostr.application.ports import TargetUnavailableError
    from roostr.application.use_cases.daemon import DaemonSchedulerUseCase

    storage.save_job(_stall_job(alert_after_minutes=46))
    dispatcher_mock = MagicMock()
    dispatcher_mock.dispatch.side_effect = TargetUnavailableError("No open tab 'Main' in space 'Agents'")
    notifier_mock = MagicMock()
    executor = ExecuteJobUseCase(storage=storage, dispatcher=dispatcher_mock, notifier=notifier_mock)
    daemon = DaemonSchedulerUseCase(storage=storage, execute_job_use_case=executor)

    start = datetime(2026, 12, 7, 10, 0)
    attempts, alert_ticks = [], []
    for offset in range(91):
        now = start + timedelta(minutes=offset, milliseconds=350)  # real ticks land a bit after the minute
        before = notifier_mock.notify.call_count
        if daemon.tick(now):
            attempts.append(now.strftime("%H:%M"))
        if notifier_mock.notify.call_count > before:
            alert_ticks.append(now)

    # The #8 backoff spaces the skips out, so the alert waits for the first run past the limit.
    assert attempts == ["10:00", "10:01", "10:03", "10:07", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30"]
    assert [t.strftime("%H:%M") for t in alert_ticks] == ["11:00"]
    delay_after_threshold = alert_ticks[0] - (start + timedelta(minutes=46))
    assert delay_after_threshold <= timedelta(minutes=15)
    assert notifier_mock.notify.call_args.kwargs["message"].startswith("Watcher failing since 10:00:")


def test_stall_alert_uses_the_run_just_recorded_even_with_a_later_manual_row(storage):
    storage.save_job(_stall_job(alert_after_minutes=60))
    run, notifier_mock = _stall_use_case(storage)

    run(datetime(2026, 12, 7, 10, 0), "skip")
    # A manual run stamped later than the next scheduled run is already in the history
    # (e.g. the scheduler received a slightly earlier `now`). It must not be mistaken for the
    # run just recorded, which would hide the alert.
    storage.record_execution(
        ExecutionRecord(
            id=None,
            job_id="watcher",
            timestamp=datetime(2026, 12, 7, 11, 10),
            trigger_type=TriggerType.MANUAL,
            status=ExecutionStatus.SKIPPED_TARGET_OFFLINE,
            details="manual",
        )
    )
    run(datetime(2026, 12, 7, 11, 0), "skip")
    assert _stall_alerts(notifier_mock) == ["Watcher failing since 10:00: No open tab 'Main' in space 'Agents'"]
