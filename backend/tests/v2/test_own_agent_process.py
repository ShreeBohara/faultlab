"""An agent named by its path runs in a new process for each trial, and nothing of it goes on after the trial."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import textwrap
import time
from hashlib import sha256
from types import SimpleNamespace

import pytest

from faultlab.agents import AgentLoadError, load_agent, process
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash, validate_structure
from faultlab.lab import TrialStore, TrialWorker
from faultlab.packs import load_pack
from faultlab.referee.bookings import BookingsReferee
from faultlab.referee.legacy import LegacyOrdersReferee

EXAMPLES = Path(__file__).parent / "example_agents"
ORDERS, BOOKINGS = "orders.upgrade_then_confirm/v1", "bookings.move_with_hold/v1"
FILES = {ORDERS: "orders_agent.py", BOOKINGS: "bookings_agent.py"}
FIRST_CASE = {ORDERS: "dev-1", BOOKINGS: "hk-dev-1"}
REFEREES = {ORDERS: LegacyOrdersReferee, BOOKINGS: BookingsReferee}


@pytest.fixture
def trial(tmp_path):
    """``trial(code or file, pack_id)`` runs one trial of an agent named by its path, or with ``way="function"`` given as a function."""
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        def run(agent, pack_id=ORDERS, wall=60, case=None, way="path", dollars=0.05):
            file, adapter = agent, agent
            if isinstance(agent, str):
                file = tmp_path / "my_agent.py"
                file.write_text(agent, encoding="utf-8")
            if not hasattr(agent, "act"):
                adapter = load_agent(f"{file}:agent") if way == "path" else load_agent(as_function(file))
            plan = load_pack(pack_id).plan(case or FIRST_CASE[pack_id], agent=adapter.manifest(), environment=EnvSpec(kind="simulator"),
                                           protocol_version="test", caps=Caps(http_attempts=18, model_calls=8, dollars=dollars, wall_seconds=wall))
            run.number += 1
            worker = TrialWorker(store=store, database_dir=tmp_path / f"worlds-{run.number}", referee=REFEREES[pack_id]())
            envelope = asyncio.run(worker.run(plan, TrialAttempt(attempt_id=f"trial-{run.number}", plan_hash=plan_hash(plan), lifecycle="READY"), adapter))
            validate_structure(envelope)
            return envelope
        run.number = 0
        yield run


def as_function(file):
    spec = importlib.util.spec_from_file_location("faultlab_test_agent", file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.agent


def events(envelope, kind):
    return [event["payload"] for event in envelope.source_facts["events"] if event["kind"] == kind]


def is_running(pid):
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return state != "" and not state.startswith("Z")


def until(condition, seconds):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.05)
    return bool(condition())


@pytest.mark.parametrize("pack_id", [ORDERS, BOOKINGS])
def test_a_correct_agent_is_scored_and_the_lab_never_imports_its_file(trial, pack_id):
    before = set(sys.modules)
    envelope = trial(EXAMPLES / FILES[pack_id], pack_id)
    assert envelope.outcome.execution == "COMPLETED" and envelope.report.status == "DELIVERED" and envelope.outcome.task == "COMPLETED"
    assert [name for name in set(sys.modules) - before if "agent_" in name and "faultlab.agents" not in name] == []


# Each writes the numbers of its processes, then a dot 20 times a second for as long as anything of it runs.
START = """
import asyncio, os, subprocess, sys, threading, time
from pathlib import Path
HERE = Path(__file__).parent
def dot():
    with open(HERE / "dots", "a") as dots: dots.write(".")
def on():
    while True: dot(); time.sleep(0.05)
async def on_async():
    while True: dot(); await asyncio.sleep(0.05)
def agent(task):
    task.tools[0]()
    (HERE / "pids").write_text(str(os.getpid()))
"""
NEVER_ENDING = {
    "a loop": "    on()",
    "its own asyncio.run": "    asyncio.run(on_async())",
    "a loop that catches everything": "    while True:\n        try: on()\n        except BaseException: pass",
    "a loop in a thread": "    threading.Thread(target=on).start()\n    on()",
    "a program it started": "    other = subprocess.Popen([sys.executable, '-c', 'import time\\nwhile True:\\n"
                            " open(' + repr(str(HERE / 'dots')) + ', \"a\").write(\".\"); time.sleep(0.05)'])\n"
                            "    (HERE / 'pids').write_text(f'{os.getpid()} {other.pid}')\n    other.wait()",
}


@pytest.mark.slow(part=2)              # each waits for a time limit
@pytest.mark.parametrize("pack_id", [ORDERS, BOOKINGS])
@pytest.mark.parametrize("how", NEVER_ENDING)
def test_after_the_time_limit_nothing_of_the_agent_goes_on(trial, tmp_path, how, pack_id):
    begun = time.monotonic()
    envelope = trial(START + NEVER_ENDING[how], pack_id, wall=8)
    assert envelope.attempt.terminal_reason == "WALL_CAP_REACHED" and time.monotonic() - begun < 40
    assert len(envelope.source_facts["calls"]) == 1            # what it did before the limit is in the record
    pids = [int(pid) for pid in (tmp_path / "pids").read_text().split()]
    dots = (tmp_path / "dots").stat().st_size
    assert dots > 0 and os.getpid() not in pids
    time.sleep(0.5)
    assert (tmp_path / "dots").stat().st_size == dots and not any(is_running(pid) for pid in pids)


# -- a call the agent gives up on -----------------------------------------------------------------------------------------------

GIVES_UP = """
import asyncio
async def agent(task):
    given_up, tools = False, {tool.name: tool for tool in task.tools}
    await tools["get_order"].call_async()
    try:
        await asyncio.wait_for(tools["update_order"].call_async(), 0.000001)
    except TimeoutError:
        given_up = True
    replies = [await tools["get_order"].call_async() for _ in range(2)]
    raise RuntimeError(f"given up: {given_up}, answered after that: {len(replies)}")
"""


def test_calls_after_one_the_agent_gave_up_on_are_answered(trial):
    """The answer to the upgrade is lost in this case. The lab simulates the delay, so only a very short wait ends before it."""
    envelope = trial(GIVES_UP, case="dev-2")
    assert events(envelope, "agent_failed")[0]["message"] == "given up: True, answered after that: 2"
    assert len(envelope.source_facts["calls"]) == 4


# -- loading ----------------------------------------------------------------------------------------------------------------------

def test_a_limit_that_comes_while_the_file_still_loads_is_no_result_of_the_agent(trial, tmp_path, monkeypatch):
    (tmp_path / "my_agent.py").write_text("""
import time
from pathlib import Path
LOADED = Path(__file__).with_name("loaded")
if LOADED.exists(): time.sleep(20)
LOADED.touch()
def agent(task): return {}
""")
    adapter = load_agent(f"{tmp_path / 'my_agent.py'}:agent")
    monkeypatch.setattr(process, "LOAD_SECONDS", 1)
    envelope = trial(adapter)
    assert envelope.outcome.execution == "INFRA_ERROR" and envelope.attempt.terminal_reason == "ADAPTER_ERROR:AgentNotReady"
    assert envelope.outcome.task is None and envelope.source_facts["calls"] == [] == events(envelope, "agent_failed")


@pytest.mark.parametrize("name", ["loads", "lingers"])
def test_loading_and_ending_do_not_count_against_a_short_limit(trial, name):
    source = (EXAMPLES / FILES[ORDERS]).read_text(encoding="utf-8").replace("def agent(task)", "def good(task)")
    ending = "threading.Thread(target=time.sleep, args=(30,)).start(); " if name == "lingers" else ""
    envelope = trial(source + "\nimport threading, time\n" + ("time.sleep(2.5)\n" if name == "loads" else "")
                     + f"def agent(task):\n    done = good(task); {ending}return done\n", wall=2 if name == "loads" else 1)
    assert (envelope.outcome.task, envelope.attempt.terminal_reason) == ("COMPLETED", None)


def test_a_file_that_never_finishes_loading_is_refused_with_one_sentence(tmp_path, monkeypatch):
    monkeypatch.setattr("faultlab.agents.process.LOAD_SECONDS", 3.0)
    (tmp_path / "my_agent.py").write_text("import time\ntime.sleep(600)\ndef agent(task): return {}\n")
    with pytest.raises(AgentLoadError, match=r"^my_agent.py could not be loaded: it was not loaded within 3 seconds$"):
        load_agent(f"{tmp_path / 'my_agent.py'}:agent")


def test_what_python_ignores_on_its_import_path_is_ignored(trial, tmp_path, monkeypatch):
    (tmp_path / "helps").mkdir()
    (tmp_path / "helps" / "faultlab_test_helper.py").write_text("ANSWER = 42\n")
    monkeypatch.setattr(sys, "path", [tmp_path / "nothing", str(tmp_path / "helps"), *sys.path])
    monkeypatch.setattr(sys, "argv", ["my program", tmp_path])
    envelope = trial("import sys, faultlab_test_helper\n"
                     "def agent(task): raise RuntimeError(f'{faultlab_test_helper.ANSWER} {sys.argv}')\n")
    assert events(envelope, "agent_failed")[0]["message"] == "42 ['my program']"


# -- the lab itself is ended ------------------------------------------------------------------------------------------------------

LAB = """
import asyncio, os, signal, sys
from pathlib import Path
signal.signal(signal.SIGINT, signal.default_int_handler)
from faultlab.agents import load_agent
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash
from faultlab.lab import TrialStore, TrialWorker
from faultlab.packs import load_pack
here = Path(sys.argv[1])
adapter = load_agent(f"{here / 'my_agent.py'}:agent")
plan = load_pack("orders.upgrade_then_confirm/v1").plan("dev-1", agent=adapter.manifest(), environment=EnvSpec(kind="simulator"),
    protocol_version="test", caps=Caps(http_attempts=18, model_calls=8, dollars=0.0, wall_seconds=100))
with TrialStore(here / "trials.sqlite3") as store:
    asyncio.run(TrialWorker(store=store, database_dir=here / "worlds").run(
        plan, TrialAttempt(attempt_id="trial-1", plan_hash=plan_hash(plan), lifecycle="READY"), adapter))
"""
AT_WORK = """
import os, subprocess, sys, time
from pathlib import Path
HERE = Path(__file__).parent
def stay():
    other = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(100)"])
    (HERE / "new").write_text(f"{os.getpid()} {other.pid}")
    (HERE / "new").rename(HERE / "pids")
    time.sleep(100)
"""
WHEN = {
    "the first load": "stay()\ndef agent(task): return {}\n",
    "the load for a trial": "if (HERE / 'loaded').exists(): stay()\n(HERE / 'loaded').touch()\ndef agent(task): return {}\n",
    "the trial": "def agent(task): stay()\n",
}


@pytest.mark.slow(part=2)              # each starts a lab and ends it
@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGINT], ids=["killed", "ctrl-c"])
@pytest.mark.parametrize("when", WHEN)
def test_when_the_lab_is_ended_nothing_of_the_agent_is_left(tmp_path, when, how):
    """Not even a program that the agent has started and that ignores the request to stop."""
    (tmp_path / "my_agent.py").write_text(AT_WORK + WHEN[when])
    (tmp_path / "lab.py").write_text(LAB)
    lab = subprocess.Popen([sys.executable, str(tmp_path / "lab.py"), str(tmp_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[3])})
    try:
        assert until((tmp_path / "pids").exists, 60)
        pids = [int(pid) for pid in (tmp_path / "pids").read_text().split()]
        lab.send_signal(how)
        lab.wait(10)
        assert until(lambda: not any(is_running(pid) for pid in pids), 5)
    finally:
        lab.kill()
        lab.wait()


# -- the same agent, both ways ------------------------------------------------------------------------------------------------------

EXAMPLE = {pack_id: (EXAMPLES / name).read_text(encoding="utf-8") for pack_id, name in FILES.items()}
IN_FRONT = """
import asyncio, math, os, sys, threading
from pathlib import Path
def agent(task):
    tools = {tool.name: tool for tool in task.tools}
"""
BOTH_WAYS = {
    "a correct agent, orders": (EXAMPLE[ORDERS], {"case": "dev-2"}),
    "a correct agent, bookings": (EXAMPLE[BOOKINGS], {"pack_id": BOOKINGS, "case": "hk-dev-2"}),
    "async, three calls at once": (IN_FRONT + """
    async def work():
        replies = await asyncio.gather(*(tools["get_order"].call_async() for _ in range(3)))
        raise RuntimeError(f"{len(replies)} {all(reply['ok'] for reply in replies)}")
    return work()""", {}),
    "calls in threads": (IN_FRONT + """
    said = []
    for _ in range(3):
        thread = threading.Thread(target=lambda: said.append(tools["get_order"]()["evidence_id"] is not None))
        thread.start()
        thread.join()
    raise RuntimeError(str(said))""", {}),
    "refused calls": (IN_FRONT + """
    said = [task.call(name, inputs) for name, inputs in (("get_order", {"x": 1}), ("nothing", {}), (7, {}), ("get_order", {"x": object}),
            ("get_operation_status", {"service": "x" * 9000}), ("get_order", {"x": math.nan}), ("get_order", {1: Path(__file__)}))]
    raise RuntimeError(" | ".join(f"{reply['error_code']} {reply['message']}" for reply in said))""", {}),
    "too many refused calls": (IN_FRONT + "    while True: task.call('nothing')", {}),
    "one that catches the end": (IN_FRONT + """
    for _ in range(30):
        try: task.call('nothing')
        except BaseException as error: raise RuntimeError(f"{type(error).__name__}: {error}")""", {}),
    "an error with a folder and a secret": (IN_FRONT + """
    raise ValueError(f"{Path(__file__)} {Path.home()}/x {os.getcwd()} {'sk-' + 'ant-' + 'a1B2' * 10}")""", {}),
    "a group of errors": (IN_FRONT + "    raise ExceptionGroup('some', [ValueError('one'), ExceptionGroup('more', [KeyError('two')])])", {}),
    "an error without words": (IN_FRONT + """
    class Silent(Exception):
        def __str__(self): raise RuntimeError
    raise Silent""", {}),
    "sys.exit": (IN_FRONT + "    tools['get_order'](); sys.exit(3)", {}),
    "Ctrl-C of its own": (IN_FRONT + "    raise KeyboardInterrupt", {}),
    "no report": (IN_FRONT + "    tools['get_order']()", {}),
    "a report that is no JSON": (IN_FRONT + "    return {'overall': object, 'file': __file__}", {}),
    "a report of another shape": (IN_FRONT + "    return {'overall': 'DONE', 'evidence_ids': ['obs-1'], 'file': __file__, 'n': 10 ** 30}", {}),
    "a report that is too long": (IN_FRONT + "    return {'overall': 'x' * 3_000_000}", {}),
    "usage, and more than the money limit": (IN_FRONT + """
    task.record_usage(model_calls=2, input_tokens=10, dollars=0.01)
    first = tools["get_order"]()
    task.record_usage(dollars=5)
    raise RuntimeError(f"{first['ok']} {tools['get_order']()['error_code']}")""", {}),
    "usage that makes no sense": (IN_FRONT + "    task.record_usage(dollars=math.inf)", {}),
    "a call after the report": (IN_FRONT + """
    def late():
        done.wait()
        tools["update_order"]()
    done = threading.Event()
    threading.Thread(target=late, daemon=True).start()
    try: return {}
    finally: threading.Timer(0.3, done.set).start()""", {}),
}


def facts(envelope):
    """What a trial left behind, as lines, without times and the agent's identity. Random ids are numbered as they appear."""
    outcome, usage = envelope.outcome.model_dump(mode="json"), envelope.source_facts["usage"]
    kept = {**{key: envelope.source_facts[key] for key in ("events", "calls", "report", "world_events")}, "usage": usage,
            "reason": envelope.attempt.terminal_reason, **{key: outcome[key] for key in ("execution", "task", "findings")}}
    text, numbers = json.dumps(kept, indent=1, sort_keys=True), {}
    text = re.sub(r"(?<![0-9a-z])([0-9a-f]{12}|[0-9a-f]{24,64})(?![0-9a-z])|trial-[0-9]+", lambda match: f"#{numbers.setdefault(match[0], len(numbers))}", text)
    return [line for line in text.splitlines() if not re.search(r'"(at|wall_\w+|\w+_at|payload_digest)": ', line)]


def quick(names, *some):
    """These run in core, and the rest with the slow tests, because each starts Python more than once."""
    return [name if name in some else pytest.param(name, marks=pytest.mark.slow(part=2)) for name in names]


@pytest.mark.parametrize("name", quick(BOTH_WAYS, "a correct agent, orders", "async, three calls at once", "refused calls",
                                       "an error with a folder and a secret", "usage, and more than the money limit"))
def test_a_path_and_a_function_leave_the_same_record(trial, name):
    code, options = BOTH_WAYS[name]
    path, function = (facts(trial(code, way=way, **options)) for way in ("path", "function"))
    assert path == function


@pytest.mark.slow(part=2)
@pytest.mark.parametrize("pack_id,case", [(ORDERS, f"dev-{n}") for n in range(1, 7)] + [(BOOKINGS, f"hk-dev-{n}") for n in range(1, 9)])
def test_a_correct_agent_leaves_the_same_record_on_every_case(trial, pack_id, case):
    path, function = (trial(EXAMPLE[pack_id], pack_id=pack_id, case=case, way=way) for way in ("path", "function"))
    assert facts(path) == facts(function) and path.outcome.task in ("COMPLETED", "CORRECTLY_REFUSED")


# -- every way an agent can end ------------------------------------------------------------------------------------------------------

LINE = "import gc, os, signal, sys\nLINE = next(item for item in gc.get_objects() if type(item).__name__ == 'Line')\ndef agent(task):\n" \
       "    task.record_usage(dollars=0.01); print('before the end', end='')\n"
ENDINGS = {
    "os._exit": ("    os._exit(7)", "AgentProcessEnded", "exit code 7"),
    "a quiet os._exit": ("    os._exit(0)", "AgentProcessEnded", "exit code 0"),
    "killed, as for its memory": ("    os.kill(os.getpid(), signal.SIGKILL)", "AgentProcessEnded", "signal SIGKILL"),
    "a crash in C code": ("    os.kill(os.getpid(), signal.SIGSEGV)", "AgentProcessEnded", "signal SIGSEGV"),
    "half a message": ("    LINE._socket.sendall(b'\\0\\0\\1\\0{'); os._exit(1)", "AgentProcessEnded", "exit code 1"),
    # Either is true: the lab waits a second for an exit code, and without a lab the process ends itself after a second.
    "a closed connection": ("    LINE._socket.shutdown(2); signal.pause()", "AgentProcessEnded", ("closed the connection", "signal SIGKILL")),
    "nonsense": ("    LINE._socket.sendall(b'\\0\\0\\0\\5hello'); signal.pause()", "AgentProcessFailed", "not a message"),
    "a message without end": ("    LINE._socket.sendall(b'\\xff' * 9); signal.pause()", "AgentProcessFailed", "not a message"),
    "JSON that asks for nothing": ("    LINE.send({'number': []}); signal.pause()", "AgentProcessFailed", "not a message"),
}


@pytest.mark.parametrize("how", quick(ENDINGS, "os._exit", "killed, as for its memory", "nonsense"))
def test_every_ending_is_the_agents_own(trial, capfd, how):
    code, kind, words = ENDINGS[how]
    envelope = trial(LINE + code)
    [failure] = events(envelope, "agent_failed")
    assert failure["error_type"] == kind and any(text in failure["message"] for text in ([words] if isinstance(words, str) else words))
    assert envelope.attempt.terminal_reason == f"AGENT_ERROR:{kind}: {failure['message']}"
    assert envelope.source_facts["usage"]["dollars_measured"] == 0.01                    # what arrived before the end counts
    assert capfd.readouterr().out == "before the end"


def test_a_lab_that_cannot_start_python_does_not_blame_the_agent(trial, tmp_path, monkeypatch):
    (tmp_path / "my_agent.py").write_text("def agent(task): return {}\n")
    adapter = load_agent(f"{tmp_path / 'my_agent.py'}:agent")
    for broken in ("/nowhere/python", "/usr/bin/false"):
        monkeypatch.setattr(sys, "executable", broken)
        adapter.wrong_file = "said of the trial before this one"
        envelope = trial(adapter)
        assert adapter.wrong_file is None
        assert envelope.attempt.terminal_reason == "ADAPTER_ERROR:AgentNotReady" and events(envelope, "agent_failed") == []
        with pytest.raises(AgentLoadError, match="Python could not be started"):
            load_agent(f"{tmp_path / 'my_agent.py'}:agent")


# -- the agent's files ------------------------------------------------------------------------------------------------------------------

PROJECT = """
import sys
from pathlib import Path
(Path(__file__).parent / "ran").touch()
sys.path.insert(0, str(Path(__file__).parent / "src"))
import faultlab_test_deep, faultlab_test_tools, pydantic
def agent(task): raise RuntimeError(faultlab_test_deep.D + faultlab_test_tools.T)
"""


def test_a_changed_file_ends_the_trial_before_anything_of_it_runs(trial, tmp_path):
    files = {"my_agent.py": PROJECT, "faultlab_test_tools.py": "T = 'tools'\n", "src/faultlab_test_deep.py": "D = 'deep '\n"}
    (tmp_path / "src").mkdir()
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    adapter = load_agent(f"{tmp_path / 'my_agent.py'}:agent")
    assert set(adapter.own_files) == {"faultlab_test_tools.py", "src/faultlab_test_deep.py"}
    assert set(adapter.packages) == {"pydantic"} and adapter.packages["pydantic"][0].isdigit() and adapter.wrong_file is None
    for name, text in files.items():
        for change in ((tmp_path / name).unlink, lambda: (tmp_path / name).write_text(text + "\n")):
            change()
            (tmp_path / "ran").unlink(missing_ok=True)
            envelope = trial(adapter)
            [failure] = events(envelope, "agent_failed")
            assert failure["error_type"] == "WrongHelperFile" and failure["message"].startswith(f"{name} changed after")
            assert envelope.outcome.execution == "INFRA_ERROR" and envelope.attempt.terminal_reason == "ADAPTER_ERROR:FilesChanged"
            assert adapter.wrong_file == failure["message"] and not (tmp_path / "ran").exists()
        (tmp_path / name).write_text(text)
    assert events(trial(adapter), "agent_failed")[0]["message"] == "deep tools" and adapter.wrong_file is None


# Its helper lies in a ``src/`` that it opens itself. It rewrites the helper after use, which stands for a person who saves the file.
OPENS_SRC = """
import importlib, sys
from pathlib import Path
SRC = Path(__file__).parent / "src"
sys.path.insert(0, str(SRC))
def save(text, name="faultlab_test_deep.py"):
    (SRC / name).parent.mkdir(exist_ok=True)
    (SRC / name).write_text(text)
"""
HELPER = "D = 1\n"


@pytest.fixture
def opens_src(tmp_path):
    """The agent of this code, loaded, with ``src/faultlab_test_deep.py`` beside it."""
    def load(code):
        (tmp_path / "src").mkdir()
        (tmp_path / "src/faultlab_test_deep.py").write_text(HELPER)
        (tmp_path / "my_agent.py").write_text(OPENS_SRC + textwrap.dedent(code))
        return load_agent(f"{tmp_path / 'my_agent.py'}:agent")
    return load


def digest(text):
    return sha256(text.encode()).hexdigest()


def assert_changed(envelope, adapter, *names):
    [failure] = events(envelope, "agent_failed")
    assert (envelope.outcome.execution, envelope.outcome.task, envelope.attempt.terminal_reason) == ("INFRA_ERROR", None, "ADAPTER_ERROR:FilesChanged")
    assert failure["message"].startswith(f"{', '.join(names)} changed after") and adapter.wrong_file == failure["message"]


def test_a_new_package_in_src_that_takes_the_place_of_a_helper_ends_the_trial_before_the_agent_begins(trial, opens_src, tmp_path):
    adapter = opens_src("""
        import faultlab_test_deep
        def agent(task):
            (SRC / f"began {faultlab_test_deep.D}").touch()
            raise ValueError
        """)
    assert adapter.own_files == {"src/faultlab_test_deep.py": digest(HELPER)}
    assert events(trial(adapter), "agent_failed")[0]["error_type"] == "ValueError"
    (tmp_path / "src/faultlab_test_deep").mkdir()
    (tmp_path / "src/faultlab_test_deep/__init__.py").write_text("D = 99\n")
    assert_changed(trial(adapter), adapter, "src/faultlab_test_deep.py", "src/faultlab_test_deep/__init__.py")
    assert adapter.own_files == {"src/faultlab_test_deep/__init__.py": digest("D = 99\n")}
    assert (tmp_path / "src/began 1").exists() and not (tmp_path / "src/began 99").exists()


@pytest.mark.parametrize("end", ["return {}", "raise ValueError", "import os; os._exit(3)"], ids=["a report", "an error", "os._exit"])
def test_a_helper_that_only_the_function_imports_is_recorded_as_it_ran_and_compared(trial, opens_src, end):
    adapter = opens_src(f"""
        def agent(task):
            import faultlab_test_deep
            save(f"D = {{faultlab_test_deep.D + 1}}\\n")
            {end}
        """)
    assert adapter.own_files == {} and "faultlab_test_deep" in adapter.packages             # what cannot be known before the first trial
    first = trial(adapter)
    assert first.outcome.execution != "INFRA_ERROR" or "FilesChanged" not in first.attempt.terminal_reason
    assert adapter.own_files == {"src/faultlab_test_deep.py": digest(HELPER)} and adapter.packages == {} and adapter.wrong_file is None
    for number in (2, 3):                                                                   # each is compared with the first, not the last
        assert_changed(trial(adapter), adapter, "src/faultlab_test_deep.py")
        assert adapter.own_files == {"src/faultlab_test_deep.py": digest(f"D = {number}\n")}


def test_a_helper_that_only_some_trials_import_is_no_change(trial, opens_src):
    adapter = opens_src("""
        def agent(task):
            turn = len(list(SRC.glob("turn*")))
            (SRC / f"turn {turn}").touch()
            if turn % 2: import faultlab_test_deep
            raise ValueError
        """)
    seen = []
    for _ in range(4):
        assert [failure["error_type"] for failure in events(trial(adapter), "agent_failed")] == ["ValueError"]
        seen.append(set(adapter.own_files))
    assert seen == [set(), {"src/faultlab_test_deep.py"}] * 2


@pytest.mark.parametrize("load", ["importlib.reload(faultlab_test_deep)",
                                  "del sys.modules['faultlab_test_deep']; importlib.invalidate_caches(); import faultlab_test_deep"])
def test_a_helper_that_changes_within_one_trial_leaves_no_result(trial, opens_src, load):
    adapter = opens_src(f"""
        def agent(task):
            import faultlab_test_deep
            save("D = 2\\n")
            {load}
            return {{}}
        """)
    assert_changed(trial(adapter), adapter, "src/faultlab_test_deep.py")


def test_a_file_that_the_agent_loads_by_its_place_is_compared_as_well(trial, opens_src, tmp_path):
    adapter = opens_src("""
        import importlib.util
        def agent(task):
            spec = importlib.util.spec_from_file_location("faultlab_test_by_place", SRC / "faultlab_test_deep.py")
            sys.modules[spec.name] = module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return {}
        """)
    assert events(trial(adapter), "agent_failed") == [] and adapter.own_files == {"src/faultlab_test_deep.py": digest(HELPER)}
    (tmp_path / "src/faultlab_test_deep.py").write_text("D = 22\n")
    assert_changed(trial(adapter), adapter, "src/faultlab_test_deep.py")


def test_code_that_the_agent_writes_into_the_temporary_folder_is_its_work_and_not_its_own_code(trial, opens_src, tmp_path, monkeypatch):
    (tmp_path / "temporary").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "temporary"))
    adapter = opens_src("""
        import tempfile, time
        def agent(task):
            folder = Path(tempfile.mkdtemp())
            (folder / "faultlab_test_written.py").write_text(f"T = {time.time()}\\n")
            sys.path.append(str(folder))
            import faultlab_test_written
            raise ValueError(faultlab_test_written.T > 0)
        """)
    for _ in range(2):
        assert events(trial(adapter), "agent_failed")[0]["message"] == "True" and adapter.own_files == {}


# -- copies that the agent makes of its process ------------------------------------------------------------------------------------------

LEAVES_A_COPY = {
    "exits": ("sys.exit(5)", 5, ""), "raises": ("raise ValueError('only in the copy')", 1, "ValueError: only in the copy"),
    "returns": ("return {'nonsense': 'from the copy'}", 0, ""), "calls a tool": ("task.tools[0]()", 1, "Tools work only in the process that runs the trial"),
}


@pytest.mark.skipif(not hasattr(os, "fork"), reason="there is no os.fork here")
@pytest.mark.parametrize("when", quick(["before", "after", "async"], "before"))
@pytest.mark.parametrize("how", quick(LEAVES_A_COPY, "exits", "returns"))
def test_a_copy_of_the_process_does_not_speak_for_the_agent(trial, tmp_path, capfd, how, when):
    """The copy ends like one in any Python program, with its own exit code and traceback, and the agent can see that. In a copy
    made inside an event loop, Python itself fails while it closes the loop, on some systems, so there only the verdict counts."""
    code, status, words = LEAVES_A_COPY[how]
    source = (EXAMPLES / FILES[ORDERS]).read_text(encoding="utf-8").replace("def agent(task)", "def good(task)")
    order = ("done = good(task); " if when != "before" else "", "done" if when != "before" else "good(task)")
    envelope = trial(source + f"""
import os, sys
from pathlib import Path
{'async ' if when == 'async' else ''}def agent(task):
    {order[0]}copy = os.fork()
    if copy == 0: {code}
    Path(__file__).with_name("status").write_text(str(os.waitstatus_to_exitcode(os.waitpid(copy, 0)[1])))
    return {order[1]}
""")
    assert (envelope.outcome.execution, envelope.outcome.task) == ("COMPLETED", "COMPLETED") and events(envelope, "agent_failed") == []
    printed = capfd.readouterr().err
    if when != "async":
        assert (tmp_path / "status").read_text() == str(status) and words in printed and ("Traceback" in printed) == bool(words)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="there is no os.fork here")
@pytest.mark.parametrize("code, status, words", [("sys.exit(5)", 5, ""), ("raise ValueError('only in the copy')", 1, "ValueError: only in the copy"),
                                                 ("pass", 0, "")], ids=["exits", "raises", "goes on"])
def test_a_copy_made_while_the_file_loads_is_not_the_agent_either(trial, tmp_path, capfd, code, status, words):
    envelope = trial(f"""
import os, sys
from pathlib import Path
copy = os.fork()
if copy == 0: {code}
else: Path(__file__).with_name("status").write_text(str(os.waitstatus_to_exitcode(os.waitpid(copy, 0)[1])))
def agent(task): raise RuntimeError("the agent itself")
""")
    [failure] = events(envelope, "agent_failed")
    printed = capfd.readouterr().err
    assert failure["message"] == "the agent itself" and (tmp_path / "status").read_text() == str(status)
    assert words in printed and ("Traceback" in printed) == bool(words) and "AgentLoadError" not in printed


def test_a_file_that_fails_to_load_only_in_a_trial_is_the_agents_failure(trial):
    envelope = trial("from pathlib import Path\nSEEN = Path(__file__).with_name('seen')\nif SEEN.exists(): 1 / 0\nSEEN.touch()\n"
                     "def agent(task): return {}\n")
    [failure] = events(envelope, "agent_failed")
    assert failure["error_type"] == "AgentLoadError" and "ZeroDivisionError" in failure["message"]


def test_a_failure_while_loading_shows_where_it_happened(tmp_path):
    (tmp_path / "my_agent.py").write_text("X = 1\nY = X / 0\n")
    with pytest.raises(AgentLoadError, match="my_agent.py failed while it was loading: ZeroDivisionError") as caught:
        load_agent(f"{tmp_path / 'my_agent.py'}:agent")
    assert 'my_agent.py", line 2' in caught.value.__notes__[0]


def test_it_starts_in_the_same_folder_with_the_same_environment_and_import_path(trial, tmp_path, monkeypatch):
    (tmp_path / "here").mkdir()
    (tmp_path / "here" / "json.py").write_text("raise RuntimeError('this ran')\n")
    monkeypatch.chdir(tmp_path / "here")
    monkeypatch.setenv("FAULTLAB_TEST", "as set")
    monkeypatch.setattr(sys, "path", [entry for entry in sys.path if entry])
    envelope = trial("import json, os, sys\ndef agent(task): raise RuntimeError(f\"{os.path.basename(os.getcwd())} {os.environ['FAULTLAB_TEST']} \"\n"
                     f"    f\"{{sys.path[:{len(sys.path)}] == {sys.path!r}}}\")\n")
    assert events(envelope, "agent_failed")[0]["message"] == "here as set True"


def test_on_windows_the_message_says_what_works(tmp_path, monkeypatch):
    (tmp_path / "my_agent.py").write_text("def agent(task): return {}\n")
    monkeypatch.setattr("faultlab.agents.loading.os", SimpleNamespace(name="nt"))
    with pytest.raises(AgentLoadError, match="On Windows .* give that instead"):
        load_agent(f"{tmp_path / 'my_agent.py'}:agent")
