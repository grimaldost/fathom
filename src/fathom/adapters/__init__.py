"""Model-call adapters.

All model invocations go through a ``Runner`` (ADR-0001).  A scenario's ``adapter`` picks
one from :data:`fathom.adapters.registry.ADAPTERS`: ``claude-cli``, built on
:class:`~fathom.adapters.claude_cli.ClaudeCliRunner`, or ``opencode-cli``, built on
:class:`~fathom.adapters.opencode_cli.OpencodeCliRunner`.
"""

from __future__ import annotations

from fathom.adapters.base import ExitStatus, Runner, RunRecord
from fathom.adapters.claude_cli import (
    ClaudeCliRunner,
    build_command,
    cleanup_dir,
    make_isolated_config,
    parse_stream,
)

__all__ = [
    "ClaudeCliRunner",
    "ExitStatus",
    "RunRecord",
    "Runner",
    "build_command",
    "cleanup_dir",
    "make_isolated_config",
    "parse_stream",
]
