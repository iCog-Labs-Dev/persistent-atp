#!/usr/bin/env python3
"""Provider-only bounded comparisons; requires explicitly pinned native assets.

Use the provider Python environment and put its paired checkout on PYTHONPATH.
The header file contains a declaration signature only, without a proof body.
This records native search/compilation controls, not deployed HTTP qualification.
"""
import argparse
import asyncio
import json
import subprocess
from pathlib import Path


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('bundle','mathlib','pantograph','header','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--profiles',nargs='+',default=['constructed-best-first-v1','constructed-local-applications-v1',
        'constructed-progress-guard-v1','constructed-local-progress-v1'])
    args=parser.parse_args()
    from maths_ai.accepted_gnn.flat_policy import LiveJointPolicy
    from maths_ai.accepted_gnn.constructed_policy import ConstructedPolicy,LocalApplicationPolicy
    from maths_ai.accepted_gnn.best_first import search_gnn,GnnSearchBudget
    from maths_ai.gnn_inference.atp_lean_gnn.native_session import LiveLeanSession,environment_binding
    from maths_ai.gnn_inference.atp_lean_gnn.proof_verification import LeanProofVerifier
    from maths_ai.gnn_inference.atp_lean_gnn.retrieval_artifacts import file_hash
    profiles={'constructed-best-first-v1','constructed-local-applications-v1',
        'constructed-progress-guard-v1','constructed-local-progress-v1'}
    if not set(args.profiles)<=profiles:parser.error('unsupported native comparison profile')
    native=environment_binding(args.mathlib,args.pantograph)
    import maths_ai.accepted_gnn.best_first as search_module
    provider=Path(search_module.__file__).resolve().parents[1]
    inventory={str(p.relative_to(provider)):file_hash(p) for p in provider.rglob('*.py') if '__pycache__' not in str(p)}
    inventory['gnn_inference/lean/GnnSearch.lean']=file_hash(provider/'gnn_inference/lean/GnnSearch.lean')
    revision=subprocess.check_output(['git','rev-parse','HEAD'],cwd=provider.parent,text=True).strip()
    policy=LiveJointPolicy.from_bundle(args.bundle,device='cpu')
    result={'format':'persistent-atp-provider-comparison-v1','native':native,
        'source_inventory':inventory,'provider_revision':revision,
        'bundle_sha256':file_hash(args.bundle/'bundle.json'),'header_sha256':file_hash(args.header),
        'header':args.header.read_text(),'runs':[],'qualification':'provider-only; deployed receipt gate pending'}
    async def compare():
        for profile in args.profiles:
            selected=LocalApplicationPolicy(policy.system) if profile in {'constructed-local-applications-v1','constructed-local-progress-v1'} else ConstructedPolicy(policy.system)
            verifier=LeanProofVerifier(source_root=args.mathlib,imports=('Init','Mathlib'))
            async with LiveLeanSession(source_root=args.mathlib,pantograph_root=args.pantograph) as session:
                session.progress_guard=profile in {'constructed-progress-guard-v1','constructed-local-progress-v1'}
                report=await search_gnn(selected,session,result['header'],verifier,budget=GnnSearchBudget(
                    tactic_trials=144,model_calls=24,nodes=96,depth=24,top_k=8,seconds=60,verification_seconds=30))
            # Fresh independent compilation after search has completely stopped.
            replay=await verifier.verify(result['header'],report['accepted_path'],timeout=30) if report['proof_verified'] else None
            result['runs'].append({'profile':profile,'report':report,'independent_replay':replay})
            args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
            print(json.dumps({'profile':profile,'status':report['status'],'trials':report['tactic_trials'],
                'model_calls':report['model_calls'],'replay':(replay or {}).get('status')}),flush=True)
    asyncio.run(compare())
    return 0


if __name__=='__main__':raise SystemExit(main())
