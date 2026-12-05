from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Static

from roostr.domain.models import UpdateInfo
from roostr.i18n.schema import Messages
from roostr.ui.clipboard import copy_to_clipboard


def _summarize_notes(notes: str, max_lines: int = 8) -> str:
    lines = [line.rstrip() for line in notes.splitlines() if line.strip()]
    if not lines:
        return ""
    if len(lines) <= max_lines:
        return "\n".join(lines)
    return "\n".join(lines[:max_lines]) + "\n..."


class UpdateModal(ModalScreen[None]):
    DEFAULT_CSS = """
    UpdateModal {
        align: center middle;
        background: rgba(0, 0, 0, 0.65);
    }

    #update-dialog {
        width: 72;
        height: auto;
        max-height: 90%;
        background: $background;
        border: solid $primary;
        padding: 1 2;
        overflow-y: auto;
    }

    #update-title {
        text-style: bold;
        color: $foreground;
        border-bottom: solid $panel;
        padding-bottom: 1;
        margin-bottom: 1;
        width: 100%;
    }

    #update-versions {
        color: $warning;
        text-style: bold;
        margin-bottom: 1;
    }

    #update-release-title {
        color: $primary;
        text-style: bold;
    }

    #update-release-url {
        color: $secondary;
        margin-bottom: 1;
    }

    #update-notes {
        color: $foreground;
        background: $panel;
        padding: 1;
        margin-bottom: 1;
    }

    #update-install-method {
        color: $secondary;
    }

    #update-command {
        color: $success;
        background: $panel;
        padding: 1;
        margin-top: 1;
        margin-bottom: 1;
    }

    .update-actions {
        height: auto;
        align: right middle;
        border-top: solid $panel;
        padding-top: 1;
    }

    Button {
        background: $panel;
        color: $foreground;
        border: none !important;
        height: 1;
        min-width: 14;
        margin-left: 1;
        padding: 0 1;
    }

    Button.-primary {
        background: $primary;
        color: $background !important;
        text-style: bold;
    }
    """

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("c", "copy_command", "Copy"),
    ]

    def __init__(self, update_info: UpdateInfo, messages: Messages):
        super().__init__()
        self.update_info = update_info
        self.msg = messages

    @property
    def recommended_command(self) -> str:
        if self.update_info.install.can_auto_upgrade:
            return "roostr update"
        return self.update_info.install.upgrade_command

    def compose(self) -> ComposeResult:
        with Vertical(id="update-dialog"):
            yield Label(self.msg.modal_title_update, id="update-title")
            yield Label(
                self.msg.lbl_update_versions.format(
                    current=self.update_info.current_version,
                    latest=self.update_info.latest_version,
                ),
                id="update-versions",
            )
            yield Label(self.update_info.release.title, id="update-release-title")
            if self.update_info.release.url:
                yield Label(self.update_info.release.url, id="update-release-url")
            excerpt = _summarize_notes(self.update_info.release.notes)
            if excerpt:
                yield Static(excerpt, id="update-notes", markup=False)
            yield Label(
                self.msg.lbl_update_install_method.format(method=self.update_info.install.method.value),
                id="update-install-method",
            )
            yield Label(self.msg.lbl_update_run_hint, id="update-run-hint")
            yield Static(self.recommended_command, id="update-command", markup=False)

            with Horizontal(classes="update-actions"):
                yield Button(self.msg.btn_copy_command, variant="primary", id="btn-copy")
                yield Button(self.msg.btn_close, id="btn-close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-copy":
            self.action_copy_command()
        elif event.button.id == "btn-close":
            self.action_close()

    def action_copy_command(self) -> None:
        cmd = self.recommended_command
        copy_to_clipboard(self.app, cmd)
        self.app.notify(self.msg.notify_copied_upgrade.format(cmd=cmd), title=self.msg.key_update)

    def action_close(self) -> None:
        self.dismiss(None)
