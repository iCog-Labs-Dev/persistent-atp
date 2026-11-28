# Container deployment

Host prerequisites are Git, Docker with BuildKit and Docker Compose. The full
CPU profile requires Linux x86-64 with AES/SSE2. The reference profile runs
without the native/model stack. No host Python, Rust, Lean, Neo4j or LangGraph
installation is required.

## Reference profile

From the repository root:

```bash
docker compose --profile reference build reference-init
docker compose --profile reference up -d --wait receiver-reference
curl --fail http://127.0.0.1:8765/ready
docker compose --profile reference stop
```

`/health` is process liveness. `/ready` checks the selected storage and provider
configuration in background workers. A listening process is not yet ready.
Readiness never establishes mathematical verification.

`bash scripts/test-container-reference.sh` creates and removes an isolated test
project, including its test volumes. It collects evidence in
`.runs/container-reference`. Ordinary `docker compose down` retains application
volumes. Use a separate Compose project for experiments.

The initializer creates the token and configuration once. Repeated startup
validates the existing bytes. A changed supplied token, profile, or native
binding fails instead of changing pending requests' interpretation.

## Full CPU build and startup

The manifest pins Python base images, PostgreSQL, Omega/PeTTa, Lean, Mathlib,
Pantograph, MORK, Rust, the provider source/patch, and model/tokenizer assets.
The native build runs Rust tests and requires 97 native Python tests with no
skips. Build logs are necessary evidence; file presence is not a passing gate.

```bash
bash scripts/build-containers.sh
```

This downloads and builds substantial native/model dependencies. Application
images retain Git, elan/lake and native Git metadata because runtime environment
validation uses them. Receiver and provider use separate Python environments.
Each application image records its actual source file hashes at
`/opt/atp/runtime-source.json`.

Set `PERSISTENT_ATP_DB_PASSWORD` in your environment or private root `.env`.
The database receives it through libpq environment settings, so URI escaping is
unnecessary. Set `PERSISTENT_ATP_INTAKE_PROVIDER=DeepSeek` or `ASIOne` and the
corresponding API key to enable informal intake/research. Empty leaves live
intake disabled. Credentials are supplied at runtime and excluded from image
contexts. `HF_TOKEN` is optional for the currently public pinned model release.

```bash
docker compose -f compose.full.yaml up -d --wait --wait-timeout 900 receiver
```

Startup proceeds through installation/model initialization, PostgreSQL schema,
provider readiness, immutable environment binding and receiver readiness.
Only the receiver is published, on host loopback. Model and native inputs are
read-only in application containers. PostgreSQL, provider runs, receiver journals,
installation bindings and Omega memory have separate named volumes.

For native provider acceptance, mount an evidence directory writable by UID
10001 and the deployment's `model-assets` volume into the provider image, then
run its `native-test` command. It requires every test in the constructor,
constructed-search and frozen-native scopes to execute without skips and writes
`/evidence/native-provider-coverage.json`. It checks quantified goals, malformed
commands, independent replay and negative controls. This gate must pass before
claiming native readiness for release.

## Live deployed task

After the native gate passes, enable intake credentials and run:

```bash
docker compose -f compose.full.yaml --profile live-acceptance up -d
docker compose -f compose.full.yaml wait acceptance
```

The acceptance client hosts the WebSocket endpoint; Omega connects to it. The
default input is the implication specification in `fixtures/proof_probe`.
Override the client's `--spec`, `--policy`, `--expect` and `--expect-reason` for
other cases. Expected outcomes and budgets are operator test settings, separate
from the literal theorem specification.

The client sends one managed task, checks the final report against receiver
authority, requires settled execution, collects the real SDK export and verifies
its hash chain/artifacts. Evidence is written under `.runs/full-acceptance`.
The client runs in a container and does not have the Docker socket.

For an external WebSocket endpoint, use profile `omega` and set `OMEGA_WS_URL`.
The selected Omega provider/model can be set with
`PERSISTENT_ATP_OMEGA_PROVIDER` and `PERSISTENT_ATP_OMEGA_MODEL`.

## Acceptance checks and limits

Reference acceptance does not cover the full CPU deployment. Release acceptance
must also demonstrate a positive native proof, verified lemma reuse, bounded
exhaustion, and separate Omega/receiver/provider restart cases. Restart evidence
must retain original task/request/run identities and budgets. Uncertain replay
delivery must be reconciled against its original receipt; restarting a container
does not authorize replacement mathematical work.

Use a fresh `COMPOSE_PROJECT_NAME=atp-acceptance-...` and evidence directory for
each independent case. The shell drivers require the same database/intake
settings as Compose. Root `.env` supplies runtime credentials to Compose;
credentials do not belong in case files or committed evidence.

```bash
export COMPOSE_PROJECT_NAME=atp-acceptance-conjunction
bash scripts/test-container-case.sh .runs/conjunction --spec /cases/conjunction.json
```

`scripts/test-container-case.sh` forwards the remaining arguments to the task
client. For a restart case, prepare a new evidence directory containing its
`case.override.json` and any referenced policy/spec files, then run:

```bash
export COMPOSE_PROJECT_NAME=atp-acceptance-restart-omega
bash scripts/test-container-restart.sh omega .runs/restart-omega
```

That driver starts the stack with its watcher already attached, kills the
selected service during an observed native attempt, and checks both the final
client report and original task/operation/run/budget identities. Use separate
projects for `receiver` and `provider`. The provider interruption case must
configure the client to expect an unverified outcome; frontier restoration is
not available. A case that misses the active attempt fails.

`scripts/test-container-mathlib-reuse.sh EVIDENCE_DIRECTORY` runs five required
controlled Mathlib tests against the provisioned native assets and binding. It
uses controlled candidates/tactics and actual Lean verification, rather than
claiming live invention. `scripts/test-container-replay-delivery.sh` injects a
lost verified replay reply in its own `atp-acceptance-replay-*` project and
requires the receiver to retain uncertainty without another replay.

After collection, `docker compose -f compose.full.yaml down` stops that selected
project while retaining its volumes. Use the same Compose override files when
collecting logs or stopping a case. `PERSISTENT_ATP_TEST_MODEL_VOLUME` can name
an existing verified model volume for test reuse; its contents are validated
again, never trusted from a marker alone.

Local acceptance was exercised on Linux x86-64 with AES/SSE2, Docker Compose
5.0.1, and a host with 15.24 GiB RAM. One observed loaded provider used about
2.3 GiB; that sample is not a peak-memory guarantee or a minimum host spec.
Native builds and model downloads require substantially more disk and time
than the reference profile. Reusing verified caches is supported; an empty-cache
build and a cached reproduction are different evidence.

Native frontier restoration and ThreadKeeper dispatch are outside this runtime's
current contracts. The unpublished advanced MORK fork is excluded. No image
publication or remote push is performed by these scripts.
