import asyncio
import threading

from omegaclaw.api import serve
from omegaclaw.container_acceptance import export_proof
from omegaclaw.receiver import ReferenceReceiver
from omegaclaw.service import OperationService


def test_acceptance_collects_real_http_export_without_direct_storage_access(tmp_path):
    service = OperationService(tmp_path / 'service')
    service.submit({'schema_version': 1, 'request_id': 'create-for-export', 'workspace': 'reference',
        'operation': 'proof-create', 'arguments': {'spec': '{"proof_id":"exportCase","title":"Export","literal_target":"True"}'}})
    receiver = ReferenceReceiver(service)
    token = 'container-acceptance-export-test-token'
    server = serve(service, token, receiver=receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        result = asyncio.run(export_proof(f'http://127.0.0.1:{server.server_port}', token, 'exportCase', tmp_path))
        assert result['lifecycle'] == 'succeeded'
        assert result['result']['formal_verified'] is False
        assert (tmp_path / 'proof-export.json').is_file()
    finally:
        server.shutdown()
        server.server_close()
        receiver.close()
        service.close()
