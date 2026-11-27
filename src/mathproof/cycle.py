"""Lease -> shared context compiler -> worker -> proposal -> commit gate."""
from __future__ import annotations

from copy import deepcopy
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from commit_gate.gate import CommitGate, CommitResult
from commit_gate.proposal import Proposal
from commit_gate.state import ReadView
from context_compiler import CompiledDispatch, ContextLeaseCompiler, LeaseSnapshotProvider
from context_compiler.contracts import PacketKind
from context_compiler.errors import ContextValidationError
from .dispatch import Dispatcher, result_to_proposal
from .critic import validate_critic_result
from .schemas import validate as validate_schema
from .scheduler import GlobalScheduler, Lease

__all__ = ["CycleDigest", "run_cycle", "category_of"]


@dataclass(frozen=True, slots=True)
class CycleDigest:
    """Commit outcome plus the exact context provenance used by the worker."""
    lease_issued: bool = False
    selected_move_id: str | None = None
    worker_class: str | None = None
    accepted: bool = False
    revision: int | None = None
    rejections: tuple = field(default=())
    audit_recommended: bool = False
    event_hash: str | None = None
    compiled_dispatch: CompiledDispatch | None = None

    @classmethod
    def empty_frontier(cls) -> "CycleDigest":
        return cls(audit_recommended=True)


def category_of(move_id: str) -> str:
    local = move_id.rsplit("/", 1)[-1]
    if local.startswith("rm-"):
        return "research-move"
    if local.startswith(("fd-", "fr-")):
        return "formal-run"
    if local.startswith("c-"):
        return "critic-task"
    if local.startswith("obs-"):
        return "obstruction-task"
    raise ValueError(f"cannot infer a frontier category from {move_id!r}")


def run_cycle(
    proof_id: str,
    *,
    view: ReadView,
    gate: CommitGate,
    scheduler: GlobalScheduler,
    dispatcher: Dispatcher,
    context_compiler: ContextLeaseCompiler,
    worker_class: str = "llm-research",
    actor: str | None = None,
    ttl_seconds: float = 600.0,
    maintenance: Callable[[Any, CommitResult], None] | None = None,
    proposal_builder: Callable[[Mapping[str, Any], Lease, ReadView], Proposal] | None = None,
) -> CycleDigest:
    """Dispatch only through the merged context runtime.

    Handlers receive the complete CompiledDispatch, including its canonical
    packet and manifest. Formal handlers own explicit backend continuation;
    this function never guesses run IDs or resumes a cached adapter request.
    Unsupported roles fail at compilation. Obstruction execution additionally
    requires a coordinator-owned proposal builder/handled-marker policy.

    Pre-handoff failures release the lease. Exceptions after worker handoff
    leave its fenced lease intact because execution may be ambiguous. The host
    must reconcile such work; no fresh request or automatic retry is created.
    """
    if not isinstance(context_compiler, ContextLeaseCompiler):
        raise TypeError("context_compiler must be a ContextLeaseCompiler")
    if (view is not gate.view or context_compiler.view is not view
            or context_compiler.journal is not gate.store):
        raise ContextValidationError("compiler and gate must use the same view and journal")
    lease = scheduler.lease_next(
        proof_id, worker_class, ttl_seconds=ttl_seconds, actor=actor or worker_class,
        categories=_dispatch_categories(worker_class, context_compiler),
    )
    if lease is None:
        return CycleDigest.empty_frontier()
    try:
        compiled = context_compiler.compile(lease)
        current = LeaseSnapshotProvider(view, gate.store).for_lease(lease).view
        if compiled.packet.packet_kind is PacketKind.FORMAL:
            _validate_formal_dispatch(compiled, lease)
        if compiled.packet.packet_kind is PacketKind.CRITIC and compiled.worker_input != compiled.packet.content:
            raise ContextValidationError("critic worker input differs from its canonical packet")
        if compiled.packet.packet_kind is PacketKind.OBSTRUCTION and proposal_builder is None:
            raise ContextValidationError("obstruction execution requires an explicit proposal builder")
        # A handler may adapt the request in place. Preserve the authoritative
        # compilation for result checks and the returned provenance receipt.
        worker_dispatch = deepcopy(compiled)
    except Exception as exc:
        try:
            if not scheduler.release(proof_id, lease.lease_id, fencing_token=lease.fencing_token):
                exc.add_note("failed context handoff lease was not released")
        except Exception as release_error:
            exc.add_note(f"failed to release context handoff lease: {release_error!r}")
        raise

    result = dict(dispatcher.run(lease, worker_dispatch))
    _validate_result_binding(result, lease, compiled)
    builder = proposal_builder or result_to_proposal
    proposal = builder(result, lease, current)
    _validate_proposal_binding(proposal, lease)
    commit = gate.commit(proposal)
    scheduler.update_statistics(commit, category_of(lease.selected_move_id))
    terminal = result.get("terminal", result.get("disposition") != "searching")
    if not commit.accepted or terminal:
        scheduler.release(proof_id, lease.lease_id, fencing_token=lease.fencing_token)
    if commit.accepted and maintenance is not None:
        maintenance(proposal, commit)
    return CycleDigest(
        lease_issued=True, selected_move_id=lease.selected_move_id,
        worker_class=lease.worker_class, accepted=commit.accepted,
        revision=commit.revision, rejections=commit.rejections,
        event_hash=commit.event_hash, compiled_dispatch=compiled,
    )


def _dispatch_categories(
    worker_class: str, compiler: ContextLeaseCompiler,
) -> frozenset[str]:
    categories = {
        "llm-research": {"research-move"},
        "formal-atp": {"formal-run"},
        "critic": {"critic-task"},
    }.get(worker_class, set())
    if worker_class == compiler.obstruction.consumer_worker_class.value:
        categories.add("obstruction-task")
    if not categories:
        raise ContextValidationError(f"no shared context runtime for worker class {worker_class!r}")
    return frozenset(categories)


def _validate_formal_dispatch(compiled: CompiledDispatch, lease: Lease) -> None:
    """Reject legacy wire shapes and changed authority before backend handoff."""
    request = compiled.worker_input
    errors = validate_schema("formal-search-request", request)
    if errors:
        raise ContextValidationError("invalid compiled formal request: " + "; ".join(errors))
    for key, expected in {
        "proof_id": lease.proof_id,
        "run_id": lease.selected_move_id,
        "base_revision": lease.base_revision,
        "lease_id": lease.lease_id,
        "fencing_token": lease.fencing_token,
    }.items():
        if request[key] != expected:
            raise ContextValidationError(f"compiled formal request changed leased {key}")
    limits = compiled.packet.formal_limits
    expected_budget = {
        "max_steps": limits.max_steps,
        "wall_clock_ms": limits.wall_clock_ms,
    } if limits is not None else None
    if expected_budget is None or request.get("budget") != expected_budget:
        raise ContextValidationError("compiled formal request differs from packet execution limits")
    if (request.get("search_policy") or {}).get("deny_sorry") is not True:
        raise ContextValidationError("compiled formal request must deny sorry")


def _validate_result_binding(result, lease, compiled):
    # Optional worker echoes are checked, never used to replace host authority.
    for key, expected in {
        "proof_id": lease.proof_id, "base_revision": lease.base_revision,
        "lease_id": lease.lease_id, "fencing_token": lease.fencing_token,
        "context_digest": compiled.packet_digest,
    }.items():
        if key in result and result[key] != expected:
            raise ValueError(f"worker result {key} differs from compiled dispatch")
    if compiled.packet.packet_kind is PacketKind.CRITIC:
        payload = json.loads(compiled.packet.content)
        allowed = {record["id"] for record in payload["sources"] + payload["artifacts"]}
        validate_critic_result(result, claim_id=lease.selected_move_id, evidence_ids=allowed)
        if (result["reviewed_input_hash"] != payload["input_hash"]
                or result["review_source_count"] != len(payload["sources"])):
            raise ValueError("critic result differs from compiled review sources")
    if compiled.packet.packet_kind is PacketKind.FORMAL:
        request = compiled.worker_input
        for result_key, request_key in (
            ("proof_id", "proof_id"), ("run_id", "run_id"),
            ("environment_hash", "environment_hash"),
            ("declaration_id", "formal_declaration_id"),
        ):
            if result.get(result_key) != request[request_key]:
                raise ValueError(f"formal result {result_key} differs from compiled request")
        certificate = result.get("certificate")
        if certificate and certificate.get("status", "candidate") not in {"candidate", "replay-pending"}:
            raise ValueError("search results cannot perform independent replay promotion")
        if any(state.get("status") == "lean-verified" for state in result.get("states", [])):
            raise ValueError("search results cannot mark states lean-verified")


def _validate_proposal_binding(proposal, lease):
    if not isinstance(proposal, Proposal):
        raise TypeError("proposal builder must return a Proposal")
    for key in ("proof_id", "actor", "worker_class", "base_revision", "lease_id",
                "fencing_token", "selected_move_id"):
        if getattr(proposal, key) != getattr(lease, key):
            raise ValueError(f"proposal builder changed leased {key}")
