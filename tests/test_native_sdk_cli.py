"""SDK declarations use the exact standalone parser and dispatcher without duplicate entrypoints."""
import argparse

from hermes_sdk.commands import CliCommand

import hermcp
from hermcp import cli


def _commands():
    return {item.name.removeprefix("hermcp "): item for item in hermcp.plugin.extensions
            if isinstance(item, CliCommand)}


def test_native_cli_registration_preserves_all_legacy_leaves():
    parser = argparse.ArgumentParser()
    cli.setup_parser(parser)

    def visit(node, prefix=""):
        for action in node._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():
                    yield from visit(child, f"{prefix} {name}".strip())
                return
        yield prefix

    assert _commands().keys() == set(visit(parser))
    assert not hasattr(hermcp, "register")


def test_native_cli_preserves_scope_flag_tristate_and_exact_namespace(monkeypatch):
    command = _commands()["keys scopes"]
    flags = {arg.dest: arg for arg in command.arguments}
    assert flags["dangerous"].negatable and flags["approvals"].negatable
    parser = argparse.ArgumentParser()
    cli.setup_parser(parser)
    expected = vars(parser.parse_args(["keys", "scopes", "synthetic", "--no-dangerous"]))
    actual = []
    monkeypatch.setattr(cli, "dispatch", lambda namespace: actual.append(vars(namespace)) or 0)
    args = {arg.dest: expected[arg.dest] for arg in command.arguments}
    result = command.callback(None, args)
    assert result.status == 0 and actual == [expected]


def test_native_cli_missing_required_key_name_fails_without_dispatch(monkeypatch):
    def no_dispatch(_args):
        raise AssertionError("A missing name must not create a key")

    monkeypatch.setattr(cli, "dispatch", no_dispatch)
    command = _commands()["keys create"]
    result = command.callback(None, {"name": None})
    assert result.status == 2


def test_native_hooks_match_manifest():
    from hermcp._yaml import safe_load
    from pathlib import Path

    manifest = safe_load((Path(hermcp.__file__).parent / "plugin.yaml").read_text())
    assert hermcp.plugin.declarations()["provides_hooks"] == sorted(manifest["provides_hooks"])
