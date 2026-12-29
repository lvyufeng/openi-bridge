"""Registration surface checks for OpenI bridge tools."""

from __future__ import annotations

import asyncio

from openi_bridge import (
    catalog,
    diagnostics,
    notebooks,
    operations,
    planning,
    recipes,
    server,
    sync,
    watch,
)

_MODULES = (
    planning, operations, notebooks, catalog, diagnostics, watch, recipes, sync
)

_NEW_TOOLS = (
    "openi_doctor", "openi_task_follow", "openi_task_guard", "openi_task_compare",
    "openi_task_sync", "openi_task_recipe",
)


def _registered_tools() -> dict[str, object]:
    return {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}


def _schema_properties(tool) -> dict:
    schema = getattr(tool, "inputSchema", None)
    if schema is None:
        schema = getattr(tool, "input_schema", None)
    assert isinstance(schema, dict), f"{tool.name} has no input schema"
    properties = schema.get("properties")
    assert isinstance(properties, dict), f"{tool.name} schema has no properties"
    return properties


def test_module_all_tools_are_registered() -> None:
    registered = _registered_tools()
    for module in _MODULES:
        missing = [name for name in module.__all__ if name not in registered]
        assert not missing, f"{module.__name__} tools missing from MCP: {missing}"
    exported = {name for module in _MODULES for name in module.__all__}
    missing_new = [name for name in _NEW_TOOLS if name not in exported]
    assert not missing_new, f"new tools missing from module __all__: {missing_new}"


def test_whoami_is_registered_without_token() -> None:
    registered = _registered_tools()
    names = dict.fromkeys(
        name for module in _MODULES for name in module.__all__
    )
    for name in names:
        assert name in registered, f"{name} is not registered"
        properties = _schema_properties(registered[name])
        assert "whoami" in properties, f"{name} input schema lacks whoami"
        for forbidden in ("token", "endpoint"):
            assert forbidden not in properties, (
                f"{name} input schema exposes {forbidden}"
            )


def test_confirmation_parameters_default_to_false() -> None:
    registered = _registered_tools()
    for name in ("openi_task_guard", "openi_task_sync", "openi_task_recipe"):
        confirm = _schema_properties(registered[name]).get("confirm")
        assert isinstance(confirm, dict), f"{name} schema lacks confirm"
        assert confirm.get("default") is False, f"{name}.confirm must default to false"


def test_preflight_covers_create_inputs() -> None:
    registered = _registered_tools()
    create_properties = _schema_properties(registered["openi_task_create"])
    preflight_properties = _schema_properties(registered["openi_task_preflight"])
    missing = [name for name in create_properties if name not in preflight_properties]
    assert not missing, (
        f"openi_task_preflight lacks openi_task_create params: {missing}"
    )
