"""Per-spawn copies of an arm's ``[context]`` body and ``[plugins]`` mounts.

Stdlib only. An adapter passes the copies to its command in place of the declared paths.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path

# Names left out of a staged plugin tree: the ones the plugin's tree_sha skips (version
# control, caches, a local virtual environment and Claude Code's own cache markers). The
# copy holds what enters config_hash, and a virtual environment would carry the absolute
# paths of the original.
_STAGE_SKIP: frozenset[str] = frozenset({"__pycache__", ".venv", ".git", ".in_use", ".orphaned_at"})

# The directory name a staged plugin copy takes when its manifest names the plugin.
STAGED_PLUGIN_DIRNAME = "plugin"


def _staged_mount_name(source: Path) -> str:
    """The directory name for the copy of the plugin mounted from *source*.

    A plugin whose ``.claude-plugin/plugin.json`` gives a name is known by that name,
    so its copy takes the fixed :data:`STAGED_PLUGIN_DIRNAME`: the directory an author
    mounts is often named after the arm, and the argv and the skill base directory
    Claude Code shows the model would otherwise carry it. Without a manifest name,
    Claude Code takes the plugin's name from its directory, so the copy keeps it; that
    name is then the plugin's identity, which the model sees in any case.
    """
    try:
        meta = json.loads((source / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = None
    if isinstance(meta, dict) and meta.get("name"):
        return STAGED_PLUGIN_DIRNAME
    return source.name or STAGED_PLUGIN_DIRNAME


def stage_arm_files(
    dest: Path, *, inject: str | None, plugin_dirs: Sequence[str]
) -> tuple[str | None, tuple[str, ...]]:
    """Copy the arm's ``[context]`` body and ``[plugins]`` mounts into *dest*.

    Returns the paths to pass in the argv instead of the declared ones. A scenario
    declares these files under the data root, and whatever the argv names, the agent
    can learn: a shell grant reads the process table, and Claude Code tells the model a
    loaded skill's base directory. The copies live in a directory of the spawn's own.
    Only paths change: config_hash is taken over the files' content, so no hash or
    resume key moves.

    A declared file or directory that does not exist is not copied, and its staged
    path, which does not exist either, is passed on: the CLI meets the same missing
    file it would have met before, without the declared path. Symbolic links are
    copied as the files they point to, so no link target reaches the copy. A copy that
    fails raises ``OSError``.

    A mount's copy leaves out the names in :data:`_STAGE_SKIP` (``.git``, ``.venv``,
    ``__pycache__`` and Claude Code's cache markers) and is named as
    :func:`_staged_mount_name` says. A plugin that needs one of the left-out names, or
    a path outside its own directory, does not work from the copy.
    """
    staged_inject: str | None = None
    if inject:
        source = Path(inject)
        target = dest / f"context{source.suffix}"
        if source.is_file():
            shutil.copyfile(source, target)
        staged_inject = str(target)
    staged_mounts: list[str] = []
    for index, mount in enumerate(plugin_dirs):
        source = Path(mount)
        # Each mount gets a slot of its own, so two mounts cannot collide.
        target = dest / f"plugin-{index}" / _staged_mount_name(source)
        if source.is_dir():
            shutil.copytree(
                source,
                target,
                ignore=lambda _dir, names: {n for n in names if n in _STAGE_SKIP},
                ignore_dangling_symlinks=True,
            )
        staged_mounts.append(str(target))
    return staged_inject, tuple(staged_mounts)
