import json
import os
from datetime import datetime, timedelta

from roostr import __version__
from roostr.application.ports import (
    DaemonServicePort,
    JobRepositoryPort,
    PackageInstallerPort,
    ReleaseLookupPort,
)
from roostr.domain.models import ReleaseInfo, UpdateInfo, UpdateResult

UPDATE_CACHE_KEY = "update_check_cache"
SUCCESS_CACHE_TTL = timedelta(hours=24)
FAILURE_COOLDOWN_TTL = timedelta(hours=1)
NO_UPDATE_CHECK_ENV = "ROOSTR_NO_UPDATE_CHECK"


def is_auto_update_check_disabled() -> bool:
    raw = os.environ.get(NO_UPDATE_CHECK_ENV, "").strip().lower()
    return raw in ("1", "true", "yes")


class CheckUpdatesUseCase:
    def __init__(
        self,
        storage: JobRepositoryPort,
        release_lookup: ReleaseLookupPort,
        installer: PackageInstallerPort,
        daemon_service: DaemonServicePort | None = None,
        current_version: str = __version__,
    ):
        self.storage = storage
        self.release_lookup = release_lookup
        self.installer = installer
        self.daemon_service = daemon_service
        self.current_version = current_version

    def _read_cache(self) -> dict | None:
        raw = self.storage.get_setting(UPDATE_CACHE_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _write_cache(self, now: datetime, ok: bool, release: ReleaseInfo | None) -> None:
        payload = {
            "checked_at": now.isoformat(),
            "ok": ok,
            "release": release.to_dict() if release is not None else None,
        }
        self.storage.set_setting(UPDATE_CACHE_KEY, json.dumps(payload))

    def _release_from_cache(self, cache: dict | None) -> ReleaseInfo | None:
        if not cache:
            return None
        rel = cache.get("release")
        if not isinstance(rel, dict) or not rel.get("version"):
            return None
        return ReleaseInfo(
            version=str(rel["version"]),
            title=str(rel.get("title") or rel["version"]),
            url=str(rel.get("url") or ""),
            notes=str(rel.get("notes") or ""),
        )

    def _build_update_info(self, release: ReleaseInfo) -> UpdateInfo:
        install = self.installer.detect_install()
        return UpdateInfo(
            current_version=self.current_version,
            release=release,
            install=install,
        )

    def get_cached_update(self) -> UpdateInfo | None:
        release = self._release_from_cache(self._read_cache())
        if release is None:
            return None
        info = self._build_update_info(release)
        return info if info.update_available else None

    def is_cache_stale(self, now: datetime | None = None) -> bool:
        current_dt = now or datetime.now()
        cache = self._read_cache()
        if not cache or not cache.get("checked_at"):
            return True
        try:
            checked_at = datetime.fromisoformat(str(cache["checked_at"]))
        except ValueError:
            return True
        ttl = SUCCESS_CACHE_TTL if cache.get("ok") else FAILURE_COOLDOWN_TTL
        return (current_dt - checked_at) >= ttl

    def mark_refresh_started(self, now: datetime | None = None) -> None:
        current_dt = now or datetime.now()
        existing_release = self._release_from_cache(self._read_cache())
        self._write_cache(current_dt, ok=False, release=existing_release)

    def check(self, force_refresh: bool = False, now: datetime | None = None) -> UpdateInfo | None:
        current_dt = now or datetime.now()
        cache = self._read_cache()
        if not force_refresh and not self.is_cache_stale(current_dt):
            release = self._release_from_cache(cache)
            return self._build_update_info(release) if release is not None else None

        release = self.release_lookup.fetch_latest_release()
        if release is None:
            existing_release = self._release_from_cache(cache)
            self._write_cache(current_dt, ok=False, release=existing_release)
            return None

        self._write_cache(current_dt, ok=True, release=release)
        return self._build_update_info(release)

    def perform_update(self, now: datetime | None = None) -> UpdateResult:
        info = self.check(force_refresh=True, now=now)
        if info is None:
            return UpdateResult(
                success=False,
                upgraded=False,
                already_up_to_date=False,
                daemon_restarted=False,
                message="Could not reach GitHub Releases to check for updates.",
                info=None,
            )

        if not info.update_available:
            return UpdateResult(
                success=True,
                upgraded=False,
                already_up_to_date=True,
                daemon_restarted=False,
                message=f"Roostr is already up to date ({info.current_version}).",
                info=info,
            )

        if not info.install.can_auto_upgrade:
            return UpdateResult(
                success=False,
                upgraded=False,
                already_up_to_date=False,
                daemon_restarted=False,
                message=f"Manual upgrade required. Run: {info.install.upgrade_command}",
                info=info,
            )

        ok, output = self.installer.upgrade()
        if not ok:
            return UpdateResult(
                success=False,
                upgraded=False,
                already_up_to_date=False,
                daemon_restarted=False,
                message=f"Upgrade failed: {output}",
                info=info,
            )

        daemon_restarted = False
        daemon_error: str | None = None
        if self.daemon_service is not None and self.daemon_service.is_running():
            try:
                self.daemon_service.restart()
                daemon_restarted = True
            except (RuntimeError, OSError) as exc:
                daemon_error = str(exc)

        if daemon_error is not None:
            return UpdateResult(
                success=False,
                upgraded=True,
                already_up_to_date=False,
                daemon_restarted=False,
                daemon_error=daemon_error,
                message=(
                    f"Upgraded to {info.latest_version}, but restarting the daemon failed: "
                    f"{daemon_error}. Run 'roostr daemon install' to reload it."
                ),
                info=info,
            )

        suffix = " Daemon reloaded." if daemon_restarted else ""
        return UpdateResult(
            success=True,
            upgraded=True,
            already_up_to_date=False,
            daemon_restarted=daemon_restarted,
            message=f"Upgraded roostr {info.current_version} -> {info.latest_version}.{suffix}",
            info=info,
        )
