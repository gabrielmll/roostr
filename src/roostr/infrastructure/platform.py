import os
import shutil
import sys

from roostr.application.ports import DaemonServicePort, ExecutionTargetPort, NotificationPort


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def _get_login_shell() -> str | None:
    """Return the user's login shell from the account database, or None if unusable."""
    try:
        import pwd

        shell = pwd.getpwuid(os.getuid()).pw_shell
    except Exception:
        return None
    if not shell or os.path.basename(shell) in ("nologin", "false") or not os.access(shell, os.X_OK):
        return None
    return shell


def get_default_shell() -> str:
    """Resolve the shell: $SHELL, then the account's login shell (covers launchd, which
    does not set $SHELL), then bash/sh/zsh found on PATH."""
    env_shell = os.environ.get("SHELL")
    if env_shell:
        return env_shell

    login_shell = _get_login_shell()
    if login_shell:
        return login_shell

    for candidate in ("bash", "sh", "zsh"):
        found = shutil.which(candidate)
        if found:
            return found

    return "/bin/sh"


def get_default_daemon_service() -> DaemonServicePort:
    if is_macos():
        from roostr.infrastructure.launchd import LaunchdServiceAdapter

        return LaunchdServiceAdapter()
    elif is_linux() or sys.platform.startswith("freebsd") or sys.platform.startswith("openbsd"):
        from roostr.infrastructure.systemd import SystemdUserServiceAdapter

        return SystemdUserServiceAdapter()
    else:
        raise NotImplementedError(f"Unsupported operating system for background daemon: {sys.platform}")


def get_default_notifier() -> NotificationPort:
    if is_macos():
        from roostr.infrastructure.notifier import MacNotifierAdapter

        return MacNotifierAdapter()
    else:
        from roostr.infrastructure.notifier import LinuxNotifierAdapter

        return LinuxNotifierAdapter()


def get_default_terminal_target_adapter() -> ExecutionTargetPort:
    if is_macos():
        from roostr.infrastructure.targets.terminal import TerminalTargetAdapter

        return TerminalTargetAdapter()
    else:
        from roostr.infrastructure.targets.linux_terminal import LinuxTerminalTargetAdapter

        return LinuxTerminalTargetAdapter()
