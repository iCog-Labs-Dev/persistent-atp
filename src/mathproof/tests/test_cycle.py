"""Real gate/journal tests for the scheduler's shared compiler handoff."""
from dataclasses import replace
from unittest.mock import patch

import pytest

from commit_gate.gate import CommitGate
from commit_gate.ops import AddEdge, UpsertNode
from commit_gate.proposal import Proposal
from commit_gate.state import MemoryView
from commit_gate.store import JournalStore
from context_compiler import (
    CompiledDispatch, ContextLeaseCompiler, FormalRuntimeConfig,
    ObstructionRuntimeConfig, ResearchRuntimeConfig,
)
from context_compiler.contracts import FormalExecutionLimits, PacketKind
from context_compiler.errors import ContextValidationError, FormalRunPreparationRequired
from context_compiler.formal import CheckpointPolicy, PremiseAccessibility
from mathproof.context_compiler import compile_context, compile_formal_request
from mathproof.cycle import run_cycle
from mathproof.dispatch import ScriptedDispatcher, result_to_proposal
from mathproof.scheduler import GlobalScheduler

DIGEST = "sha256:" + "a" * 64


class NoArtifacts:
    def exists(self, pointer): return False
    def get(self, pointer): raise KeyError(pointer)


class ContractOnlyView:
    """Delegate the public ReadView contract while hiding memory dictionaries."""
    def __init__(self, view): self.inner = view
    def __getattr__(self, name):
        if name in {"nodes", "edges"}: raise AttributeError(name)
        return getattr(self.inner, name)
    def snapshot(self, proof):
        revision, view = self.inner.snapshot(proof)
        return revision, ContractOnlyView(view)
    def node(self, node_id): return self.inner.node(node_id)
    def edge(self, edge_id): return self.inner.edge(edge_id)
    def edges_from(self, node_id, rel_type): return self.inner.edges_from(node_id, rel_type)
    def edges_to(self, node_id, rel_type): return self.inner.edges_to(node_id, rel_type)
    def list_nodes(self, proof_id, label=None): return self.inner.list_nodes(proof_id, label)
    def list_edges(self, proof_id, rel_type=None): return self.inner.list_edges(proof_id, rel_type)


def runtime(*, view=None, store=None):
    view = view if view is not None else MemoryView()
    store = store if store is not None else JournalStore()
    compiler = ContextLeaseCompiler(
        view, store, NoArtifacts(),
        ResearchRuntimeConfig("Advance the exact target.", "Return a research result.", "Use supplied context.", max_tokens=2000),
        FormalRuntimeConfig(FormalExecutionLimits(100, 60000), PremiseAccessibility(frozenset()), CheckpointPolicy(10), "best-first"),
        ObstructionRuntimeConfig(),
    )
    return view, store, CommitGate(view, store), GlobalScheduler(view, store), compiler


def seed(gate, operations, proof="p1"):
    token = gate.store.acquire_lease(proof, f"{proof}/seed", actor="seed", worker_class="maintenance")
    try:
        result = gate.commit(Proposal(proof_id=proof, actor="seed", worker_class="maintenance",
            base_revision=gate.store.head(proof)[0], lease_id=f"{proof}/seed", fencing_token=token,
            ops=tuple(operations)))
        assert result.accepted, result.rejections
    finally:
        gate.store.release_lease(proof, f"{proof}/seed", fencing_token=token)


def research(gate, proof="p1"):
    seed(gate, [
        UpsertNode("Claim", f"{proof}/c-1", {"status":"conjectural", "statement":f"Exact target for {proof}"}),
        UpsertNode("ResearchState", f"{proof}/rs-1", {"status":"open", "description":"Find a direct argument."}),
        UpsertNode("ResearchMove", f"{proof}/rm-1", {"status":"queued", "description":"Try the contrapositive."}),
        AddEdge("PROPOSES",f"{proof}/rs-1",f"{proof}/rm-1",f"{proof}/e-proposes"),
        AddEdge("MOVE_TARGETS",f"{proof}/rm-1",f"{proof}/c-1",f"{proof}/e-targets"),
    ],proof)


def formal(gate, *, prepared, hypotheses=None):
    ops=[
        UpsertNode("Claim","p1/c-1",{"status":"conjectural","statement":"True"}),
        UpsertNode("FormalDeclaration","p1/fd-1",{"status":"searching" if prepared else "aligned","claim_id":"p1/c-1","lean_type":"True","lean_name":"Example.main"}),
        UpsertNode("Environment","p1/env-1",{"environment_hash":DIGEST,"toolchain":"leanprover/lean4:v4.9.0"}),
        AddEdge("PINNED_ENVIRONMENT","p1/fd-1","p1/env-1","p1/e-pin"),
    ]
    if prepared:
        ops += [
            UpsertNode("FormalRun","p1/fr-1",{"status":"searching"}),
            UpsertNode("FormalState","p1/fs-1",{"status":"open","goal_text":"True","exact_state_hash":DIGEST,"semantic_signature":DIGEST,"environment_hash":DIGEST,
                **({"hypotheses": hypotheses} if hypotheses is not None else {})}),
            UpsertNode("FormalCheckpoint","p1/fc-1",{}),
            AddEdge("SEARCHES","p1/fr-1","p1/fd-1","p1/e-search"),
            AddEdge("HAS_ROOT","p1/fr-1","p1/fs-1","p1/e-root"),
            AddEdge("RAN_UNDER","p1/fr-1","p1/env-1","p1/e-environment"),
            AddEdge("HAS_CHECKPOINT","p1/fr-1","p1/fc-1","p1/e-checkpoint"),
            AddEdge("CHECKPOINT_FRONTIER","p1/fc-1","p1/fs-1","p1/e-frontier"),
        ]
    seed(gate,ops)


def cycle(case, handler, **kwargs):
    view, store, gate, scheduler, compiler=case
    return run_cycle("p1",view=view,gate=gate,scheduler=scheduler,
        context_compiler=compiler,dispatcher=ScriptedDispatcher({kwargs.get("worker_class","llm-research"):handler}),**kwargs)


def proposal_result(lease, dispatch):
    return {"parent_state_id":"p1/rs-1","detail":"A bounded new investigation.","context_digest":dispatch.packet_digest}


@pytest.mark.parametrize("wrapped",[False,True])
def test_shared_research_compiler_works_with_lagging_projection_and_readview_only(wrapped):
    case=runtime(view=ContractOnlyView(MemoryView()) if wrapped else MemoryView())
    research(case[2]); research(case[2],"other")
    seen=[]
    def worker(lease, dispatch):
        seen.append(dispatch)
        assert isinstance(dispatch,CompiledDispatch)
        assert dispatch.packet.packet_kind is PacketKind.RESEARCH
        assert dispatch.packet_digest == dispatch.manifest["packet_digest"]
        assert "Exact target for p1" in dispatch.worker_input
        assert "Exact target for other" not in dispatch.worker_input
        return proposal_result(lease,dispatch)
    digest=cycle(case,worker)
    assert digest.accepted, digest.rejections
    assert digest.revision == 2 and digest.event_hash
    assert digest.compiled_dispatch == seen[0]
    assert case[1].active_leases("p1") == []
    assert case[1].verify_chain("p1")
    ops=case[1].read_events_between("p1",1,2)[0]["ops"]
    assert any(op.get("id")=="p1/rm-2" for op in ops)


def test_idle_cycle_does_not_compile_or_call_worker():
    case=runtime()
    with patch.object(ContextLeaseCompiler,"compile",side_effect=AssertionError("unexpected compile")):
        digest=cycle(case,lambda *_: pytest.fail("unexpected worker"))
    assert not digest.lease_issued and digest.audit_recommended


def test_compile_failure_releases_lease_without_advancing_journal():
    case=runtime(); research(case[2])
    with patch.object(ContextLeaseCompiler,"compile",side_effect=ContextValidationError("missing context")):
        with pytest.raises(ContextValidationError,match="missing context"):
            cycle(case,lambda *_: pytest.fail("unexpected worker"))
    assert case[1].active_leases("p1") == []
    assert case[1].head("p1")[0] == 1


def test_cleanup_failure_preserves_the_original_compilation_error():
    case=runtime(); research(case[2])
    with patch.object(ContextLeaseCompiler,"compile",side_effect=ContextValidationError("missing context")), patch.object(GlobalScheduler,"release",side_effect=RuntimeError("release failed")):
        with pytest.raises(ContextValidationError,match="missing context") as raised:
            cycle(case,lambda *_: None)
    assert "release failed" in " ".join(raised.value.__notes__)


def test_ambiguous_worker_failure_retains_fenced_lease():
    case=runtime(); research(case[2])
    def worker(*_): raise TimeoutError("delivery unknown")
    with pytest.raises(TimeoutError,match="delivery unknown"): cycle(case,worker)
    assert len(case[1].active_leases("p1")) == 1
    assert case[1].head("p1")[0] == 1


@pytest.mark.parametrize(("field","value"),[("proof_id","other"),("context_digest","sha256:"+"b"*64),("base_revision",99),("fencing_token",999)])
def test_worker_cannot_replace_context_or_lease_identity(field,value):
    case=runtime(); research(case[2])
    def worker(lease,dispatch): return {**proposal_result(lease,dispatch),field:value}
    with pytest.raises(ValueError,match=field): cycle(case,worker)
    assert case[1].head("p1")[0] == 1


def test_worker_cannot_choose_a_different_research_parent():
    case=runtime(); research(case[2])
    with pytest.raises(ValueError,match="unique parent"):
        cycle(case,lambda lease,dispatch:{**proposal_result(lease,dispatch),"parent_state_id":"p1/rs-other"})


def test_concurrent_commit_is_rejected_by_the_gate_instead_of_rebasing():
    case=runtime(); research(case[2])
    # A maintenance lease would conflict with live dispatch. Simulate an already
    # authorized concurrent non-conflicting proof mutation under another lease.
    def concurrent(lease,dispatch):
        token=case[1].issue_lease("p1","p1/ls-concurrent",actor="maintenance",worker_class="maintenance",selected_move_id="p1/c-1")
        try:
            accepted=case[2].commit(Proposal(proof_id="p1",actor=token.actor,worker_class=token.worker_class,
                base_revision=1,lease_id=token.lease_id,fencing_token=token.fencing_token,selected_move_id=token.selected_move_id,
                ops=(UpsertNode("ResearchState","p1/rs-2",{"status":"open"}),)))
            assert accepted.accepted,accepted.rejections
        finally:
            case[1].release_lease("p1",token.lease_id,fencing_token=token.fencing_token)
        return proposal_result(lease,dispatch)
    digest=cycle(case,concurrent)
    assert not digest.accepted
    assert case[1].head("p1")[0] == 2
    assert case[1].active_leases("p1") == []


def test_critic_tasks_fail_explicitly_until_shared_critic_compilation_exists():
    case=runtime(); seed(case[2],[UpsertNode("Claim","p1/c-1",{"status":"provisional"})])
    with pytest.raises(ContextValidationError,match="unsupported label"):
        cycle(case,lambda *_: pytest.fail("unexpected worker"),worker_class="critic")
    assert case[1].active_leases("p1") == []


def test_formal_declaration_requires_committed_run_preparation():
    case=runtime(); formal(case[2],prepared=False)
    with pytest.raises(FormalRunPreparationRequired):
        cycle(case,lambda *_: pytest.fail("unexpected worker"),worker_class="formal-atp")
    assert case[1].active_leases("p1") == []
    assert case[1].head("p1")[0] == 1


def test_formal_worker_receives_current_budget_request_and_full_context():
    case=runtime(); formal(case[2],prepared=True)
    def worker(lease,dispatch):
        assert dispatch.packet.packet_kind is PacketKind.FORMAL
        assert dispatch.worker_input["run_id"] == "p1/fr-1"
        assert dispatch.worker_input["budget"] == {"max_steps":100,"wall_clock_ms":60000}
        assert dispatch.worker_input["fencing_token"] == lease.fencing_token
        assert dispatch.manifest["packet_digest"] == dispatch.packet_digest
        assert '"context"' in dispatch.packet.content
        raise TimeoutError("backend handoff intentionally not performed")
    with pytest.raises(TimeoutError,match="intentionally"): cycle(case,worker,worker_class="formal-atp")


def test_compatibility_helpers_delegate_without_reading_memory_dictionaries():
    case=runtime(); research(case[2])
    lease=case[3].lease_next("p1","llm-research",actor="research")
    dispatch=compile_context(lease,case[4])
    assert dispatch.packet_digest == case[4].compile(lease).packet_digest
    with pytest.raises(TypeError,match="not a bare view"): compile_context(lease,case[0])
    with pytest.raises(ContextValidationError,match="formal dispatch"): compile_formal_request(lease,case[4])


def test_compiler_cannot_be_bound_to_another_journal():
    case=runtime(); research(case[2])
    other=replace(case[4],journal=JournalStore())
    with pytest.raises(ContextValidationError,match="same view and journal"):
        run_cycle("p1",view=case[0],gate=case[2],scheduler=case[3],dispatcher=ScriptedDispatcher({}),context_compiler=other)
    assert case[1].active_leases("p1") == []


def test_custom_proposal_builder_cannot_change_the_lease():
    case=runtime(); research(case[2])
    def forged(result,lease,view):
        return replace(result_to_proposal(result,lease,view),actor="another-actor")
    with pytest.raises(ValueError,match="changed leased actor"): cycle(case,proposal_result,proposal_builder=forged)


def formal_result(dispatch):
    return {
        "proof_id": "p1", "run_id": "p1/fr-1", "declaration_id": "p1/fd-1",
        "environment_hash": DIGEST, "disposition": "budget-exhausted",
        "root_state_id": "p1/fs-1",
        "states": [
            {"state_id": "p1/fs-1", "kind": "or", "goal_text": "True",
             "exact_state_hash": DIGEST, "semantic_signature": DIGEST, "status": "expanded"},
            {"state_id": "p1/fs-2", "kind": "or", "goal_text": "True (child)",
             "exact_state_hash": "sha256:" + "b" * 64,
             "semantic_signature": "sha256:" + "c" * 64, "status": "open"},
        ],
        "tactic_edges": [{"tactic_id": "p1/ta-1", "source_state_id": "p1/fs-1",
                         "tactic_label": "intro", "executor_result": "lean-accepted",
                         "subgoal_count": 1, "produced_goal_ids": ["p1/fs-2"]}],
        "checkpoint": {"epoch_ms": 1, "frontier_state_ids": ["p1/fs-2"]},
        "obstructions": [], "artifacts": [],
    }


def test_prepared_formal_result_reaches_gate_with_every_child_preserved():
    case = runtime()
    formal(case[2], prepared=True)
    digest = cycle(case, lambda lease, dispatch: formal_result(dispatch), worker_class="formal-atp")
    assert digest.accepted, digest.rejections
    event = case[1].read_events_between("p1", 1, 2)[0]
    children = [op for op in event["ops"] if op.get("rel") == "FORMAL_REQUIRES"]
    assert len(children) == 1
    assert children[0]["dst"] == "p1/fs-2"
    assert not any(op.get("value") == "lean-verified" for op in event["ops"])


def test_missing_formal_child_is_rejected_before_journal_append():
    case = runtime()
    formal(case[2], prepared=True)
    def worker(lease, dispatch):
        result = formal_result(dispatch)
        result["states"].pop()
        return result
    with pytest.raises(ValueError, match="unsound formal result"):
        cycle(case, worker, worker_class="formal-atp")
    assert case[1].head("p1")[0] == 1


def test_worker_mutation_of_request_cannot_change_expected_run_identity():
    case = runtime()
    formal(case[2], prepared=True)
    def worker(lease, dispatch):
        dispatch.worker_input["run_id"] = "p1/fr-99"
        result = formal_result(dispatch)
        result["run_id"] = "p1/fr-99"
        return result
    with pytest.raises(ValueError, match="run_id differs"):
        cycle(case, worker, worker_class="formal-atp")


def test_search_worker_cannot_manufacture_replay_acceptance():
    case = runtime()
    formal(case[2], prepared=True)
    def worker(lease, dispatch):
        result = formal_result(dispatch)
        result["certificate"] = {"status": "replay-accepted", "artifact_hash": DIGEST}
        return result
    with pytest.raises(ValueError, match="independent replay promotion"):
        cycle(case, worker, worker_class="formal-atp")


def test_expired_fencing_token_cannot_commit_worker_result():
    now = [1_000_000_000]
    case = runtime(store=JournalStore(clock_ns=lambda: now[0]))
    research(case[2])
    def worker(lease, dispatch):
        now[0] += 2_000_000_000
        return proposal_result(lease, dispatch)
    digest = cycle(case, worker, ttl_seconds=1)
    assert not digest.accepted
    assert case[1].head("p1")[0] == 1
    assert case[1].active_leases("p1") == []


def test_obstruction_requires_explicit_result_conversion_policy():
    from context_compiler.tests.test_obstruction_runtime import (
        Artifacts, append_obstruction_graph,
    )
    case = runtime()
    append_obstruction_graph(case[1])
    compiler = replace(case[4], artifacts=Artifacts())
    with pytest.raises(ContextValidationError, match="explicit proposal builder"):
        run_cycle("p1", view=case[0], gate=case[2], scheduler=case[3],
                  dispatcher=ScriptedDispatcher({}), context_compiler=compiler,
                  worker_class="coordinator")
    assert case[1].active_leases("p1") == []


def test_compiled_formal_request_is_accepted_by_the_strict_http_adapter():
    from mathproof.http_atp import HTTPFormalATP
    from mathproof.schemas import validate

    case = runtime()
    hypotheses = ["n : Nat", "h : n > 0"]
    formal(case[2], prepared=True, hypotheses=hypotheses)
    adapter = HTTPFormalATP("https://atp.example.test")
    observed = []

    def worker(lease, dispatch):
        request = dispatch.worker_input
        observed.append(request)
        assert validate("formal-search-request", request) == []
        assert request["hypotheses"] == hypotheses
        assert request["search_policy"] == {"policy_name": "best-first", "deny_sorry": True}
        assert request["budget"] == {"max_steps": 100, "wall_clock_ms": 60000}
        with patch.object(adapter, "_call", return_value=formal_result(dispatch)) as send:
            result = adapter.formal_search_start(request)
            send.assert_called_once_with("POST", "/formal-search/start", request)
            return result

    digest = cycle(case, worker, worker_class="formal-atp")
    assert digest.accepted, digest.rejections
    assert digest.compiled_dispatch.worker_input == observed[0]


@pytest.mark.parametrize(("field", "value", "message"), [
    ("lean_source_artifact", "theorem example : True := by trivial", "invalid compiled formal request"),
    ("search_policy", "best-first", "invalid compiled formal request"),
    ("search_policy", {"deny_sorry": False}, "invalid compiled formal request"),
    ("budget", {"max_steps": 200, "wall_clock_ms": 60000}, "packet execution limits"),
    ("budget", None, "invalid compiled formal request"),
    ("fencing_token", 999, "changed leased fencing_token"),
    ("base_revision", 999, "changed leased base_revision"),
    ("run_id", "p1/fr-999", "changed leased run_id"),
])
def test_invalid_formal_handoff_fails_before_backend_execution(field, value, message):
    case = runtime()
    formal(case[2], prepared=True)
    original = ContextLeaseCompiler.compile

    def malformed(compiler, lease):
        dispatch = original(compiler, lease)
        return replace(dispatch, worker_input={**dispatch.worker_input, field: value})

    with patch.object(ContextLeaseCompiler, "compile", autospec=True, side_effect=malformed):
        with pytest.raises(ContextValidationError, match=message):
            cycle(case, lambda *_: pytest.fail("backend must not be called"), worker_class="formal-atp")
    assert case[1].head("p1")[0] == 1
    assert case[1].active_leases("p1") == []
