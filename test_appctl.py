"""Behavioural tests for appctl, derived directly from SPEC.md."""

import os
import subprocess
import sys

import pytest

import appctl
from appctl import Registry, SynopsisParser, ArgumentValidator, ExitError

HERE = os.path.dirname(os.path.abspath(__file__))


def run(*args, **kwargs):
    env = dict(os.environ)
    env.pop("APPCTL_STRICT_ARGS_MODE", None)
    env.update(kwargs.pop("env", {}))
    return subprocess.run(
        [sys.executable, os.path.join(HERE, "appctl.py")] + list(args),
        capture_output=True,
        text=True,
        env=env,
        cwd=HERE,
    )


# -- synopsis classification -------------------------------------------------


@pytest.mark.parametrize(
    "token,expected",
    [
        ("<site-name>", "positional"),
        ("--type=<type>", "assoc"),
        ("--force", "flag"),
        ("--[no-]color", "flag"),
        ("--<field>=<value>", "generic"),
        ("garbage", "unknown"),
        ("-x", "unknown"),
    ],
)
def test_token_classification(token, expected):
    assert SynopsisParser.classify(token)["type"] == expected


def test_optional_and_repeating_modifiers():
    spec = SynopsisParser.classify("[<file>...]")
    assert spec["type"] == "positional"
    assert spec["optional"] and spec["repeating"]

    spec = SynopsisParser.classify("[--[no-]color]")
    assert spec["type"] == "flag"
    assert spec["optional"] and spec["negatable"]


def test_negatable_flag_defaults_true_plain_flag_defaults_false():
    reg = Registry()
    cmd = reg.register("x", synopsis="[--force] [--[no-]color]", handler=lambda a: 0)
    args = ArgumentValidator(cmd).validate([])
    assert args.get("force") is False
    assert args.get("color") is True

    args = ArgumentValidator(cmd).validate(["--no-color", "--force"])
    assert args.get("color") is False
    assert args.get("force") is True


# -- defaults ----------------------------------------------------------------


def test_optional_argument_default_is_applied():
    reg = Registry()
    cmd = reg.register(
        "x", synopsis="<n> [--type=<type>]", handler=lambda a: 0,
        defaults={"type": "static"},
    )
    args = ArgumentValidator(cmd).validate(["a"])
    assert args.get("type") == "static"
    args = ArgumentValidator(cmd).validate(["a", "--type=blog"])
    assert args.get("type") == "blog"


# -- positional validation ---------------------------------------------------


def test_missing_positional_prints_usage_to_stdout_exit_1():
    result = run("site", "create")
    assert result.returncode == 1
    assert result.stdout.startswith("usage: appctl site create <site-name>")
    assert result.stderr == ""


def test_excess_positionals_rejected():
    result = run("site", "create", "a", "b")
    assert result.returncode == 1
    assert "Error: Too many positional arguments: b" in result.stderr


def test_repeating_positional_accepts_many():
    result = run("container", "run", "nginx", "a", "b", "c")
    assert result.returncode == 0


# -- associative validation --------------------------------------------------


def test_missing_required_associative_collected():
    reg = Registry()
    cmd = reg.register("x", synopsis="--a=<v> --b=<v>", handler=lambda a: 0)
    with pytest.raises(ExitError) as caught:
        ArgumentValidator(cmd).validate([])
    assert caught.value.message == "Parameter errors:\nmissing --a parameter\nmissing --b parameter"
    assert caught.value.stream == "stderr"
    assert caught.value.status == 1


def test_empty_value_counts_as_missing():
    reg = Registry()
    cmd = reg.register("x", synopsis="--a=<v>", handler=lambda a: 0)
    with pytest.raises(ExitError) as caught:
        ArgumentValidator(cmd).validate(["--a="])
    assert "missing --a parameter" in caught.value.message


def test_unknown_parameter_with_suggestion():
    result = run("site", "create", "s", "--typ=blog")
    assert result.returncode == 1
    assert "Error: Parameter errors:" in result.stderr
    assert "unknown --typ parameter, did you mean --type?" in result.stderr


def test_unknown_parameter_without_suggestion():
    result = run("site", "create", "s", "--zzzzzzzz=1")
    assert result.returncode == 1
    assert "unknown --zzzzzzzz parameter" in result.stderr
    assert "did you mean" not in result.stderr


def test_multiple_parameter_errors_each_on_own_line():
    result = run("site", "create", "s", "--aaa=1", "--bbb=2")
    lines = result.stderr.strip().split("\n")
    assert lines[0] == "Error: Parameter errors:"
    assert len(lines) == 3


def test_generic_keyed_field_accepts_any_key():
    result = run("site", "config", "set", "mysite", "--owner=me", "--region=eu")
    assert result.returncode == 0
    assert "owner=me" in result.stdout and "region=eu" in result.stdout


# -- unrecognized commands ---------------------------------------------------


def test_unregistered_top_level_command():
    result = run("bogus")
    assert result.returncode == 1
    assert result.stderr.strip() == (
        "Error: 'bogus' is not a registered appctl command. "
        "See 'appctl help' for available commands."
    )
    assert result.stdout == ""


def test_unregistered_top_level_with_suggestion():
    result = run("sit")
    assert result.returncode == 1
    lines = result.stderr.strip().split("\n")
    assert lines[0] == (
        "Error: 'sit' is not a registered appctl command. "
        "See 'appctl help' for available commands."
    )
    assert lines[1] == "Did you mean 'site'?"


def test_unregistered_subcommand():
    result = run("site", "zzzzzzzz")
    assert result.returncode == 1
    assert result.stderr.strip() == (
        "Error: 'zzzzzzzz' is not a registered subcommand of 'site'. "
        "See 'appctl help site' for available subcommands."
    )


def test_unregistered_subcommand_with_suggestion():
    result = run("site", "creat")
    lines = result.stderr.strip().split("\n")
    assert lines[0] == (
        "Error: 'creat' is not a registered subcommand of 'site'. "
        "See 'appctl help site' for available subcommands."
    )
    assert lines[1] == "Did you mean 'create'?"


def test_alias_dispatch_wins_over_synonym_suggestion():
    result = run("site", "rm", "mysite")
    assert result.returncode == 0
    assert "Did you mean" not in result.stderr


def test_synonym_only_offered_when_registered():
    reg = Registry()
    reg.register("delete", handler=lambda a: 0)
    assert appctl.get_suggestion("remove", reg.root_names()) == "delete"
    empty = Registry()
    empty.register("unrelated", handler=lambda a: 0)
    assert appctl.get_suggestion("remove", empty.root_names()) == ""


# -- rewrites ----------------------------------------------------------------


def test_command_help_rewritten_to_help_command():
    assert appctl.rewrite_argv(["site", "--help"]) == ["help", "site"]
    assert appctl.rewrite_argv(["site", "create", "--help"]) == [
        "help", "site", "create",
    ]


def test_version_rewritten_to_cli_version():
    assert appctl.rewrite_argv(["--version"]) == ["cli", "version"]
    result = run("--version")
    assert result.returncode == 0
    assert result.stdout.strip() == "appctl %s" % appctl.__version__


# -- help / ordering ---------------------------------------------------------


def test_no_args_prints_help_exit_0():
    result = run()
    assert result.returncode == 0
    assert "Available commands:" in result.stdout


def test_top_level_help_is_case_insensitive_alphabetical():
    result = run()
    body = result.stdout.split("Available commands:")[1]
    names = [
        line.split()[0]
        for line in body.strip().split("\n")
        if line.startswith("  ") and line.strip()
    ]
    assert names == sorted(names, key=str.lower)


def test_help_entries_are_column_aligned():
    result = run()
    body = result.stdout.split("Available commands:")[1]
    offsets = set()
    for line in body.strip().split("\n"):
        if not line.startswith("  ") or len(line.split()) < 2:
            continue
        stripped = line.rstrip()
        name = stripped.split()[0]
        offsets.add(stripped.index(name) + len(name) + (
            len(stripped[stripped.index(name) + len(name):])
            - len(stripped[stripped.index(name) + len(name):].lstrip())
        ))
    assert len(offsets) == 1


def test_group_without_handler_prints_usage_with_subcommands():
    result = run("site")
    assert "Available subcommands:" in result.stdout
    assert "create" in result.stdout


def test_subcommands_sorted_within_parent():
    result = run("help", "site")
    body = result.stdout.split("Available subcommands:")[1]
    names = [
        line.split()[0]
        for line in body.strip().split("\n")
        if line.startswith("  ") and line.strip()
    ]
    assert names == sorted(names, key=str.lower)


# -- strict args mode --------------------------------------------------------


def test_global_flag_accepted_after_positional_by_default():
    result = run("site", "create", "s", "--debug")
    assert result.returncode == 0


def test_strict_mode_rejects_global_flag_after_positional():
    result = run("site", "create", "s", "--debug",
                 env={"APPCTL_STRICT_ARGS_MODE": "1"})
    assert result.returncode == 1
    assert "unknown --debug parameter" in result.stderr


def test_strict_mode_allows_global_flag_before_positional():
    result = run("--debug", "site", "create", "s",
                 env={"APPCTL_STRICT_ARGS_MODE": "1"})
    assert result.returncode == 0


# -- determinism -------------------------------------------------------------


def test_suggestion_is_deterministic():
    outputs = {run("sit").stderr for _ in range(5)}
    assert len(outputs) == 1


# -- generic field requirements ---------------------------------------------


def test_required_generic_field_needs_at_least_one_key():
    result = run("site", "config", "set", "mysite")
    assert result.returncode == 1
    assert "missing --field parameter" in result.stderr


def test_bare_double_dash_is_not_a_command():
    result = run("--")
    assert result.returncode == 0
    assert "Available commands:" in result.stdout


def test_punctuation_input_gets_no_suggestion():
    reg = Registry()
    reg.register("help", handler=lambda a: 0, alias="?")
    assert appctl.get_suggestion("--", reg.root_names()) == ""


def test_double_dash_passes_remaining_as_positionals():
    reg = Registry()
    cmd = reg.register("x", synopsis="<a>...", handler=lambda a: 0)
    args = ArgumentValidator(cmd).validate(["--", "--not-a-flag"])
    assert args.positionals == ["--not-a-flag"]
