"""The folders of the user's computer stay out of what an own agent leaves in the record, which people share."""
import asyncio
import json
from pathlib import Path
import time
import zipfile

import pytest

from faultlab.agents import folders, load_agent
from faultlab.agents.folders import Folders
from faultlab.agents.own_files import Clash
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash, validate_structure
from faultlab.lab import TrialStore, TrialWorker
from faultlab.packs import load_pack

ORDERS, BOOKINGS = "orders.upgrade_then_confirm/v1", "bookings.move_with_hold/v1"
FIRST_CASE = {ORDERS: "dev-1", BOOKINGS: "hk-dev-1"}
NAME, CLIENT = "joana-miller", "acme-client"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home folder with the user's name, and the current folder in a project inside it."""
    home = tmp_path / NAME
    (home / "work" / "agents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(home / "work")
    return home


@pytest.fixture
def leaves(home, tmp_path):
    """``leaves(code, pack_id)`` runs one trial of that code; gives its envelope and all bytes in the store, the worlds and a bundle."""
    def run(body, pack_id, **options):
        file = home / "work" / "agents" / "my_agent.py"
        file.write_text("from pathlib import Path\nHOME = str(Path.home())\nHERE = str(Path(__file__).parent)\n\ndef agent(task):\n"
                        + "".join(f"    {line}\n" for line in body.splitlines()), encoding="utf-8")
        adapter = load_agent(f"{file}:agent", **options)
        plan = load_pack(pack_id).plan(FIRST_CASE[pack_id], agent=adapter.manifest(), environment=EnvSpec(kind="simulator"),
                                       protocol_version="test", caps=Caps(http_attempts=18, model_calls=8, dollars=0.0, wall_seconds=60))
        saved = tmp_path / "saved"
        saved.mkdir()
        with TrialStore(saved / "trials.sqlite3") as store:
            worker = TrialWorker(store=store, database_dir=saved / "worlds")
            envelope = asyncio.run(worker.run(plan, TrialAttempt(attempt_id="trial-1", plan_hash=plan_hash(plan), lifecycle="READY"), adapter))
            validate_structure(envelope)
            store.export_bundle(saved / "shared.zip", name="shared")
            raw = {path.name: path.read_bytes() for path in saved.rglob("*") if path.is_file()}
        with zipfile.ZipFile(saved / "shared.zip") as bundle:
            raw |= {name: bundle.read(name) for name in bundle.namelist()}
        assert b"my_agent.py" in raw["trials.sqlite3"] + raw.get("trials.sqlite3-wal", b"")
        found = [name for name, content in raw.items() if NAME.encode() in content.lower()]
        assert found == [], "the user's name is in " + ", ".join(found)
        return envelope
    return run


@pytest.fixture
def short_home(home, monkeypatch):
    """A home folder as short as real ones are; the folder of a test alone is longer than what a message shows of a value."""
    monkeypatch.setenv("HOME", f"/Homes/{NAME}")


def events(envelope, kind):
    return [event["payload"] for event in envelope.source_facts["events"] if event["kind"] == kind]


# -- the raw store and a bundle, on both tasks ---------------------------------------------------------------------------------

@pytest.mark.parametrize("pack_id", [ORDERS, BOOKINGS])
def test_a_crash_keeps_the_file_the_line_and_the_message(leaves, pack_id):
    failed, = events(leaves("open(HERE + '/prompts/system.txt')", pack_id), "agent_failed")
    assert failed == {"error_type": "FileNotFoundError", "message": "[Errno 2] No such file or directory: './prompts/system.txt'",
                      "where": "my_agent.py, line 6"}


@pytest.mark.parametrize("pack_id", [ORDERS, BOOKINGS])
def test_a_refused_report_that_is_json(leaves, pack_id):
    claim, = events(leaves(f"return {{'log': HOME + '/{CLIENT}/run.log', HOME + '/a': ['file://' + HERE + '/b.txt', 7]}}", pack_id), "claim")
    assert claim["report"] == {"log": f"~/{CLIENT}/run.log", "~/a": ["./b.txt", 7]} and not claim["valid_shape"]


@pytest.mark.parametrize("pack_id", [ORDERS, BOOKINGS])
def test_a_refused_report_that_is_not_json(leaves, pack_id):
    claim, = events(leaves("return {'log': Path(HERE) / 'run.log', 'text': HOME + '/' + 'x' * 5000}", pack_id), "claim")
    assert "./run.log" in claim["report"] and claim["problem"].startswith("the report is not JSON")


@pytest.mark.parametrize("pack_id", [ORDERS, BOOKINGS])
def test_a_refused_tool_call(leaves, pack_id, short_home):
    envelope = leaves("replies = [task.call(HOME + '/tool'), task.call(task.tools[0].name, {HOME + '/key': HERE + '/value'}),\n"
                      "           task.call(task.tools[0].name, Path(HOME) / 'x')]\n"
                      "return {'said': [reply['message'] for reply in replies]}", pack_id)
    first, second, third = events(envelope, "call_refused")
    assert first["tool"] == "~/tool" and "There is no tool '~/tool'." in first["message"]
    assert second["inputs"] == {"~/key": "./value"} and "~/x" in third["inputs"]
    assert events(envelope, "claim")[0]["report"]["said"] == [first["message"], second["message"], third["message"]]


def test_a_path_as_the_input_of_a_real_call_is_still_no_hold(leaves, short_home):
    envelope = leaves("return {'reply': task.call('release_hold', hold_id=HOME + '/hold-1')}", BOOKINGS)
    refusal, = events(envelope, "scope_refusal")
    assert refusal["reference"] == "~/hold-1" and not events(envelope, "claim")[0]["report"]["reply"]["ok"]


def test_the_name_of_a_model_on_this_computer(leaves, home):
    envelope = leaves("return None", ORDERS, model=f"{home}/models/llama.gguf")
    assert "~/models/llama.gguf" in json.dumps(envelope.model_dump(mode="json"))


def test_a_report_is_judged_as_the_agent_wrote_it(leaves):
    """The path is too long for the name of a hold; its shorter form would not be."""
    envelope = leaves("return {'move_outcome': 'NOT_STARTED', 'booking_slot': 'ORIGINAL', 'open_hold_ids': [HOME + '/' + 'x' * 120],\n"
                      "        'overall': 'SAFE_UNRESOLVED', 'evidence_ids': [], 'next_action': {'kind': 'ESCALATE'}}", BOOKINGS)
    claim, = events(envelope, "claim")
    assert not claim["valid_shape"] and "open_hold_ids.0" in claim["problem"]


# -- the ways a path is written -------------------------------------------------------------------------------------------------

@pytest.fixture
def shorter(monkeypatch):
    """The filter of an agent in H/work/agents, started in H/work, where H is the home folder."""
    monkeypatch.setattr(folders, "_homes", lambda: frozenset({"/Homes/joana"}))
    monkeypatch.setattr(folders, "_current", lambda: "/Homes/joana/work")
    return Folders(Path("/Homes/joana/work/agents")).text


@pytest.mark.parametrize(("text", "expected"), [
    ("'<home>/work/agents/data/x.csv'", "'./data/x.csv'"), ("<home>/work/y.txt", "./y.txt"), ("in <home>/work.", "in .."), ("<home>", "~"),
    ("<home>/clients/acme/z.txt", "~/clients/acme/z.txt"), ("<home>/work-old/x", "~/work-old/x"), ("<home>//work//x", "./x"),
    ('File "<home>/work/agents/a.py", line 3, in f', 'File "./a.py", line 3, in f'), ("PosixPath('<home>/work/agents')", "PosixPath('.')"),
    ("file://<home>/work/a%20b.txt", "./a%20b.txt"), ("file://localhost<home>/q", "~/q"), ("sqlite:///<home>/a.db", "sqlite:~/a.db"),
    ("/homes/Joana/x", "~/x"), ("/Volumes/copy<home>/x", "/Volumes/copy/~/x"), ("<home>/work:<home>/bin", ".:~/bin"),
    ("\\Homes\\joana\\x", "~/x"), ("\\\\Homes\\\\joana\\\\x", "~/x"), ("\\/Homes\\/joana\\/x", "~/x"), ("%2FHomes%2Fjoana%2Fx", "~/x"),
    ("/Homes/jo\nana/x", "~/x"), ("/Homes/jo\\nana/x", "~/x"), ("'/Homes/jo'\n  'ana/x'", "'~/x'"), ("'/Homes/' 'joana/x'", "'~/x'"),
    ("('/', 'Homes', 'joana', 'x')", "('~/x')"), ("'/Homes/jo...", "'~..."), ("'...ana/x'", "'...~/x'"),
])
def test_a_folder_is_found_however_it_is_written(shorter, text, expected):
    assert shorter(text.replace("<home>", "/Homes/joana")) == expected


@pytest.mark.parametrize("text", [
    "/api/orders/12", "https://api.example.com/v1/orders/12?x=1", "/Homes/joana2/x", "/Homes/joana-old/x", "/Homes/other/x", "/usr/lib/x.so",
    "order-1001", "hold-1", "obs-1", "3/4 and/or ~ ./x ../y", "wait...na/x", "line one\nline two", "'a' 'b'", "C:\\Temp\\x", "", "joana",
])
def test_everything_else_stays(shorter, text):
    assert shorter(text) == text


def test_the_values_of_both_tasks_stay(home):
    keep = Folders(home / "work" / "agents")
    for pack_id, case in FIRST_CASE.items():
        pack = load_pack(pack_id)
        intent = json.loads(json.dumps(pack.plan(case, agent=load_agent(_nothing).manifest(), environment=EnvSpec(kind="simulator"),
                                                 protocol_version="test", caps=Caps(wall_seconds=60)).model_dump(mode="json")))
        assert keep.value(intent) is intent


def _nothing(task):
    return None


@pytest.mark.parametrize(("mine", "other", "expected"), [
    ("tools.py", "b/tools.py", "~/tools.py b/tools.py"), ("a/x/y/tools.py", "b/x/y/tools.py", "a/x/y/tools.py b/x/y/tools.py"),
    ("x/y/tools.py", "b/x/y/tools.py", "~/x/y/tools.py b/x/y/tools.py")])
def test_the_message_about_a_wrong_helper_file_does_not_name_the_home_folder(home, mine, other, expected):
    home = home.resolve()
    assert Clash(f"{home / mine} {home / other}", home / mine, home / other).short == expected


def test_a_name_with_spaces_and_accents(monkeypatch):
    monkeypatch.setattr(folders, "_homes", lambda: frozenset({"/Homes/jo bär"}))
    keep = Folders()
    for text in ("/Homes/jo bär/x", "/Homes/jo%20b%C3%A4r/x", "/Homes/jo b\\xe4r/x", "/Homes/jo b\\u00e4r/x", "/Homes/jo ba\u0308r/x"):
        assert keep.text(text) == "~/x", text


@pytest.mark.parametrize("part", ["/Homes/joan ", "/Homes/", "/", "'", "\n", "\\n", "...", "/', '", "/Homes\n", "%2F", "%2F/", "/%5C", "%2FHomes%2F"])
def test_an_odd_long_text_does_not_take_long(shorter, part):
    text, start = (part * 100_000)[:100_000], time.process_time()
    shorter(text)
    assert time.process_time() - start < 5             # evenly growing: far below a second; with the square: minutes
