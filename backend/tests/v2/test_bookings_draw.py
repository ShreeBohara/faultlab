"""New bookings cases (second task plan, step 4): a grammar-valid space without the public cases, a draw fixed by its seed
text, and drawn cases the correct agent plays cleanly through the worker with every fault fired."""

from faultlab.packs.bookings.pack import SCENARIOS
from faultlab.research.bookings_draw import STRATA, case_space, draw, load_cases, pack_with, playable, scenario
from taskpacks.bookings_move_with_hold import world as september


def test_the_space_is_grammar_valid_fireable_and_leaves_out_the_public_cases():
    space = case_space()
    assert len(space) > 200 and {c["stratum"] for c in space} == set(STRATA)
    public = {(s.fixture_id, str([p.model_dump(mode="json") for p in s.fault_spec.primitives])) for s in SCENARIOS}
    for candidate in space:
        spec = {"scope": "bookings.move_with_hold/v1",
                "primitives": [{k: p[k] for k in ("kind", "target_tool", "occurrence", "parameters")} for p in candidate["primitives"]]}
        september.validate_fault_spec(spec, candidate["fixture_id"])
        assert not september.cannot_fire(spec, candidate["fixture_id"])
        assert (candidate["fixture_id"], str(candidate["primitives"])) not in public
    assert len({c["key"] for c in space}) == len(space)


def test_the_draw_is_fixed_by_its_seed_text_and_takes_playable_cases_in_order(tmp_path):
    always = draw("seed-a", 3, play=lambda candidate: True)
    assert always == draw("seed-a", 3, play=lambda candidate: True) != draw("seed-b", 3, play=lambda candidate: True)
    assert [c["stratum"] for c in always["cases"]] == [name for name in STRATA for _ in range(3)]
    refused = draw("seed-a", 1, play=lambda candidate: candidate["key"] != always["cases"][0]["schedule_digest"])
    assert refused["cases"][0]["schedule_digest"] == always["cases"][1]["schedule_digest"] and refused["tried"]["lost_create"] == 2
    real = draw("seed-a", 1)                                       # the reference through the worker, at $0
    assert len(real["cases"]) == len(STRATA) and all(playable({"key": c["schedule_digest"], "stratum": c["stratum"],
                                                               "fixture_id": c["scenario"]["fixture_id"],
                                                               "primitives": c["scenario"]["fault_spec"]["primitives"]}) for c in real["cases"])
    path = tmp_path / "cases.json"
    path.write_text(__import__("json").dumps(real))
    scenarios = load_cases(path)
    pack = pack_with(scenarios)
    assert [s.scenario_id for s in pack.scenarios] == [f"hk-new-{n}" for n in range(1, len(STRATA) + 1)]
    assert pack.digest() != pack_with(SCENARIOS).digest() and pack_with(SCENARIOS).digest() == __import__(
        "faultlab.packs.bookings.pack", fromlist=["PACK"]).PACK.digest()


def test_a_later_draw_leaves_out_earlier_cases_and_names_its_own(tmp_path):
    """Bookings screen 3 leaves out screen 2's cases by their schedule keys and names its cases apart (hk-s3-...)."""
    from faultlab.research.bookings_draw import schedule_key
    always = draw("seed-a", 3, play=lambda candidate: True)
    assert "excluded" not in always                                # without exclusions the cases file is as before
    first = always["cases"][0]
    path = tmp_path / "earlier.json"
    path.write_text(__import__("json").dumps(always))
    earlier = load_cases(path)
    assert [schedule_key(case) for case in earlier] == [c["schedule_digest"] for c in always["cases"]]
    assert {schedule_key(case) for case in SCENARIOS} & {c["key"] for c in case_space()} == set()
    later = draw("seed-a", 3, play=lambda candidate: True, exclude={schedule_key(case) for case in earlier}, prefix="hk-s3-")
    assert {c["schedule_digest"] for c in later["cases"]}.isdisjoint(c["schedule_digest"] for c in always["cases"])
    assert later["excluded"] == {name: 3 for name in STRATA}
    assert all(later["space"][name] == always["space"][name] - 3 for name in STRATA)
    assert [c["case_id"] for c in later["cases"]] == [f"hk-s3-{n}" for n in range(1, 13)]
    assert [c["scenario"]["scenario_id"] for c in later["cases"]] == [c["case_id"] for c in later["cases"]]
    one = draw("seed-a", 1, play=lambda candidate: True, exclude={first["schedule_digest"]})
    assert one["cases"][0]["schedule_digest"] != first["schedule_digest"] and one["excluded"]["lost_create"] == 1
