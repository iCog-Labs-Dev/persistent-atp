"""Dispatch: turn a lease into worker output, and output into ops (Section 6).

The dispatcher is a seam: `ScriptedDispatcher` serves tests and the Phase 3
harness; real LLM/Hyperon workers implement the same `run(lease, context)`
contract later. The converters here are the missing glue between a
formal-search-result payload (or a critic/explorer verdict) and an inert
`Proposal` the commit gate will accept.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from commit_gate.ops import AddEdge, SetField, UpsertNode
from commit_gate.proposal import Proposal
from commit_gate.state import ReadView
from commit_gate.vocab import AttemptStatus
from context_compiler import CompiledDispatch
from .schemas import validate
from .soundness import validate_formal_search_result
from .critic import validate_critic_result

__all__ = ["Dispatcher", "ScriptedDispatcher", "result_to_proposal"]


class Dispatcher:
    """A worker-class router: run one leased move to a structured result."""

    def run(self, lease, context: CompiledDispatch) -> Mapping[str, Any]:
        raise NotImplementedError


class ScriptedDispatcher(Dispatcher):
    """Maps worker_class -> handler(lease, context) for tests and staging."""

    def __init__(
        self,
        handlers: Mapping[str, Callable[[Any, CompiledDispatch], Mapping[str, Any]]],
    ):
        self._handlers = dict(handlers)

    def run(self, lease, context: CompiledDispatch) -> Mapping[str, Any]:
        handler = self._handlers.get(lease.worker_class)
        if handler is None:
            raise NotImplementedError(
                f"no dispatcher handler for worker class {lease.worker_class!r}"
            )
        return handler(lease, context)


# -- result -> proposal --------------------------------------------------------


def result_to_proposal(
    result: Mapping[str, Any],
    lease,
    view: ReadView,
    *,
    attempt_id: str | None = None,
) -> Proposal:
    """Convert any dispatched worker's result into an inert `Proposal`.

    Dispatch by the leased worker class:

    * ``formal-atp`` -- a formal-search-result payload becomes state/tactic/
      checkpoint/certificate/obstruction ops.
    * ``critic``     -- a verdict becomes the critic's Attempt plus its
      REVIEWS_CLAIM edge (and the claim promotion when favorable).
    * ``llm-research``/``hyperon`` -- retire the executed move and create a
      queued successor with the same target and prerequisite claims.
    """
    worker_class = lease.worker_class
    if worker_class == "formal-atp":
        ops = formal_result_to_ops(result, view, actor=lease.actor)
    elif worker_class == "critic":
        ops = critic_result_to_ops(
            {**result, "actor": lease.actor},
            claim_id=lease.selected_move_id,
            attempt_id=attempt_id or f"{lease.proof_id}/at-{_next_serial(view, 'at', lease.proof_id)}",
        )
    elif worker_class in {"llm-research", "hyperon"}:
        ops = research_result_to_ops(
            result,
            proof_id=lease.proof_id,
            view=view,
            leased_move_id=lease.selected_move_id,
        )
    else:
        raise ValueError(f"worker class {worker_class!r} requires an explicit proposal builder")
    # The gate binds a leased proposal to its holder and move, so both come
    # from the lease the scheduler issued, never from what the worker reports.
    return Proposal(
        proof_id=lease.proof_id,
        actor=lease.actor,
        worker_class=worker_class,
        ops=tuple(ops),
        base_revision=lease.base_revision,
        lease_id=lease.lease_id,
        fencing_token=lease.fencing_token,
        selected_move_id=lease.selected_move_id,
    )


def formal_result_to_ops(
    result: Mapping[str, Any], view: ReadView, *, actor: str = "formal-atp"
) -> list[Any]:
    """Ops committing one formal-search-result payload.

    Creates what is absent, annotates what exists: states, tactic edges with
    their required children, checkpoints, terminal dispositions, candidate
    certificates and obstructions. Admission/reconciliation owns result
    deduplication: committing a fresh checkpoint is a new journal mutation.
    """
    errors = validate("formal-search-result", result)
    if errors:
        raise ValueError("invalid formal result: " + "; ".join(errors))
    certificate = result.get("certificate")
    if certificate and (
        certificate["status"] not in {"candidate", "replay-pending"}
        or certificate.get("replay_result") is not None
    ):
        raise ValueError("search results cannot perform independent replay promotion")
    if any(state.get("status") == "lean-verified" for state in result["states"]):
        raise ValueError("search results cannot mark states lean-verified")
    findings = validate_formal_search_result(result)
    if findings:
        raise ValueError("unsound formal result: " + "; ".join(item.detail for item in findings))
    proof_id = result["proof_id"]
    ops: list[Any] = []

    for state in result.get("states", []):
        fields = {
            key: value
            for key, value in state.items()
            if key not in ("state_id",) and value is not None
        }
        fields["environment_hash"] = result["environment_hash"]
        existing = view.node(state["state_id"])
        if existing is not None:
            for key in ("kind", "goal_text", "exact_state_hash", "semantic_signature", "environment_hash"):
                if key in existing.fields and key in fields and fields[key] != existing.fields[key]:
                    raise ValueError(f"formal result changed existing state identity {key}")
        if existing is None:
            ops.append(UpsertNode("FormalState", state["state_id"], fields))
        else:
            _advance_status(ops, "FormalState", existing, fields)

    run_id = result.get("run_id")
    disposition = result.get("disposition")
    if run_id is not None:
        existing_run = view.node(run_id)
        run_fields = {"actor": actor, "status": disposition,
                      "environment_hash": result["environment_hash"]}
        if existing_run is None:
            ops.append(UpsertNode("FormalRun", run_id, run_fields))
        elif disposition:
            _advance_status(ops, "FormalRun", existing_run, {"status": disposition})
        root_id = result.get("root_state_id")
        if existing_run is not None:
            roots = {edge.dst_id for edge in view.edges_from(run_id, "HAS_ROOT")}
            if root_id is not None and roots != {root_id}:
                raise ValueError("formal result changed the committed run root")
            recorded_environment = existing_run.fields.get("environment_hash")
            if recorded_environment is not None and recorded_environment != result["environment_hash"]:
                raise ValueError("formal result changed the committed run environment")
        if root_id is not None and existing_run is None:
            ops.append(
                AddEdge("HAS_ROOT", run_id, root_id, f"{run_id}-root")
            )
        searched = {edge.dst_id for edge in view.edges_from(run_id, "SEARCHES")}
        declaration_id = result.get("declaration_id")
        if searched and declaration_id is not None and searched != {declaration_id}:
            raise ValueError("formal result changed the committed run declaration")
        if declaration_id and declaration_id not in searched:
            ops.append(
                AddEdge("SEARCHES", run_id, declaration_id, f"{run_id}-searches")
            )

    for edge in result.get("tactic_edges", []):
        tactic_id = edge["tactic_id"]
        existing = view.node(tactic_id)
        if existing is not None:
            _validate_existing_tactic(edge, existing, view)
        else:
            fields = {
                key: value
                for key, value in edge.items()
                if key
                not in (
                    "tactic_id",
                    "source_state_id",
                    "produced_goal_ids",
                )
                and value is not None
            }
            fields.setdefault("subgoal_count", len(edge.get("produced_goal_ids", [])))
            if edge.get("tactic_label") is not None:
                fields["tactic_label"] = edge["tactic_label"]
            ops.append(UpsertNode("TacticApplication", tactic_id, fields))
            ops.append(
                AddEdge(
                    "HAS_TACTIC", edge["source_state_id"], tactic_id, f"{tactic_id}-at"
                )
            )
            produced = edge.get("produced_goal_ids", [])
            for child_index, goal_id in enumerate(produced):
                ops.append(
                    AddEdge(
                        "FORMAL_REQUIRES",
                        tactic_id,
                        goal_id,
                        f"{tactic_id}-req-{child_index}",
                        {"child_index": child_index},
                    )
                )
            if not produced and edge.get("executor_result") == "lean-accepted":
                ops.append(
                    AddEdge(
                        "CLOSES_STATE",
                        tactic_id,
                        edge["source_state_id"],
                        f"{tactic_id}-closes",
                    )
                )

    checkpoint = result.get("checkpoint")
    if checkpoint and checkpoint.get("frontier_state_ids"):
        serial = _next_serial(view, "fc", proof_id)
        checkpoint_id = f"{result['proof_id']}/fc-{serial}"
        ops.append(
            UpsertNode(
                "FormalCheckpoint",
                checkpoint_id,
                {
                    "epoch_ms": checkpoint.get("epoch_ms", 0),
                    "actor": actor,
                },
            )
        )
        ops.append(
            AddEdge("HAS_CHECKPOINT", run_id, checkpoint_id, f"{checkpoint_id}-in")
        )
        for position, state_id in enumerate(checkpoint["frontier_state_ids"]):
            ops.append(
                AddEdge(
                    "CHECKPOINT_FRONTIER",
                    checkpoint_id,
                    state_id,
                    f"{checkpoint_id}-{position}",
                )
            )

    certificate = result.get("certificate")
    if certificate:
        certificate_id = f"{proof_id}/cert-{_next_serial(view, 'cert', proof_id)}"
        ops.append(
            UpsertNode(
                "Certificate",
                certificate_id,
                {
                    "actor": actor,
                    "producer_run_id": result["run_id"],
                    "artifact_hash": certificate["artifact_hash"],
                    "environment_hash": result["environment_hash"],
                    "status": certificate.get("status", "candidate"),
                },
            )
        )
        ops.append(
            AddEdge(
                "PRODUCED_CERTIFICATE",
                result["run_id"],
                certificate_id,
                f"{certificate_id}-produced",
            )
        )
        declaration_id = result.get("declaration_id")
        if declaration_id:
            ops.append(
                AddEdge(
                    "CERTIFIES",
                    certificate_id,
                    declaration_id,
                    f"{certificate_id}-certifies",
                )
            )

        environments = {edge.dst_id for edge in view.edges_from(result["run_id"], "RAN_UNDER")}
        if len(environments) != 1:
            raise ValueError("certificate requires one committed run environment")
        environment_id = next(iter(environments))
        environment = view.node(environment_id)
        if environment is None or environment.fields.get("environment_hash") != result["environment_hash"]:
            raise ValueError("certificate environment differs from committed run environment")
        ops.append(AddEdge(
            "CERTIFICATE_ENVIRONMENT", certificate_id, environment_id,
            f"{certificate_id}-environment",
        ))

    for obstruction in result.get("obstructions", []):
        obstruction_id = obstruction["obstruction_id"]
        if view.node(obstruction_id) is not None:
            continue
        ops.append(
            UpsertNode(
                "Obstruction",
                obstruction_id,
                {
                    **{key: value for key, value in obstruction.items() if key != "obstruction_id"},
                    "description": obstruction.get("description", ""), "actor": actor,
                },
            )
        )
        ops.append(
            AddEdge(
                "RAISED_OBSTRUCTION",
                obstruction["formal_run_id"],
                obstruction_id,
                f"{obstruction_id}-raised",
            )
        )
        for position, state_id in enumerate(obstruction.get("formal_state_ids", [])):
            ops.append(
                AddEdge(
                    "AT_STATE",
                    obstruction_id,
                    state_id,
                    f"{obstruction_id}-state-{position}",
                )
            )

    return ops


def _validate_existing_tactic(edge, existing, view):
    """A repeated backend ID must describe exactly the committed AND branch."""
    if existing.label != "TacticApplication":
        raise ValueError("formal result reused a non-tactic identity")
    tactic_id = edge["tactic_id"]
    for key in ("tactic_label", "tactic_args", "executor_result", "subgoal_count",
                "diagnostic_artifact", "model_provenance"):
        if key in edge and existing.fields.get(key) != edge[key]:
            raise ValueError(f"formal result changed existing tactic {key}")
    sources = {item.src_id for item in view.edges_to(tactic_id, "HAS_TACTIC")}
    children = view.edges_from(tactic_id, "FORMAL_REQUIRES")
    expected = {(index, child) for index, child in enumerate(edge["produced_goal_ids"])}
    actual = {(item.fields.get("child_index"), item.dst_id) for item in children}
    if sources != {edge["source_state_id"]} or len(children) != len(expected) or actual != expected:
        raise ValueError("formal result changed existing tactic source or mandatory children")


def critic_result_to_ops(
    result: Mapping[str, Any], *, claim_id: str, attempt_id: str
) -> list[Any]:
    """A critic verdict: the Attempt, its review edge, maybe the promotion."""
    # Actor is injected from the lease by result_to_proposal, never the model.
    validate_critic_result({key: value for key, value in result.items() if key != "actor"},
                           claim_id=claim_id)
    verdict = result["verdict"]
    ops: list[Any] = [
        UpsertNode(
            "Attempt",
            attempt_id,
            {
                "actor": result.get("actor", "critic"),
                "worker_class": "critic",
                "status": verdict,
                "explanation": result["explanation"],
                "evidence_ids": list(result["evidence_ids"]),
                "backend_id": result["backend_id"],
                "context_digest": result["context_digest"],
                "reviewed_input_hash": result["reviewed_input_hash"],
                "review_source_count": result["review_source_count"],
            },
        ),
        AddEdge(
            "REVIEWS_CLAIM",
            attempt_id,
            claim_id,
            f"{attempt_id}-reviews",
        ),
    ]
    if verdict in (AttemptStatus.SUPPORTED.value, AttemptStatus.CRITIC_ACCEPTED.value):
        ops.append(
            SetField("Claim", claim_id, "status", "critic-accepted", prior="provisional")
        )
    return ops


def research_result_to_ops(
    result: Mapping[str, Any], *, proof_id: str, view: ReadView,
    leased_move_id: str | None = None,
) -> list[Any]:
    """Complete one investigation and queue a successor under the same state.

    This small contract supports one research alternative, not a mathematical
    decomposition. Reject richer results rather than silently dropping goals.
    Model output cannot select IDs or change the executed move's scope.
    """
    allowed = {"parent_state_id", "detail", "move_id", "context_digest", "proof_id",
               "base_revision", "lease_id", "fencing_token"}
    if unknown := set(result) - allowed:
        raise ValueError(f"unsupported research result fields: {sorted(unknown)}")
    parent_state_id = result["parent_state_id"]
    detail = result.get("detail")
    if not isinstance(detail, str) or not detail.strip():
        raise ValueError("research result detail must be a non-empty string")
    ops: list[Any] = []
    inherited: dict[str, Any] = {}
    targets: set[str] = set()
    if leased_move_id is not None:
        parents = {edge.src_id for edge in view.edges_to(leased_move_id, "PROPOSES")}
        if parents != {parent_state_id}:
            raise ValueError("research result must target the leased move's unique parent")
        move = view.node(leased_move_id)
        if move is None or move.label != "ResearchMove":
            raise ValueError("leased research move is not committed")
        status = move.fields.get("status")
        if status not in {"queued", "open", "leased"}:
            raise ValueError("leased research move is no longer executable")
        if status == "queued":
            ops.append(SetField("ResearchMove", leased_move_id, "status", "open", prior=status))
            status = "open"
        ops.append(SetField("ResearchMove", leased_move_id, "status", "closed", prior=status))
        if "required_claim_ids" in move.fields:
            inherited["required_claim_ids"] = move.fields["required_claim_ids"]
        targets = {edge.dst_id for edge in view.edges_from(leased_move_id, "MOVE_TARGETS")}
    serial = _next_serial(view, "rm", proof_id)
    move_id = f"{proof_id}/rm-{serial}"
    if "move_id" in result and result["move_id"] != move_id:
        raise ValueError("research successor move_id must match the host-allocated identity")
    ops.extend([
        UpsertNode(
            "ResearchMove",
            move_id,
            {"status": "queued", "detail": detail, **inherited},
        ),
        AddEdge("PROPOSES", parent_state_id, move_id, f"{move_id}-proposed"),
    ])
    for index, target in enumerate(sorted(targets)):
        ops.append(AddEdge("MOVE_TARGETS", move_id, target, f"{move_id}-target-{index}"))
    return ops


# -- helpers --------------------------------------------------------------------


def _advance_status(ops: list[Any], label: str, record, fields: Mapping[str, Any]) -> None:
    """Queue a compare-and-set status write only where it moves forward."""
    new_status = fields.get("status")
    current = record.fields.get("status")
    if new_status and new_status != current:
        ops.append(SetField(label, record.node_id, "status", new_status, prior=current))


def _next_serial(view: ReadView, prefix: str, proof_id: str) -> int:
    """One past the highest committed ``<prefix>-<serial>`` local id."""
    import re

    pattern = re.compile(r"^[^/]+/" + re.escape(prefix) + r"-([1-9][0-9]*)$")
    highest = 0
    for record in view.list_nodes(proof_id):
        match = pattern.match(record.node_id)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1
