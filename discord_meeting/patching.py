"""Find the classes the *running* gateway actually uses.

hermes imports directory-based plugins under its own namespace
(``hermes_plugins.<slug>``, see hermes_cli/plugins_loader.py:_NS_PARENT), so
the Discord adapter the gateway is running is not
``plugins.platforms.discord.adapter``. Importing it by that on-disk path
produces a *second, unrelated* class object. Patching that one succeeds
silently and changes nothing at runtime, which is exactly how auto-join came
out dead on arrival.

The namespaced name is not stable either: the slug comes from the manifest key
(``platforms/discord`` → ``platforms__discord``), and a second profile adds a
``__home_<digest>`` suffix.

So: never import a fresh copy, and do not guess its name. Scan ``sys.modules``
for every loaded module whose source is the Discord adapter file, and patch
every match, whatever name it arrived under.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, List, Tuple

logger = logging.getLogger(__name__)


def _source_matches(module: Any, file_suffixes: Tuple[str, ...]) -> bool:
    path = getattr(module, "__file__", None)
    if not isinstance(path, str):
        return False
    path = os.path.normcase(os.path.normpath(path))
    return any(path.endswith(os.sep + suffix) for suffix in file_suffixes)


def live_attr(attr: str, file_suffixes: Tuple[str, ...]) -> List[Tuple[Any, Any]]:
    """Return ``(module, value)`` for every loaded module exposing *attr*
    whose source file ends with one of *file_suffixes*.

    Every import of the file counts. If several are loaded, all of them get
    patched, since which one a given call site holds is not knowable from here.
    """
    found: List[Tuple[Any, Any]] = []
    for _name, module in list(sys.modules.items()):
        if module is None or not _source_matches(module, file_suffixes):
            continue
        value = getattr(module, attr, None)
        if value is not None:
            found.append((module, value))
    if not found:
        logger.warning(
            "discord_meeting: %s not found in any loaded %s — patch skipped",
            attr, " / ".join(file_suffixes),
        )
    return found


DISCORD_ADAPTER_FILES = (
    os.path.normcase(os.path.join("platforms", "discord", "adapter.py")),
)
