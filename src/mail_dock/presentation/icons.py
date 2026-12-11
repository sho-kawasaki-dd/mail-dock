"""Application icon resources shared by all presentation surfaces."""

from __future__ import annotations

from PySide6.QtGui import QIcon

from mail_dock.infrastructure.app_paths import bundle_root


def application_icon() -> QIcon:
    """Load the mail-dock icon from the source tree or frozen bundle."""

    path = bundle_root() / "mail-dock.ico"
    if not path.is_file():
        raise FileNotFoundError(f"Application icon is missing: {path}")
    icon = QIcon(str(path))
    if icon.isNull():
        raise RuntimeError(f"Application icon could not be loaded: {path}")
    return icon
