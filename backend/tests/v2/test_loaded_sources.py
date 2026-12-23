"""Which source files a program was made of, as they were when it loaded them; and records from before the code was in them."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import time

import pytest

from faultlab.adapters import load_adapter
from faultlab.core import content_hash
from faultlab.core.digests import LOADED, LoadedSources, files_digest, tree_digest
from faultlab.evidence import EnvSpec, TrialEnvelope, schema_digest, seal, validate_structure
from faultlab.lab import TrialStore, TrialWorker, run_batch, schedule, worker
from faultlab.packs import load_pack
from faultlab.referee.bookings import BookingsReferee
from faultlab.referee.legacy import LegacyOrdersReferee

ROOT = Path(__file__).resolve().parents[3]
SCHEMA_OF_THE_OLD_RECORDS = "774c2ebc792f33cc7cd26d0d0e26eb34b67a87d4dd18cc0a328edd19e5ac46fa"           # in records made with commit eba355c
OLD_KEYS = {"max_attempts_per_call", "plan_hash", "transport", "worker_mapping_digest"}                 # their whole configuration


@pytest.fixture
def module(tmp_path, monkeypatch):
    """Loads a file as a module of FaultLab's, like an import would."""
    def load(path, name="taskpacks.only_in_this_test"):
        spec = importlib.util.spec_from_file_location(name, path)
        loaded = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, loaded)
        spec.loader.exec_module(loaded)
        return name
    return load


def written(path, text):
    path.write_text(text)
    time.sleep(0.05)                                   # older than the next look by more than a file system's clock step
    return path


def test_a_file_edited_after_it_was_loaded_keeps_the_digest_of_what_was_loaded(tmp_path, module):
    path = written(tmp_path / "one.py", "A = 1\n")
    sources = LoadedSources()
    name = module(path)
    before = sources.source(name)
    path.write_text("A = 2\n")
    sources.look()
    assert before.certain and sources.source(name) is before


def test_loading_it_again_reads_it_again(tmp_path, module):
    path = written(tmp_path / "one.py", "A = 1\n")
    sources = LoadedSources()
    before = sources.source(module(path))
    written(path, "A = 2\n")
    sources.look()
    after = sources.source(module(path))
    assert after.certain and after.sha256 != before.sha256


def test_a_file_edited_between_loading_and_looking_is_not_certain(tmp_path, module):
    path = written(tmp_path / "one.py", "A = 1\n")
    sources = LoadedSources()
    name = module(path)
    path.write_text("A = 2\n")
    late = sources.source(name)
    assert not late.certain
    sure = LoadedSources()
    sure._sources[name] = type(late)(late.path, late.sha256, True)
    assert files_digest({"x": late}) != files_digest({"x": sure._sources[name]})


def test_a_module_that_was_deleted_or_never_had_a_file_is_not_certain(tmp_path, module):
    path = written(tmp_path / "one.py", "A = 1\n")
    sources = LoadedSources()
    name = module(path)
    path.unlink()
    assert (sources.source(name).certain, sources.source(name).sha256) == (False, None)
    assert LOADED.source("taskpacks.there_is_no_such_module") is None and LOADED.source("faultlab.core.Digests") is None


def test_the_kernel_digest_is_still_the_one_of_its_folder():
    assert worker.kernel_digest() == tree_digest(ROOT / "faultlab" / "env" / "kernel")


def test_an_adapter_edited_during_a_batch_keeps_its_digest_and_a_new_program_sees_the_new_one(tmp_path, monkeypatch):
    path = tmp_path / "adapter_of_this_test.py"
    path.write_text("from faultlab.adapters.reference import ReferenceOrdersAdapter\nclass Mine(ReferenceOrdersAdapter):\n    edit = None\n"
                    "    async def act(self, session):\n        self.edit()\n        return await super().act(session)\n")
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.delitem(sys.modules, path.stem, raising=False)
    adapter = importlib.import_module(path.stem).Mine()
    first = adapter.digest
    adapter.edit = lambda: path.write_text(path.read_text() + "\n")
    plan = load_pack("orders.upgrade_then_confirm/v1").plan("dev-1", agent=adapter.manifest(), environment=EnvSpec(kind="simulator"),
                                                            protocol_version="t")
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        batch = schedule(store, [plan.model_copy(update={"repetition": plan.repetition.model_copy(update={"k": 2})})], name="t")
        one, two = asyncio.run(run_batch(store, batch.batch_id, TrialWorker(store=store), adapter))
    codes = [envelope.source_facts["world"]["configuration"]["code"] for envelope in (one, two)]
    assert codes[0] == codes[1] and codes[0]["not_certain"] == []
    assert one.outcome.identity.adapter_digest == two.outcome.identity.adapter_digest == first
    monkeypatch.delitem(sys.modules, path.stem)
    assert importlib.import_module(path.stem).Mine().digest != first
    monkeypatch.delitem(sys.modules, path.stem)


@pytest.mark.parametrize("pack_id,case,adapter,referee", [
    ("orders.upgrade_then_confirm/v1", "dev-1", "reference-orders", LegacyOrdersReferee),
    ("bookings.move_with_hold/v1", "hk-dev-1", "reference-bookings", BookingsReferee)])
def test_a_record_in_the_shape_from_before_this_change_validates_and_keeps_its_verdict(tmp_path, pack_id, case, adapter, referee):
    """A record is refused when its schema is not today's, so today's must stay the one of the records that exist."""
    assert schema_digest() == SCHEMA_OF_THE_OLD_RECORDS
    adapter = load_adapter(adapter)
    plan = load_pack(pack_id).plan(case, agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="t")
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        batch = schedule(store, [plan], name="t")
        [new] = asyncio.run(run_batch(store, batch.batch_id, TrialWorker(store=store, referee=referee()), adapter))
    fields = new.model_dump(mode="json", exclude={"digest", "facts_digest", "schema_digest", "schema_version"})
    configuration = fields["source_facts"]["world"]["configuration"]
    fields["source_facts"]["world"]["configuration"] = old = {key: configuration[key] for key in OLD_KEYS}
    fields["outcome"]["identity"]["configuration_digest"] = content_hash(old)
    record = seal(**fields)
    read = validate_structure(TrialEnvelope.model_validate_json(record.model_dump_json()))
    assert read == record and read.outcome.task == new.outcome.task == "COMPLETED"
    assert read.outcome.findings == new.outcome.findings and read.outcome.claims == new.outcome.claims
