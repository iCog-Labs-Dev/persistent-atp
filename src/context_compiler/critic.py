"""Complete, bounded context for an informal claim review.

The critic reads exact committed claims and evidence. It never derives formal
verification from a review, or silently truncates a required dependency.
"""
from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import dataclass
from typing import Any, Mapping

from commit_gate.canon import content_hash
from commit_gate.state import belongs_to_proof
from shared.vocab import ClaimStatus, WorkerClass

from .budgeting import CharHeuristicTokenCounter, Section, TokenCounter, fit_sections
from .contracts import CompileRequest, CompiledResult, ContextPacket, PacketKind, SelectionDecision
from .errors import ContextValidationError
from .finalize import finalize_packet
from .snapshot import ProofSnapshot
from .sources import ArtifactSource


@dataclass(frozen=True)
class ResolvedCriticTask:
    claim_id: str
    records: tuple[Mapping[str, Any], ...]
    links: tuple[Mapping[str, Any], ...]
    input_hash: str


# Explicit traversal prevents unrelated proof history and prior reviews from
# entering the packet (or invalidating their own review fingerprints).
_LINKS = {
    "Claim": (("out", "DEPENDS_ON", "Claim"), ("out", "PROVED_BY", "Certificate"),
              ("in", "ALIGNS_CLAIM", "Alignment")),
    "Certificate": (("out", "REPLAYED_BY", "LeanReplay"),
                    ("out", "CERTIFIES", "FormalDeclaration"),
                    ("out", "CERTIFICATE_ENVIRONMENT", "Environment"),
                    ("in", "PRODUCED_CERTIFICATE", "FormalRun")),
    "Alignment": (("out", "ALIGNS_DECLARATION", "FormalDeclaration"),),
    "FormalDeclaration": (("out", "PINNED_ENVIRONMENT", "Environment"),),
    "FormalRun": (("out", "RAN_UNDER", "Environment"),
                  ("out", "SEARCHES", "FormalDeclaration")),
    "LeanReplay": (("out", "REPLAY_ENVIRONMENT", "Environment"),),
}


def _claim_text(fields):
    texts = [fields[key] for key in ("claim_text", "statement")
             if isinstance(fields.get(key), str) and fields[key].strip()]
    if not texts or len(set(texts)) != 1:
        raise ContextValidationError("critic claim needs unambiguous claim_text or statement")
    return texts[0]


def resolve_critic_task(
    snapshot: ProofSnapshot, claim_id: str, *, max_nodes: int = 200,
) -> ResolvedCriticTask:
    """Resolve all claim dependencies and linked evidence at one revision."""
    if not isinstance(snapshot, ProofSnapshot):
        raise ContextValidationError("snapshot must be a ProofSnapshot")
    if type(max_nodes) is not int or max_nodes <= 0:
        raise ContextValidationError("max_nodes must be a positive integer")
    records, links = {}, {}
    queue = deque([(claim_id, "Claim")])
    while queue:
        identity, expected_label = queue.popleft()
        if not isinstance(identity, str) or not belongs_to_proof(identity, snapshot.proof_id):
            raise ContextValidationError("critic context source is outside the proof")
        if identity in records:
            if records[identity]["label"] != expected_label:
                raise ContextValidationError("critic context has conflicting source labels")
            continue
        if len(records) >= max_nodes:
            raise ContextValidationError("critic dependency/evidence retrieval exceeds max_nodes")
        node = snapshot.view.node(identity)
        if node is None or node.label != expected_label:
            raise ContextValidationError(f"required critic source {identity!r} is missing or has the wrong label")
        fields = dict(node.fields)
        if expected_label == "Claim":
            _claim_text(fields)
            assumptions = fields.get("assumptions", [])
            if not isinstance(assumptions, (list, tuple)) or not all(
                isinstance(item, str) and item.strip() for item in assumptions
            ):
                raise ContextValidationError("critic assumptions must be a list of non-empty strings")
            try:
                ClaimStatus(fields.get("status"))
            except (ValueError, TypeError) as exc:
                raise ContextValidationError("critic claim has invalid status") from exc
        if identity == claim_id:
            if fields.get("status") != ClaimStatus.PROVISIONAL.value:
                raise ContextValidationError("critic target must be provisional")
            if not isinstance(fields.get("argument"), str) or not fields["argument"].strip():
                raise ContextValidationError("critic target requires a non-empty argument")
        records[identity] = {"id": identity, "label": node.label, "fields": fields}
        for direction, rel_type, label in _LINKS.get(node.label, ()):
            edges = (snapshot.view.edges_from(identity, rel_type) if direction == "out"
                     else snapshot.view.edges_to(identity, rel_type))
            for edge in sorted(edges, key=lambda item: item.edge_id):
                links[edge.edge_id] = {"id": edge.edge_id, "type": rel_type,
                                       "source": edge.src_id, "target": edge.dst_id,
                                       "fields": dict(edge.fields)}
                queue.append((edge.dst_id if direction == "out" else edge.src_id, label))
    sources = tuple(records[key] for key in sorted(records))
    relationships = tuple(links[key] for key in sorted(links))
    try:
        fingerprint = content_hash({"sources": sources, "links": relationships})
    except (ValueError, TypeError) as exc:
        raise ContextValidationError("critic sources must be canonical JSON") from exc
    return ResolvedCriticTask(claim_id, sources, relationships, fingerprint)


def compile_critic(
    request: CompileRequest, snapshot: ProofSnapshot, artifacts: ArtifactSource,
    *, claim_id: str, max_nodes: int = 200, token_counter: TokenCounter | None = None,
) -> CompiledResult:
    """Keep the claim, assumptions, dependencies and evidence mandatory."""
    if not isinstance(request, CompileRequest) or not isinstance(snapshot, ProofSnapshot):
        raise ContextValidationError("critic compilation requires a request and proof snapshot")
    if request.packet_kind is not PacketKind.CRITIC or request.worker_class is not WorkerClass.CRITIC:
        raise ContextValidationError("critic compilation requires a critic packet and worker")
    if request.text_budget is None:
        raise ContextValidationError("critic compilation requires a text budget")
    snapshot.require_matches(request)
    task = resolve_critic_task(snapshot, claim_id, max_nodes=max_nodes)
    references = set()
    for record in task.records:
        fields = record["fields"]
        pointers = fields.get("evidence_artifacts", []) if record["label"] == "Claim" else []
        if not isinstance(pointers, (list, tuple)):
            raise ContextValidationError("evidence_artifacts must be a list of content hashes")
        if record["label"] == "Certificate":
            pointers = [*pointers, fields.get("artifact_hash")]
        for pointer in pointers:
            if not isinstance(pointer, str) or len(pointer) != 71 or not pointer.startswith("sha256:"):
                raise ContextValidationError("critic evidence requires sha256 content hashes")
            references.add(pointer)
    evidence = []
    for pointer in sorted(references):
        if not artifacts.exists(pointer):
            raise ContextValidationError(f"required critic evidence {pointer!r} is unavailable")
        data = artifacts.get(pointer)
        if not isinstance(data, bytes) or "sha256:" + hashlib.sha256(data).hexdigest() != pointer:
            raise ContextValidationError("critic artifact content hash mismatch")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ContextValidationError("critic evidence must be UTF-8 text") from exc
        evidence.append({"id": pointer, "text": text})
    payload = {"role": "critic", "task_id": request.task_id, "proof_id": request.proof_id,
               "revision": request.base_revision, "claim_id": claim_id,
               "sources": task.records, "links": task.links, "artifacts": evidence,
               "input_hash": task.input_hash}
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    fit = fit_sections(
        (Section("critic", "Critic context", serialized, mandatory=True),),
        request.text_budget, token_counter or CharHeuristicTokenCounter(),
        render=lambda sections: "\n\n".join(section.body for section in sections),
    )
    decisions = tuple(SelectionDecision(
        record["id"], content_hash(record),
        record["fields"].get("status") or record["fields"].get("lifecycle") or "pending",
        True, "required claim or linked review evidence",
    ) for record in task.records)
    decisions += tuple(SelectionDecision(pointer, pointer, "pending", True, "required evidence artifact")
                       for pointer in sorted(references))
    packet = ContextPacket(request.task_id, request.proof_id, request.base_revision,
                           PacketKind.CRITIC, fit.text, text_budget=request.text_budget)
    return finalize_packet(packet, decisions, compiler_version="critic/1", rendering_version="canonical-json/1")
