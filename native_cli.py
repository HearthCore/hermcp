"""Bind the one existing argparse command tree to public Hermes SDK CLI declarations.

The standalone parser remains authoritative (including required flags and defaults).
No Hermes private parser/registrar APIs are used here. SDK argument construction is
limited to the argparse action shapes actually supported by the current CLI;
an unsupported new shape fails registration rather than silently dropping an option.
"""
from __future__ import annotations

import argparse

try:  # SDK types are only needed when Hermes registers the CLI
    from hermes_sdk import CliArgument, CliResult
except ModuleNotFoundError:  # pragma: no cover - standalone runtime without Hermes
    CliArgument = CliResult = None

from . import cli


def _argument(action: argparse.Action) -> CliArgument:
    name = action.option_strings[0] if action.option_strings else action.dest
    help_text = action.help if isinstance(action.help, str) else ""
    if isinstance(action, argparse.BooleanOptionalAction):
        if action.default is not None:
            raise ValueError(f"{name}: SDK negatable flags require a None default")
        return CliArgument(name, help=help_text, flag=True, negatable=True)
    if isinstance(action, argparse._StoreTrueAction):
        if action.default is not False:
            raise ValueError(f"{name}: SDK flags require a False default")
        return CliArgument(name, help=help_text, flag=True)
    if not isinstance(action, argparse._StoreAction) or action.nargs not in (None, "?"):
        raise ValueError(f"{name}: unsupported standalone CLI argument")
    result = CliArgument(
        name, help=help_text, kind=action.type or str,
        choices=tuple(action.choices or ()), default=action.default,
        optional=not action.option_strings and action.nargs == "?",
        aliases=tuple(action.option_strings[1:]),
    )
    if result.dest != action.dest:
        raise ValueError(f"{name}: SDK and standalone destinations differ")
    return result


def _handler(selectors: dict, required: tuple[str, ...]):
    # Each SDK leaf receives just its declared values. The standalone dispatcher
    # still enforces the actual business/permission rules and returns an exit code.
    def invoke(_ctx, values):
        missing = [key for key in required if values.get(key) is None]
        if missing:
            options = ", ".join("--" + key.replace("_", "-") for key in missing)
            return CliResult(f"Missing required argument(s): {options}", status=2)
        return CliResult(status=cli.dispatch(argparse.Namespace(**selectors, **values)))
    return invoke


def _declare_tree(plugin, parser: argparse.ArgumentParser,
                  name: str, description: str, selectors: dict) -> None:
    actions = [action for action in parser._actions if not isinstance(action, argparse._HelpAction)]
    subparsers = [action for action in actions if isinstance(action, argparse._SubParsersAction)]
    if subparsers:
        if len(subparsers) != 1 or len(actions) != 1:
            raise ValueError(f"{name}: unsupported parent CLI arguments")
        sub = subparsers[0]
        # Register only leaves. The SDK creates the command groups itself.
        descriptions = {choice.dest: choice.help or choice.dest for choice in sub._choices_actions}
        for child_name, child in sub.choices.items():
            _declare_tree(plugin, child, f"{name} {child_name}", descriptions.get(child_name, child_name),
                          {**selectors, sub.dest: child_name})
        return
    arguments = tuple(_argument(action) for action in actions)
    required = tuple(action.dest for action in actions if action.option_strings and action.required)
    plugin.cli_command(name, description, arguments=arguments)(_handler(selectors, required))


def declare_cli(plugin) -> None:
    parser = argparse.ArgumentParser(prog="hermes hermcp")
    cli.setup_parser(parser)
    _declare_tree(plugin, parser, "hermcp", "Manage and run H.E.R.MCP", {})
