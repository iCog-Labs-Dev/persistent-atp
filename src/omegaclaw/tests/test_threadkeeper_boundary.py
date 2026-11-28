"""An undefined external transport cannot acquire dispatch or admission authority."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mathproof.dispatch import result_to_proposal
from omegaclaw.contracts import ContractError, validate_request


def test_undefined_threadkeeper_transport_cannot_enter_the_receiver_operation_contract():
    with pytest.raises(ContractError, match='unknown operation'):
        validate_request({'schema_version': 1, 'request_id': 'external-dispatch', 'workspace': 'reference',
            'operation': 'threadkeeper-dispatch', 'arguments': {'proof': 'p'}})


def test_transport_worker_label_cannot_substitute_for_a_trusted_proposal_builder():
    view = Mock()
    with pytest.raises(ValueError, match='explicit proposal builder'):
        result_to_proposal({'status': 'verified'}, SimpleNamespace(worker_class='threadkeeper'), view)
    assert not view.mock_calls
