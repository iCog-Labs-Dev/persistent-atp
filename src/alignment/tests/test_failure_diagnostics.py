"""Distinct failures remain ambiguous and never expose request credentials."""
import io
import urllib.error
from unittest.mock import patch

import pytest

from alignment.llm_client import MockLLMClient
from alignment.models import AlignmentReviewRequest
from alignment.reviewer import LLMAlignmentReviewer
from shared.llm_client import HTTPLLMClient, LLMRequestError

REQUEST = AlignmentReviewRequest('p', 'p/c-1', 'p/fd-1', 'True', 'theorem t : True')
REVIEW = {'verdict': 'aligned', 'relation': 'exact', 'quantifier_correspondence': 'none',
    'domain_correspondence': 'Prop', 'selected_definitions_match': True, 'implication_to_target_explicit': True,
    'universe_assumptions': [], 'typeclass_assumptions': [], 'classical_assumptions': [],
    'constructive_assumptions': [], 'reasoning': 'Same proposition.'}


@pytest.mark.parametrize('reply,category', [('not JSON', 'invalid-json'), ({'verdict': 'aligned'}, 'incomplete-criteria'),
    (REVIEW | {'verdict': 'ambiguous'}, 'semantic-review')])
def test_distinct_received_diagnostics(reply, category):
    result = LLMAlignmentReviewer(MockLLMClient(responses=[reply]), strict=True).review(REQUEST)
    assert result.diagnostic['category'] == category
    assert result.diagnostic['delivery'] == 'received'
    assert result.verdict.value != 'aligned' or result.lifecycle.value != 'reviewed'
    assert result.diagnostic['retryable'] is (category != 'semantic-review')


@pytest.mark.parametrize('status,category,delivery,retryable', [(429, 'http-rejected', 'rejected', True),
    (401, 'http-rejected', 'rejected', False), (503, 'transport-uncertain', 'uncertain', False)])
def test_http_error_diagnostics_exclude_credentials_and_response_bodies(status, category, delivery, retryable):
    secret = 'secret-api-token'
    client = HTTPLLMClient(api_key=secret, endpoint_url='https://example.invalid/?key=' + secret)
    error = urllib.error.HTTPError(client.endpoint_url, status, secret, {}, io.BytesIO(secret.encode()))
    with patch('urllib.request.urlopen', side_effect=error):
        result = LLMAlignmentReviewer(client, strict=True).review(REQUEST)
    assert result.diagnostic['category'] == category
    assert result.diagnostic['delivery'] == delivery
    assert result.diagnostic['retryable'] is retryable
    assert secret not in str(result)


def test_timeout_does_not_authorize_repeating_a_model_call():
    client = HTTPLLMClient()
    with patch('urllib.request.urlopen', side_effect=TimeoutError('secret')):
        result = LLMAlignmentReviewer(client, strict=True).review(REQUEST)
    assert result.diagnostic['category'] == 'transport-uncertain'
    assert result.diagnostic['retryable'] is False
    assert 'secret' not in str(result)
