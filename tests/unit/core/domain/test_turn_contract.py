from typing import cast

import pytest

from taskmill_client.core.domain.harness import ClientGate, GateRefusal, TurnContract


def test_turn_contract_should_default_to_empty_gate_refusals_and_retry_fallback() -> None:
    # Setup
    contract = TurnContract()

    # Execute & Assert
    assert contract.gate_refusals == {}
    assert contract.refusal_for(ClientGate.PR_GREEN) is GateRefusal.RETRY
    assert contract.refusal_for(None) is GateRefusal.RETRY


def test_refusal_for_should_return_override_when_mapped_and_fallback_otherwise() -> None:
    # Setup
    contract = TurnContract(
        on_refusal=GateRefusal.RETRY,
        gate_refusals={ClientGate.PR_GREEN: GateRefusal.SEND_BACK},
    )

    # Execute & Assert
    assert contract.refusal_for(ClientGate.PR_GREEN) is GateRefusal.SEND_BACK
    assert contract.refusal_for(ClientGate.PR_ROLE_APPROVED) is GateRefusal.RETRY
    assert contract.refusal_for(None) is GateRefusal.RETRY


def test_turn_contract_should_isolate_and_freeze_gate_refusals() -> None:
    # Setup
    source: dict[ClientGate, GateRefusal] = {ClientGate.PR_GREEN: GateRefusal.SEND_BACK}
    contract = TurnContract(gate_refusals=source)

    # Execute
    source[ClientGate.PR_ROLE_APPROVED] = GateRefusal.SEND_BACK
    source[ClientGate.PR_GREEN] = GateRefusal.RETRY

    # Assert
    assert dict(contract.gate_refusals) == {ClientGate.PR_GREEN: GateRefusal.SEND_BACK}
    mutable_view = cast(dict[ClientGate, GateRefusal], contract.gate_refusals)
    with pytest.raises(TypeError):
        mutable_view[ClientGate.PR_SET] = GateRefusal.SEND_BACK
