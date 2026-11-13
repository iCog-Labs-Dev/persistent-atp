"""Bounded critic context and lease contract checks."""
import hashlib
import json
from dataclasses import replace

import pytest

from commit_gate.state import MemoryView
from context_compiler import CompileRequest, CriticRuntimeConfig, PacketKind, TextBudget, compile_critic
from context_compiler.critic import resolve_critic_task
from context_compiler.critic_runtime import compile_critic_for_lease
from context_compiler.errors import ContextValidationError
from context_compiler.snapshot import ProofSnapshot, StaleSnapshotError
from context_compiler.tests.test_lease_runtime import FakeLease
from shared.vocab import WorkerClass


class Artifacts:
    def __init__(self, values=None): self.values = values or {}
    def exists(self, pointer): return pointer in self.values
    def get(self, pointer): return self.values[pointer]


def graph():
    view = MemoryView()
    view.add_node("p1/c-1", "Claim", {"status": "provisional", "claim_text": "P",
                                     "argument": "P follows from Q.", "assumptions": ["A"]})
    view.add_node("p1/c-2", "Claim", {"status": "provisional", "claim_text": "Q"})
    view.add_edge("DEPENDS_ON", "p1/c-1", "p1/c-2", "p1/e-dependency")
    view.add_node("other/c-1", "Claim", {"status": "provisional", "claim_text": "SECRET"})
    return view


def request(**overrides):
    return replace(CompileRequest("p1/c-1", "p1", 0, PacketKind.CRITIC,
                                 WorkerClass.CRITIC, TextBudget(4000)), **overrides)


def compile(view=None, artifacts=None, **kwargs):
    return compile_critic(request(), ProofSnapshot("p1", 0, view or graph()),
                          artifacts or Artifacts(), claim_id="p1/c-1", **kwargs)


def test_packet_preserves_exact_argument_assumptions_and_unverified_dependency_status():
    first = compile()
    assert first == compile()
    payload = json.loads(first.packet.content)
    records = {record["id"]: record for record in payload["sources"]}
    assert records["p1/c-1"]["fields"]["argument"] == "P follows from Q."
    assert records["p1/c-1"]["fields"]["assumptions"] == ["A"]
    assert records["p1/c-2"]["fields"]["status"] == "provisional"
    assert "SECRET" not in first.packet.content
    assert {item.source_id for item in first.selection_decisions} == {"p1/c-1", "p1/c-2"}
    assert first.manifest["packet_digest"] == first.packet_digest


def test_dependency_and_evidence_changes_invalidate_review_fingerprint():
    view = graph()
    before = resolve_critic_task(ProofSnapshot("p1", 0, view), "p1/c-1").input_hash
    view.set_field("p1/c-2", "claim_text", "Q with a changed assumption")
    after = resolve_critic_task(ProofSnapshot("p1", 0, view), "p1/c-1").input_hash
    assert before != after


def test_transitive_dependencies_and_cycles_are_included_without_recursion_or_omission():
    view = graph()
    view.add_node("p1/c-3", "Claim", {"status": "refuted", "claim_text": "R"})
    view.add_edge("DEPENDS_ON", "p1/c-2", "p1/c-3", "p1/e-next")
    view.add_edge("DEPENDS_ON", "p1/c-3", "p1/c-1", "p1/e-cycle")
    payload = json.loads(compile(view).packet.content)
    assert len(payload["sources"]) == 3
    assert len(payload["links"]) == 3


def test_required_artifact_bytes_are_hashed_and_available_to_critic():
    data = b"A recorded experiment; not a proof."
    pointer = "sha256:" + hashlib.sha256(data).hexdigest()
    view = graph()
    view.set_field("p1/c-1", "evidence_artifacts", [pointer])
    compiled = compile(view, Artifacts({pointer: data}))
    assert json.loads(compiled.packet.content)["artifacts"] == [{"id": pointer, "text": data.decode()}]
    assert pointer in {item.source_id for item in compiled.selection_decisions}


@pytest.mark.parametrize("values, message", [({}, "unavailable"),
    ({"sha256:" + "a" * 64: b"wrong content"}, "hash mismatch")])
def test_missing_or_corrupt_artifact_fails_closed(values, message):
    view = graph()
    view.set_field("p1/c-1", "evidence_artifacts", ["sha256:" + "a" * 64])
    with pytest.raises(ContextValidationError, match=message):
        compile(view, Artifacts(values))


@pytest.mark.parametrize("field,value,message", [
    ("argument", "", "argument"), ("status", "conjectural", "provisional"),
    ("assumptions", "silently dropped", "assumptions"),
    ("statement", "different statement", "unambiguous"),
    ("evidence_artifacts", ["not-a-hash"], "sha256"),
])
def test_invalid_required_claim_context_is_rejected(field, value, message):
    view = graph()
    view.set_field("p1/c-1", field, value)
    with pytest.raises(ContextValidationError, match=message): compile(view)


def test_cross_proof_dependency_is_rejected():
    view = graph()
    view.add_edge("DEPENDS_ON", "p1/c-1", "other/c-1", "p1/e-bad")
    with pytest.raises(ContextValidationError, match="outside the proof"): compile(view)


def test_missing_dependency_is_rejected():
    view = graph()
    view.add_edge("DEPENDS_ON", "p1/c-2", "p1/c-99", "p1/e-missing")
    with pytest.raises(ContextValidationError, match="missing"): compile(view)


def test_required_context_is_not_truncated_to_fit_token_or_node_limits():
    view = graph()
    with pytest.raises(ContextValidationError):
        compile_critic(request(text_budget=TextBudget(10)), ProofSnapshot("p1", 0, view),
                        Artifacts(), claim_id="p1/c-1")
    with pytest.raises(ContextValidationError, match="max_nodes"):
        compile(view, max_nodes=1)


@pytest.mark.parametrize("changes", [{"worker_class": WorkerClass.FORMAL_ATP},
                                     {"packet_kind": PacketKind.RESEARCH}, {"text_budget": None}])
def test_incompatible_request_is_rejected(changes):
    with pytest.raises(ContextValidationError):
        compile_critic(request(**changes), ProofSnapshot("p1", 0, graph()), Artifacts(), claim_id="p1/c-1")


def test_critic_lease_binds_snapshot_and_canonical_packet():
    lease = FakeLease(worker_class="critic", selected_move_id="p1/c-1")
    dispatch = compile_critic_for_lease(lease, ProofSnapshot("p1", 0, graph()), Artifacts(), CriticRuntimeConfig())
    assert dispatch.lease_id == lease.lease_id
    assert dispatch.worker_input == dispatch.packet.content
    with pytest.raises(StaleSnapshotError):
        compile_critic_for_lease(lease, ProofSnapshot("p1", 1, graph()), Artifacts(), CriticRuntimeConfig())


@pytest.mark.parametrize("changes", [{"max_tokens": 0}, {"max_nodes": True}, {"max_tokens": 1.5}])
def test_invalid_critic_runtime_configuration(changes):
    with pytest.raises(ContextValidationError): CriticRuntimeConfig(**changes)
