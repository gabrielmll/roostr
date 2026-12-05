import importlib.metadata
import json
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urlparse

from roostr import __version__
from roostr.application.ports import PackageInstallerPort, ReleaseLookupPort
from roostr.domain.enums import InstallMethod
from roostr.domain.models import InstallInfo, ReleaseInfo

GITHUB_LATEST_RELEASE_URL = "https://api.github.com/repos/tiagoornelas/roostr/releases/latest"
GITHUB_REPO_GIT_URL = "git+https://github.com/tiagoornelas/roostr.git"
DEFAULT_HTTP_TIMEOUT_SECONDS = 2.0


class GitHubReleaseAdapter(ReleaseLookupPort):
    def __init__(
        self,
        url: str = GITHUB_LATEST_RELEASE_URL,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        opener: Callable[..., object] | None = None,
    ):
        self._url = url
        self._timeout = timeout
        self._opener = opener or urllib.request.urlopen

    def fetch_latest_release(self) -> ReleaseInfo | None:
        req = urllib.request.Request(
            self._url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"roostr/{__version__}",
            },
        )
        try:
            with self._opener(req, timeout=self._timeout) as resp:  # type: ignore[attr-defined]
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError):
            return None

        if not isinstance(payload, dict) or not payload.get("tag_name"):
            return None

        tag = str(payload["tag_name"]).strip()
        title = str(payload.get("name") or tag).strip()
        html_url = str(payload.get("html_url") or "").strip()
        body = str(payload.get("body") or "").strip()
        return ReleaseInfo(version=tag, title=title, url=html_url, notes=body)


def _read_direct_url_json(package_name: str = "roostr") -> dict | None:
    try:
        dist = importlib.metadata.distribution(package_name)
        raw = dist.read_text("direct_url.json")
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (importlib.metadata.PackageNotFoundError, OSError, ValueError):
        return None


class PackageInstallerAdapter(PackageInstallerPort):
    def __init__(
        self,
        cmd_runner: Callable[..., subprocess.CompletedProcess] | None = None,
        direct_url_reader: Callable[[], dict | None] | None = None,
        sys_prefix: str | None = None,
        which_fn: Callable[[str], str | None] | None = None,
    ):
        self._cmd_runner = cmd_runner or subprocess.run
        self._direct_url_reader = direct_url_reader or _read_direct_url_json
        self._sys_prefix = sys_prefix if sys_prefix is not None else sys.prefix
        self._which = which_fn or shutil.which

    def _resolve_install(self) -> tuple[InstallInfo, tuple[tuple[str, ...], ...]]:
        direct = self._direct_url_reader()
        prefix_lower = self._sys_prefix.lower().replace("\\", "/")

        if direct and isinstance(direct.get("url"), str):
            url = direct["url"]
            if url.startswith("file://"):
                local_path = unquote(urlparse(url).path)
                quoted = shlex.quote(local_path)
                cmd = f"git -C {quoted} pull --ff-only && uv tool install --force {quoted} && roostr daemon install"
                return (
                    InstallInfo(
                        method=InstallMethod.UV_TOOL_LOCAL,
                        upgrade_command=cmd,
                        can_auto_upgrade=False,
                    ),
                    (),
                )
            if direct.get("vcs_info") and "uv/tools/" in prefix_lower:
                git_url = url if url.startswith("git+") else f"git+{url}"
                steps = (("uv", "tool", "install", "--force", git_url),)
                return (
                    InstallInfo(
                        method=InstallMethod.UV_TOOL_GIT,
                        upgrade_command=f"uv tool install --force {git_url}",
                        can_auto_upgrade=True,
                    ),
                    steps,
                )

        if "pipx/venvs/" in prefix_lower:
            steps = (("pipx", "upgrade", "roostr"),)
            return (
                InstallInfo(
                    method=InstallMethod.PIPX,
                    upgrade_command="pipx upgrade roostr",
                    can_auto_upgrade=True,
                ),
                steps,
            )

        if "uv/tools/" in prefix_lower:
            steps = (("uv", "tool", "upgrade", "roostr"),)
            return (
                InstallInfo(
                    method=InstallMethod.UV_TOOL_PYPI,
                    upgrade_command="uv tool upgrade roostr",
                    can_auto_upgrade=True,
                ),
                steps,
            )

        fallback_cmd = f"uv tool install --force {GITHUB_REPO_GIT_URL}"
        return (
            InstallInfo(
                method=InstallMethod.UNKNOWN,
                upgrade_command=fallback_cmd,
                can_auto_upgrade=False,
            ),
            (),
        )

    def detect_install(self) -> InstallInfo:
        info, _ = self._resolve_install()
        return info

    def upgrade(self) -> tuple[bool, str]:
        info, steps = self._resolve_install()
        if not info.can_auto_upgrade or not steps:
            return False, f"Manual upgrade required: {info.upgrade_command}"

        outputs: list[str] = []
        for argv in steps:
            if not self._which(argv[0]):
                return False, f"Required executable '{argv[0]}' not found in PATH"
            try:
                res = self._cmd_runner(
                    list(argv),
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return False, str(exc)

            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip() or f"exit code {res.returncode}"
                return False, detail
            if res.stdout:
                outputs.append(res.stdout.strip())

        return True, "\n".join(outputs) or "Upgraded successfully"


def default_check_updates_use_case(
    storage,
    daemon_service=None,
    current_version: str = __version__,
):
    from roostr.application.use_cases.check_updates import CheckUpdatesUseCase

    return CheckUpdatesUseCase(
        storage=storage,
        release_lookup=GitHubReleaseAdapter(),
        installer=PackageInstallerAdapter(),
        daemon_service=daemon_service,
        current_version=current_version,
    )


def spawn_detached_update_check(db_path: Path) -> None:
    subprocess.Popen(
        [sys.executable, "-m", "roostr", "update", "--check", "--quiet", "--db", str(db_path)],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
