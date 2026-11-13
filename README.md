# Persistent ATP

This checkout combines the shared proof-system foundation with lease-bound scheduler dispatch.

Persistent ATP is a Python research prototype for long-running automated theorem proving. It stores research claims, formal proof states, tactic branches, reviews, and provenance across search sessions. Workers propose graph changes; a deterministic commit gate decides what becomes durable state.

The reference write path is:

```text
worker result → Proposal → CommitGate validation → hash-chained SQLite journal
                                               → MORK graph projection (when configured)
```

The journal is authoritative. Leases and scheduling events are audited separately from the proof hash chain. The gate can project committed events into MORK and catch up the graph after an interrupted projection.

## Features

- **Deterministic commits:** Typed graph operations, schema and status validation, worker authority checks, base-revision checks, fenced leases, typed rejections, and an append-only SHA-256 journal (`src/commit_gate/`).
- **Live MORK projection:** A proof-scoped graph view backed by `libmork_ffi.so`, an event projector, and journal-to-graph catch-up after a restart (`mork/backend/`, `mork/projector/`). The FFI is an optional runtime dependency.
- **Formal proof graph:** Exact formal states are OR nodes; a tactic application requires *every* Lean-produced child goal. Failed tactics retain diagnostics and cannot close a state (`src/mathproof/`, `schemas/`).
- **Global scheduler:** Ranks research moves, formal targets, critic tasks, and obstructions from committed state. `lease_next` grants work atomically under contention with actor, revision, and fencing checks (`src/mathproof/scheduler.py`).
- **Formal ATP boundary:** Schema-validated HTTP providers and an optional maths-ai/Pantograph/Lean adapter share the formal-search contract. `FakeFormalATP` supports local tests (`src/mathproof/`).
- **Lease-bound dispatch:** Research, critic review, and prepared formal work use the shared context compiler, explicit worker handlers, and gate-only result commits. Context packets retain budgets, source manifests, and exact revision/lease identity (`src/context_compiler/`, `src/mathproof/cycle.py`).
- **Critic reviews:** Bounded claim/dependency/evidence packets, replaceable review backends, validated verdicts, and journalled explanations and provenance. Unchanged negative or inconclusive reviews are not repeatedly dispatched (`src/mathproof/critic.py`).
- **Statement alignment:** Informal claims and Lean declarations remain separate. Reviewers produce alignment records, but a model review alone cannot establish a formal proof (`src/alignment/`).
- **Content-addressed artifacts:** A PostgreSQL store can save exact bytes under `sha256:` identifiers; its schema is applied explicitly (`src/artifacts/`).
- **MORK tooling:** MeTTa query rules, a file projector, and a proof visualizer live under `mork/`.

The dispatch cycle requires configured worker handlers. Formal-run preparation and continuation, obstruction-consumer policy, and an OmegaClaw agent service remain separate integrations. Heuristic scores, LLM reviews, and fake ATP output do not count as Lean verification. Formal promotion requires the gate's replay and alignment checks; a deployment must supply independent Lean replay before treating certificates as verified.

## Context compilation

The context compilation subsystem builds deterministic, budgeted context
packets for formal ATP, research, critic review, and obstruction-analysis tasks. See the
[context compiler guide](src/context_compiler/README.md) for its architecture,
end-to-end usage, selection behavior, outputs, and current integration
boundaries.

## Set up the reference environment

Use Python **3.11 or newer**. The system `python` on some development machines is 3.10 and cannot import this package. From the repository root:

```bash
python3.11 -m venv .venv  # or use another installed Python 3.11+
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest \
  src/commit_gate/tests src/shared/tests src/mathproof/tests \
  src/alignment/tests src/artifacts/tests/test_hashing.py \
  mork/projector/tests mork/visualizer/tests mork/tests -q
```

If the venv was created without pip, run `.venv/bin/python -m ensurepip --upgrade` before installing. This service-free test selection uses SQLite and in-memory views. Real MORK FFI tests are skipped when its library is unavailable; no ATP service is needed.

The full test suite is `.venv/bin/python -m pytest -q`. It also includes PostgreSQL artifact tests when a test database is configured.

## Optional integrations

### Live MORK graph

The MORK view needs `libmork_ffi.so` loaded at process start. With a built library, run its integration tests and inspect a journal through the recovery CLI:

```bash
export MORK_LIBRARY=/absolute/path/to/libmork_ffi.so
scripts/with-mork.sh .venv/bin/python -m pytest mork/tests src/commit_gate/tests/test_gate_projection.py -q
scripts/with-mork.sh .venv/bin/python -m commit_gate --db journal.db status
scripts/with-mork.sh .venv/bin/python -m commit_gate --db journal.db catch-up
```

`scripts/with-mork.sh --install <command>` can fetch and build pinned sources; it needs Git, Cargo, a nightly Rust toolchain, and network access. See `mork/README.md` for the FFI and projection details.

### PostgreSQL artifact store

Create an artifact database, set `ARTIFACT_DB_URL` to its connection URL, and apply the schema once:

```bash
export ARTIFACT_DB_URL='postgresql://USER:PASSWORD@localhost:5432/artifacts'
.venv/bin/python -m artifacts.schema
```

See `.env.example` for configuration names. Database integration tests run when `ARTIFACT_TEST_DB_URL` is set in the environment **or `.env`**. Point it to a **separate** database whose name contains `test`; those tests truncate the artifact table. If the variable is absent from both places, the database tests are skipped. PostgreSQL artifact storage is a separate component, not the default journal store.

### Real formal ATP

The real adapter depends on the external `mathematics-ai-atp` package and its Lean/Pantograph tooling. With access to that repository, install the optional extra using `uv sync --extra real-atp`. The maths-ai adapter imports the backend lazily; the base install and reference tests do not require it. Independent Lean replay must also be configured for formal verification; the fake ATP and replay stub are test components.

## Repository map

| Path | Purpose |
| --- | --- |
| `src/commit_gate/` | Validation, journal, leases, and graph read contract |
| `src/mathproof/` | Scheduler, formal adapter, and soundness checks |
| `src/context_compiler/` | Budgeted, lease-bound research/formal/obstruction context |
| `src/alignment/` | Claim-to-declaration review and worker output |
| `src/artifacts/` | PostgreSQL byte store and hashing |
| `schemas/` | JSON contracts for proofs, leases, states, results, and alignment |
| `mork/` | Live FFI view, projection, MeTTa rules, and visualization |
| `scripts/with-mork.sh` | Preload or build the MORK FFI before running a command |
