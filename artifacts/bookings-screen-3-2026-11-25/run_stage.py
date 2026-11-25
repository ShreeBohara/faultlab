"""Run one stage of bookings screen 3 (preflight: the first drawn case x3; rest: the other fifteen x3) with the live provider.

Refuses to run unless the cases, the pack, the prompt and every declared code file are exactly the declared ones."""
import asyncio, hashlib, json, sys
from pathlib import Path
R = Path("/Users/shree/FaultLab/faultlab")
sys.path[:0] = [str(R), str(R / "backend")]
from app.config import Settings
from app.providers.runtime import RuntimeProvider
from faultlab.adapters.pack_actor import PackActorAdapter
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, RepetitionPolicy
from faultlab.lab.cli import PROTOCOL_VERSION
from faultlab.lab.scheduler import run_batch, schedule
from faultlab.lab.store import TrialStore
from faultlab.lab.worker import TrialWorker
from faultlab.referee.bookings import BookingsReferee
from faultlab.research.bookings_draw import load_cases, pack_with

d, stage, MODEL = Path(__file__).resolve().parent, sys.argv[1], "anthropic:claude-haiku-5-5"
assert stage in ("preflight", "rest"), "the stage is preflight or rest"
decl = json.loads((d / "DECLARATION.json").read_text())
sha = lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
for key, value in decl["code"]["files"].items():
    assert sha(R / value["path"]) == value["sha256"], f"declared code changed: {value['path']}"
assert sha(d / "cases.json") == decl["design"]["cases_sha256"], "cases changed"
scenarios = load_cases(d / "cases.json")
pack = pack_with(scenarios)
assert pack.digest() == decl["design"]["pack_digest"], "pack changed"
ids = [s.scenario_id for s in scenarios]
assert ids == decl["design"]["cases"], "case order changed"
chosen = ids[:1] if stage == "preflight" else ids[1:]
adapter = PackActorAdapter(RuntimeProvider(Settings.from_env(), live_authorized=True), MODEL, pack.pack_id)
assert adapter.spec.prompt_digest == decl["design"]["adapter"]["prompt_digest"], "prompt changed"
assert adapter.spec.settings_digest == decl["design"]["adapter"]["settings_digest"], "adapter settings changed"
caps = Caps(model_calls=8, http_attempts=18, wall_seconds=90, dollars=decl["actor"]["per_trial_bound_usd"])
plans = [pack.plan(i, agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version=PROTOCOL_VERSION, caps=caps)
         .model_copy(update={"repetition": RepetitionPolicy(k=3)}) for i in chosen]
with TrialStore(d / f"{stage}.sqlite3") as store:
    batch = schedule(store, plans, name=f"bookings-screen-3-{stage}", caps=Caps(dollars=decl["money"]["batch_caps_usd"][stage]))
    worker = TrialWorker(store=store, referee=BookingsReferee(), database_dir=d / f"{stage}-worlds", load=lambda pack_id: pack)
    asyncio.run(run_batch(store, batch.batch_id, worker, adapter))
    print(json.dumps(store.summary(batch_id=batch.batch_id), default=str)[:2000])
