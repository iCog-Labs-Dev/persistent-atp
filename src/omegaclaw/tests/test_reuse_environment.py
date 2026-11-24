"""Mandatory environment binding checks; no provider or Mathlib installation."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from commit_gate.canon import canonical_json, content_hash
from alignment.llm_client import MockLLMClient
from omegaclaw.formal_runtime import FormalProviderConfig
from omegaclaw.intake_runtime import IntakeConfig
from omegaclaw.lemma_reuse import verified_lemma, validate_binding
from omegaclaw.reuse_environment import (
    audit_environment, binding, build_profile, file_hash, load_profile, validate_profile,
    TOOLCHAIN, MATHLIB_REVISION, PANTOGRAPH_REVISION,
)
from omegaclaw.tests.test_lemma_reuse import verified_graph


@pytest.fixture
def pinned_environment(tmp_path,monkeypatch):
    monkeypatch.setattr('omegaclaw.reuse_environment._check_checkout',lambda *args:None)
    lean=tmp_path/'toolchain/bin/lean';lean.parent.mkdir(parents=True)
    lean.write_bytes(b'controlled compiler');lean.chmod(0o755)
    stdlib=tmp_path/'toolchain/lib/lean';stdlib.mkdir(parents=True)
    (stdlib/'Init.olean').write_bytes(b'controlled standard library')
    project=tmp_path/'mathlib';library=project/'.lake/build/lib';library.mkdir(parents=True)
    (library/'Mathlib.olean').write_bytes(b'controlled Mathlib')
    (project/'lean-toolchain').write_text('leanprover/lean4:v4.10.0-rc1\n')
    (project/'lake-manifest.json').write_text('{"packages":[]}')
    provider=tmp_path/'provider';helper=provider/'gnn_inference/lean/GnnSearch.lean';helper.parent.mkdir(parents=True)
    helper.write_bytes(b'controlled native helper')
    implementation=provider/'formal/frozen_runtime.py';implementation.parent.mkdir(parents=True)
    implementation.write_bytes(b'controlled provider implementation')
    pantograph=tmp_path/'pantograph';backend=pantograph/'.lake/build/lib'
    (backend/'Pantograph').mkdir(parents=True)
    (backend/'Pantograph.olean').write_bytes(b'controlled native backend')
    (backend/'Pantograph/Serial.olean').write_bytes(b'controlled native serialization')
    manifest={'format':'frozen-gnn-environment-v1','backend':'accepted-gnn','imports':['Init','Mathlib'],
        'lean_sha256':file_hash(lean)[7:],'inference_device':'cpu',
        'native':{'revisions':{'source':MATHLIB_REVISION,'pantograph':PANTOGRAPH_REVISION},
            'toolchain':TOOLCHAIN,'lean_version':'controlled fixture','native_helper_sha256':file_hash(helper)[7:],
            'compiled_backend_sha256':{name:file_hash(backend/name)[7:] for name in ('Pantograph.olean','Pantograph/Serial.olean')}},
        'implementation':{'formal/frozen_runtime.py':file_hash(implementation)[7:]},
        'library':{'imports':['Init','Mathlib'],'toolchain_sha256':file_hash(project/'lean-toolchain')[7:],
            'lake_manifest_sha256':file_hash(project/'lake-manifest.json')[7:],
            'compiled':{'.lake/build/lib/Mathlib.olean':file_hash(library/'Mathlib.olean')[7:]}}}
    profile=build_profile(deployment_id='fixture',environment_id='fixture-lean',provider_manifest=manifest,
        toolchain='leanprover/lean4:v4.10.0-rc1',lean=lean,project_root=project,
        library_paths=[library],provider_root=provider,pantograph_root=pantograph)
    path=tmp_path/'audit-profile.json';path.write_bytes(canonical_json(profile))
    return path,profile


def test_profile_matches_existing_provider_hash_and_pins_local_assets(pinned_environment):
    path,profile=pinned_environment
    selected={'backend':'accepted-gnn','environment_id':'fixture-lean','environment_hash':profile['environment_hash']}
    assert load_profile(str(path),deployment=('fixture','bounded',selected))==profile
    assert binding(profile)['profile_artifact']==content_hash(profile)
    assert profile['files'][profile['lean']]==file_hash(profile['lean'])
    assert any(name.endswith('/Init.olean') for name in profile['files'])


@pytest.mark.parametrize('change',['compiler','stdlib','library','dependency','backend','new-module','deleted-module','symlink-module','shared-library'])
def test_asset_or_membership_drift_is_detected_even_after_a_cached_check(pinned_environment,change):
    _path,profile=pinned_environment
    validate_profile(profile)
    project=Path(profile['project_root']);library=Path(profile['library_paths'][0])
    target={'compiler':Path(profile['lean']),'stdlib':Path(profile['lean']).parent.parent/'lib/lean/Init.olean',
        'library':library/'Mathlib.olean','dependency':project/'lake-manifest.json',
        'backend':Path(profile['pantograph_root'])/'.lake/build/lib/Pantograph.olean','new-module':library/'Injected.olean',
        'deleted-module':library/'Mathlib.olean','symlink-module':library/'Shadow.olean',
        'shared-library':Path(profile['lean']).parent.parent/'lib/injected.so.1'}[change]
    if change=='deleted-module':target.unlink()
    elif change=='symlink-module':target.symlink_to(library/'Mathlib.olean')
    else:target.write_bytes(b'changed content')
    with pytest.raises(ValueError,match='changed|unavailable|missing'):
        validate_profile(profile)


@pytest.mark.parametrize('field,value',[
    ('environment_hash','sha256:'+'0'*64),('imports',['Init']),('toolchain','wrong-toolchain'),
    ('lean','relative/lean'),('provider_root','relative/provider'),
])
def test_forged_or_incomplete_environment_binding_is_refused(pinned_environment,field,value):
    _path,profile=pinned_environment
    changed=deepcopy(profile);changed[field]=value
    with pytest.raises(ValueError):validate_profile(changed)


def test_provider_identity_and_local_assets_are_both_required(pinned_environment):
    _path,profile=pinned_environment
    changed=deepcopy(profile)
    changed['provider_manifest']['library']['compiled']['.lake/build/lib/Mathlib.olean']='b'*64
    changed['environment_hash']=content_hash({'environment_id':changed['environment_id'],
        'manifest':changed['provider_manifest']})
    with pytest.raises(ValueError,match='assets differ'):validate_profile(changed)
    with pytest.raises(ValueError,match='deployment differs'):
        validate_profile(profile,deployment=('other','bounded',{'backend':'accepted-gnn',
            'environment_id':profile['environment_id'],'environment_hash':profile['environment_hash']}))


def test_audit_environment_does_not_inherit_ambient_library_paths_or_secrets(pinned_environment,monkeypatch,tmp_path):
    _path,profile=pinned_environment
    monkeypatch.setenv('LEAN_PATH','/untrusted/library');monkeypatch.setenv('LLM_API_KEY','private')
    result=audit_environment(profile,tmp_path)
    assert result['LEAN_PATH']==':'.join(profile['library_paths'])
    assert 'LLM_API_KEY' not in result and '/untrusted' not in json.dumps(result)
    assert result['LEAN_SYSROOT']==str(Path(profile['lean']).parent.parent)


def test_legacy_formal_configuration_hash_is_preserved():
    config=FormalProviderConfig('http://fixture')
    original={key:value for key,value in config.__dict__.items() if key!='reuse_environment'}
    assert config.checkpoint_values()==original
    assert replace(config,reuse_environment='/profile.json').checkpoint_values()!=original


def test_mathlib_reuse_without_a_profile_stops_before_provider_or_model_io(tmp_path,monkeypatch):
    from omegaclaw.service import OperationService
    monkeypatch.setattr(IntakeConfig,'llm',lambda config:MockLLMClient())
    service=OperationService(tmp_path,formal_config=FormalProviderConfig('http://fixture'),
        intake_config=IntakeConfig('DeepSeek','leanprover/lean4:v4.10.0-rc1',
            imports=('Init','Mathlib'),lemma_reuse='source-prefix'))
    def forbidden(*args,**kwargs):raise AssertionError('no provider or model work before environment validation')
    monkeypatch.setattr(service.formal,'client',forbidden)
    monkeypatch.setattr(IntakeConfig,'llm',forbidden)
    try:
        with pytest.raises(ValueError,match='pinned receiver environment profile'):
            service.intake.run('unstarted','p1')
        assert not service.store.proof_ids()
    finally:service.close()


@pytest.mark.parametrize('configuration',['valid','missing','incompatible'])
def test_capabilities_advertise_only_a_supported_mathlib_profile(pinned_environment,tmp_path,monkeypatch,configuration):
    import asyncio
    from omegaclaw.receiver import ReferenceReceiver
    from omegaclaw.service import OperationService
    path,profile=pinned_environment
    monkeypatch.setattr(IntakeConfig,'llm',lambda config:MockLLMClient())
    if configuration=='incompatible':
        changed=deepcopy(profile);changed['imports']=['Init'];path.write_bytes(canonical_json(changed))
    config=FormalProviderConfig('http://fixture',mode='real',reuse_lean=profile['lean'],
        reuse_environment=None if configuration=='missing' else str(path))
    service=OperationService(tmp_path/'receiver',formal_config=config,
        intake_config=IntakeConfig('DeepSeek',profile['toolchain'],imports=('Init','Mathlib'),lemma_reuse='source-prefix'))
    monkeypatch.setattr(service.formal,'ready',lambda:True)
    receiver=ReferenceReceiver(service)
    try:
        caps=asyncio.run(receiver.capabilities('2.4'))
        assert ('bounded-refine' in caps.actions)==(configuration=='valid')
        assert ('parent-refine' in caps.actions)==(configuration=='valid')
    finally:receiver.close();service.close()


def mathlib_graph(service,path,profile):
    """Adapt an input-only view fixture; production integration uses gate writes."""
    env=profile['environment_hash'];artifacts=service.artifacts
    source=artifacts.put(b'import Init\nimport Mathlib\n\ntheorem bridge : True := by\n  exact persistent_atp_pending_proof\n')
    cert=service.view.node('p1/cert-1');manifest=json.loads(artifacts.get(cert.fields['input_artifact_hash']))
    manifest['input']['artifact_hash']=source;manifest.update(source_artifact_hash=source,environment_hash=env)
    input_ref=artifacts.put(canonical_json(manifest))
    receipt=json.loads(artifacts.get(service.view.node('p1/replay-1').fields['receipt_artifact']))
    receipt.update(source_artifact_hash=source,input_artifact_hash=input_ref,environment_hash=env)
    receipt['verification_cost']['axiom_audit']['source']=receipt['verification_cost']['axiom_audit']['source'].replace(
        'import Init\n','import Init\nimport Mathlib\n')
    for identity in ('p1/cert-1','p1/replay-1'):
        for key,value in dict(source_artifact_hash=source,input_artifact_hash=input_ref,environment_hash=env).items():
            service.view.set_field(identity,key,value)
    service.view.set_field('p1/replay-1','receipt_artifact',artifacts.put(canonical_json(receipt)))
    service.view.set_field('p1/fd-2','lean_source_artifact',source)
    service.view.set_field('p1/al-2','source_hash',source)
    for key,value in {'environment_hash':env,'provider_environment_id':profile['environment_id'],
            'toolchain':profile['toolchain'],'audit_environment_artifact':artifacts.put(canonical_json(profile))}.items():
        service.view.set_field('p1/env-1',key,value)
    service.formal=SimpleNamespace(reuse_profile=lambda:load_profile(str(path)))


def test_mathlib_binding_preserves_imports_and_rejects_environment_drift(verified_graph,pinned_environment):
    path,profile=pinned_environment;mathlib_graph(verified_graph,path,profile)
    saved=verified_lemma(verified_graph,'p1','p1/c-2')
    assert saved['format']=='persistent-atp-verified-lemma-v2'
    assert saved['source'].startswith('import Init\nimport Mathlib\n\n')
    assert saved['audit_environment']==binding(profile)
    validate_binding(verified_graph,saved)
    Path(profile['library_paths'][0],'Mathlib.olean').write_bytes(b'drift')
    with pytest.raises(ValueError):validate_binding(verified_graph,saved)
