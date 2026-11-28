ARG RECEIVER_BASE=python@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
FROM ${RECEIVER_BASE} AS packages
WORKDIR /build
RUN python -m pip install --no-cache-dir uv==0.8.3
COPY . /build/
RUN uv build --wheel --project packages/persistent-atp-client --out-dir /wheels && \
    uv build --wheel --out-dir /wheels && \
    uv export --locked --no-dev --no-hashes --no-emit-project --no-emit-package persistent-atp-client --output-file /core.txt > /dev/null && \
    uv export --locked --no-dev --extra persistence --no-hashes --no-emit-project --no-emit-package persistent-atp-client --output-file /persistence.txt > /dev/null
RUN --mount=type=cache,target=/root/.cache/uv uv venv --python /usr/local/bin/python /opt/atp/venv && \
    uv pip install --python /opt/atp/venv/bin/python -r /core.txt /wheels/*.whl && \
    /opt/atp/venv/bin/python -m omegaclaw.deployment_manifest --manifest deploy/runtime-manifest.json --root /build check --require-build-inputs && \
    /opt/atp/venv/bin/python -m omegaclaw.deployment_manifest --manifest deploy/runtime-manifest.json --root /build source-identity --output /opt/atp/runtime-source.json && \
    /opt/atp/venv/bin/python -m omegaclaw.deployment_manifest --manifest deploy/runtime-manifest.json --root /build prepare-tokenizer --destination /opt/atp/tokenizer-cache

FROM ${RECEIVER_BASE} AS reference
RUN groupadd --gid 10001 atp && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /var/lib/atp atp
ENV PATH=/opt/atp/venv/bin:$PATH \
    PYTHON_DOTENV_DISABLED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOME=/tmp TIKTOKEN_CACHE_DIR=/opt/atp/tokenizer-cache
COPY --from=packages /opt/atp /opt/atp
WORKDIR /var/lib/atp
USER 10001:10001
RUN --network=none python -c 'from context_compiler.budgeting import CanonicalTokenCounter; assert CanonicalTokenCounter().count("offline runtime check") > 0'
EXPOSE 8765
ENTRYPOINT ["python", "-m", "omegaclaw.cli"]
CMD ["serve", "--config", "/installation/receiver.json"]

FROM packages AS persistent-packages
RUN --mount=type=cache,target=/root/.cache/uv uv pip install --python /opt/atp/venv/bin/python -r /persistence.txt

FROM packages AS acceptance-packages
RUN --mount=type=cache,target=/root/.cache/uv uv export --locked --no-dev --extra omega-playground --no-hashes \
    --no-emit-project --no-emit-package persistent-atp-client --output-file /acceptance.txt > /dev/null && \
    uv pip install --python /opt/atp/venv/bin/python -r /acceptance.txt

FROM reference AS acceptance
COPY --from=acceptance-packages /opt/atp/venv /opt/atp/venv
COPY fixtures/proof_probe/ /cases/
ENTRYPOINT ["python", "-m", "omegaclaw.container_acceptance"]

FROM persistent-atp/native-assets:local AS native-assets
FROM reference AS production
USER root
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git libgmp10 && \
    rm -rf /var/lib/apt/lists/*
COPY --from=persistent-packages /opt/atp/venv /opt/atp/venv
COPY --from=native-assets --chown=10001:10001 /opt/atp/native /opt/atp/native
COPY --from=native-assets --chown=10001:10001 /opt/atp/toolchain /opt/atp/toolchain
COPY --from=native-assets /opt/atp/provider/maths_ai /opt/atp/provider/maths_ai
ENV PATH=/opt/atp/toolchain/bin:/opt/atp/venv/bin:$PATH \
    ELAN_HOME=/opt/atp/toolchain GIT_OPTIONAL_LOCKS=0
USER 10001:10001
ENTRYPOINT ["python", "-m", "omegaclaw.deployment"]
CMD ["serve-production"]
