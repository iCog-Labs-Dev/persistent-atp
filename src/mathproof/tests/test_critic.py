import json
from unittest.mock import Mock

import pytest

from commit_gate.ops import AddEdge, SetField, UpsertNode
from mathproof.critic import CriticHandler, LLMCriticBackend
from mathproof.tests.test_cycle import (
    ContractOnlyView, committed_view, cycle, runtime, seed,
)
from commit_gate.state import MemoryView


def claim(case, *, aligned=True):
    operations = [UpsertNode("Claim", "p1/c-1", {"status": "provisional", "claim_text": "True",
                                               "argument": "True has a direct constructive proof."})]
    if aligned:
        operations += [
            UpsertNode("Alignment", "p1/al-1", {"lifecycle": "reviewed", "verdict": "aligned"}),
            AddEdge("ALIGNS_CLAIM", "p1/al-1", "p1/c-1", "p1/e-alignment"),
        ]
    seed(case[2], operations)


class Backend:
    backend_id = "test-critic"

    def __init__(self, verdict="supported", modify=None):
        self.verdict, self.modify, self.calls = verdict, modify, []

    def review(self, dispatch):
        self.calls.append(dispatch)
        result = {"claim_id": "p1/c-1", "verdict": self.verdict,
                  "explanation": "The supplied argument supports the exact claim.",
                  "evidence_ids": ["p1/c-1"]}
        if self.modify: self.modify(result, dispatch)
        return result


@pytest.mark.parametrize("wrapped", [False, True])
def test_real_gate_critic_cycle_persists_review_provenance_and_promotes_only_to_critic_accepted(wrapped):
    case = runtime(view=ContractOnlyView(MemoryView()) if wrapped else MemoryView())
    claim(case)
    backend = Backend()
    digest = cycle(case, CriticHandler(backend), worker_class="critic", actor="reviewer-1")
    assert digest.accepted, digest.rejections
    current = committed_view(case)
    assert current.node("p1/c-1").fields["status"] == "critic-accepted"
    review = current.node("p1/at-1").fields
    assert review["actor"] == "reviewer-1"
    assert review["context_digest"] == digest.compiled_dispatch.packet_digest
    assert review["backend_id"] == "test-critic"
    assert review["explanation"] and review["evidence_ids"] == ["p1/c-1"]
    assert review["reviewed_input_hash"] == json.loads(digest.compiled_dispatch.packet.content)["input_hash"]
    assert current.edges_from("p1/at-1", "REVIEWS_CLAIM")[0].dst_id == "p1/c-1"
    assert case[3].statistics.attempts("critic-task") == 1
    assert case[1].active_leases("p1") == []
    assert not cycle(case, CriticHandler(backend), worker_class="critic").lease_issued
    assert len(backend.calls) == 1
    assert case[1].verify_chain("p1")


def test_positive_review_without_accepted_alignment_is_rejected_by_gate():
    case = runtime()
    claim(case, aligned=False)
    digest = cycle(case, CriticHandler(Backend()), worker_class="critic")
    assert not digest.accepted
    assert any("alignment" in str(item).lower() for item in digest.rejections)
    assert case[1].head("p1")[0] == 1
    assert case[1].active_leases("p1") == []


@pytest.mark.parametrize("verdict", ["refuted", "pending"])
def test_negative_or_inconclusive_review_does_not_refute_claim_or_repeat_unchanged_work(verdict):
    case = runtime()
    claim(case)
    backend = Backend(verdict)
    digest = cycle(case, CriticHandler(backend), worker_class="critic")
    assert digest.accepted, digest.rejections
    assert committed_view(case).node("p1/c-1").fields["status"] == "provisional"
    assert not cycle(case, CriticHandler(backend), worker_class="critic").lease_issued
    # An unrelated operational/proof event does not invalidate the review.
    seed(case[2], [UpsertNode("ResearchState", "p1/rs-1", {"status": "open"})])
    assert not cycle(case, CriticHandler(backend), worker_class="critic").lease_issued
    seed(case[2], [SetField("Claim", "p1/c-1", "argument", "A revised argument.",
                           prior="True has a direct constructive proof.")])
    again = cycle(case, CriticHandler(backend), worker_class="critic")
    assert again.accepted, again.rejections
    assert len(backend.calls) == 2


def test_changed_dependency_reenables_review():
    case = runtime()
    claim(case)
    # Keep the dependency as context, rather than a second scheduled critic target.
    seed(case[2], [UpsertNode("Claim", "p1/c-2", {"status": "conjectural", "claim_text": "A lemma"}),
                   AddEdge("DEPENDS_ON", "p1/c-1", "p1/c-2", "p1/e-dep")])
    backend = Backend("pending")
    assert cycle(case, CriticHandler(backend), worker_class="critic").accepted
    seed(case[2], [SetField("Claim", "p1/c-2", "status", "refuted", prior="conjectural")])
    digest = cycle(case, CriticHandler(backend), worker_class="critic")
    assert digest.accepted, digest.rejections
    assert len(backend.calls) == 2


@pytest.mark.parametrize("change, message", [
    ({"verdict": "lean-verified"}, "verdict"), ({"claim_id": "other/c-1"}, "claim_id"),
    ({"evidence_ids": ["p1/c-99"]}, "absent"), ({"evidence_ids": ["p1/c-1", "p1/c-1"]}, "unique"),
    ({"explanation": ""}, "explanation"), ({"ops": []}, "declared"),
    ({"actor": "forged"}, "declared"), ({"context_digest": "forged"}, "declared"),
])
def test_invalid_backend_review_cannot_reach_the_journal(change, message):
    case = runtime()
    claim(case)
    backend = Backend(modify=lambda result, _: result.update(change))
    with pytest.raises(ValueError, match=message):
        cycle(case, CriticHandler(backend), worker_class="critic")
    assert case[1].head("p1")[0] == 1
    assert len(case[1].active_leases("p1")) == 1


def test_backend_cannot_change_original_packet_or_returned_provenance():
    case = runtime()
    claim(case)
    def mutate(result, dispatch):
        dispatch.manifest["packet_digest"] = "forged"
    digest = cycle(case, CriticHandler(Backend(modify=mutate)), worker_class="critic")
    assert digest.accepted, digest.rejections
    assert digest.compiled_dispatch.manifest["packet_digest"] != "forged"


def test_expired_critic_lease_cannot_commit():
    from commit_gate.store import JournalStore
    now = [1_000_000_000]
    case = runtime(store=JournalStore(clock_ns=lambda: now[0]))
    claim(case)
    def expire(result, dispatch): now[0] += 2_000_000_000
    digest = cycle(case, CriticHandler(Backend(modify=expire)), worker_class="critic", ttl_seconds=1)
    assert not digest.accepted
    assert case[1].head("p1")[0] == 1


def test_llm_backend_uses_configured_client_and_strict_structured_handler():
    client = Mock()
    client.generate.return_value = json.dumps({"claim_id": "p1/c-1", "verdict": "pending",
                                              "explanation": "More evidence needed.", "evidence_ids": []})
    case = runtime()
    claim(case)
    digest = cycle(case, CriticHandler(LLMCriticBackend(client, backend_id="configured-model")), worker_class="critic")
    assert digest.accepted, digest.rejections
    prompt, context = client.generate.call_args.args
    assert "not Lean verification" in prompt
    assert json.loads(context)["claim_id"] == "p1/c-1"
    assert committed_view(case).node("p1/at-1").fields["backend_id"] == "configured-model"


def test_forged_context_echo_from_custom_handler_is_rejected():
    case = runtime()
    claim(case)
    def handler(lease, dispatch):
        result = dict(CriticHandler(Backend())(lease, dispatch))
        result["reviewed_input_hash"] = "sha256:" + "0" * 64
        return result
    with pytest.raises(ValueError, match="review sources"):
        cycle(case, handler, worker_class="critic")
