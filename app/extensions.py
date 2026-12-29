"""Loader for the private extensions that live outside the public repository.

The public repo ships this file and nothing else: the chat panel Dobby speaks through
is part of the household's own deployment, not of the product. An extension is a
package under ``app/ext/<name>/`` exposing ``register(app, templates)``; it is loaded
only when ``BANANA_EXTENSIONS`` names it *and* the folder is present.

An extension may add routes, a static mount and template files, and it must import
cleanly (and be inert) when its edition or the folder is absent.
"""
from __future__ import annotations

import importlib
import logging

from jinja2 import ChoiceLoader, FileSystemLoader

from . import config

logger = logging.getLogger("banana.ext")

_loaded: list[str] = []


def load(app, templates) -> list[str]:
    """Mount every configured extension. Returns the names that loaded."""
    _loaded.clear()
    for name in config.EXTENSIONS:
        package = config.EXT_DIR / name
        if not (package / "__init__.py").exists():
            logger.warning("extension %r requested but %s is missing", name, package)
            continue
        try:
            module = importlib.import_module(f"app.ext.{name}")
            module.register(app, templates)
        except Exception:  # noqa: BLE001 - one extension must not stop sign-in
            logger.exception("extension %r failed to load", name)
            continue
        _add_template_dir(templates, package / "templates")
        _loaded.append(name)
        logger.info("extension loaded: %s", name)
    return list(_loaded)


def loaded() -> list[str]:
    return list(_loaded)


def _add_template_dir(templates, path) -> None:
    """Append the extension's templates after the app's own, so it cannot shadow a page."""
    if not path.is_dir():
        return
    loader = templates.env.loader
    loaders = list(getattr(loader, "loaders", [loader]))
    loaders.append(FileSystemLoader(str(path)))
    templates.env.loader = ChoiceLoader(loaders)
