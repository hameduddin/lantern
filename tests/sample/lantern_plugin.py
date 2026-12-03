"""Test plugin: one module override and two facts."""

NAME = "sample-plugin"


def module_of(path):
    return None  # keep lantern.toml grouping


def facts(ctx):
    yield {"kind": "greeting", "value": ctx.options["greeting"]}
    yield {"kind": "entry_point", "value": "program entry", "symbol": "main", "file": "src/main.cpp"}
