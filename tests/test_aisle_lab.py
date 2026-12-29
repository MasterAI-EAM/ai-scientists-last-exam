from __future__ import annotations

import base64
import hashlib
import json
import os
import py_compile
import socket
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aisle_lab as A  # noqa: E402


def make_lab():
    lab = A.Lab(budget=3)

    @lab.action(cost=1, limits={"x": (-10, 100)})
    def measure(x: int) -> dict:
        if x < 0:
            raise A.Reject("x must be non-negative")
        lab.attach("trace.txt", f"x={x}".encode())
        return {"y": x * 2}

    @lab.action(cost=0)
    def check(code: str) -> str:
        return "ok" if "def" in code else "syntax error"

    @lab.action(cost=1)
    def flaky(kind: str) -> dict:
        if kind == "lab":
            raise A.LabError("instrument offline")
        if kind == "set":
            return {"bad": {1, 2}}
        if kind == "bug":
            return {}["missing"]
        raise A.Failed("sample spilled")

    @lab.action(cost=2, live=True)
    def run_on_robot(protocol: str) -> dict:
        return {"ran": len(protocol)}

    return lab


def test_annotations_survive_future_import_and_bad_types_fail_early():
    # This module uses `from __future__ import annotations`, so make_lab's hints are strings.
    assert make_lab().actions["measure"]["params"]["x"]["type"] == "integer"
    with pytest.raises(TypeError):
        A.Lab(1).action()(lambda x: x)


def test_requests_are_checked_for_free(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    for name, args in [("measure", {"x": "2"}), ("measure", {"x": True}), ("measure", {"x": 101}),
                       ("check", {"code": "x" * (A.MAX_ARGS + 1)}), ("nope", {}), ("measure", [1])]:
        assert gw.submit(name, args)[0] == 400, (name, args)
    assert gw.submit("measure", {"x": -1})[1]["status"] == "rejected"         # Reject inside the action
    assert gw.status()["used"] == 0


def test_costs_outcomes_and_budget(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    assert gw.submit("measure", {"x": 2})[1]["result"] == {"y": 4}
    assert gw.submit("check", {"code": "x"})[1]["result"] == "syntax error"     # cost 0
    assert gw.submit("flaky", {"kind": "lab"})[1]["status"] == "error"          # lab fault: free
    assert gw.submit("flaky", {"kind": "set"})[1]["status"] == "error"          # not JSON: free
    assert gw.submit("flaky", {"kind": "bug"})[1]["status"] == "error"          # bug in the lab: free
    view = gw.submit("flaky", {"kind": "run"})[1]
    assert view["status"] == "failed" and view["cost"] == 1                      # Failed: charged
    assert gw.status()["used"] == 2
    assert gw.submit("run_on_robot", {"protocol": "p"})[0] == 409               # needs 2, 1 left


def test_live_call_is_claimed_completed_and_requeued(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    call_id = gw.submit("run_on_robot", {"protocol": "abc"})[1]["id"]
    claimed = gw.claim(1, "robot-1")
    assert claimed["id"] == call_id and "doc" in claimed and gw.claim(0.1, "lab") is None
    run = gw.run_id
    assert gw.complete(call_id, {"requeue": True}, "lab:other", run)[0] == 409  # not the claimant
    gw.complete(call_id, {"requeue": True}, "robot-1", run)                     # operator stepped away
    assert gw.complete(call_id, {"result": {"ran": 3}}, run=run)[0] == 409       # not claimed now
    assert gw.claim(1, "lab:robot-2")["id"] == call_id
    assert gw.complete(call_id, {"result": {"ran": 3}}, run="old-run")[0] == 409  # leftover from another run
    assert gw.complete(call_id, {"result": {"ran": 3}, "files": {"log": b"done"}}, "lab:robot-2", run)[0] == 200
    assert gw.complete(call_id, {"result": {"ran": 4}}, "lab:robot-2", run)[0] == 409  # no second completion
    view = gw.wait(call_id, 1)[1]
    assert view["status"] == "done" and (tmp_path / "files" / view["files"]["log"]).read_bytes() == b"done"
    assert gw.calls[0]["completed_by"] == "lab:robot-2"


def test_connected_lab_can_reject_for_free(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    call_id = gw.submit("run_on_robot", {"protocol": "bad"})[1]["id"]
    gw.claim(1, "lab")
    gw.complete(call_id, {"rejected": "protocol refers to an unknown labware"}, run=gw.run_id)
    assert gw.wait(call_id, 1)[1]["status"] == "rejected" and gw.status()["used"] == 0


def test_restart_keeps_ledger_and_budget(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    gw.submit("measure", {"x": 1})
    ext = gw.submit("run_on_robot", {"protocol": "p"})[1]["id"]
    gw.claim(1, "lab")
    gw.complete(ext, {"ack": True}, run=gw.run_id)                             # the lab is measuring
    gw2 = A.Gateway(make_lab(), tmp_path)
    assert gw2.status()["used"] == 3 and len(gw2.calls) == 2
    assert gw2.run_id == gw.run_id
    assert gw2.complete(ext, {"result": {"ran": 1}}, run=gw.run_id)[0] == 200   # lab still answers
    assert gw2.finish("done")[0] == 200 and gw2.finish("again")[0] == 409
    assert A.Gateway(make_lab(), tmp_path).submit("measure", {"x": 1})[0] == 409
    ledger = json.loads((tmp_path / "ledger.json").read_text())
    assert ledger["used"] == 3 and ledger["answer"] == "done"


def test_wait_param_is_bounded():
    assert [A._wait_param(q) for q in ("wait=nan", "wait=abc", "wait=-5", "wait=999", "", "wait=3")] == \
        [0, 0, 0, A.WAIT_CHUNK, 0, 3]


def _serve(state, token="secret"):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    threading.Thread(target=A.serve, args=(make_lab(), port, state, token, "127.0.0.1"), daemon=True).start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            if A._request(f"{url}/health")[0] == 200:
                return url
        except OSError:
            threading.Event().wait(0.1)
    raise RuntimeError("gateway did not start")


def test_serve_needs_a_token_for_live_actions(tmp_path):
    with pytest.raises(SystemExit):
        A.serve(make_lab(), 0, tmp_path, None)


def test_http_round_trip_and_bad_requests(tmp_path):
    url = _serve(tmp_path)
    code, body = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "xy"}})
    assert code == 200 and body["status"] == "queued"
    assert A._request(f"{url}/lab/next?wait=1")[0] == 401
    nxt = A._request(f"{url}/lab/next?wait=1&by=bench", token="secret")[1]
    claimed = nxt["call"]
    A._request(f"{url}/lab/calls/{claimed['id']}", "POST", {"result": {"ran": 2}, "by": "bench", "run": nxt["run"]},
               token="secret")
    assert A._request(f"{url}/calls/{claimed['id']}?wait=1")[1]["result"] == {"ran": 2}
    assert A._request(f"{url}/calls", "POST", [1])[0] == 400
    assert A._request(f"{url}/calls", "POST", {"action": []})[0] == 400
    assert A._request(f"{url}/calls/1?wait=a=b")[0] == 200
    assert A._request(f"{url}/files/..%2fledger.json")[0] == 404


def test_lab_loop_stops_on_bad_or_missing_token(tmp_path):
    url = _serve(tmp_path)
    with pytest.raises(SystemExit):
        A._lab_loop(url, "secret-but-wrong", "bench", A._connect_handler(make_lab()))
    with pytest.raises(SystemExit):
        A._lab_loop(url, "", "bench", A._connect_handler(make_lab()))


def test_only_authenticated_bench_can_write_a_measurement(tmp_path):
    url = _serve(tmp_path)
    _, call = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "xy"}})
    _, claim = A._request(f"{url}/lab/next?by=bench", token="secret")
    endpoint = f"{url}/lab/calls/{call['id']}"
    payload = {"by": "bench", "run": claim["run"], "result": {"ran": 2}}
    for token in (None, "wrong-token"):
        assert A._request(endpoint, "POST", payload, token)[0] == 401
    assert A._request(f"{url}/calls/{call['id']}")[1]["status"] == "running"
    assert A._request(endpoint, "POST", payload, token="secret")[0] == 200
    assert A._request(f"{url}/calls/{call['id']}")[1]["result"] == {"ran": 2}


def test_connector_checks_local_limits_before_calling_driver():
    bench = A.Lab(budget=1)
    invoked = []

    @bench.action(limits={"x": (0, 10)})
    def measure(x: int) -> dict:
        invoked.append(x)
        return {"value": x}

    handle = A._connect_handler(bench)
    assert "rejected" in handle({"action": "measure", "args": {"x": 11}})
    assert "rejected" in handle({"action": "unknown", "args": {}})
    assert invoked == []
    assert handle({"action": "measure", "args": {"x": 10}})["result"] == {"value": 10}
    assert invoked == [10]


def test_call_args_from_set_and_files(tmp_path):
    proto = tmp_path / "p.py"
    proto.write_text("def run(ctx): pass")
    ns = type("NS", (), {"set": ["b=2", "c=text", f"code=@{proto}", "d=[1,2]"]})()
    assert A._call_args(ns) == {"b": 2, "c": "text", "code": "def run(ctx): pass", "d": [1, 2]}


def test_deliver_retries_until_the_gateway_has_the_result(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "SPOOL", tmp_path / "spool")
    gw_state = tmp_path / "state"
    url = _serve(gw_state)
    call_id = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "xyz"}})[1]["id"]
    nxt = A._request(f"{url}/lab/next?wait=1&by=bench", token="secret")[1]
    real, failures = A._request, iter([True, True, False])

    def flaky_request(*args, **kwargs):
        if args[1:2] == ("POST",) and next(failures, False):
            raise ConnectionResetError("network blip")
        return real(*args, **kwargs)

    monkeypatch.setattr(A, "_request", flaky_request)
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    A._deliver(url, "secret", tmp_path / "spool", nxt["run"], call_id, {"result": {"ran": 3}, "by": "bench"})
    assert real(f"{url}/calls/{call_id}")[1]["result"] == {"ran": 3}
    assert not list((tmp_path / "spool").glob("*.json"))


def test_slow_gateway_action_returns_queued_and_restart_frees_cut_off_calls(tmp_path, monkeypatch):
    lab = A.Lab(budget=2)
    gate = threading.Event()

    @lab.action(cost=1)
    def slow() -> dict:
        gate.wait(5)
        return {"ok": True}

    monkeypatch.setattr(A, "WAIT_CHUNK", 0.2)
    gw = A.Gateway(lab, tmp_path)
    view = gw.submit("slow", {})[1]
    assert view["status"] in A.OPEN and view["used"] == 1
    gw2 = A.Gateway(lab, tmp_path)                                   # restart while it runs
    assert gw2.calls[0]["status"] == "error" and gw2.status()["used"] == 0
    gate.set()


def test_failed_gateway_action_keeps_its_files_and_big_results_are_refused(tmp_path):
    lab = A.Lab(budget=3)

    @lab.action(cost=1)
    def crash() -> dict:
        lab.attach("run_log.txt", b"step 3 failed")
        raise A.Failed("tip collision")

    @lab.action(cost=1)
    def huge() -> dict:
        return {"steps": "x" * (A.MAX_RESULT + 1)}

    gw = A.Gateway(lab, tmp_path)
    assert "run_log.txt" in gw.submit("crash", {})[1]["files"]
    assert gw.submit("huge", {})[1]["status"] == "error"
    assert gw.submit("crash", {"nan": float("nan")})[0] == 400


def test_lab_cannot_complete_gateway_calls(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    gate_call = gw.submit("check", {"code": "def"})[1]["id"]
    assert gw.complete(gate_call, {"result": "forged"}, run=gw.run_id)[0] == 409


def test_waiting_lab_is_woken_by_a_new_call(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    got = []
    worker = threading.Thread(target=lambda: got.append(gw.claim(10, "lab")))
    worker.start()
    threading.Event().wait(0.2)
    started = A.time.monotonic()
    gw.submit("run_on_robot", {"protocol": "p"})
    worker.join(5)
    assert got and got[0]["id"] == 1 and A.time.monotonic() - started < 1


def test_choices_returns_and_validate(tmp_path):
    lab = A.Lab(budget=5)

    def on_grid(x: float, mode: str = "fast") -> None:
        if round(x * 20) != x * 20:
            raise A.Reject("x must be a multiple of 0.05")

    @lab.action(limits={"x": (0.0, 1.0), "mode": ["fast", "slow"]}, returns={"sigma": float}, validate=on_grid)
    def measure(x: float, mode: str = "fast") -> dict:
        return {"sigma": x}

    @lab.action(limits={"n": [1, 5]}, returns={"sigma": float}, live=True)
    def measure_live(n: int) -> dict:
        return {"sigma": 1.0}

    @lab.action(returns={"sigma": float})
    def broken() -> dict:
        return {"sigma": "high"}

    gw = A.Gateway(lab, tmp_path)
    assert gw.submit("measure_live", {"n": 3})[0] == 400                    # list = allowed values
    assert gw.submit("measure", {"x": 0.5, "mode": "medium"})[0] == 400
    assert gw.submit("measure", {"x": 0.33})[0] == 400                      # validate runs in the gateway
    assert gw.submit("measure", {"x": 0.35})[1]["result"] == {"sigma": 0.35}
    assert gw.submit("broken", {})[1]["status"] == "error"                  # bad result: lab's fault, free
    call_id = gw.submit("measure_live", {"n": 5})[1]["id"]
    assert gw.claim(1, "lab")["returns"] == {"sigma": "number"}
    assert gw.complete(call_id, {"result": 1.5}, run=gw.run_id)[0] == 400    # refused, call stays open
    assert gw.complete(call_id, {"result": {"sigma": 1.5}}, run=gw.run_id)[0] == 200
    ledger = json.loads((tmp_path / "ledger.json").read_text())
    assert [c["cost"] for c in ledger["calls"]] == [1, 0, 1] and ledger["used"] == 2


def test_bad_limits_fail_at_registration():
    lab = A.Lab(budget=1)

    def by_int(x: int) -> dict:
        return {}

    def by_str(s: str) -> dict:
        return {}

    with pytest.raises(TypeError, match="limit"):
        lab.action(limits={"x": 3})(by_int)
    with pytest.raises(TypeError, match="limit"):
        lab.action(limits={"s": ("a", "z")})(by_str)       # a range only makes sense for numbers


def test_state_of_another_lab_is_refused(tmp_path):
    A.Gateway(make_lab(), tmp_path).submit("measure", {"x": 1})
    with pytest.raises(SystemExit):
        A.Gateway(A.Lab(budget=3), tmp_path)


def test_ledger_tracks_executed_source_even_with_stale_bytecode(tmp_path):
    entry = tmp_path / "lab.py"
    source = (b"from aisle_lab import Lab\n"
              b"lab = Lab(2, inputs={'data': b'raw'})\n"
              b"@lab.action()\ndef measure():\n    return 1\n")
    entry.write_bytes(source)
    stamp = entry.stat().st_mtime_ns
    py_compile.compile(str(entry), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    changed = source.replace(b"return 1", b"return 2")
    entry.write_bytes(changed)
    os.utime(entry, ns=(stamp, stamp))  # Same size and mtime as the cached module.

    lab = A.load_lab(str(entry))
    gw = A.Gateway(lab, tmp_path)
    assert gw.submit("measure", {})[1]["result"] == 2
    ledger = (tmp_path / "ledger.json").read_text()
    assert json.loads(ledger)["lab_provenance"] == {
        "entrypoint_sha256": hashlib.sha256(changed).hexdigest(),
        "inputs_sha256": {"data": hashlib.sha256(b"raw").hexdigest()},
    }
    assert "raw" not in ledger and "data" not in json.dumps(lab.describe())


@pytest.mark.parametrize("legacy", [True, False])
def test_missing_or_inconsistent_provenance_preserves_the_ledger(tmp_path, legacy):
    A.Gateway(make_lab(), tmp_path)
    path = tmp_path / "ledger.json"
    saved = json.loads(path.read_text())
    if legacy:
        del saved["lab_provenance"]
    else:
        saved["lab_provenance"]["inputs_sha256"]["data"] = "0" * 64
    original = json.dumps(saved).encode()
    path.write_bytes(original)
    with pytest.raises(SystemExit, match="new --state"):
        A.Gateway(make_lab(), tmp_path)
    assert path.read_bytes() == original


def test_resolve_closes_a_stuck_call_by_hand(tmp_path):
    url = _serve(tmp_path)
    call_id = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "p"}})[1]["id"]
    A._request(f"{url}/lab/next?wait=1", token="secret")                     # claimed, then the lab dies
    code, _ = A._request(f"{url}/lab/calls/{call_id}", "POST", {"rejected": "robot offline", "resolve": True},
                         token="secret")
    view = A._request(f"{url}/calls/{call_id}")[1]
    assert code == 200 and view["status"] == "rejected" and view["reason"] == "robot offline" and view["used"] == 0


def test_bare_failed_and_reject_close_the_call(tmp_path):
    lab = A.Lab(budget=4)

    @lab.action(returns={"y": float})
    def boom(kind: str) -> dict:
        raise A.Failed() if kind == "failed" else A.Reject()

    gw = A.Gateway(lab, tmp_path)
    failed, rejected = gw.submit("boom", {"kind": "failed"})[1], gw.submit("boom", {"kind": "rejected"})[1]
    assert (failed["status"], failed["cost"], failed["reason"]) == ("failed", 1, "failed")
    assert (rejected["status"], rejected["cost"]) == ("rejected", 0) and gw.status()["used"] == 1


def test_resolve_wins_over_a_gateway_call_waiting_for_the_lock(tmp_path):
    lab = A.Lab(budget=3)
    gate = threading.Event()

    @lab.action()
    def slow() -> dict:
        gate.wait(5)
        return {"ok": True}

    gw = A.Gateway(lab, tmp_path)
    threading.Thread(target=gw.submit, args=("slow", {})).start()
    threading.Event().wait(0.2)                                              # call 1 holds the lock
    threading.Thread(target=gw.submit, args=("slow", {})).start()
    threading.Event().wait(0.2)                                              # call 2 waits for it
    assert gw.complete(2, {"requeue": True}, resolve=True)[0] == 409          # gateway calls are not requeued
    assert gw.complete(2, {"rejected": "cancelled"}, resolve=True)[0] == 200
    gate.set()
    assert gw.wait(1, 5)[1]["status"] == "done"
    threading.Event().wait(0.2)
    assert gw.calls[1]["status"] == "rejected" and gw.status()["used"] == 1


def test_agent_wait_outlasts_a_long_gateway_outage(monkeypatch, capsys):
    outage = iter([True] * 8)

    def request(url, *args, **kwargs):
        if next(outage, False):
            raise ConnectionRefusedError("gateway restarting")
        return 200, {"status": "done", "result": {"y": 1}}

    monkeypatch.setattr(A, "_request", request)
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    args = type("NS", (), {"cmd": "wait", "id": 1})()
    assert A._agent(args) == 0 and '"y": 1' in capsys.readouterr().out


def test_request_checks_never_crash_the_gateway(tmp_path):
    lab = A.Lab(budget=2)

    def broken_check(x: int) -> None:
        raise KeyError("oops")

    @lab.action(validate=broken_check)
    def measure(x: int) -> dict:
        return {}

    assert A.Gateway(lab, tmp_path).submit("measure", {"x": 1})[0] == 400


def test_bad_files_from_a_lab_are_a_400(tmp_path):
    url = _serve(tmp_path)
    call_id = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "p"}})[1]["id"]
    nxt = A._request(f"{url}/lab/next?wait=1&by=b", token="secret")[1]
    body = {"result": {"ran": 1}, "files": {"x": "not base64!"}, "run": nxt["run"], "by": "b"}
    assert A._request(f"{url}/lab/calls/{call_id}", "POST", body, token="secret")[0] == 400


def test_whole_numbers_for_float_parameters_are_recorded_as_floats(tmp_path):
    lab = A.Lab(budget=1)

    @lab.action()
    def heat(temperature_c: float, minutes: int) -> dict:
        return {"t": temperature_c}

    view = A.Gateway(lab, tmp_path).submit("heat", {"temperature_c": 60, "minutes": 5})[1]
    assert view["args"] == {"temperature_c": 60.0, "minutes": 5} and type(view["args"]["temperature_c"]) is float


def test_unacknowledged_claim_returns_to_the_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "ACK_TIMEOUT", 0.2)
    gw = A.Gateway(make_lab(), tmp_path)
    call_id = gw.submit("run_on_robot", {"protocol": "p"})[1]["id"]
    assert gw.claim(1, "ghost")["id"] == call_id                               # the poller is gone
    threading.Event().wait(0.3)
    assert gw.claim(1, "lab")["id"] == call_id                                 # handed to a live lab
    assert gw.complete(call_id, {"ack": True}, "ghost", gw.run_id)[0] == 409


def test_retried_submit_with_the_same_key_is_charged_once(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    first = gw.submit("measure", {"x": 1}, key="k1")[1]
    again = gw.submit("measure", {"x": 1}, key="k1")[1]
    assert first["id"] == again["id"] and gw.status()["used"] == 1 and len(gw.calls) == 1


def test_oversized_lab_result_is_kept_for_a_person(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "SPOOL", tmp_path / "spool")
    monkeypatch.setattr(A, "MAX_BODY", 1000)
    A._deliver("http://127.0.0.1:9", "t", tmp_path / "spool", "run1", 7, {"result": {"blob": "x" * 2000}})
    assert [p.name for p in (tmp_path / "spool").iterdir()] == ["run1-7.refused"]


def test_a_result_for_a_call_closed_meanwhile_is_kept_not_lost(tmp_path, monkeypatch):
    url = _serve(tmp_path / "state")
    call_id = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "p"}})[1]["id"]
    run = A._request(f"{url}/lab/next?wait=1&by=bench", token="secret")[1]["run"]
    A._request(f"{url}/lab/calls/{call_id}", "POST", {"ack": True, "by": "bench", "run": run}, token="secret")
    A._request(f"{url}/lab/calls/{call_id}", "POST", {"error": "gave up", "resolve": True}, token="secret")
    spool = tmp_path / "spool"
    A._deliver(url, "secret", spool, run, call_id, {"result": {"ran": 5}, "by": "bench"})   # measured anyway
    assert [p.suffix for p in spool.iterdir()] == [".refused"]


def test_resolving_a_gateway_call_as_failed_is_refused(tmp_path):
    lab = A.Lab(budget=2)
    gate = threading.Event()

    @lab.action()
    def slow() -> dict:
        gate.wait(5)
        return {}

    gw = A.Gateway(lab, tmp_path)
    threading.Thread(target=gw.submit, args=("slow", {})).start()
    threading.Thread(target=gw.submit, args=("slow", {})).start()
    threading.Event().wait(0.3)
    queued = next(c["id"] for c in gw.calls if c["status"] == "queued")
    assert gw.complete(queued, {"failed": "x"}, resolve=True)[0] == 409
    gate.set()


def test_huge_numbers_are_rejected_not_a_crash(tmp_path):
    lab = A.Lab(budget=1)

    @lab.action()
    def heat(t: float) -> dict:
        return {}

    assert A.Gateway(lab, tmp_path).submit("heat", {"t": 10 ** 400})[0] == 400


@pytest.mark.parametrize("stage", ["driver", "result", "attachments"])
def test_interrupted_handler_preserves_work(tmp_path, monkeypatch, stage):
    monkeypatch.setattr(A, "SPOOL", tmp_path / "spool")
    url = _serve(tmp_path / "state")
    call_id = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "p"}})[1]["id"]

    def stopped(call):
        raise KeyboardInterrupt

    def interrupted_input(prompt):
        if stage == "attachments":
            if prompt == "> ":
                return '{"ran": 1}'
            raise KeyboardInterrupt
        raise EOFError

    monkeypatch.setattr("builtins.input", interrupted_input)
    if stage == "attachments":
        A._lab_loop(url, "secret", "bench", A._operator)
        call = A._request(f"{url}/calls/{call_id}")[1]
        assert call["status"] == "done" and call["result"] == {"ran": 1}
        assert "attaching" in call["attachment_error"]
        return
    with pytest.raises(KeyboardInterrupt if stage == "driver" else EOFError):
        A._lab_loop(url, "secret", "bench", stopped if stage == "driver" else A._operator)
    assert A._request(f"{url}/calls/{call_id}")[1]["status"] == "running"
    held = A._request(f"{url}/lab/next?wait=0&by=bench&actions=none", token="secret")[1]["held"]
    assert held == [call_id]


def test_a_retried_delivery_that_already_arrived_is_accepted(tmp_path):
    url = _serve(tmp_path / "state")
    call_id = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "p"}})[1]["id"]
    run = A._request(f"{url}/lab/next?wait=1&by=bench", token="secret")[1]["run"]
    A._request(f"{url}/lab/calls/{call_id}", "POST", {"ack": True, "by": "bench", "run": run}, token="secret")
    A._deliver(url, "secret", tmp_path / "spool", run, call_id, {"result": {"ran": 1}, "by": "bench"})
    A._deliver(url, "secret", tmp_path / "spool", run, call_id, {"result": {"ran": 1}, "by": "bench"})  # reply lost
    assert not list((tmp_path / "spool").iterdir())


def test_resolve_can_enter_a_refused_measurement(tmp_path):
    url = _serve(tmp_path / "state")
    call_id = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "p"}})[1]["id"]
    body = {"result": {"ran": 7}, "by": "alice", "resolve": True}
    assert A._request(f"{url}/lab/calls/{call_id}", "POST", body, token="secret")[0] == 200
    view = A._request(f"{url}/calls/{call_id}")[1]
    assert view["status"] == "done" and view["result"] == {"ran": 7} and view["used"] == 2


def test_refused_requests_are_kept_in_the_ledger(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    gw.submit("measure", {"x": 500})                                            # out of range
    gw.submit("measure", {"x": float("nan")})
    gw.submit("nope", {})
    def reject_constant(name):
        raise ValueError(name)

    ledger = json.loads((tmp_path / "ledger.json").read_text(), parse_constant=reject_constant)  # strict JSON
    assert [r["action"] for r in ledger["refused"]] == ["measure", "measure", "nope"]
    assert ledger["calls"] == [] and ledger["used"] == 0
    assert isinstance(ledger["refused"][1]["args"], str)


def test_call_saves_attached_files_for_the_agent(tmp_path, monkeypatch, capsys):
    url = _serve(tmp_path / "state")
    monkeypatch.setenv("AISLE_LAB_URL", url)
    monkeypatch.setenv("AISLE_FILES_DIR", str(tmp_path / "out"))
    args = type("NS", (), {"cmd": "call", "action": "measure", "set": ["x=3"], "reasoning": "", "no_wait": False})()
    assert A._agent(args) == 0
    saved = json.loads(capsys.readouterr().out)["saved_files"]
    assert Path(saved["trace.txt"]).read_text() == "x=3"


def test_oversized_attachment_does_not_block_a_live_result(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "MAX_BODY", 1000)
    state = tmp_path / "state"
    url = _serve(state)
    call_id = A._request(f"{url}/calls", "POST", {"action": "run_on_robot", "args": {"protocol": "p"}})[1]["id"]
    run = A._request(f"{url}/lab/next?by=bench", token="secret")[1]["run"]
    assert A._request(f"{url}/lab/calls/{call_id}", "POST", {"ack": True, "by": "bench", "run": run}, "secret")[0] == 200
    attachment = base64.b64encode(b"x" * 2000).decode()
    spool = tmp_path / "spool"
    A._deliver(url, "secret", spool, run, call_id,
               {"result": {"ran": 1}, "files": {"trace.txt": attachment}, "by": "bench"})

    call = A._request(f"{url}/calls/{call_id}")[1]
    assert call["status"] == "done" and call["used"] == 2 and call["pending"] == []
    assert call["result"] == {"ran": 1} and call["files"] == {}
    assert "upload limit" in call["attachment_error"]
    ledger_call, = json.loads((state / "ledger.json").read_text())["calls"]
    assert ledger_call["attachment_error"] == call["attachment_error"]
    backed_up, = spool.iterdir()
    assert backed_up.suffix == ".oversize"
    assert json.loads(backed_up.read_text())["files"] == {"trace.txt": attachment}


def test_finish_waits_for_pending_calls_and_conflicting_retries_keep_the_result(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    call_id = gw.submit("run_on_robot", {"protocol": "p"})[1]["id"]
    assert gw.finish("answer")[0] == 409
    assert gw.claim(0, "bench")["id"] == call_id
    assert gw.finish("answer")[0] == 409
    result = {"result": {"ran": 1}, "files": {"trace.csv": b"original"}}
    assert gw.complete(call_id, result, by="bench", run=gw.run_id)[0] == 200
    assert gw.finish("answer")[0] == 200
    assert gw.claim(0, "bench") is None
    assert gw.complete(call_id, result, by="bench", run=gw.run_id)[0] == 200
    changed = {**result, "files": {"trace.csv": b"replacement"}}
    assert gw.complete(call_id, changed, by="bench", run=gw.run_id)[0] == 409
    assert next(gw.files.iterdir()).read_bytes() == b"original"


def test_a_retry_from_another_run_is_refused(tmp_path):
    gw = A.Gateway(make_lab(), tmp_path)
    call_id = gw.submit("run_on_robot", {"protocol": "p"})[1]["id"]
    gw.claim(0, "bench")
    assert gw.complete(call_id, {"result": {"ran": 1}}, by="bench", run=gw.run_id)[0] == 200
    assert gw.complete(call_id, {"result": {"ran": 1}}, by="bench", run="old-run")[0] == 409
    assert gw.complete(call_id, {"ack": True}, by="bench", run=gw.run_id)[0] == 409


def test_end_of_input_finishes_the_attachment_list(monkeypatch):
    answers = iter(['{"ran": 1}'])

    def read(prompt):
        try:
            return next(answers)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", read)
    call = {"id": 1, "action": "run", "submitted_at": "", "doc": "", "args": {}, "reasoning": "", "returns": {"ran": "integer"}}
    assert A._operator(call) == {"result": {"ran": 1}, "files": {}}


def test_a_ledger_without_a_recorded_runtime_keeps_it_unknown(tmp_path):
    A.Gateway(make_lab(), tmp_path)
    ledger = json.loads((tmp_path / "ledger.json").read_text())
    del ledger["runtime_sha256"]
    (tmp_path / "ledger.json").write_text(json.dumps(ledger))
    A.Gateway(make_lab(), tmp_path)
    assert json.loads((tmp_path / "ledger.json").read_text())["runtime_sha256"] is None


def test_a_ledger_from_another_runtime_is_not_resumed(tmp_path):
    A.Gateway(make_lab(), tmp_path)
    ledger = json.loads((tmp_path / "ledger.json").read_text())
    ledger["runtime_sha256"] = "0" * 64
    (tmp_path / "ledger.json").write_text(json.dumps(ledger))
    with pytest.raises(SystemExit, match="different runtime"):
        A.Gateway(make_lab(), tmp_path)


@pytest.mark.parametrize("budget, cost", [(-1, 1), (3, -1), (3, 1.5)])
def test_budget_and_costs_are_nonnegative_integers(budget, cost):
    with pytest.raises(TypeError):
        lab = A.Lab(budget)

        @lab.action(cost=cost)
        def measure(x: int) -> dict:
            return {}
