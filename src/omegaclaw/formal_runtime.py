"""Trusted receiver driver over PR85's formal-v2 client and admission helpers.

Provider requests and leases remain in the existing operational ledger, outside
Omega's cache. Network work never holds the journal connection's service lock.
"""
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import time
import os
from urllib.parse import urlsplit
from types import SimpleNamespace
from pathlib import Path

from commit_gate.canon import canonical_json, content_hash
from commit_gate.ops import AddEdge, UpsertNode
from commit_gate.proposal import Proposal
from context_compiler.contracts import FormalExecutionLimits
from context_compiler.formal import CheckpointPolicy, PremiseAccessibility
from context_compiler.formal_runtime import FormalLeaseCompiler, FormalRuntimeConfig
from mathproof.formal_v2 import MANIFEST_HASH
from mathproof.maths_ai_http import MathsAIAPIError as FormalV2Error, MathsAIHTTPFormalATP
from mathproof.formal_v2_admission import admit_search, admit_replay, promotion_proposal
from mathproof.scheduler import GlobalScheduler


class ReplayReconciliationRequired(FormalV2Error):
    def __init__(self, message):
        super().__init__(message, code='FORMAL_REPLAY_RECONCILIATION_REQUIRED')
    public_summary = 'Independent replay delivery is uncertain; reconcile its receipt before authorizing another replay.'


class ReplayObservationPending(FormalV2Error):
    public_summary = 'The original replay receipt is pending; observation will resume without replacing its allowance.'

    def __init__(self):
        super().__init__(self.public_summary, code='FORMAL_REPLAY_OBSERVATION_PENDING')


class LemmaUsageRejected(FormalV2Error):
    public_summary = 'Independent parent replay did not use the selected verified lemma; the parent remains unpromoted.'

    def __init__(self):
        super().__init__(self.public_summary, code='VERIFIED_LEMMA_NOT_USED')


class LemmaUsageInconclusive(FormalV2Error):
    public_summary = 'The actual-use audit could not determine whether the parent used the verified lemma.'

    def __init__(self, *, timed_out=False):
        code = 'PARENT_USE_AUDIT_TIMEOUT' if timed_out else 'PARENT_USE_AUDIT_INCONCLUSIVE'
        super().__init__(self.public_summary, code=code)


class ContractMigrationRequired(FormalV2Error):
    public_summary = 'This operation uses an earlier formal contract; reconcile it before starting a new operation.'

    def __init__(self):
        super().__init__(self.public_summary, code='FORMAL_CONTRACT_MIGRATION_REQUIRED')


class _Artifacts:
    """Serialize local repository access; provider I/O never holds this lock."""
    def __init__(self, service):
        self.service = service

    def _call(self, method, *args):
        if self.service is None:
            raise FormalV2Error('readiness checks cannot access execution artifacts')
        with self.service.lock:
            return getattr(self.service.artifacts, method)(*args)

    def get(self, key): return self._call('get', key)
    def put(self, raw): return self._call('put', raw)
    def exists(self, key): return self._call('exists', key)


@dataclass(frozen=True)
class FormalProviderConfig:
    url: str
    deployment_id: str | None = None
    profile: str | None = None
    token: str | None = None
    timeout: float = 90
    max_steps: int = 100
    wall_clock_ms: int = 30000
    replay_steps: int = 128
    replay_wall_clock_ms: int = 60000
    poll_seconds: float = .25
    mode: str = 'real'
    reuse_lean: str | None = None
    reuse_environment: str | None = None

    def checkpoint_values(self):
        values = dict(self.__dict__)
        if self.reuse_environment is None:
            values.pop('reuse_environment')  # Preserve admitted Init operation identities.
        return values

    def __post_init__(self):
        parsed = urlsplit(self.url)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('formal endpoint cannot embed credentials, queries, or fragments')
        for name in ('max_steps', 'wall_clock_ms', 'replay_steps', 'replay_wall_clock_ms'):
            if type(getattr(self, name)) is not int or getattr(self, name) <= 0:
                raise ValueError(f'{name} must be a positive integer')
        if self.mode not in {'real', 'scripted-test'} or not .05 <= self.poll_seconds <= 5:
            raise ValueError('invalid formal execution mode or poll interval')
        if self.replay_wall_clock_ms / 1000 > self.timeout:
            raise ValueError('formal HTTP timeout must cover independent replay allowance')
        if not 0 < self.timeout <= 120:
            raise ValueError('formal HTTP timeout must be within (0, 120] seconds')
        MathsAIHTTPFormalATP(self.url, artifacts=_Artifacts(None), timeout=self.timeout)

    @classmethod
    def from_environment(cls):
        url = os.environ.get('PERSISTENT_ATP_FORMAL_URL', '')
        if not url:
            raise ValueError('PERSISTENT_ATP_FORMAL_URL is required')
        return cls(url=url, deployment_id=os.environ.get('PERSISTENT_ATP_FORMAL_DEPLOYMENT') or None,
            profile=os.environ.get('PERSISTENT_ATP_FORMAL_PROFILE') or None,
            token=os.environ.get('PERSISTENT_ATP_FORMAL_TOKEN') or None,
            max_steps=int(os.environ.get('PERSISTENT_ATP_FORMAL_MAX_STEPS', '100')),
            wall_clock_ms=int(os.environ.get('PERSISTENT_ATP_FORMAL_WALL_CLOCK_MS', '30000')),
            replay_steps=int(os.environ.get('PERSISTENT_ATP_FORMAL_REPLAY_STEPS', '128')),
            replay_wall_clock_ms=int(os.environ.get('PERSISTENT_ATP_FORMAL_REPLAY_WALL_CLOCK_MS', '60000')),
            timeout=float(os.environ.get('PERSISTENT_ATP_FORMAL_HTTP_TIMEOUT', '90')),
            reuse_lean=os.environ.get('PERSISTENT_ATP_REUSE_LEAN') or None,
            reuse_environment=os.environ.get('PERSISTENT_ATP_REUSE_ENVIRONMENT') or None)


class _Evidence:
    """Already validated network evidence, consumed offline under the gate lock."""
    def __init__(self, binding, canonical, artifacts, receipt=None):
        self.value, self.canonical, self.artifacts, self.receipt = deepcopy(binding), deepcopy(canonical), artifacts, receipt
        run = binding['request']['run_id']
        self.requests = {run: binding['request']}
        self.latest = {run: binding['snapshot']}

    def run_evidence(self, run_id):
        return deepcopy(self.latest[run_id]), deepcopy(self.canonical)

    def request_for(self, run_id):
        return deepcopy(self.requests[run_id])

    def binding(self, run_id):
        assert run_id in self.requests
        return deepcopy(self.value)

    def get_artifact(self, address):
        return self.artifacts[address]

    def restore(self, binding):
        if binding != self.value:
            raise FormalV2Error('persisted search binding changed')

    def replay_attestation(self, *args, **kwargs):
        if self.receipt is None:
            raise FormalV2Error('independent replay receipt is unavailable')
        return deepcopy(self.receipt)


class FormalWorkflow:
    def __init__(self, service, config):
        self.service, self.config = service, config
        self._callbacks = {}

    def client(self):
        return MathsAIHTTPFormalATP(self.config.url, artifacts=_Artifacts(self.service),
            timeout=self.config.timeout, token=self.config.token)

    def reuse_profile(self, *, deployment=None, verify_files=True):
        intake = getattr(self.service, 'intake', None)
        if intake is None or intake.config.lemma_reuse == 'disabled' or intake.config.imports == ('Init',):
            return None
        if not self.config.reuse_environment:
            raise ValueError('Mathlib lemma reuse requires a pinned receiver environment profile')
        if not self.config.reuse_lean:
            raise ValueError('Mathlib lemma reuse requires an explicitly configured Lean auditor')
        from .reuse_environment import load_profile
        return load_profile(self.config.reuse_environment, lean=self.config.reuse_lean,
            imports=intake.config.imports, toolchain=intake.config.toolchain,
            deployment=deployment, verify_files=verify_files)

    def deployment(self, client):
        caps = client.formal_capabilities()  # Exact pinned nine-schema compatibility.
        identity = self.config.deployment_id or (caps.get('default') or {}).get('deployment_id')
        deployment = caps['deployments'].get(identity)
        if not deployment or not deployment['available'] or not deployment.get('environment_hash'):
            raise FormalV2Error('configured formal deployment is unavailable')
        profile = self.config.profile
        if profile is None and identity == (caps.get('default') or {}).get('deployment_id'):
            profile = (caps.get('default') or {}).get('profile')
        if profile is None and len(deployment['profiles']) == 1:
            profile = next(iter(deployment['profiles']))
        if profile not in deployment['profiles']:
            raise FormalV2Error('explicit formal profile is required')
        if 'source' not in deployment['inputs']:
            raise FormalV2Error('configured deployment cannot execute committed Lean source inputs')
        return identity, profile, deployment

    def ready(self):
        try:
            client = self.client()
            client.timeout = min(client.timeout, 5)
            client.observation_deadline = time.time() + 5
            deployment = self.deployment(client)
            self.reuse_profile(deployment=deployment)
            return True
        except (FormalV2Error, OSError, ValueError, KeyError, TypeError):
            return False

    def _load(self, operation):
        with self.service.lock:
            return self.service.jobs.formal_state(operation)

    def _save(self, operation, state):
        with self.service.lock:
            self.service.jobs.save_formal(operation, state)
            callback = self._callbacks.get(operation)
        if callback:
            callback(self._report(state, lifecycle='running'))

    def _release(self, lease):
        self.service.store.release_lease(lease.proof_id, lease.lease_id, fencing_token=lease.fencing_token)

    @staticmethod
    def _accepted(result):
        if not result.accepted:
            raise FormalV2Error('commit gate rejected formal evidence; review current revision and authority')

    def reconcile_search(self, operation, proof, *, deadline=None):
        """Observe and admit one original search, without any provider POST.

        A terminal search response proves search quiescence under the pinned
        provider contract. It says nothing about an uncertain independent
        replay. Original lease authority remains mandatory for new evidence.
        """
        service, state = self.service, self._load(operation)
        if not state or state.get('contract_manifest') != MANIFEST_HASH:
            raise ContractMigrationRequired()
        if (state.get('provider_url') != self.config.url or state.get('proof_id') != proof
                or state.get('request', {}).get('proof_id') != proof
                or state.get('request', {}).get('run_id') != state.get('run_id')):
            raise FormalV2Error('original search binding changed')
        if state.get('phase') not in {'prepared', 'searching', 'search-admitted', 'search-reconciled',
                'obstruction-bound', 'obstruction-ready'}:
            raise ReplayReconciliationRequired('only search-only outcomes can be reconciled by this control')
        # Never substitute a current deployment or refresh the original request.
        client = self.client()
        client.observation_deadline = deadline
        client.restore_prepared(state['request'])
        if state.get('binding'):
            client.restore(state['binding'], refresh=False)
        client.formal_search_status(state['run_id'])
        snapshot, canonical = client.cached_evidence(state['run_id'])
        if snapshot['status'] not in {'finished', 'interrupted'} or snapshot.get('result') is None:
            raise FormalV2Error('original provider search is not settled')
        if snapshot.get('replays'):
            # Verdict-only entries cannot establish receipt delivery or replay
            # quiescence. The full receipt retrieval API remains unavailable.
            raise ReplayReconciliationRequired('provider reports replay activity without retrievable full receipts')
        binding = client.binding(state['run_id'])
        result = snapshot['result']
        addresses = {item['sha256'] for item in result['artifacts']}
        addresses.update(result[key] for key in ('input_artifact_hash', 'source_artifact_hash') if result.get(key))
        evidence = _Evidence(binding, canonical, {key: _Artifacts(service).get(key) for key in addresses})
        with service.lock:
            if deadline is not None and time.time() >= deadline:
                raise FormalV2Error('search reconciliation observation deadline elapsed')
            service.catch_up(proof)
            node = service.view.node(state['run_id'])
            existing = node.fields.get('provider_binding_artifact') if node else None
            if existing:
                if service.artifacts.get(existing) != canonical_json(binding):
                    raise FormalV2Error('admitted search differs from the original provider result')
            else:
                # The gate rejects stale revision, expired lease or fencing
                # authority. Reconciliation never re-leases old search evidence.
                self._accepted(admit_search(evidence, state['run_id'], SimpleNamespace(**state['search_lease']),
                    service.gate, service.artifacts))
                service.catch_up(proof)
            self._release(SimpleNamespace(**state['search_lease']))
            receipt = {'format': 'persistent-atp-search-reconciliation-v1',
                'proof_id': proof, 'run_id': state['run_id'], 'provider_url': state['provider_url'],
                'contract_manifest': MANIFEST_HASH, 'request_digest': snapshot['request_digest'],
                'provider_request_hash': content_hash(state['request']),
                'environment_hash': state['request']['environment_hash'],
                'provider_status': snapshot['status'], 'attempt': snapshot['attempts'],
                'disposition': snapshot['result']['disposition'],
                'binding_artifact': service.artifacts.put(canonical_json(binding)),
                'execution_settled': True, 'replay_performed': False,
                'revision': service.store.head(proof)[0], 'event_hash': service.store.head(proof)[1]}
            state.update(binding=binding, phase='search-reconciled')
            self._save(operation, state)
        return receipt

    def _observe_replay(self, client, payload, *, allow_legacy=False):
        try:
            return client.replay_operation(payload)
        except FormalV2Error as error:
            if allow_legacy and error.status_code == 404:
                return None
            if (error.status_code is not None and error.status_code >= 500
                    or error.code in {'FORMAL_TRANSPORT_TIMEOUT', 'FORMAL_TRANSPORT_ERROR'}):
                raise ReplayObservationPending() from error
            raise ReplayReconciliationRequired('original replay receipt cannot be validated') from error
        except OSError as error:
            raise ReplayObservationPending() from error

    def _authorize_replay_start(self, state):
        # A known no-execution refusal can retry the same identity, but only
        # under the original live authority, revision and native allowance.
        with self.service.lock:
            saved = state['replay_lease']
            leases = self.service.store.active_leases(state['proof_id'])
            if (not any(row.to_dict() == saved for row in leases)
                    or self.service.store.head(state['proof_id'])[0] != saved['base_revision']):
                raise FormalV2Error('original replay dispatch authority is no longer valid')
            deadline = min(state['deadline'], saved['expires_at'], state.get('replay_observation_deadline', state['deadline']))
            if time.time() >= deadline:
                raise ReplayReconciliationRequired('original replay dispatch deadline elapsed')

    def _prepare(self, operation, proof, claim, budget, client, deployment, *, selection=None, replay_budget=None):
        identity, profile, selected = deployment
        service = self.service
        declarations = [edge.dst_id for edge in service.view.edges_from(claim, 'FORMALIZES')]
        declarations += [edge.src_id for edge in service.view.edges_to(claim, 'FORMALIZES')]
        # Existing formalization/review paths may associate through Alignment.
        for alignment in service.view.edges_to(claim, 'ALIGNS_CLAIM'):
            declarations.extend(e.dst_id for e in service.view.edges_from(alignment.src_id, 'ALIGNS_DECLARATION'))
        declarations = sorted({name for name in declarations if service.view.node(name)
            and service.view.node(name).label == 'FormalDeclaration'
            and service.view.node(name).fields.get('status') in {'aligned', 'searching'}})
        if selection is not None:
            declarations = [name for name in declarations if name == selection['declaration_id']]
        if len(declarations) != 1:
            raise FormalV2Error('one reviewed formal declaration is required for this claim')
        declaration = service.view.node(declarations[0])
        if declaration.fields.get('claim_id') not in (None, claim):
            raise FormalV2Error('formal declaration belongs to another claim')
        if not declaration.fields.get('lean_name') or not declaration.fields.get('lean_type'):
            raise FormalV2Error('trusted formalization must supply the original Lean name and type')
        source = declaration.fields['lean_source_artifact']
        source_bytes = service.artifacts.get(source)
        if 'sha256:' + hashlib.sha256(source_bytes).hexdigest() != source:
            raise FormalV2Error('formal source bytes differ from their content address')
        pins = service.view.edges_from(declaration.node_id, 'PINNED_ENVIRONMENT')
        if len(pins) != 1:
            raise FormalV2Error('formalization must pin one environment before dispatch')
        environment = service.view.node(pins[0].dst_id)
        if (environment is None or environment.fields.get('environment_hash') != selected['environment_hash']
                or environment.fields.get('provider_environment_id') != selected['environment_id']):
            raise FormalV2Error('committed environment differs from configured provider deployment')
        audit_profile = self.reuse_profile(deployment=deployment)
        if audit_profile is not None:
            from .reuse_environment import binding as environment_binding
            if environment.fields.get('audit_environment_artifact') != content_hash(audit_profile):
                raise FormalV2Error('formal declaration differs from the pinned local audit environment')
        reuse = None
        if declaration.fields.get('lemma_reuse_artifact'):
            from .lemma_reuse import _artifact, validate_binding
            binding_ref = declaration.fields['lemma_reuse_artifact']
            binding = json.loads(_artifact(service, binding_ref))
            validate_binding(service, binding)
            if binding['environment_hash'] != selected['environment_hash']:
                raise FormalV2Error('parent and verified lemma environments differ')
            binary = Path(self.config.reuse_lean or '')
            if not binary.is_absolute() or not binary.is_file():
                raise FormalV2Error('verified lemma reuse requires an installed native Lean auditor')
            reuse = {'binding_artifact': binding_ref, 'lean': str(binary),
                'lean_binary_hash': 'sha256:' + hashlib.sha256(binary.read_bytes()).hexdigest()}
            if binding.get('audit_environment'):
                from .reuse_environment import binding as environment_binding
                if audit_profile is None or environment_binding(audit_profile) != binding['audit_environment']:
                    raise FormalV2Error('parent local audit environment differs from its verified lemma')
                reuse['audit_environment'] = binding['audit_environment']
        number = int(content_hash(operation)[7:], 16)
        run, root, checkpoint = f'{proof}/fr-{number}', f'{proof}/fs-{number}', f'{proof}/fc-{number}'
        actor = 'omega-formal-atp'
        if selection is not None:
            original = SimpleNamespace(**selection['selection_lease'])
            if (original.proof_id != proof or original.worker_class != 'formal-atp'
                    or original.actor != actor or original.selected_move_id != declaration.node_id):
                raise FormalV2Error('cycle selection does not authorize this declaration')
        if service.view.node(run) is None:
            seed = original if selection is not None else service.store.issue_lease(
                proof, f'{proof}/prepare-{operation}', actor='omega-coordinator',
                worker_class='coordinator', selected_move_id=claim)
            try:
                # This display root is a run occurrence, never a native state identity.
                fields = {'status': 'open', 'goal_text': declaration.fields['lean_type'],
                    'environment_hash': selected['environment_hash'], 'exact_state_hash': content_hash([run, source]),
                    'semantic_signature': content_hash(declaration.fields['lean_type']),
                    'exact_hash_scope': 'run-occurrence', 'transposition_eligible': False}
                ops = (UpsertNode('FormalRun', run, {'status': 'searching', 'actor': actor,
                        'environment_hash': selected['environment_hash'], 'operation_id': operation}), UpsertNode('FormalState', root, fields),
                    UpsertNode('FormalCheckpoint', checkpoint, {}),
                    AddEdge('SEARCHES', run, declaration.node_id, f'{proof}/search-{operation}'),
                    AddEdge('RAN_UNDER', run, environment.node_id, f'{proof}/env-{operation}'),
                    AddEdge('HAS_ROOT', run, root, f'{proof}/root-{operation}'),
                    AddEdge('HAS_CHECKPOINT', run, checkpoint, f'{proof}/checkpoint-{operation}'),
                    AddEdge('CHECKPOINT_FRONTIER', checkpoint, root, f'{proof}/frontier-{operation}'))
                self._accepted(service.gate.commit(Proposal(proof, seed.actor, seed.worker_class, ops=ops,
                    base_revision=seed.base_revision, lease_id=seed.lease_id, fencing_token=seed.fencing_token,
                    selected_move_id=seed.selected_move_id)))
                service.catch_up(proof)
            finally:
                self._release(seed)
        else:
            # No prepared request means no provider mutation was sent. A crash
            # between leasing/compiling and saving can leave only our own
            # orphaned lease; release it before recompiling the same run.
            existing = service.view.node(run)
            if (existing.fields.get('actor') != actor or existing.fields.get('provider_binding_artifact')
                    or selection is not None and existing.fields.get('operation_id') != operation):
                raise FormalV2Error('formal run already belongs to another execution')
            for orphan in service.store.active_leases(proof):
                if orphan.selected_move_id == run and orphan.actor == actor and orphan.worker_class == 'formal-atp':
                    self._release(orphan)
            if selection is not None:
                self._release(original)
        lease = GlobalScheduler(service.view, service.store).lease_selected(proof, run, 'formal-atp', actor=actor,
            ttl_seconds=self.config.wall_clock_ms / 1000 + 300)
        if lease is None:
            raise FormalV2Error('formal run is not free and schedulable')
        try:
            ceiling = selected['profiles'][profile]
            config = FormalRuntimeConfig(FormalExecutionLimits(min(budget['max_steps'], self.config.max_steps, ceiling['max_steps']),
                min(budget['wall_clock_ms'], self.config.wall_clock_ms, ceiling['wall_clock_ms'])), PremiseAccessibility(frozenset()),
                CheckpointPolicy(10), 'formal-v2', protocol_version=2, kernel_id=claim,
                backend={'name': selected['backend'], 'profile': profile}, deployment_id=identity)
            dispatch = FormalLeaseCompiler(service.view, service.store, service.artifacts, config).compile(lease)
            request = client.prepare(dispatch.worker_input)
            packet = service.artifacts.put(dispatch.packet.content.encode('utf-8'))
        except BaseException:
            self._release(lease)
            raise
        return {'contract_manifest': MANIFEST_HASH, 'phase': 'prepared', 'run_id': run, 'proof_id': proof, 'claim_id': claim,
            'provider_url': self.config.url, 'request': request, 'search_lease': lease.to_dict(),
            **({'selected_move_id': selection['selected_move_id'], 'operation_kind': 'proof-cycle'} if selection else {}),
            'replay_steps': min(self.config.replay_steps, selected['verification']['max_steps'],
                replay_budget['max_steps'] if replay_budget else self.config.replay_steps),
            'replay_wall_clock_ms': min(self.config.replay_wall_clock_ms, selected['verification']['wall_clock_ms'],
                replay_budget['wall_clock_ms'] if replay_budget else self.config.replay_wall_clock_ms),
            **({'replay_request_budget': replay_budget} if replay_budget else {}),
            'packet_artifact': packet, 'deadline': time.time() + self.config.wall_clock_ms / 1000 + 120,
            **({'audit_environment': environment_binding(audit_profile)} if audit_profile is not None else {}),
            **({'lemma_reuse': reuse} if reuse is not None else {})}

    def run_selected(self, operation, selection, *, cancelled=lambda: False, on_progress=None):
        """Execute a durable scheduler selection through the same provider workflow."""
        return self.run(operation, selection['proof_id'], selection['claim_id'], selection['budget'],
            cancelled=cancelled, on_progress=on_progress, selection=selection,
            replay_budget=selection.get('replay_budget'))

    def run(self, operation, proof, claim, budget, cancelled=lambda: False, expected_revision=None, on_progress=None,
            *, selection=None, replay_budget=None):
        with self.service.lock:
            self._callbacks[operation] = on_progress
        try:
            return self._run(operation, proof, claim, budget, cancelled, expected_revision,
                selection=selection, replay_budget=replay_budget)
        finally:
            with self.service.lock:
                self._callbacks.pop(operation, None)

    def _run(self, operation, proof, claim, budget, cancelled, expected_revision, *, selection=None, replay_budget=None):
        service, client = self.service, self.client()
        state = self._load(operation)
        if state and state.get('contract_manifest') != MANIFEST_HASH:
            raise ContractMigrationRequired()
        if state and state['provider_url'] != self.config.url:
            raise FormalV2Error('configured provider changed during an admitted operation')
        if state and state.get('replay_request_budget') != replay_budget:
            raise FormalV2Error('saved replay allowance changed')
        if cancelled() and not state:
            return {'proof_id': proof, 'lifecycle': 'cancelled', 'component_mode': 'formal-v2-' + self.config.mode}
        if not state:
            deployment = self.deployment(client)
            with service.lock:
                if expected_revision is not None and service.store.head(proof)[0] != expected_revision:
                    raise FormalV2Error('proof changed before formal dispatch; reconsider the original intent')
                state = self._prepare(operation, proof, claim, budget, client, deployment,
                    **({'selection': selection} if selection is not None else {}), replay_budget=replay_budget)
                self._save(operation, state)  # BEFORE any provider mutation.
        if state.get('audit_environment') or state.get('lemma_reuse', {}).get('audit_environment'):
            from .reuse_environment import binding as environment_binding
            profile = self.reuse_profile()
            if profile is None or environment_binding(profile) != state.get('audit_environment',
                    state.get('lemma_reuse', {}).get('audit_environment')):
                raise FormalV2Error('saved parent audit environment changed')
        run = state['run_id']
        client.restore_prepared(state['request'])
        if state.get('binding'):
            client.restore(state['binding'], refresh=False)
        while True:
            with service.lock:
                imported = service.view.node(run)
                admitted = bool(imported and imported.fields.get('provider_binding_artifact'))
            if admitted:
                break
            try:
                client.formal_search_status(run)
                snapshot, canonical = client.cached_evidence(run)
            except FormalV2Error as exc:
                if exc.status_code is None or exc.status_code >= 500:
                    if time.time() >= state['deadline']:
                        raise
                    time.sleep(self.config.poll_seconds)
                    continue
                if exc.status_code != 404:
                    raise
                if cancelled():
                    with service.lock:
                        self._release(SimpleNamespace(**state['search_lease']))
                    return self._report(state, lifecycle='cancelled')
                try:
                    # The consolidated adapter uploads the exact durable source
                    # before sending this original idempotent request.
                    client.formal_search_start(state['request'])  # Same idempotent start only.
                    snapshot, canonical = client.cached_evidence(run)
                except FormalV2Error as start_error:
                    if (start_error.status_code is None or start_error.status_code >= 500) and time.time() < state['deadline']:
                        time.sleep(self.config.poll_seconds)
                        continue  # Reconcile by GET before any further POST.
                    raise
            state.update(binding=client.binding(run), phase='searching')
            self._save(operation, state)
            if cancelled() and not snapshot.get('cancel_requested') and snapshot.get('result') is None:
                try:
                    client.formal_search_cancel(run)
                    snapshot, canonical = client.cached_evidence(run)
                except FormalV2Error as error:
                    if (error.status_code is None or error.status_code >= 500) and time.time() < state['deadline']:
                        time.sleep(self.config.poll_seconds)
                        continue  # GET reconciles whether the backend received cancellation.
                    raise
                state.update(binding=client.binding(run), cancel_requested=True)
                self._save(operation, state)
            if snapshot.get('result') is not None:
                result = snapshot['result']
                addresses = {item['sha256'] for item in result['artifacts']}
                addresses.update(value for key, value in result.items() if key in {'input_artifact_hash', 'source_artifact_hash'} and value)
                evidence = _Evidence(client.binding(run), canonical, {key: _Artifacts(service).get(key) for key in addresses})
                with service.lock:
                    self._accepted(admit_search(evidence, run, SimpleNamespace(**state['search_lease']), service.gate, service.artifacts))
                    service.catch_up(proof)
                    self._release(SimpleNamespace(**state['search_lease']))
                    state['phase'] = 'search-admitted'
                    self._save(operation, state)
                break
            if time.time() > state['deadline']:
                raise FormalV2Error('formal observation deadline exceeded; retain original request for reconciliation')
            time.sleep(self.config.poll_seconds)
        result = state['binding']['snapshot']['result']
        if not cancelled() and result['disposition'] in {'stagnated', 'budget-exhausted'}:
            from .obstruction_runtime import prepare_obstruction_context
            prepare_obstruction_context(self, operation, state)
        observing_replay = state.get('phase') == 'replay-started' and state.get('replay_request')
        if (cancelled() and not observing_replay) or result['disposition'] != 'proved-pending-replay':
            return self._report(state, lifecycle='cancelled' if cancelled() else 'succeeded')
        if self.config.mode != 'real':
            return self._report(state)  # Test-only evidence never promotes a claim.
        with service.lock:
            certificate = next(e.dst_id for e in service.view.edges_from(run, 'PRODUCED_CERTIFICATE'))
            certificate_status = service.view.node(certificate).fields['status']
        if certificate_status == 'replay-pending':
            if state['phase'] == 'replay-started' and 'receipt' not in state and not state.get('replay_request'):
                raise ReplayReconciliationRequired('replay delivery is uncertain; reconcile provider receipts before authorizing another replay')
            if 'replay_lease' not in state:
                with service.lock:
                    checker = service.store.issue_lease(proof, f'{proof}/replay-{operation}', actor='omega-independent-replayer',
                        worker_class='replayer', selected_move_id=certificate, ttl_seconds=self.config.replay_wall_clock_ms / 1000 + 120)
                    state['replay_lease'] = checker.to_dict()
            independent = self.client()
            independent.observation_deadline = min(state['deadline'], state['replay_lease']['expires_at'],
                state.get('replay_observation_deadline', state['deadline']))
            independent.restore(state['binding'], refresh=False)
            _, canonical = independent.cached_evidence(run)
            if state.get('replay_request'):
                expected = independent.prepare_replay(canonical['certificate'], result['environment_hash'],
                    max_steps=state['replay_steps'], wall_clock_ms=state['replay_wall_clock_ms'])
                if state['replay_request'] != expected:
                    raise FormalV2Error('saved replay identity or allowance changed')
            if 'receipt' not in state:
                if not state.get('replay_request'):
                    payload = independent.prepare_replay(canonical['certificate'], result['environment_hash'],
                        max_steps=state['replay_steps'], wall_clock_ms=state['replay_wall_clock_ms'])
                    # The first capability probe is read-only, but can fail or
                    # be interrupted too. Retain its intent and original lease
                    # before I/O so the same bounded observer can resume it.
                    state.update(replay_request=payload, replay_probe_pending=True, phase='replay-started')
                    self._save(operation, state)
                if state.get('replay_probe_pending'):
                    probe = self._observe_replay(independent, state['replay_request'], allow_legacy=True)
                    state['replay_probe_pending'] = False
                    if probe is None:
                        # Only a confirmed missing endpoint permits the legacy
                        # POST. Save its uncertainty barrier before dispatch.
                        state.pop('replay_request')
                    self._save(operation, state)
                if state.get('replay_request'):
                    original = self._observe_replay(independent, state['replay_request'])
                    if original['status'] == 'not-started':
                        if cancelled():
                            state['phase'] = 'replay-not-started'
                            with service.lock:
                                self._release(SimpleNamespace(**state['replay_lease']))
                            self._save(operation, state)
                            return self._report(state, lifecycle='cancelled')
                        self._authorize_replay_start(state)
                        try:
                            original = independent.replay_operation(state['replay_request'], start=True)
                        except (FormalV2Error, OSError):
                            # A lost PUT response authorizes observation only.
                            original = self._observe_replay(independent, state['replay_request'])
                    if original['status'] in {'not-started', 'preparing', 'running'}:
                        raise ReplayObservationPending()
                    if original['status'] != 'completed':
                        raise ReplayReconciliationRequired('original replay execution is unknown')
                    state['receipt'] = original['receipt']
                    state['replay_operation_artifact'] = _Artifacts(service).put(canonical_json(original))
                else:
                    if cancelled():
                        state['phase'] = 'replay-not-started'
                        with service.lock:
                            self._release(SimpleNamespace(**state['replay_lease']))
                        self._save(operation, state)
                        return self._report(state, lifecycle='cancelled')
                    self._authorize_replay_start(state)
                    try:
                        state['receipt'] = independent.replay_attestation(canonical['certificate'], result['environment_hash'],
                            max_steps=state['replay_steps'], wall_clock_ms=state['replay_wall_clock_ms'])
                    except (FormalV2Error, OSError) as error:
                        raise ReplayReconciliationRequired('replay delivery is uncertain') from error
                self._save(operation, state)
            if state.get('replay_request'):
                # A complete saved envelope is sufficient even if the provider
                # is unavailable after receipt delivery. Recheck every binding.
                raw = _Artifacts(service).get(state['replay_operation_artifact'])
                validated = independent.validate_replay_operation(state['replay_request'], json.loads(raw))
                if validated['status'] != 'completed' or validated['receipt'] != state['receipt']:
                    raise ReplayReconciliationRequired('saved replay receipt differs from original operation')
            with service.lock:
                if state['receipt']['status'] == 'inconclusive':
                    state['receipt_artifact'] = service.artifacts.put(canonical_json(state['receipt']))
                    self._release(SimpleNamespace(**state['replay_lease']))
                    self._save(operation, state)
                    return self._report(state)
                evidence = _Evidence(state['binding'], canonical, {}, state['receipt'])
                self._accepted(admit_replay(evidence, SimpleNamespace(**state['replay_lease']), service.gate,
                    service.artifacts, certificate_id=certificate, max_steps=state['replay_steps'],
                    wall_clock_ms=state['replay_wall_clock_ms']))
                service.catch_up(proof)
                self._release(SimpleNamespace(**state['replay_lease']))
                state['phase'] = 'replay-admitted'
                self._save(operation, state)
        if cancelled():
            return self._report(state, lifecycle='cancelled')
        if state.get('lemma_reuse') and service.view.node(certificate).fields['status'] == 'replay-accepted':
            self._audit_lemma_reuse(operation, state, certificate, cancelled=cancelled)
        if cancelled():
            return self._report(state, lifecycle='cancelled')
        with service.lock:
            if service.view.node(certificate).fields['status'] == 'replay-accepted' and service.view.node(claim).fields['status'] != 'lean-verified':
                if state.get('lemma_reuse'):
                    from .lemma_reuse import _artifact, validate_binding
                    validate_binding(service, json.loads(_artifact(service, state['lemma_reuse']['binding_artifact'])))
                coordinator = service.store.issue_lease(proof, f'{proof}/promote-{operation}', actor='omega-coordinator',
                    worker_class='coordinator', selected_move_id=claim)
                try:
                    proposal = promotion_proposal(coordinator, service.view, claim_id=claim, certificate_id=certificate)
                    if state.get('lemma_use_audit_artifact'):
                        ref = state['lemma_use_audit_artifact']
                        extra = (UpsertNode('Artifact', ref, {'artifact_hash': ref, 'media_type': 'application/json',
                            'format': 'persistent-atp-lemma-use-audit-v1'}),
                            AddEdge('HAS_ARTIFACT', claim, ref, f'{proof}/lemma-use-{operation}'))
                        proposal = Proposal(proof, coordinator.actor, coordinator.worker_class,
                            ops=(*extra, *proposal.ops), base_revision=coordinator.base_revision,
                            lease_id=coordinator.lease_id, fencing_token=coordinator.fencing_token,
                            selected_move_id=claim)
                    self._accepted(service.gate.commit(proposal))
                    service.catch_up(proof)
                finally:
                    self._release(coordinator)
            state['claim_status'] = service.view.node(claim).fields['status']
            state['phase'] = 'completed'
            self._save(operation, state)
        return self._report(state)

    def _audit_lemma_reuse(self, operation, state, certificate_id, *, cancelled=lambda:False):
        from .lemma_reuse import _artifact, audit_parent_usage, validate_binding
        service = self.service
        reuse = state['lemma_reuse']
        with service.lock:
            binding = json.loads(_artifact(service, reuse['binding_artifact']))
            validate_binding(service, binding)
            certificate = service.view.node(certificate_id)
            declaration = next(e.dst_id for e in service.view.edges_from(certificate_id, 'CERTIFIES'))
            parent_name = service.view.node(declaration).fields['lean_name']
            if service.view.node(declaration).fields.get('lemma_reuse_artifact') != reuse['binding_artifact']:
                raise FormalV2Error('parent verified lemma binding changed')
            receipt = state.get('receipt') or {}
            if receipt.get('source_artifact_hash') != certificate.fields['source_artifact_hash']:
                raise FormalV2Error('parent replay source binding changed before lemma audit')
        binary = Path(reuse['lean'])
        if ('sha256:' + hashlib.sha256(binary.read_bytes()).hexdigest() != reuse['lean_binary_hash']
                or self.config.reuse_lean != reuse['lean']):
            raise FormalV2Error('native lemma auditor changed after parent admission')
        cost = receipt.get('verification_cost') or {}
        native_audit = cost.get('axiom_audit') or {}
        source = native_audit.get('source')
        if (cost.get('session') != 'fresh-native-compilation' or cost.get('sorry_detected') is not False
                or native_audit.get('status') != 'passed' or native_audit.get('exit_code') != 0
                or native_audit.get('forbidden_axioms') != [] or not isinstance(source, str)
                or binding['source'].split('\n\n', 1)[1].strip() not in source):
            raise FormalV2Error('parent replay has no complete native source for usage audit')
        expected = {'proof_id': state['proof_id'], 'claim_id': state['claim_id'],
            'certificate_id': certificate_id, 'certificate_hash': certificate.fields['artifact_hash'],
            'environment_hash': certificate.fields['environment_hash'],
            'source_artifact_hash': certificate.fields['source_artifact_hash'],
            'lemma_binding_artifact': reuse['binding_artifact'], 'parent_name': parent_name,
            'lemma_name': binding['lean_name'], 'lean_binary_hash': reuse['lean_binary_hash'],
            'source_hash': 'sha256:' + hashlib.sha256(source.encode()).hexdigest()}
        profile = None
        if reuse.get('audit_environment'):
            from .reuse_environment import binding as environment_binding
            profile = self.reuse_profile()
            if profile is None or environment_binding(profile) != reuse['audit_environment']:
                raise FormalV2Error('parent audit environment changed before usage verification')
            expected['audit_environment'] = reuse['audit_environment']
        from .bounded_ledger import BoundedLedger
        with service.lock:
            task = BoundedLedger(service.jobs).child_owner(operation)
            bounded = BoundedLedger(service.jobs).state(task) if task else {}
        durable = bounded.get('request', {}).get('policy', {}).get('version') == 2
        if 'lemma_use_audit_artifact' not in state and durable:
            from .usage_audit import ParentUseAudit, MAX_MS
            executor = ParentUseAudit(service)
            request = {'task': task, 'parent_operation': operation, 'run_id': state['run_id'],
                'binding': expected, 'budget': {'invocations': 1, 'milliseconds': MAX_MS},
                'deadline': bounded['request']['deadline']}
            def execute(timeout):
                result = audit_parent_usage(source, parent_name, binding['lean_name'], lean=reuse['lean'], timeout=timeout, deadline=request['deadline'],
                    **({'environment': profile} if profile else {}))
                result.update({key: value for key, value in expected.items() if key not in result})
                return result
            terminal = executor.run(task, request, execute, cancelled=cancelled)
            audit = {**terminal['audit'], **expected, 'format': 'persistent-atp-lemma-use-audit-v1',
                'audit_policy': 'durable-use-v1', 'execution_receipt': terminal}
            state['lemma_use_audit_artifact'] = service.artifacts.put(canonical_json(audit))
            self._save(operation, state)
        if 'lemma_use_audit_artifact' not in state:
            remaining = min(state['replay_wall_clock_ms'] / 1000, state['deadline'] - time.time())
            if remaining <= 0:
                raise FormalV2Error('parent lemma usage audit deadline elapsed')
            audit = audit_parent_usage(source, parent_name, binding['lean_name'], lean=reuse['lean'], timeout=remaining,
                **({'environment': profile} if profile else {}))
            audit.update({key: value for key, value in expected.items() if key not in audit})
            state['lemma_use_audit_artifact'] = service.artifacts.put(canonical_json(audit))
            self._save(operation, state)  # BEFORE promoting the parent claim.
        audit = json.loads(_artifact(service, state['lemma_use_audit_artifact']))
        if durable:
            from .usage_audit import validate_attached_audit
            terminal = validate_attached_audit(audit, task=task)
            if terminal['request']['binding'] != expected or terminal['request']['parent_operation'] != operation or terminal['request']['run_id'] != state['run_id']:
                raise FormalV2Error('parent audit executor identity changed')
            if terminal['verdict'] == 'timeout':
                raise LemmaUsageInconclusive(timed_out=True)
        if any(audit.get(key) != value for key, value in expected.items()):
            raise FormalV2Error('parent lemma usage audit binding changed')
        if (audit.get('used') is False and audit.get('exit_code') != 0
                and 'VERIFIED_LEMMA_NOT_USED' in audit.get('diagnostics','')):
            raise LemmaUsageRejected()
        if audit.get('used') is not True:
            if durable:
                raise LemmaUsageInconclusive()
            raise FormalV2Error('independent parent replay did not use the selected verified lemma')

    def _report(self, state, lifecycle='succeeded'):
        snapshot = state.get('binding', {}).get('snapshot', {})
        disposition = (snapshot.get('result') or {}).get('disposition')
        if state.get('claim_status') == 'lean-verified':
            disposition = 'lean-verified'
        return {'proof_id': state['proof_id'], 'run_id': state['run_id'], 'phase': state['phase'],
            'claim_id': state['claim_id'],
            'lifecycle': lifecycle, 'mathematical_disposition': disposition,
            'claim_status': state.get('claim_status'),
            **({'lemma_use_audit_artifact': state['lemma_use_audit_artifact']}
                if state.get('lemma_use_audit_artifact') else {}),
            **({'selected_move_id': state['selected_move_id']} if 'selected_move_id' in state else {}),
            **({'obstruction_contexts': [{'obstruction_id': key, **{field: value for field, value in entry.items()
                if field.endswith('_artifact')}} for key, entry in sorted(state['obstruction_dispatches'].items())]}
                if state.get('obstruction_dispatches') else {}),
            'budget': snapshot.get('budget'), 'replay_status': state.get('receipt', {}).get('status'),
            'component_mode': 'formal-v2-' + self.config.mode}
