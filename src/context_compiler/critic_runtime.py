"""Bind critic context compilation to the scheduler's exact lease snapshot."""
from dataclasses import dataclass

from shared.vocab import WorkerClass

from .contracts import CompileRequest, PacketKind, TextBudget
from .critic import compile_critic
from .dispatch import CompiledDispatch, LeaseLike
from .errors import ContextValidationError
from .snapshot import ProofSnapshot, StaleSnapshotError
from .sources import ArtifactSource


@dataclass(frozen=True)
class CriticRuntimeConfig:
    max_tokens: int = 4000
    max_nodes: int = 200

    def __post_init__(self):
        for name in ("max_tokens", "max_nodes"):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise ContextValidationError(f"{name} must be a positive integer")


def compile_critic_for_lease(
    lease: LeaseLike, snapshot: ProofSnapshot, artifacts: ArtifactSource,
    config: CriticRuntimeConfig,
) -> CompiledDispatch:
    if not isinstance(lease, LeaseLike) or lease.worker_class != WorkerClass.CRITIC.value:
        raise ContextValidationError("critic compilation requires a critic lease")
    if not isinstance(config, CriticRuntimeConfig):
        raise ContextValidationError("config must be a CriticRuntimeConfig")
    if not isinstance(snapshot, ProofSnapshot):
        raise ContextValidationError("snapshot must be a ProofSnapshot")
    if lease.proof_id != snapshot.proof_id or lease.base_revision != snapshot.revision:
        raise StaleSnapshotError("critic snapshot differs from leased proof or revision")
    request = CompileRequest(
        task_id=lease.selected_move_id, proof_id=lease.proof_id,
        base_revision=lease.base_revision, packet_kind=PacketKind.CRITIC,
        worker_class=WorkerClass.CRITIC, text_budget=TextBudget(config.max_tokens),
    )
    result = compile_critic(request, snapshot, artifacts, claim_id=lease.selected_move_id,
                            max_nodes=config.max_nodes)
    return CompiledDispatch.from_compilation(lease=lease, compilation=result, worker_input=result.packet.content)
