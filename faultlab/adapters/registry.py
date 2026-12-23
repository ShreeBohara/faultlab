"""The adapter registry: reviewed adapters by id. Request data never chooses code."""

from __future__ import annotations

from importlib import import_module

from faultlab.adapters.base import BaseAdapter
from faultlab.core.errors import FaultLabError
from faultlab.surroundings import in_repository

ADAPTERS: dict[str, tuple[str, str]] = {
    "reference-orders": ("faultlab.adapters.reference", "ReferenceOrdersAdapter"),
    # Needs settings: provider (the legacy RuntimeProvider shape) and model (canonical name).
    "model-actor": ("faultlab.adapters.model_actor", "ModelActorAdapter"),
    # Needs settings: model (an API model id, run through the Claude Code CLI on the owner's subscription).
    "claude-agent": ("faultlab.adapters.claude_agent", "ClaudeAgentAdapter"),
    "reference-bookings": ("faultlab.adapters.september_bookings", "ReferenceBookingsAdapter"),
    # Needs settings: name (a buggy agent of the September bookings pack, taskpacks/bookings_move_with_hold/mutants.py).
    "buggy-bookings": ("faultlab.adapters.september_bookings", "BuggyBookingsAdapter"),
    # Needs settings: provider, model and pack_id (a pack that declares an actor brief, such as the bookings pack).
    "pack-actor": ("faultlab.adapters.pack_actor", "PackActorAdapter"),
}


# These drive paid models through the legacy backend, which only a checkout of the repository has.
REPOSITORY_ONLY = ("model-actor", "claude-agent", "pack-actor")


class AdapterError(FaultLabError, ValueError):
    """An adapter id the registry does not know, or an entry that does not resolve to an adapter."""


class SettingsNeeded(AdapterError, TypeError):
    """The adapter exists, but cannot be made without a setting."""


def adapter_ids() -> list[str]:
    """The adapters that work here: an installed FaultLab leaves out those that need the repository."""
    return [adapter_id for adapter_id in ADAPTERS if adapter_id not in REPOSITORY_ONLY or in_repository()]


def load_adapter(adapter_id: str, **settings) -> BaseAdapter:
    if adapter_id not in ADAPTERS:
        raise AdapterError(f"Unknown adapter {adapter_id!r}; known: {', '.join(adapter_ids())}")
    if adapter_id not in adapter_ids():
        raise AdapterError(f"The adapter {adapter_id!r} works only in a checkout of the FaultLab repository, not in an installed FaultLab")
    if adapter_id == "buggy-bookings" and "name" not in settings:
        raise SettingsNeeded("The adapter 'buggy-bookings' needs to know which buggy agent to run, and only Python can name it: "
                             "load_adapter(\"buggy-bookings\", name=\"blind_retry_create\")")
    module_name, attribute = ADAPTERS[adapter_id]
    factory = getattr(import_module(module_name), attribute)
    adapter = factory(**settings)
    if not isinstance(adapter, BaseAdapter) or adapter.adapter_id != adapter_id:
        raise AdapterError(f"Registry entry {adapter_id!r} does not resolve to an adapter with that id")
    return adapter


def load_adapters() -> list[BaseAdapter]:
    """Every adapter that needs no settings (the ones a listing or an offline run can construct)."""
    adapters = []
    for adapter_id in adapter_ids():
        try:
            adapters.append(load_adapter(adapter_id))
        except TypeError:
            continue
    return adapters


__all__ = ["ADAPTERS", "AdapterError", "REPOSITORY_ONLY", "SettingsNeeded", "adapter_ids", "load_adapter", "load_adapters"]
