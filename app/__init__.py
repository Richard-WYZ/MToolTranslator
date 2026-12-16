"""Application layer for MToolTranslator.

This package owns HTTP/Desktop concerns and delegates translation behavior to
the translation layer. The application composition root lives in ``app.main``.
"""

from common.paths import bundled_base_dir


def app_version() -> str:
    try:
        return (bundled_base_dir() / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "dev"
