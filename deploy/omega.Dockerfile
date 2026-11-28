FROM persistent-atp/receiver:local AS overlay
USER root
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
COPY deploy/runtime-manifest.json /build/runtime-manifest.json
RUN python -c 'import json,subprocess; m=json.load(open("/build/runtime-manifest.json")); s=m["sources"]["omega"]; p="/build/Omega"; subprocess.run(["git","init",p],check=True); subprocess.run(["git","-C",p,"fetch","--depth=1",s["url"],s["revision"]],check=True); subprocess.run(["git","-C",p,"checkout","--detach","FETCH_HEAD"],check=True)'
RUN python -m omegaclaw.installer --omega-root /build/Omega --bundle-dir /bundle \
    --base-image singularitynet/omega@sha256:a258d30a92b58b8b4bc104605ee57f20b2c2527b2a9ac3532186057098619f3b

FROM singularitynet/omega@sha256:a258d30a92b58b8b4bc104605ee57f20b2c2527b2a9ac3532186057098619f3b
USER root
WORKDIR /PeTTa
ENV OMEGA_DIR=/PeTTa/repos/Omega \
    PERSISTENT_ATP_OMEGA_STATE=/PeTTa/repos/Omega/memory/persistent_atp/workflow.json
RUN test "$(git -C /PeTTa rev-parse HEAD)" = 7037f4c2ad378c52fc328004fe216d5118b674f0
COPY --from=overlay /bundle/omega/ /PeTTa/repos/Omega/
COPY --from=overlay /bundle/omega/run.metta /PeTTa/run.metta
COPY --from=overlay --chown=www-data:www-data --chmod=0600 /bundle/omega/proxy/nginx.conf.template /bundle/omega/proxy/nginx.sh /opt/nginx/
COPY deploy/start-omega.sh /opt/atp/start-omega.sh
COPY --from=overlay /opt/atp/runtime-source.json /opt/atp/runtime-source.json
RUN python3 -c 'import sys,httpx; assert sys.version_info >= (3,11)' && \
    swipl -q -g 'use_module(library(janus)), py_call(sys:version_info, _), halt' && \
    PYTHONPATH=/PeTTa/repos/Omega/plugins/persistent_atp python3 -c 'from omegaclaw.runtime import verify_manifest; verify_manifest("/PeTTa/repos/Omega")'
ENTRYPOINT ["/bin/bash", "/opt/atp/start-omega.sh"]
