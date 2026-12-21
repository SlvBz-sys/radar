"""Composition root and CLI entry point.

This is the only place where core commands and modules are wired together.
radar.core never imports radar.modules.
"""

from __future__ import annotations

import typer

from radar.bootstrap import load_modules
from radar.core.cli import register_core_commands
from radar.core.modules import ModuleLoader


def create_app(module_loader: ModuleLoader | None = None) -> typer.Typer:
    """Build the root Typer application.

    ``module_loader`` is injectable for tests; production uses bootstrap.load_modules.
    """
    app = typer.Typer(
        name="radar",
        help="Radar core — local deterministic collection platform.",
        no_args_is_help=True,
        add_completion=False,
    )
    register_core_commands(app, module_loader=module_loader or load_modules)
    return app


app = create_app()


def main() -> None:
    """Console script entry point."""
    app()
