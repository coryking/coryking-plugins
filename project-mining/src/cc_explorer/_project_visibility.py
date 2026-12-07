"""Project opt-outs for cc-explorer's local transcript discovery."""

from pathlib import Path


def is_hidden_path(cwd: str) -> bool:
    path = Path(cwd).expanduser().resolve()
    for directory in (path, *path.parents):
        try:
            if (directory / ".cc-explorer-ignore").is_file():
                return True
        except PermissionError:
            # An unreadable directory cannot be checked for the marker.
            return True
    return False
