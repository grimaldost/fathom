"""The adapter helpers that are not specific to the Claude CLI have modules of their own.

``adapters/isolation.py`` (the environment a child gets), ``adapters/process.py`` (the
subprocess boundary and process trees) and ``adapters/staging.py`` (per-spawn copies of an
arm's files) hold them; ``adapters/claude_cli.py`` keeps every one importable under the name
it always had there.

Stdlib-runnable: ``python tests/test_adapter_modules.py``.
"""

from __future__ import annotations

import ast
import inspect
import sys
import unittest
from pathlib import Path

# Allow `python tests/test_adapter_modules.py` from the project root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fathom.adapters import claude_cli, isolation, process, staging

PACKAGE = Path(__file__).resolve().parent.parent / "src" / "fathom"

# Each moved name as claude_cli has it, with the module that holds it. Where the new module
# publishes a name under another spelling, RENAMED gives it.
MOVED = {
    isolation: (
        "HARNESS_ENV_PREFIX",
        "HARNESS_DIR_VARS",
        "without_harness_vars",
        "_HIDDEN_DIRS",
        "hidden_from_children",
        "hidden_dirs",
        "_comparable",
        "_dir_spellings",
        "_withholdable",
        "withhold_hidden_dirs",
        "env_for_agent_code",
        "_SPAWN_ENV_STRIP",
        "_ENV_VAR_RE",
        "_apply_env_template",
        "_subst_env",
    ),
    process: (
        "Spawn",
        "_subprocess_spawn",
        "terminate_process_tree",
        "pid_alive",
        "_SHELL_DRAIN_S",
        "_stop_shell_tree",
        "_drain_stopped",
        "run_shell_bounded",
        "cleanup_dir",
    ),
    staging: (
        "_STAGE_SKIP",
        "STAGED_PLUGIN_DIRNAME",
        "_staged_mount_name",
        "stage_arm_files",
    ),
}
RENAMED = {"_apply_env_template": "apply_env_template", "_subprocess_spawn": "subprocess_spawn"}

# The modules that import the helpers from where they live now.
IMPORTERS = (
    "strategies/gated_session.py",
    "validate.py",
    "arming.py",
    "smoke.py",
    "cli.py",
    "armingprobe.py",
)

CLAUDE_CLI = "fathom.adapters.claude_cli"


def _imports(path: Path) -> list[tuple[str, str | None]]:
    """Every import in *path*, at any depth, as ``(module, name)``; ``name`` is ``None``
    for a plain ``import module``. A relative import is given its absolute module."""
    package = ("fathom", *path.relative_to(PACKAGE).parts[:-1])
    found: list[tuple[str, str | None]] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [(alias.name, None) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = list(package[: len(package) - node.level + 1]) if node.level else []
            module = ".".join([*base, *([node.module] if node.module else [])])
            found += [(module, alias.name) for alias in node.names]
    return found


class TestMovedNames(unittest.TestCase):
    def test_each_moved_name_is_one_object_under_both_imports(self):
        for module, names in MOVED.items():
            for name in names:
                with self.subTest(module=module.__name__, name=name):
                    new_name = RENAMED.get(name, name)
                    self.assertIs(getattr(claude_cli, name), getattr(module, new_name))

    def test_the_runner_spawns_through_the_moved_boundary_by_default(self):
        default = inspect.signature(claude_cli.ClaudeCliRunner).parameters["spawn"].default
        self.assertIs(default, claude_cli._subprocess_spawn)
        self.assertIs(default, process.subprocess_spawn)


class TestImportDirections(unittest.TestCase):
    def test_the_new_modules_import_nothing_claude_specific(self):
        forbidden = (CLAUDE_CLI, "fathom.credentials", "fathom.smoke")
        for module in MOVED:
            path = Path(module.__file__)
            for source, name in _imports(path):
                imported = f"{source}.{name}" if name else source
                with self.subTest(module=path.name, imported=imported):
                    for banned in forbidden:
                        self.assertFalse(
                            imported == banned or imported.startswith(banned + "."),
                            f"{path.name} imports {imported}",
                        )

    def test_the_importers_take_moved_names_from_their_new_modules(self):
        home: dict[str, str] = {}
        for module, names in MOVED.items():
            for name in names:
                home[name] = home[RENAMED.get(name, name)] = module.__name__
        # The one exception: tests replace `_subprocess_spawn` on claude_cli, and only a
        # lookup through claude_cli at call time sees the replacement.
        home["_subprocess_spawn"] = CLAUDE_CLI
        for relative in IMPORTERS:
            imports = _imports(PACKAGE / relative)
            with self.subTest(importer=relative):
                # The module itself is never imported, which would reach any name through it.
                self.assertNotIn(("fathom.adapters", "claude_cli"), imports)
                self.assertNotIn((CLAUDE_CLI, None), imports)
            for source, name in imports:
                # Under its new spelling the spawn would bypass that replacement.
                with self.subTest(importer=relative, name=name):
                    self.assertNotEqual(name, "subprocess_spawn")
                if name in home:
                    with self.subTest(importer=relative, name=name):
                        self.assertEqual(source, home[name])

    def test_the_default_spawn_is_still_looked_up_on_claude_cli(self):
        for relative in ("smoke.py", "armingprobe.py"):
            with self.subTest(importer=relative):
                self.assertIn((CLAUDE_CLI, "_subprocess_spawn"), _imports(PACKAGE / relative))


if __name__ == "__main__":
    unittest.main()
