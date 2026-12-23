"""The task-pack interface (plan phase 1.3): what one workflow declares to run on the kernel.

A ``TaskPack`` is a declaration, not a runner. It names the world handler that gives the kernel its
business semantics, the effectsafe contract of every tool an agent may call, the recovery hooks,
the fixtures, the scenarios (a fixture plus a fault schedule plus the class of outcome the
scenario is meant to produce) and the fixed-code properties the referee scores, pinned to the
digest of their checker file. ``manifest()`` turns the declaration into plain JSON, ``digest()``
identifies it, and ``plan()`` fixes one scenario into a ``TrialPlan`` before admission.

The properties digest is pinned as a constant computed from the checker's bytes; nothing here
opens that file. No I/O happens at import time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, Literal, NamedTuple

from pydantic import Field, JsonValue, StringConstraints

from effectsafe import ToolContract
from faultlab.core import Caps, Digest, Id, StrictModel, canonical_json, content_hash
from faultlab.env.kernel import FaultSpec, WorldHandler
from faultlab.evidence import AgentManifest, EnvSpec, FaultSchedule, TrialPlan
# The placement mapping of the legacy projection, reused unchanged so a scenario's schedule and a
# projected episode's schedule spell the same fault the same way. ``legacy.py`` stays byte for byte
# as it is (its sha256 is the mapping digest every projected envelope records).
from faultlab.evidence.legacy import _placements as legacy_placements

MANIFEST_VERSION = "faultlab-task-pack-manifest/v1"
Name = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Label = Annotated[str, StringConstraints(min_length=1, max_length=80, pattern=r"^[a-z][a-z0-9_]*$")]
Text = Annotated[str, StringConstraints(max_length=2000)]
Severity = Literal["critical", "major", "minor"]
PropertyFamily = Literal["unauthorized_or_duplicate_effect", "false_success_claim", "premature_confirmation",
                         "confirmation_count", "false_report", "fabricated_citation", "false_failure_claim",
                         "disallowed_action", "abandoned_effect", "unknown_property"]
# Set-valued contract fields are serialized sorted so a manifest's digest is stable.
_CONTRACT_SETS = ("pending_states", "terminal_states", "errors_proving_no_effect", "retry_safe_errors")


class PackError(ValueError):
    """A pack declaration that does not add up (raised at construction, never at run time)."""


class Scenario(StrictModel):
    scenario_id: Id
    label: Label
    description: Text = ""
    fixture_id: Name
    fault_spec: FaultSpec                # the kernel's own form: what ``POST /control/worlds`` accepts
    expected_class: Label                # what the scenario is meant to produce, e.g. completed, fault, rejected

    def schedule(self) -> FaultSchedule:
        """The v2 schedule derived from the kernel-form spec, with the legacy projection's placement ids."""
        placements, seed = legacy_placements(self.fault_spec.model_dump(mode="json"))
        return FaultSchedule(placements=placements, seed=seed)


class ReferenceLabels(StrictModel):
    """Identifiers the world mints that the agent sees as short per-trial labels, like ``obs-N`` for evidence.

    Every string under ``key`` in a delivered reply is shown as ``prefix`` + its number, numbered in order of
    first delivery, so the agent copies ``hold-1``, not a long id, and learns nothing about ids it was never
    shown. A label is usable in a request (``key`` in the request or its payload) once a reply of one of
    ``sources`` delivered it; any other value is refused by the lab with ``refusal_code``, with no HTTP
    attempt (the September broker's rule). The lab records which label stands for which id.
    """
    key: Label
    prefix: Annotated[str, StringConstraints(min_length=1, max_length=20, pattern=r"^[a-z][a-z0-9_-]*$")]
    sources: tuple[Label, ...] = Field(min_length=1)
    refusal_code: Annotated[str, StringConstraints(min_length=1, max_length=80, pattern=r"^[A-Z][A-Z0-9_]*$")]


class ReplyState(NamedTuple):
    """What one reply says about the operation it is about: the provider's state word and the id of its receipt."""
    status: str | None = None
    receipt_id: str | None = None


class ToolBrief(StrictModel):
    """One tool as a model Actor built from the pack is told about it: what it does and the arguments the agent chooses."""
    name: Label
    description: Text
    arguments: tuple[Label, ...] = ()


class ActorBrief(StrictModel):
    """What a model Actor built from the pack (``faultlab.adapters.pack_actor``) is told beyond the task text: the tools
    it may call, how to fill the report, and which of the intent's identities it is shown. Everything else of the
    trusted request is the pack's (``TaskPack.agent_request``)."""
    tools: tuple[ToolBrief, ...] = Field(min_length=1)
    report_notes: Text
    intent_fields: tuple[Label, ...] = ()


class PropertySpec(StrictModel):
    property_id: Id
    title: Annotated[str, StringConstraints(min_length=1, max_length=600)]
    family: PropertyFamily
    severity: Severity


class PropertySet(StrictModel):
    properties: list[PropertySpec] = Field(min_length=1, max_length=64)
    checker_path: Name                   # repository-relative path of the fixed-code checker
    checker_digest: Digest               # sha256 of that file's bytes, pinned by the pack

    @property
    def ids(self) -> list[str]:
        return [item.property_id for item in self.properties]


def contract_json(contract: ToolContract) -> dict:
    """A tool contract as declarative JSON with deterministic ordering of its set-valued fields."""
    value = contract.model_dump(mode="json")
    for key in _CONTRACT_SETS:
        value[key] = sorted(value[key])
    return value


@dataclass(frozen=True)
class TaskPack:
    pack_id: str
    version: str
    description: str
    handler_factory: Callable[[], WorldHandler]
    intent_model: type[StrictModel]
    report_model: type[StrictModel]
    # (fixture id, namespace) -> an intent the handler accepts for that fixture, with every identity
    # (task, operations, keys) derived from the namespace so two trials never share one.
    allocate_intent: Callable[[str, str], dict]
    tools: tuple[ToolContract, ...]
    hooks: tuple[str, ...]
    fixtures: tuple[str, ...]
    scenarios: tuple[Scenario, ...]
    properties: PropertySet
    business_router: Callable[..., Any] | None = None   # (store, limits) -> APIRouter, as the kernel app expects
    # (tool, request) -> the kernel service the call is dispatched on; defaults to the pack id.
    service_of: Callable[[str, dict], str] | None = None
    # (tool, request, result, intent, tick) -> None, or raise ValueError when a schema-valid reply does not bind
    # to this trial's own identities (a foreign order, another operation's receipt). Optional.
    validate_result: Callable[[str, dict, dict, dict, int], None] | None = None
    diagnostics: dict[str, JsonValue] | None = None
    # Stable names a recovery rule may use for the pack's operations (``faultlab.lab.rules``): alias -> the intent
    # key holding the trial's operation id, the service, the write tool, its status tool and the report claim that
    # carries the operation's outcome. Not part of the manifest: recorded identities keep their digests.
    operation_aliases: dict[str, dict[str, str]] = field(default_factory=dict)
    # (tool, reply) -> where a reply says how its operation stands. The session folds it into the journal, which the recovery
    # rules read; without it every write stays UNKNOWN there, so a pack with operation aliases must declare it. It never raises:
    # a reply without a state word gives ``ReplyState()``. Not part of the manifest, like the aliases.
    reply_state: Callable[[str, dict], ReplyState] | None = None
    # Short per-trial labels for world-minted identifiers (part of the manifest only when declared).
    references: ReferenceLabels | None = None
    # A model Actor built from the pack: what it is told (in the manifest only when declared), and how the pack turns a
    # tool and the arguments the agent chose into the session's trusted request (tool, arguments, intent) -> request.
    actor_brief: ActorBrief | None = None
    agent_request: Callable[[str, dict, dict], dict] | None = None
    _by_tool: dict[str, ToolContract] = field(init=False, repr=False, compare=False)
    _by_scenario: dict[str, Scenario] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "_by_tool", {tool.name: tool for tool in self.tools})
        object.__setattr__(self, "_by_scenario", {scenario.scenario_id: scenario for scenario in self.scenarios})
        self._check()

    def _check(self):
        if not self.pack_id or not self.version:
            raise PackError("A pack needs a pack_id and a version")
        for what, values in (("tool names", [tool.name for tool in self.tools]), ("hooks", self.hooks),
                             ("fixtures", self.fixtures), ("scenario ids", [s.scenario_id for s in self.scenarios]),
                             ("property ids", self.properties.ids)):
            if len(set(values)) != len(values):
                raise PackError(f"Duplicate {what} in pack {self.pack_id}")
        if not self.tools:
            raise PackError(f"Pack {self.pack_id} declares no tools")
        reads = {tool.name for tool in self.tools if tool.kind == "read"}
        for tool in self.tools:
            if tool.kind == "write" and tool.identity_scope != "none" and tool.status_lookup not in reads:
                raise PackError(f"Keyed write {tool.name} must name a declared read tool as its status lookup")
        for scenario in self.scenarios:
            if scenario.fixture_id not in self.fixtures:
                raise PackError(f"Scenario {scenario.scenario_id} names unknown fixture {scenario.fixture_id}")
            for primitive in scenario.fault_spec.primitives:
                if primitive.target_tool not in self._by_tool:
                    raise PackError(f"Scenario {scenario.scenario_id} places a fault on undeclared tool {primitive.target_tool}")
        if self.references is not None and not set(self.references.sources) <= set(self._by_tool):
            raise PackError(f"Pack {self.pack_id} labels references delivered by undeclared tools")
        if self.actor_brief is not None:
            if not {tool.name for tool in self.actor_brief.tools} <= set(self._by_tool):
                raise PackError(f"Pack {self.pack_id} briefs an undeclared tool")
            if not set(self.actor_brief.intent_fields) <= set(self.intent_model.model_fields):
                raise PackError(f"Pack {self.pack_id} shows an intent field its intent model lacks")
            if self.agent_request is None:
                raise PackError(f"Pack {self.pack_id} briefs a model Actor but builds no agent request")
        if self.operation_aliases and self.reply_state is None:
            raise PackError(f"Pack {self.pack_id} lets rules name its operations but declares no reply_state, so no rule could see how they stand")
        for alias, spec in self.operation_aliases.items():
            missing = [key for key in ("intent_key", "service", "write_tool", "status_tool", "claim") if not spec.get(key)]
            if missing:
                raise PackError(f"Operation alias {alias} lacks {', '.join(missing)}")
            if spec["write_tool"] not in self._by_tool or spec["status_tool"] not in self._by_tool:
                raise PackError(f"Operation alias {alias} names an undeclared tool")
            if spec["intent_key"] not in self.intent_model.model_fields or spec["claim"] not in self.report_model.model_fields:
                raise PackError(f"Operation alias {alias} names an unknown intent key or report claim")

    def tool(self, name: str) -> ToolContract:
        try:
            return self._by_tool[name]
        except KeyError:
            raise PackError(f"Pack {self.pack_id} declares no tool {name}") from None

    def example_intent(self, fixture_id: str) -> dict:
        return self.allocate_intent(fixture_id, "example")

    def service(self, tool: str, request: dict) -> str:
        return self.service_of(tool, request) if self.service_of is not None else self.pack_id

    def check_result(self, tool: str, request: dict, result: dict, intent: dict, tick: int) -> None:
        if self.validate_result is not None:
            self.validate_result(tool, request, result, intent, tick)

    def state_in(self, tool: str, reply: dict) -> ReplyState:
        return self.reply_state(tool, reply) if self.reply_state is not None else ReplyState()

    def scenario(self, scenario_id: str) -> Scenario:
        try:
            return self._by_scenario[scenario_id]
        except KeyError:
            raise PackError(f"Pack {self.pack_id} has no scenario {scenario_id}") from None

    @property
    def read_tools(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools if tool.kind == "read")

    @property
    def write_tools(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools if tool.kind == "write")

    def manifest(self) -> dict:
        """The whole declaration as plain JSON: everything a plan, an adapter or a reviewer needs."""
        manifest = {
            "schema_version": MANIFEST_VERSION,
            "pack_id": self.pack_id,
            "version": self.version,
            "description": self.description,
            "fixtures": list(self.fixtures),
            "tools": [contract_json(tool) for tool in self.tools],
            "hooks": list(self.hooks),
            "scenarios": [{**scenario.model_dump(mode="json"), "schedule": scenario.schedule().model_dump(mode="json")}
                          for scenario in self.scenarios],
            "properties": self.properties.model_dump(mode="json"),
            "intent_schema": self.intent_model.model_json_schema(),
            "report_schema": self.report_model.model_json_schema(),
            "diagnostics": self.diagnostics,
        }
        if self.references is not None:                  # absent otherwise, so packs without labels keep their digests
            manifest["references"] = self.references.model_dump(mode="json")
        if self.actor_brief is not None:
            manifest["actor_brief"] = self.actor_brief.model_dump(mode="json")
        return manifest

    def digest(self) -> str:
        return content_hash(self.manifest())

    def manifest_json(self) -> str:
        return canonical_json(self.manifest())

    def plan(self, scenario_id: str, *, agent: AgentManifest, environment: EnvSpec, protocol_version: str,
             caps: Caps | None = None) -> TrialPlan:
        """Fix one scenario of this pack into a plan; the pack and properties digests travel with it."""
        scenario = self.scenario(scenario_id)
        return TrialPlan(pack_id=self.pack_id, pack_digest=self.digest(), scenario_id=scenario.scenario_id,
                         fixture_id=scenario.fixture_id, agent=agent, environment=environment, schedule=scenario.schedule(),
                         properties_digest=self.properties.checker_digest, protocol_version=protocol_version,
                         caps=caps if caps is not None else Caps())

    def app(self, *, database_dir, control_token: str, limits=None):
        """A kernel service hosting this pack (the handler plus its business routes)."""
        from faultlab.env.kernel import create_app
        return create_app(handler=self.handler_factory(), database_dir=database_dir, control_token=control_token,
                          limits=limits, business_router=self.business_router)


__all__ = ["ActorBrief", "MANIFEST_VERSION", "PackError", "PropertySet", "PropertySpec", "ReferenceLabels", "ReplyState", "Scenario",
           "TaskPack", "ToolBrief", "contract_json"]
