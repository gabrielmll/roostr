import asyncio
import logging
import signal
from datetime import datetime, time, timedelta
from typing import Any

from roostr.application.ports import JobRepositoryPort
from roostr.application.use_cases.execute_job import ExecuteJobUseCase
from roostr.domain.enums import ExecutionStatus, ScheduleFrequency
from roostr.domain.models import ExecutionRecord, Job

logger = logging.getLogger("roostr.daemon")

# Retry backoff after consecutive scheduled failures: 1, 2, 4, 8 minutes, capped at 15.
BACKOFF_BASE_MINUTES = 1
BACKOFF_MAX_MINUTES = 15
_BACKOFF_HISTORY_LIMIT = 5  # the delay is capped from the 5th consecutive failure on
_SCHEDULING_LEEWAY = timedelta(seconds=30)


def backoff_delay(consecutive_failures: int) -> timedelta:
    """Wait imposed before the next scheduled retry after `consecutive_failures` failed attempts."""
    if consecutive_failures <= 0:
        return timedelta(0)
    minutes = min(BACKOFF_BASE_MINUTES * 2 ** (consecutive_failures - 1), BACKOFF_MAX_MINUTES)
    return timedelta(minutes=minutes)


def calculate_backoff_retry_at(job: Job, now: datetime, storage: JobRepositoryPort) -> datetime | None:
    """Earliest moment a scheduled retry is allowed after consecutive failures.

    Counts the most recent non-successful attempts within the active window (current day for
    interval jobs, active slot for daily jobs, tolerance window for one-time jobs) until the
    last success, manual runs included. Any recorded status other than SUCCESS counts as a
    failure. The retry is never pushed past the last minute the active window still accepts,
    so backoff cannot make the job miss the end of its window.

    Returns None when no backoff applies.
    """
    sched = job.schedule
    is_once = sched.frequency == ScheduleFrequency.ONCE
    active_slot = sched.get_active_time_slot(now) if sched.frequency == ScheduleFrequency.DAILY else None

    failures: list[ExecutionRecord] = []
    for rec in storage.get_recent_executions(job.id, limit=_BACKOFF_HISTORY_LIMIT):
        if is_once:
            if not sched.is_within_window(rec.timestamp):
                break
        elif rec.timestamp.date() != now.date():
            break
        if active_slot is not None and not sched.is_time_within_slot_window(active_slot, rec.timestamp):
            break
        if rec.status == ExecutionStatus.SUCCESS:
            break
        failures.append(rec)

    if not failures:
        return None

    retry_at = failures[0].timestamp + backoff_delay(len(failures))

    last_chance: datetime | None = None
    if is_once:
        last_chance = sched.once_window_last_minute()
    elif active_slot is not None:
        # Slot windows compare whole minutes, so any tick during the last accepted minute runs.
        last_chance = datetime.combine(now.date(), sched.slot_window_last_minute(active_slot))
    elif sched.end_time is not None:
        # Interval windows reject cur_t > end_time with seconds, so a real tick (hh:mm:00.xx) at
        # end_time is already outside: the last reachable tick is the minute before it.
        last_chance = datetime.combine(now.date(), sched.end_time) - timedelta(minutes=1)
    if last_chance is not None:
        retry_at = min(retry_at, last_chance)

    return retry_at


class DaemonSchedulerUseCase:
    def __init__(
        self,
        storage: JobRepositoryPort,
        execute_job_use_case: ExecuteJobUseCase,
    ):
        self.storage = storage
        self.execute_job_use_case = execute_job_use_case
        self._running = False

    def is_job_due(self, job: Job, now: datetime) -> bool:
        if job.is_paused:
            return False

        # 1. Weekday check
        if not job.schedule.is_active_on_weekday(now.weekday()):
            return False

        # 2. Tolerance window check
        if not job.schedule.is_within_window(now):
            return False

        if job.schedule.frequency == ScheduleFrequency.ONCE and self.storage.has_terminal_execution(job.id):
            return False

        # 4. Backoff after consecutive failures (scheduled runs only; manual runs bypass this method)
        retry_at = calculate_backoff_retry_at(job, now, self.storage)
        if retry_at is not None and now < retry_at - _SCHEDULING_LEEWAY:
            return False

        if job.schedule.frequency == ScheduleFrequency.ONCE:
            return True

        if job.schedule.frequency == ScheduleFrequency.DAILY:
            if len(job.schedule.times_of_day) <= 1:
                if self.storage.has_succeeded_on_date(job.id, now.date()):
                    return False
                return True
            active_slot = job.schedule.get_active_time_slot(now)
            if not active_slot:
                return False
            recent = self.storage.get_recent_executions(job.id, limit=20)
            already_ran = any(
                rec.status == ExecutionStatus.SUCCESS
                and rec.timestamp.date() == now.date()
                and job.schedule.is_time_within_slot_window(active_slot, rec.timestamp)
                for rec in recent
            )
            return not already_ran
        else:
            last_exec = self.storage.get_last_execution(job.id)
            if not last_exec or last_exec.status != ExecutionStatus.SUCCESS:
                return True

            if job.schedule.frequency == ScheduleFrequency.INTERVAL_MINUTES:
                threshold_seconds = job.schedule.interval_value * 60
            else:
                threshold_seconds = job.schedule.interval_value * 3600

            elapsed = (now - last_exec.timestamp).total_seconds()
            return elapsed >= (threshold_seconds - 30)

    def tick(self, now: datetime | None = None) -> list[tuple[str, ExecutionStatus, str]]:
        current_dt = now or datetime.now()
        results: list[tuple[str, ExecutionStatus, str]] = []

        jobs = self.storage.list_jobs()
        for job in jobs:
            if self.is_job_due(job, current_dt):
                status, msg = self.execute_job_use_case.execute(
                    job.id,
                    now=current_dt,
                    force=False,
                )
                results.append((job.id, status, msg))

        return results

    async def run_forever_async(self, poll_interval_seconds: int = 60) -> None:
        self._running = True
        logger.info("Roostr daemon started")

        while self._running:
            now = datetime.now()
            try:
                self.tick(now)
            except Exception as e:
                logger.error(f"Error during daemon tick: {e}", exc_info=True)

            # Sleep until the start of next minute
            seconds_to_next_minute = 60 - datetime.now().second
            if seconds_to_next_minute <= 0:
                seconds_to_next_minute = 60

            sleep_time = min(poll_interval_seconds, seconds_to_next_minute)
            try:
                await asyncio.sleep(sleep_time)
            except asyncio.CancelledError:
                break

        logger.info("Roostr daemon stopped")

    def run_forever(self, poll_interval_seconds: int = 60) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        def _handle_signal(*args: Any) -> None:
            self._running = False
            for task in asyncio.all_tasks(loop):
                task.cancel()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_signal)
            except Exception:
                pass

        try:
            loop.run_until_complete(self.run_forever_async(poll_interval_seconds))
        finally:
            loop.close()


def calculate_next_job_run(job: Job, now: datetime, storage: JobRepositoryPort) -> datetime | None:
    if job.is_paused:
        return None

    sched = job.schedule
    if sched.frequency == ScheduleFrequency.ONCE:
        if sched.run_at is None or storage.has_terminal_execution(job.id):
            return None
        if sched.run_at > now:
            return sched.run_at + timedelta(seconds=2)
        if sched.is_within_window(now):
            sec_to_next = 60 - now.second
            if sec_to_next <= 0:
                sec_to_next = 60
            next_tick = now + timedelta(seconds=sec_to_next + 2)
            retry_at = calculate_backoff_retry_at(job, now, storage)
            if retry_at is not None:
                return max(next_tick, retry_at.replace(second=2, microsecond=0))
            return next_tick
        return None

    if not sched.days_of_week:
        return None

    if sched.frequency == ScheduleFrequency.DAILY:
        times = sorted(sched.times_of_day)
        # 1. Check today if active
        if sched.is_active_on_weekday(now.weekday()):
            for t in times:
                if len(times) <= 1:
                    already_ran = storage.has_succeeded_on_date(job.id, now.date())
                else:
                    recent = storage.get_recent_executions(job.id, limit=20)
                    already_ran = any(
                        rec.status == ExecutionStatus.SUCCESS
                        and rec.timestamp.date() == now.date()
                        and sched.is_time_within_slot_window(t, rec.timestamp)
                        for rec in recent
                    )
                if already_ran:
                    continue

                # Not succeeded yet: is now within tolerance window?
                if sched.is_time_within_slot_window(t, now):
                    sec_to_next = 60 - now.second
                    if sec_to_next <= 0:
                        sec_to_next = 60
                    next_tick = now + timedelta(seconds=sec_to_next + 2)
                    retry_at = calculate_backoff_retry_at(job, now, storage)
                    if retry_at is not None:
                        return max(next_tick, retry_at.replace(second=2, microsecond=0))
                    return next_tick

                slot_dt = datetime.combine(now.date(), t)
                if now.time() < t:
                    return slot_dt + timedelta(seconds=2)

        # 2. Today has no remaining slots or is not an active day; find next active weekday
        for offset in range(1, 8):
            next_day = (now.weekday() + offset) % 7
            if sched.is_active_on_weekday(next_day):
                target_date = now.date() + timedelta(days=offset)
                return datetime.combine(target_date, times[0]) + timedelta(seconds=2)

        return None

    # Interval frequency
    step_seconds = (
        sched.interval_value * 60
        if sched.frequency == ScheduleFrequency.INTERVAL_MINUTES
        else sched.interval_value * 3600
    )
    last_exec = storage.get_last_execution(job.id)
    if last_exec and last_exec.status == ExecutionStatus.SUCCESS:
        candidate = last_exec.timestamp + timedelta(seconds=step_seconds)
    else:
        candidate = calculate_backoff_retry_at(job, now, storage) or now

    if candidate < now:
        candidate = now

    # Ensure candidate is on an active day
    for offset in range(0, 8):
        day_candidate = (candidate.weekday() + offset) % 7
        if sched.is_active_on_weekday(day_candidate):
            if offset > 0:
                candidate = datetime.combine(
                    candidate.date() + timedelta(days=offset),
                    sched.start_time or time(0, 0),
                )
            break

    if sched.start_time and candidate.time() < sched.start_time:
        candidate = datetime.combine(candidate.date(), sched.start_time)
    elif sched.end_time and candidate.time() > sched.end_time:
        for offset in range(1, 8):
            next_day = (candidate.weekday() + offset) % 7
            if sched.is_active_on_weekday(next_day):
                candidate = datetime.combine(
                    candidate.date() + timedelta(days=offset),
                    sched.start_time or time(0, 0),
                )
                break

    if candidate <= now:
        sec_to_next = 60 - now.second
        if sec_to_next <= 0:
            sec_to_next = 60
        return now + timedelta(seconds=sec_to_next + 2)

    return candidate + timedelta(seconds=2)


def calculate_next_schedule_event(
    jobs: list[Job],
    now: datetime,
    storage: JobRepositoryPort,
) -> datetime:
    midnight = datetime.combine(now.date() + timedelta(days=1), time(0, 0, 2))
    candidates: list[datetime] = [midnight]

    for job in jobs:
        next_run = calculate_next_job_run(job, now, storage)
        if next_run and next_run > now:
            candidates.append(next_run)

    return min(candidates)
