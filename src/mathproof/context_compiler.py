"""Compatibility entry points delegating to the shared context runtime.

Callers must supply an explicitly configured ContextLeaseCompiler. A live view
alone cannot establish a lease's journal revision, artifact access, or budgets.
"""
from context_compiler import CompiledDispatch, ContextLeaseCompiler
from context_compiler.contracts import PacketKind
from context_compiler.errors import ContextValidationError
from .scheduler import Lease

__all__ = ["compile_context", "compile_formal_request"]


def compile_context(lease: Lease, compiler: ContextLeaseCompiler) -> CompiledDispatch:
    """Return the canonical packet, provenance and worker input together."""
    if not isinstance(compiler, ContextLeaseCompiler):
        raise TypeError("supply a configured ContextLeaseCompiler, not a bare view")
    return compiler.compile(lease)


def compile_formal_request(lease: Lease, compiler: ContextLeaseCompiler) -> CompiledDispatch:
    """Compile an existing run; unprepared declarations fail explicitly."""
    dispatch = compile_context(lease, compiler)
    if dispatch.packet.packet_kind is not PacketKind.FORMAL:
        raise ContextValidationError("formal request requires a formal dispatch")
    return dispatch
