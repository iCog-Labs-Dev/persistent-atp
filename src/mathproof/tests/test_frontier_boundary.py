"""Until a native checkpoint contract exists, restart must not claim frontier resume."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from mathproof.maths_ai_http import MathsAIAPIError
from mathproof.tests.test_maths_ai_http import setup_adapter, proved


def test_selected_provider_cannot_advertise_unimplemented_frontier_restoration():
    client, request, _, _, _, call, _ = setup_adapter('source')
    def unsupported(method, path, *args, **kwargs):
        value = call(method, path, *args, **kwargs)
        if path == '/formal-capabilities': value['frontier_resume'] = True
        return value
    with patch.object(client, '_call', side_effect=unsupported), pytest.raises(MathsAIAPIError, match='frontier_resume|lifecycle contract'):
        client._prepare(request)


def test_frontier_retry_cannot_replenish_the_original_allowance():
    client, request, _, _, _ = proved('source')
    increased = {**request['budget'], 'max_steps': request['budget']['max_steps'] + 1}
    with patch.object(client, '_call') as remote, pytest.raises(MathsAIAPIError, match='replenish'):
        client.formal_search_resume(request['run_id'], increased)
    remote.assert_not_called()


def test_saved_binding_does_not_claim_backend_frontier_resume():
    client, request, result, _, _ = proved('source')
    assert result['provider']['frontier_resume'] is False
    saved = deepcopy(client.binding(request['run_id']))
    with patch.object(client, '_call') as remote:
        restored = client.restore(saved, refresh=False)
    remote.assert_not_called()
    assert restored['provider']['frontier_resume'] is False
    assert 'checkpoint' not in restored
