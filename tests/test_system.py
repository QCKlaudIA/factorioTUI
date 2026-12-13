import time

import pytest

from factoriotui import system
from factoriotui.system import CommandError, OperationLocked


def test_run_error_has_exit_code_and_stderr():
    with pytest.raises(CommandError) as e:
        system.run(["sh", "-c", "echo oops >&2; exit 3"])
    assert "oops" in str(e.value) and "3" in str(e.value)


def test_run_ok_and_unchecked():
    assert system.run(["echo", "hi"]).stdout == "hi\n"
    assert system.run(["sh", "-c", "exit 4"], check=False).returncode == 4


def test_missing_command():
    with pytest.raises(CommandError, match="not found"):
        system.run(["definitely-not-a-command-xyz"])
    assert system.call(["definitely-not-a-command-xyz"]) == 127


def test_call_returns_code_and_timeout():
    assert system.call(["sh", "-c", "exit 5"]) == 5
    assert system.call(["sleep", "5"], timeout=0.2) == 124


def test_stream_yields_lines_then_raises_on_failure():
    got = []
    with pytest.raises(CommandError, match="failed"):
        for line in system.stream(["sh", "-c", "echo a; echo b; exit 2"]):
            got.append(line)
    assert got == ["a", "b"]
    assert list(system.stream(["sh", "-c", "echo x; echo y 1>&2"])) == ["x", "y"]


def test_stream_close_terminates_process():
    gen = system.stream(["sh", "-c", "echo a; sleep 30"])
    assert next(gen) == "a"
    start = time.monotonic()
    gen.close()
    assert time.monotonic() - start < 10


def test_audit_single_line_per_event(env):
    system.audit("jay", "start", "x\ny")
    system.audit("bob", "stop")
    lines = system.read_audit_tail(10)
    assert len(lines) == 2 and lines[0].endswith("jay start x y") and lines[1].endswith("bob stop")
    assert system.read_audit_tail(1) == lines[-1:]


def test_audit_tail_missing_file(env):
    assert system.read_audit_tail() == []


def test_lock_blocks_second_session(env):
    assert system.lock_holder() is None
    with system.operation_lock("jay", "update"):
        assert "jay is running update" in system.lock_holder()
        with pytest.raises(OperationLocked, match="jay"):
            with system.operation_lock("bob", "stop"):
                pytest.fail("must not get the lock")
    assert system.lock_holder() is None
    with system.operation_lock("bob", "stop"):          # free again
        pass


def test_lock_released_on_exception(env):
    with pytest.raises(RuntimeError):
        with system.operation_lock("jay", "x"):
            raise RuntimeError("boom")
    assert system.lock_holder() is None
