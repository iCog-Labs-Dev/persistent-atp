ARG PROVIDER_BASE=python@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
FROM persistent-atp/native-assets:local AS assets
FROM ${PROVIDER_BASE} AS admin
RUN python -m pip install --no-cache-dir uv==0.8.3
COPY . /build/
WORKDIR /build
RUN --mount=type=cache,target=/root/.cache/uv uv build --wheel --project packages/persistent-atp-client --out-dir /wheels && \
    uv build --wheel --out-dir /wheels && \
    uv export --locked --no-dev --no-hashes --no-emit-project --no-emit-package persistent-atp-client --output-file /core.txt > /dev/null && \
    uv venv --python /usr/local/bin/python /opt/atp/admin && \
    uv pip install --python /opt/atp/admin/bin/python -r /core.txt /wheels/*.whl && \
    /opt/atp/admin/bin/python -m omegaclaw.deployment_manifest --manifest deploy/runtime-manifest.json --root /build source-identity --output /opt/atp/runtime-source.json

FROM ${PROVIDER_BASE} AS provider
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git libgmp10 libgomp1 && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd --gid 10001 atp && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /var/lib/atp/provider atp && \
    mkdir -p /var/lib/atp/provider && chown 10001:10001 /var/lib/atp/provider
COPY --from=assets --chown=10001:10001 /opt/atp /opt/atp
COPY --from=admin /opt/atp/admin /opt/atp/admin
COPY --from=admin /opt/atp/runtime-source.json /opt/atp/runtime-source.json
COPY --from=admin /wheels /opt/atp/wheels
COPY deploy/config/ /opt/atp/config/
COPY deploy/runtime-manifest.json examples/formal_v2/constructed-deployments.json /opt/atp/config/
COPY deploy/provider-runtime.py /opt/atp/provider-runtime.py
COPY scripts/required-tests.py /opt/atp/required-tests.py
ENV PATH=/opt/atp/provider/.venv/bin:/opt/atp/toolchain/bin:$PATH \
    PYTHONPATH=/opt/atp/provider PYTHON_DOTENV_DISABLED=1 PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 ELAN_HOME=/opt/atp/toolchain GIT_OPTIONAL_LOCKS=0 \
    HOME=/tmp XDG_CACHE_HOME=/tmp/cache TORCHINDUCTOR_CACHE_DIR=/tmp/torch-inductor \
    HF_HOME=/tmp/huggingface OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
WORKDIR /var/lib/atp/provider
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["python", "/opt/atp/provider-runtime.py"]
CMD ["start"]
