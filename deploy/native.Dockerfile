ARG PROVIDER_BASE=python@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
FROM ${PROVIDER_BASE} AS build-base
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates curl git libgmp-dev libssl-dev pkg-config unzip zstd && \
    rm -rf /var/lib/apt/lists/*
RUN python -m pip install --no-cache-dir uv==0.8.3
RUN apt-get update && apt-get install -y --no-install-recommends cmake && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY pyproject.toml uv.lock README.md /build/
COPY packages/persistent-atp-client/pyproject.toml /build/packages/persistent-atp-client/pyproject.toml
RUN --mount=type=cache,target=/root/.cache/uv uv export --locked --extra dev --no-hashes --no-emit-project --no-emit-package persistent-atp-client --output-file /dependencies.txt > /dev/null && \
    uv venv --python /usr/local/bin/python /build/.venv && uv pip install --python /build/.venv/bin/python -r /dependencies.txt
COPY src/omegaclaw/__init__.py src/omegaclaw/deployment_manifest.py /build/src/omegaclaw/
COPY src/omegaclaw/config/deployment-manifest.schema.json /build/src/omegaclaw/config/deployment-manifest.schema.json
COPY deploy/runtime-manifest.json deploy/build-assets.py /build/deploy/
COPY deploy/native/Cargo.lock /build/deploy/native/Cargo.lock
COPY patches/mathematics-ai-atp/ /build/patches/mathematics-ai-atp/
COPY examples/formal_v2/constructed-deployments.json /build/examples/formal_v2/constructed-deployments.json
ENV PATH=/build/.venv/bin:/opt/atp/toolchain/bin:/root/.cargo/bin:$PATH \
    ELAN_HOME=/opt/atp/toolchain PYTHON_DOTENV_DISABLED=1 PYTHONDONTWRITEBYTECODE=1 \
    GIT_OPTIONAL_LOCKS=0 PYTHONPATH=/build/src:/build

FROM build-base AS mork
COPY src/ /build/src/
COPY mork/ /build/mork/
COPY schemas/ /build/schemas/
COPY fixtures/formal_v2/ /build/fixtures/formal_v2/
COPY packages/persistent-atp-client/ /build/packages/persistent-atp-client/
COPY scripts/build-native-runtime.py scripts/required-tests.py /build/scripts/
RUN --mount=type=cache,target=/root/.cargo --mount=type=cache,target=/root/.rustup python deploy/build-assets.py mork

FROM build-base AS lean
RUN python deploy/build-assets.py lean

FROM lean AS lean-dependencies
# Lake advertises these dependency paths even though the main libraries do not
# import them. Provision real libraries so every audited search path exists.
RUN cd /opt/atp/native/mathlib && lake build Cli && \
    cd /opt/atp/native/pantograph && lake build LSpec
RUN python -c 'import os,subprocess; from pathlib import Path; base=Path("/opt/atp/native"); roots=[base/"mathlib",base/"pantograph"]; paths=[(root/part).resolve() for root in roots for part in subprocess.check_output(["lake","env","printenv","LEAN_PATH"],cwd=root,text=True).strip().split(os.pathsep) if part]; assert all(path.is_dir() for path in paths), [str(path) for path in paths if not path.is_dir()]'

FROM build-base AS provider-packages
RUN --mount=type=cache,target=/root/.cache/uv python deploy/build-assets.py provider

FROM build-base AS source-identity
COPY . /build/
RUN mkdir -p /opt/atp && python -m omegaclaw.deployment_manifest --manifest deploy/runtime-manifest.json --root /build source-identity --output /opt/atp/runtime-source.json

FROM ${PROVIDER_BASE} AS assets
COPY --from=source-identity /opt/atp/runtime-source.json /opt/atp/runtime-source.json
COPY --from=mork /opt/atp/native/lib /opt/atp/native/lib
COPY --from=mork /opt/atp/native/mork-build/build-report.json /opt/atp/native/evidence/mork-build.json
COPY --from=mork /opt/atp/native/mork-build/native-coverage.json /opt/atp/native/evidence/mork-coverage.json
COPY --from=lean-dependencies /opt/atp/native/mathlib /opt/atp/native/mathlib
COPY --from=lean-dependencies /opt/atp/native/pantograph /opt/atp/native/pantograph
COPY --from=lean-dependencies /opt/atp/native/evidence/lean-build.json /opt/atp/native/evidence/lean-build.json
COPY --from=lean-dependencies /opt/atp/toolchain /opt/atp/toolchain
COPY --from=provider-packages /opt/atp/provider /opt/atp/provider
