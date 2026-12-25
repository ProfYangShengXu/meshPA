"""C9: capability declaration + admission.

The capability table is the single source of truth.  A ticket may declare
``needs``; admission refuses any need the designated executor cannot use, and
says which id is missing.  The evidence rule is enforced by the check script
(and again at startup), not by review.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from xys_superagent.adapters.capabilities_toml import (
    DEFAULT_CAPABILITIES_PATH,
    load_capabilities,
)
from xys_superagent.app.loop import Loop
from xys_superagent.core.admit import admit
from xys_superagent.core.capabilities import CapabilityTable
from xys_superagent.core.ticket import Ticket
from xys_superagent.core.types import DECISION_ADMIT, DECISION_REJECT, Policy

from conftest import (
    ROOT,
    FakeExecutor,
    ScriptedSource,
    make_app,
    make_event,
    ticket_fixture,
)


@pytest.fixture(scope="module")
def table() -> CapabilityTable:
    return load_capabilities(DEFAULT_CAPABILITIES_PATH)


def _policy(**overrides) -> Policy:
    base = dict(
        allowed_people=frozenset({"alice"}),
        allowed_bots=frozenset({"ci-bot"}),
        max_rounds=3,
    )
    base.update(overrides)
    return Policy(**base)


# -- the table itself ------------------------------------------------------


def test_c9_table_entries_all_carry_evidence(table):
    assert "repo.edit-tests" in table
    assert "phone.ui.send" in table
    for capability in table.capabilities:
        assert capability.evidence.strip(), f"{capability.id} has no evidence"
        assert capability.cost in {"low", "medium", "high"}


def test_c9_one_new_entry_needs_no_code_change(tmp_path):
    """A new capability is one entry in the table, nothing else."""

    copied = tmp_path / "capabilities.toml"
    copied.write_text(
        DEFAULT_CAPABILITIES_PATH.read_text(encoding="utf-8")
        + '\n[[capability]]\n'
        'id = "docs.render"\n'
        'name = "render docs"\n'
        'when = "a document must be produced from source"\n'
        'inputs = ["source_path"]\n'
        'outputs = ["document"]\n'
        'provider = "pkg:docs"\n'
        'cost = "low"\n'
        'evidence = "rendered file exists and opens"\n',
        encoding="utf-8",
    )
    extended = load_capabilities(copied)
    assert "docs.render" in extended
    assert extended.get("docs.render").provider == "pkg:docs"


def test_c9_check_script_accepts_the_real_table():
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_capabilities.py")],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "all with evidence" in completed.stdout


def test_c9_check_script_rejects_an_entry_without_evidence(tmp_path):
    bad = tmp_path / "capabilities.toml"
    bad.write_text(
        '[[capability]]\n'
        'id = "no.evidence"\n'
        'name = "unverifiable"\n'
        'when = "never"\n'
        'inputs = ["a"]\n'
        'outputs = ["b"]\n'
        'provider = "pkg:none"\n'
        'cost = "low"\n',
        encoding="utf-8",
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "check_capabilities.py"),
            "--path",
            str(bad),
        ],
        capture_output=True,
        text=True,
    )
    assert completed.returncode != 0
    assert "no.evidence" in completed.stdout
    assert "evidence" in completed.stdout.lower()


# -- the ticket field -------------------------------------------------------


def test_c9_ticket_needs_default_to_empty_and_roundtrip():
    default = ticket_fixture()
    assert default.needs == ()
    assert default.to_dict()["needs"] == []
    assert Ticket.from_dict(default.to_dict()).needs == ()

    ticket = ticket_fixture(needs=("repo.edit-tests",), executor="dsh")
    payload = ticket.to_dict()
    assert payload["needs"] == ["repo.edit-tests"]
    assert payload["executor"] == "dsh"
    restored = Ticket.from_dict(payload)
    assert restored.needs == ("repo.edit-tests",)
    assert restored.executor == "dsh"


# -- admission --------------------------------------------------------------


def test_c9_admit_rejects_an_unknown_capability_and_names_it(table):
    decision = admit(
        make_event(needs=("ghost.capability",), executor="dsh"),
        _policy(can_use={"dsh": frozenset()}, default_executor="dsh"),
        table,
    )
    assert decision.kind == DECISION_REJECT
    assert "ghost.capability" in decision.reason
    assert decision.missing == ("ghost.capability",)


def test_c9_admit_rejects_a_need_outside_the_executor_can_use(table):
    decision = admit(
        make_event(needs=("repo.edit-tests", "phone.ui.send"), executor="dsh"),
        _policy(can_use={"dsh": frozenset({"repo.edit-tests"})}),
        table,
    )
    assert decision.kind == DECISION_REJECT
    assert "phone.ui.send" in decision.reason
    assert "repo.edit-tests" not in decision.missing
    assert decision.missing == ("phone.ui.send",)


def test_c9_admit_allows_granted_needs(table):
    decision = admit(
        make_event(needs=("repo.edit-tests",), executor="dsh"),
        _policy(can_use={"dsh": frozenset({"repo.edit-tests"})}),
        table,
    )
    assert decision.kind == DECISION_ADMIT


def test_c9_loop_records_and_returns_the_missing_id(store, table):
    event = make_event("e1", needs=("ghost.capability",), executor="dsh")
    source = ScriptedSource([event])
    loop = Loop(make_app(store, {"s": source}, FakeExecutor(), capabilities=table))

    stats = loop.pass_once()

    assert stats.rejected == 1
    assert store.count_tickets() == 0
    rejections = [
        item
        for record in store.since(None)
        for item in record.payload.get("rejections", ()) or ()
    ]
    assert rejections[-1]["missing"] == ["ghost.capability"]
    assert "ghost.capability" in source.replies[0][1]
