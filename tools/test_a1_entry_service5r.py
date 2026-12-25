"""Synthetic A1 advice and real Engine/API/report orchestration; no private model."""
import copy
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw
from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'experiments/dino'),str(ROOT)]
import a1_entry_service5r as service
import example_audit_policy as original_policy
from spatial5r_runtime import Engine
from folder_batch5r import register, sha


@dataclass(frozen=True)
class SyntheticSnapshot:
    manifest: dict
    identity: str = 'synthetic-model'
    requested: str = 'synthetic'
    error: object = None
    session: object = object()

    def info(self):
        return dict(fingerprint=self.identity,execution='synthetic')


class A1EntryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='xray-a1-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = self.root/'run';self.run.mkdir()
        self.snapshot = SyntheticSnapshot(dict(sha256='synthetic',resize_shortest=224,
            mean=[.5]*3,std=[.5]*3,example_bank={'screw':{'ids':['S']},'normal':{'ids':['N']}}))
        self.bank = np.zeros((112,8,2,384),np.float32)
        self.bank[:47,:,:,0]=1;self.bank[47:,:,:,0]=-1
        pred = dict(filter_recommendation='exclude',action='discard',label='non_screw',
                    paired_evidence={'target':{'label':'non_screw'},'reference':{'label':'non_screw'}},
                    correspondence_experiment=dict(recheck=None,original_decision='exclude',
                        original_pair={'target':{'label':'non_screw'},'reference':{'label':'non_screw'}},
                        reference_std=.1,target_std=.2),canonical_object={'box':[45,45,10,10]})
        self.result = dict(candidates=[dict(id=1,x=10,y=10,w=5,h=5,priority='high',classification={'filter_recommendation':'keep'})],
            filtered_candidates=[dict(id=2,x=45,y=45,w=10,h=10,classification=pred)],
            pre_ai_count=2,proposal_count=1,filtered_count=1,high_count=1,review_count=0,
            alignment_warning=False,matrix=[[1,0,0],[0,1,0]],unrelated={'preserve':[1,2,3]})
        self.prepare(self.run,self.result)

    def prepare(self, directory, result, baseline=None):
        reference=Image.new('L',(100,100),255)
        target=reference.copy();ImageDraw.Draw(target).rectangle((45,45,54,54),fill=0)
        reference.save(directory/'reference.png');target.save(directory/'aligned.png')
        for name in ('overlay.png','all_overlay.png'):
            target.save(directory/name)
        original=copy.deepcopy(result if baseline is None else baseline)
        original.pop('local_review5r',None)
        payload=json.dumps(original,sort_keys=True).encode('utf8')
        name='baseline-4r-'+hashlib.sha256(payload).hexdigest()[:16]+'.json'
        (directory/name).write_bytes(payload)
        result['local_review5r']=dict(baseline_file=name,original_pipeline_completed=True)

    @staticmethod
    def feature(manifest, session, image):
        vector=np.zeros((2,384),np.float32)
        vector[:,0]=1 if np.asarray(image).mean()<254 else -1
        return vector

    def apply(self, result=None, enabled=True):
        result=self.result if result is None else result
        before=copy.deepcopy(result)
        overlays={name:sha(self.run/name) for name in ('overlay.png','all_overlay.png')}
        output=service.EntryReview(enabled).apply(self.snapshot,result,self.run,self.bank)
        self.assertEqual(result,before)
        self.assertEqual({k:output[k] for k in before},before)
        self.assertEqual(set(output)-set(before),{'entry_review_suggestions'})
        self.assertEqual({name:sha(self.run/name) for name in overlays},overlays)
        return output['entry_review_suggestions']

    def test_positive_original_box_and_global_bank_untouched(self):
        sentinel=object()
        with patch.object(original_policy,'BANK',sentinel),patch.object(service,'features',side_effect=self.feature):
            summary=self.apply()
            self.assertIs(original_policy.BANK,sentinel)
        self.assertEqual(summary['status'],'completed')
        self.assertEqual(summary['suggested_candidate_ids'],[2])
        evidence=json.loads((self.run/service.EVIDENCE_FILE).read_text(encoding='utf8'))
        self.assertEqual(evidence['rows'][0]['original_box'],[45,45,10,10])
        self.assertEqual(len(evidence['rows'][0]['secondary_47_65']['views']),4)

    def test_negative_and_off_zero_score(self):
        with patch.object(service,'features',return_value=-np.eye(2,384,k=0,dtype=np.float32)):
            # Explicit score boundary supplies negative margins for both sides.
            with patch.object(service,'score',return_value=dict(screw_margin=-1.,whole_margin=-1.,local_margin=-1.,input_sha256='test')):
                summary=self.apply()
        self.assertEqual(summary['status'],'completed');self.assertEqual(summary['suggested_candidate_ids'],[])
        with patch.object(service,'features') as feature,patch.object(service,'write_evidence') as writer:
            self.assertEqual(self.apply(enabled=False)['status'],'disabled')
            feature.assert_not_called();writer.assert_not_called()

    def test_gates_block_existing_entry_visible_rules_shared_and_size(self):
        for change in ('A0','visible','rules','shared','size','coverage'):
            with self.subTest(change=change):
                result=copy.deepcopy(self.result);candidate=result['filtered_candidates'][0];pred=candidate['classification']
                if change=='A0':pred['correspondence_experiment']['recheck']='complete_contour'
                if change=='visible':candidate['recovery']='r4_visible_part'
                if change=='rules':pred['r4_experiment']={'rules':['blocked']}
                if change=='shared':
                    pred['correspondence_experiment'].update(original_pair={'target':{'label':'screw'},'reference':{'label':'screw'}},reference_std=.01)
                if change=='size':pred['canonical_object']['box']=[20,20,40,40]
                if change=='coverage':pred['canonical_object']['box']=[5,5,10,10]
                self.prepare(self.run,result)
                with patch.object(service,'features') as feature:
                    summary=self.apply(result)
                self.assertEqual(summary['status'],'completed',summary)
                self.assertEqual(summary['suggested_candidate_ids'],[]);feature.assert_not_called()

    def test_missing_tampered_unknown_or_mismatched_provenance_is_unavailable(self):
        for change in ('missing','tampered','unknown','mismatch'):
            with self.subTest(change=change):
                result=copy.deepcopy(self.result)
                if change=='unknown':result['filtered_candidates'][0]['classification'].pop('correspondence_experiment')
                self.prepare(self.run,result)
                path=self.run/result['local_review5r']['baseline_file']
                if change=='missing':path.unlink()
                if change=='tampered':path.write_bytes(b'{}')
                if change=='mismatch':result['filtered_candidates'][0]['x']+=1
                with patch.object(service,'features') as feature:
                    summary=self.apply(result)
                self.assertEqual(summary['status'],'unavailable',summary)
                self.assertEqual(summary['suggested_candidate_ids'],[]);feature.assert_not_called()

    def test_score_and_evidence_failure_preserve_all_fields(self):
        with patch.object(service,'features',side_effect=RuntimeError('synthetic model failure')):
            summary=self.apply()
        self.assertEqual(summary['status'],'unavailable');self.assertEqual(summary['suggested_candidate_ids'],[])
        with patch.object(service,'features',side_effect=self.feature),patch.object(service,'write_evidence',side_effect=OSError('synthetic locked evidence')):
            summary=self.apply()
        self.assertEqual(summary['status'],'unavailable');self.assertEqual(summary['suggested_candidate_ids'],[])
        self.assertNotIn('evidence_file',summary)

    def test_explicit_bank_matches_existing_four_pad_rule(self):
        reference=np.ones((100,100),np.float32);target=reference.copy();target[45:55,45:55]=0
        with patch.object(service,'features',side_effect=self.feature),patch.object(original_policy,'features',side_effect=self.feature),patch.object(original_policy,'BANK',self.bank):
            actual=service.review(self.snapshot,reference,target,[45,45,10,10],self.bank)
            expected=original_policy.review(self.snapshot,reference,target,[45,45,10,10])
        self.assertEqual(actual['keep'],expected['keep'])
        self.assertEqual(actual['views'],expected['views'])
        for side in ('reference','target'):
            self.assertEqual(actual['pair'][side]['screw_margin'],expected['pair'][side]['screw_margin'])

    def test_new_enclosure_wrapper_route(self):
        result=copy.deepcopy(self.result);c=result['filtered_candidates'][0]
        c['recovery']='5r_enclosure';c['classification']={'enclosure_rescue5r':{'previous':c['classification']}}
        baseline=copy.deepcopy(result);baseline['filtered_candidates']=[]
        self.prepare(self.run,result,baseline)
        with patch.object(service,'features',side_effect=self.feature):summary=self.apply(result)
        self.assertEqual(summary['suggested_candidate_ids'],[2])

    def engine(self, enabled=False):
        # Only construct lightweight model/base-stage boundaries. The actual
        # Engine.snapshot and Engine.detect methods execute unmodified below.
        engine=Engine.__new__(Engine)
        engine.home=self.root;engine.lock=threading.RLock();engine.review=self.bank;engine.normal=None
        engine.entry_review=service.EntryReview(enabled);engine.policy_hash='synthetic-policy'
        engine.banks=SimpleNamespace(current=self.snapshot)
        engine.bundle=SimpleNamespace(tagged_snapshot=lambda s:s,apply=lambda s,r,*args:r)
        engine.confirmed_local=SimpleNamespace(apply=lambda r,*args:r)
        engine.cache=SimpleNamespace(clear=lambda:None)
        engine.experiment=SimpleNamespace(four_r=lambda *args:nullcontext())
        return engine

    def test_runtime_toggle_strict_boolean_and_snapshot_freeze(self):
        engine=self.engine();app=Flask(__name__);service.register_routes(app,engine);client=app.test_client()
        old=engine.snapshot()
        self.assertFalse(client.get('/api/5r/entry-review-suggestions').json['enabled'])
        for value in ('true',1,None):
            self.assertEqual(client.post('/api/5r/entry-review-suggestions',json={'enabled':value}).status_code,400)
            with self.assertRaises(ValueError):service.EntryReview(value)
        self.assertEqual(client.post('/api/5r/entry-review-suggestions',json={'enabled':True}).status_code,200)
        self.assertNotEqual(old.identity,engine.snapshot().identity)
        self.assertFalse(old.manifest['entry_review_suggestions_enabled'])
        self.assertTrue(engine.snapshot().manifest['entry_review_suggestions_enabled'])
        self.assertEqual(client.post('/api/5r/entry-review-suggestions',json={'enabled':False},environ_base={'REMOTE_ADDR':'192.0.2.1'}).status_code,403)
        self.assertIn('重啟',client.get('/5r/entry-review-suggestions').get_data(as_text=True))

    def test_actual_batch_api_engine_advice_report_on_and_off(self):
        engine=self.engine();app=Flask(__name__);service.register_routes(app,engine)
        golden=self.root/'golden.png';Image.new('L',(100,100),255).save(golden)
        folder=self.root/'NG';folder.mkdir();Image.new('L',(100,100),100).save(folder/'test.png')
        profile=dict(id='synthetic',name='MPT10',reference=str(golden),reference_sha256=sha(golden))
        register(app,self.root/'jobs',threading.Lock(),engine.lock,engine.detect,engine.snapshot,lambda _:profile,lambda _:.13)
        client=app.test_client()
        def base_detect(reference,target,name,threshold,snapshot,directory):
            result=copy.deepcopy(self.result);self.prepare(directory,result)
            return result
        with ExitStack() as stack:
            stack.enter_context(patch('detector.detect',side_effect=base_detect))
            for module in ('spatial5r','fragment_core_guard5r','enclosure_guard5r','enclosure_rescue5r'):
                if module=='spatial5r':stack.enter_context(patch(module+'.apply',side_effect=lambda s,b,r,*a:r))
                else:stack.enter_context(patch(module+'.apply',side_effect=lambda s,r,*a:r))
            stack.enter_context(patch('structure_shadow5r.apply',side_effect=lambda r,*a:r))
            feature=stack.enter_context(patch.object(service,'features',side_effect=self.feature))
            for enabled in (False,True):
                client.post('/api/5r/entry-review-suggestions',json={'enabled':enabled})
                feature.reset_mock()
                response=client.post('/api/5r/batches',json={'folder':str(folder),'machine_id':'synthetic'})
                self.assertEqual(response.status_code,202,response.json);token=response.json['id']
                deadline=time.monotonic()+15
                while time.monotonic()<deadline:
                    job=client.get('/api/5r/batches/'+token).json
                    if job['state'] not in ('running','reporting'):break
                    time.sleep(.03)
                self.assertEqual(job['state'],'done',job)
                self.assertEqual(job['summary']['ng_missed'],0)
                directory=self.root/'jobs'/token;result=json.loads((directory/'runs/000000/result.json').read_text(encoding='utf8'))
                for key in ('candidates','filtered_candidates','pre_ai_count','proposal_count','filtered_count','high_count','review_count','unrelated'):
                    self.assertEqual(result[key],self.result[key])
                self.assertEqual(result['entry_review_suggestions']['suggested_candidate_ids'],[2] if enabled else [])
                page=(directory/'photo-000000.html').read_text(encoding='utf8')
                if enabled:
                    self.assertIn('新增人工複核建議；正式仍排除，未升警報',page)
                    self.assertGreater(feature.call_count,0)
                    self.assertIn('a1-entry-suggestions.json',page)
                else:feature.assert_not_called()
                self.assertEqual(json.loads((directory/'verification.json').read_text())['status'],'passed')


if __name__ == '__main__':
    unittest.main()
