import subprocess


def copy_to_clipboard(app, text: str) -> None:
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
    except Exception:
        pass
    try:
        app.copy_to_clipboard(text)
    except Exception:
        pass
