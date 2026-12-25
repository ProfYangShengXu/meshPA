"""C20: guard the narrow waist around the bridge and the MCP call.

§13 of the review says the superagent owns the task graph and the scheduler
decisions, while contactor keeps a narrow, stable execution interface: it
"接收一次明确执行请求，报告受理与结果" and must not be asked to understand the
graph.  §18 pushes capability lookup down to the execution session: the MCP
gateway's ``call`` receives the capability's declared inputs, not the
scheduler's ticket identity.

So two things may cross the waist and nothing else:

* the bridge payload: work-shaped keys only (``taskId``/``text``/``agent``/
  ``scope``/``mode``/``reason``/``ticketId``).  ``ticketId`` is the
  2026-12-21 gate's legal work key: contactor now requires it on
  ``message/send`` so a task is attributable to its ticket.  ``messageId`` and
  ``metadata`` are the frozen bridge dialect's protocol envelope — the
  idempotency key and the cancel-reason container — kept by §13's
  "现有 message/send、tasks/get、tasks/answer、tasks/cancel 先保留"; they are
  named here so a *new* key still fails.
* the MCP call arguments: the capability table's ``inputs`` for an ``mcp:``
  provider.  It is read statically from TOML; no gateway is started.

The bridge assertions drive the real adapter against the existing fake server
(``tests/test_exec_contactor.py::_serve``) and inspect exactly what the adapter
put on the wire.
"""

from __future__ import annotations

import re

from xys_superagent.adapters.capabilities_toml import (
    DEFAULT_CAPABILITIES_PATH,
    load_capabilities,
)
from xys_superagent.adapters.exec_contactor import ContactorExecutor
from xys_superagent.core.ticket import Mandate
from xys_superagent.core.types import Message

#: The existing fake bridge and its helpers, imported rather than re-created.
#: ``bridge`` is the fixture defined in test_exec_contactor, which starts
#: ``_serve()`` and shuts it down; importing the fixture reuses it verbatim.
from test_exec_contactor import _endpoint, _work, bridge  # noqa: F401

#: §13's narrow request: what a work dispatch is allowed to carry.
NARROW_PAYLOAD_KEYS = frozenset(
    {"taskId", "text", "agent", "scope", "mode", "reason", "ticketId"}
)

#: The frozen flat-bridge dialect (§13 keeps the four existing operations).
#: These are protocol plumbing, not scheduler concepts, and each one is named
#: explicitly so that adding another envelope key is a deliberate edit here.
BRIDGE_PROTOCOL_KEYS = frozenset({"messageId", "metadata"})

#: Vocabulary that belongs to the scheduler above the waist.  ``ticketId`` is
#: the one explicit exception: the 2026-12-21 gate made it a legal work key.
UPPER_LAYER = re.compile(r"(ticket(?!Id\b)|node|profile|binding|graph)", re.IGNORECASE)

#: Names that carry a task/ticket identity into an MCP call.
TASK_IDENTITY = re.compile(r"^(task|ticket)[_-]?id$", re.IGNORECASE)


def _drive_every_bridge_operation(bridge) -> list[dict]:
    """Exercise hand-off, answer, probe and cancel; return the params sent."""

    executor = ContactorExecutor(endpoint=_endpoint(bridge), agent="dsh")
    handle = executor.hand_off(Mandate(scope_paths=("src/parser",)), _work("t123:r1"))
    executor.deliver(handle, Message(text="also fix the lexer"))
    executor.deliver(handle, Message(intent="probe"))
    executor.stop(handle, "cancelled by a person")

    return [params for _method, params in bridge.state.calls]  # type: ignore[attr-defined]


def _keys_recursive(value) -> set[str]:
    """Every key at any depth, so a leak cannot hide inside an envelope object."""

    if isinstance(value, dict):
        keys = set(value)
        for item in value.values():
            keys |= _keys_recursive(item)
        return keys
    if isinstance(value, (list, tuple)):
        keys: set[str] = set()
        for item in value:
            keys |= _keys_recursive(item)
        return keys
    return set()


def test_c20_bridge_payload_keys_stay_on_the_narrow_waist(bridge):
    payloads = _drive_every_bridge_operation(bridge)
    keys: set[str] = set()
    for params in payloads:
        keys.update(params)
    assert keys, "the fake bridge recorded no call; the test is not observing the wire"

    assert "ticketId" in keys, "the 2026-12-21 gate key must reach the bridge"
    unexpected = keys - NARROW_PAYLOAD_KEYS - BRIDGE_PROTOCOL_KEYS
    assert not unexpected, (
        "a key outside the narrow waist reached the bridge: "
        f"{sorted(unexpected)}; allowed work keys {sorted(NARROW_PAYLOAD_KEYS)} "
        f"plus the frozen protocol envelope {sorted(BRIDGE_PROTOCOL_KEYS)}"
    )


def test_c20_bridge_payload_never_names_upper_layer_concepts(bridge):
    keys: set[str] = set()
    for params in _drive_every_bridge_operation(bridge):
        keys |= _keys_recursive(params)
    leaked = sorted(key for key in keys if UPPER_LAYER.search(key))
    assert not leaked, (
        "the bridge payload leaked scheduler vocabulary "
        f"({leaked}); §13 keeps the DAG, tickets and bindings above the waist"
    )


def test_c20_mcp_call_arguments_carry_no_task_identity():
    """Static parse of the only MCP call surface this repo declares.

    ``provider = "mcp:<tool>"`` means the gateway's ``call`` is invoked with
    the entry's ``inputs`` as its arguments.  Reading the table is a static
    parse; no MCP service is started.
    """

    table = load_capabilities(DEFAULT_CAPABILITIES_PATH)
    mcp_capabilities = [
        capability for capability in table.capabilities if capability.provider.startswith("mcp:")
    ]
    assert mcp_capabilities, "no mcp: capability is declared; there is nothing to guard"

    for capability in mcp_capabilities:
        leaked = [name for name in capability.inputs if TASK_IDENTITY.match(name)]
        assert not leaked, (
            f"MCP call for {capability.id!r} takes task identity {leaked}; "
            "the gateway resolves capabilities, it does not schedule tickets"
        )
