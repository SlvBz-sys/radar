"""Composition root and CLI entry point.

This is the only place where core commands and (later) modules are wired together.
radar.core never imports radar.modules.
"""

from __future__ import annotations

import typer

from radar.core.cli import register_core_commands


def create_app() -> typer.Typer:
    """Build the root Typer application."""
    app = typer.Typer(
        name="radar",
        help="Radar core — local deterministic collection platform.",
        no_args_is_help=True,
        add_completion=False,
    )
    register_core_commands(app)
    return app


app = create_app()


def main() -> None:
    """Console script entry point."""
    app()
