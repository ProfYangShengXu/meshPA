"""CU-11: the executor is told which ticket it is working on.

Three facts travel at hand-off time and nothing else changes:

* ``XYS_TICKET_ID`` -- read out of the dispatch key the loop already puts on the
  ``WorkRef``, never guessed;
* ``XYS_PROFILE`` -- only when a frozen lease was granted, so a deployment that
  has no profile runtime gets no name at all;
* ``<workspace>/.xys-handoff.json`` -- the anchor the middle layer scans to
  attach an artifact to a ticket.
"""

from __future__ import annotations

import json
import sys
import time
from types import SimpleNamespace

import pytest

from xys_superagent.adapters.exec_cli import (
    CliExecutor,
    ExecutorUnavailable,
    ticket_id_from_dispatch_key,
)
from xys_superagent.core.ticket import Mandate
from xys_superagent.core.types import Message, WorkRef

#: Print every XYS_* the child can see as one JSON line.
DUMP_ENV = (
    "import json, os;"
    "print(json.dumps({k: v for k, v in os.environ.items() if k.startswith('XYS_')}))"
)

TICKET = "a1b2c3d4e5"


def _wait_for_exit(executor, handle: str, timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        delivery = executor.deliver(handle, Message(intent="probe"))
        if delivery.report is not None and delivery.report.status != "progress":
            return delivery
        time.sleep(0.02)
    raise AssertionError("process did not finish in time")


def _work(*, workspace: str = "demo", dispatch_key: str = f"{TICKET}:r1") -> WorkRef:
    return WorkRef(
        workspace=workspace,
        scope_paths=("src",),
        summary="echo",
        dispatch_key=dispatch_key,
    )


def _mandate() -> Mandate:
    return Mandate(scope_paths=("src",))


def _lease(profile_id: str = "coding"):
    """The only part of a lease the CLI adapter reads is the frozen profile id."""

    return SimpleNamespace(profile=SimpleNamespace(profile_id=profile_id))


def _env_of(executor, work: WorkRef, *, lease=None) -> dict[str, str]:
    if lease is not None:
        handle = executor.hand_off_session(_mandate(), work, lease)
    else:
        handle = executor.hand_off(_mandate(), work)
    delivery = _wait_for_exit(executor, handle)
    assert delivery.report is not None
    return json.loads(delivery.report.summary)


# -- the dispatch key is where the id already lives -------------------------


def test_dispatch_key_yields_the_ticket_id_and_never_a_guess():
    assert ticket_id_from_dispatch_key(f"{TICKET}:r1") == TICKET
    assert ticket_id_from_dispatch_key(f"{TICKET}:r12") == TICKET
    # Not the loop's shape: a caller's own dedup id is not a ticket id.
    assert ticket_id_from_dispatch_key("fix parser crash") == ""
    assert ticket_id_from_dispatch_key("") == ""
    assert ticket_id_from_dispatch_key(f"{TICKET}:r0") == ""


# -- a) the id reaches the child -------------------------------------------


def test_ticket_id_reaches_the_child_environment(tmp_path):
    executor = CliExecutor([sys.executable, "-c", DUMP_ENV], cwd=str(tmp_path))
    try:
        env = _env_of(executor, _work())
    finally:
        executor.close()
    assert env["XYS_TICKET_ID"] == TICKET
    # The names that were already there keep their meaning.
    assert env["XYS_WORKSPACE"] == "demo"
    assert env["XYS_BRANCH"] == ""
    assert env["XYS_SCOPE"] == "src"
    assert env["XYS_MAX_ROUNDS"] == "3"
    assert env["XYS_SUMMARY"] == "echo"


# -- b) no lease, no profile; no ticket, no id -----------------------------


def test_without_a_lease_there_is_no_profile_variable(tmp_path):
    executor = CliExecutor([sys.executable, "-c", DUMP_ENV], cwd=str(tmp_path))
    try:
        env = _env_of(executor, _work())
    finally:
        executor.close()
    assert "XYS_PROFILE" not in env


def test_a_lease_puts_the_profile_in_the_environment(tmp_path):
    executor = CliExecutor([sys.executable, "-c", DUMP_ENV], cwd=str(tmp_path))
    try:
        env = _env_of(executor, _work(), lease=_lease("review"))
    finally:
        executor.close()
    assert env["XYS_PROFILE"] == "review"
    assert env["XYS_TICKET_ID"] == TICKET


def test_a_work_ref_without_a_ticket_id_injects_nothing(tmp_path):
    executor = CliExecutor([sys.executable, "-c", DUMP_ENV], cwd=str(tmp_path))
    try:
        env = _env_of(executor, _work(dispatch_key=""))
    finally:
        executor.close()
    assert "XYS_TICKET_ID" not in env
    assert not (tmp_path / ".xys-handoff.json").exists()


# -- c) the anchor file ----------------------------------------------------


def test_handoff_file_is_written_with_the_four_keys(tmp_path):
    executor = CliExecutor([sys.executable, "-c", "pass"], cwd=str(tmp_path))
    try:
        handle = executor.hand_off_session(
            _mandate(), _work(workspace=str(tmp_path)), _lease()
        )
        _wait_for_exit(executor, handle)
    finally:
        executor.close()
    payload = json.loads((tmp_path / ".xys-handoff.json").read_text(encoding="utf-8"))
    assert set(payload) == {"ticket_id", "profile", "workspace", "started_at"}
    assert payload["ticket_id"] == TICKET
    assert payload["profile"] == "coding"
    assert payload["workspace"] == str(tmp_path)
    assert isinstance(payload["started_at"], (int, float))
    assert payload["started_at"] > 0


def test_handoff_file_records_an_empty_profile_rather_than_a_default(tmp_path):
    executor = CliExecutor([sys.executable, "-c", "pass"], cwd=str(tmp_path))
    try:
        handle = executor.hand_off(_mandate(), _work(workspace=str(tmp_path)))
        _wait_for_exit(executor, handle)
    finally:
        executor.close()
    payload = json.loads((tmp_path / ".xys-handoff.json").read_text(encoding="utf-8"))
    assert payload["profile"] == ""
    assert payload["ticket_id"] == TICKET


def test_a_second_hand_off_appends_instead_of_overwriting(tmp_path):
    executor = CliExecutor([sys.executable, "-c", "pass"], cwd=str(tmp_path))
    try:
        for _ in range(2):
            handle = executor.hand_off(_mandate(), _work(workspace=str(tmp_path)))
            _wait_for_exit(executor, handle)
    finally:
        executor.close()
    first = json.loads((tmp_path / ".xys-handoff.json").read_text(encoding="utf-8"))
    second = json.loads(
        (tmp_path / ".xys-handoff.1.json").read_text(encoding="utf-8")
    )
    assert first["ticket_id"] == second["ticket_id"] == TICKET
    assert first["started_at"] <= second["started_at"]


def test_a_workspace_that_is_not_a_directory_gets_no_anchor(tmp_path):
    executor = CliExecutor([sys.executable, "-c", "pass"], cwd=str(tmp_path))
    try:
        handle = executor.hand_off(_mandate(), _work(workspace="demo"))  # not on disk
        _wait_for_exit(executor, handle)
    finally:
        executor.close()
    assert not (tmp_path / "demo").exists()


def test_a_command_that_never_starts_leaves_no_anchor(tmp_path):
    executor = CliExecutor(["definitely-not-a-real-binary-xyz"], cwd=str(tmp_path))
    try:
        with pytest.raises(ExecutorUnavailable):
            executor.hand_off(_mandate(), _work(workspace=str(tmp_path)))
    finally:
        executor.close()
    assert not (tmp_path / ".xys-handoff.json").exists()


# -- the adapter below keeps its own behaviour -----------------------------


def test_pi_executor_inherits_the_injection(tmp_path):
    from xys_superagent.adapters.exec_pi import PiExecutor

    executor = PiExecutor([sys.executable, "-c", DUMP_ENV], mode="text", cwd=str(tmp_path))
    try:
        handle = executor.hand_off_session(
            _mandate(), _work(workspace=str(tmp_path)), _lease("coding")
        )
        delivery = _wait_for_exit(executor, handle)
    finally:
        executor.close()
    assert delivery.report is not None
    env = json.loads(delivery.report.summary.splitlines()[-1])
    assert env["XYS_TICKET_ID"] == TICKET
    assert env["XYS_PROFILE"] == "coding"
    assert (tmp_path / ".xys-handoff.json").is_file()
