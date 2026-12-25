"""New-batch API/Engine/report/local-review tests using only temporary synthetic data."""
import copy
from contextlib import ExitStack
import json
import shutil
import subprocess
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'tools'),str(ROOT/'experiments/dino'),str(ROOT)]
from flask import Flask
from PIL import Image
import a1_trial5r as trial
import a1_entry_service5r as service
import test_a1_entry_service5r as fixtures
from folder_batch5r import register,sha,FILE_LOCK


class TrialTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.A1EntryTests()
        self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.root=self.fixture.root

    def start(self,enabled=True,failure=None):
        engine=self.fixture.engine(enabled);app=Flask(__name__)
        golden=self.root/'golden.png';Image.new('L',(100,100),255).save(golden)
        folder=self.root/'NG';folder.mkdir(exist_ok=True);Image.new('L',(100,100),100).save(folder/'test.png')
        profile=dict(id='synthetic',name='MPT10',reference=str(golden),reference_sha256=sha(golden))
        register(app,self.root/'jobs',threading.Lock(),engine.lock,engine.detect,engine.snapshot,lambda _:profile,lambda _:.13)
        client=app.test_client()
        def base(*args):
            directory=args[-1];result=copy.deepcopy(self.fixture.result)
            self.fixture.prepare(directory,result);return result
        with ExitStack() as stack:
            stack.enter_context(patch('detector.detect',side_effect=base))
            stack.enter_context(patch('spatial5r.apply',side_effect=lambda s,b,r,*a:r))
            for module in ('fragment_core_guard5r','enclosure_guard5r','enclosure_rescue5r'):
                stack.enter_context(patch(module+'.apply',side_effect=lambda s,r,*a:r))
            stack.enter_context(patch('structure_shadow5r.apply',side_effect=lambda r,*a:r))
            feature=stack.enter_context(patch.object(service,'features',side_effect=RuntimeError('score unavailable') if failure=='score' else self.fixture.feature))
            if failure=='evidence':stack.enter_context(patch.object(service,'write_evidence',side_effect=OSError('write unavailable')))
            response=client.post('/api/5r/batches',json={'folder':str(folder),'machine_id':'synthetic'})
            self.assertEqual(response.status_code,202,response.json);token=response.json['id']
            deadline=time.monotonic()+15
            while time.monotonic()<deadline:
                job=client.get('/api/5r/batches/'+token).json
                if job['state'] not in ('running','reporting'):break
                time.sleep(.02)
            self.assertEqual(job['state'],'done',job)
            if not enabled:feature.assert_not_called()
        directory=self.root/'jobs'/token
        self.assertEqual(json.loads((directory/'verification.json').read_text())['status'],'passed')
        return client,token,directory

    def load(self,client,token):
        response=client.get('/api/5r/batches/'+token+'/a1-trial')
        self.assertEqual(response.status_code,200,response.json)
        return response.json

    def body(self,state,decision='correct',notes='人工備註'):
        return dict(key=state['candidates'][0]['key'],decision=decision,notes=notes,
                    expected_revision=state['revision'],source_id=state['source_id'])

    def test_actual_chain_review_reload_and_revision_preserve_result(self):
        client,token,directory=self.start();endpoint='/api/5r/batches/'+token+'/a1-trial'
        run=directory/'runs/000000';before={name:sha(run/name) for name in ('result.json','overlay.png','all_overlay.png',service.EVIDENCE_FILE)}
        state=self.load(client,token)
        self.assertEqual(state['stats']['total_photos'],1);self.assertEqual(state['stats']['suggested_candidates'],1)
        self.assertEqual(state['stats']['unreviewed'],1)
        self.assertEqual(state['stats']['score_attempted'],1);self.assertEqual(state['stats']['score_completed'],1)
        self.assertGreaterEqual(state['stats']['elapsed_seconds'],0)
        self.assertIn('a1-review.html',(directory/'index.html').read_text(encoding='utf8'))
        with client.get(f'/5r/batches/{token}/a1-review.html') as page:
            self.assertEqual(page.status_code,200);self.assertIn('未儲存成功',page.get_data(as_text=True))
        for revision,decision in enumerate(('correct','uncertain','unreviewed'),1):
            response=client.post(endpoint,json=self.body(state,decision,'note <script> '+str(revision)))
            self.assertEqual(response.status_code,200,response.json);state=response.json
            self.assertEqual(state['revision'],revision)
            self.assertEqual(state['stats'][decision],1)
            self.assertEqual(state['stats']['reviewed'],0 if decision=='unreviewed' else 1)
        reloaded=trial.TrialStore(self.root/'jobs',threading.RLock()).load(token)
        self.assertEqual(reloaded,state);self.assertEqual(len(state['history']),3)
        self.assertEqual([h['decision'] for h in state['history']],['correct','uncertain','unreviewed'])
        self.assertEqual({name:sha(run/name) for name in before},before)
        self.assertEqual(read_json(run/'result.json')['candidates'],self.fixture.result['candidates'])

    def test_wrong_candidate_stale_revision_and_remote_requests_rejected(self):
        client,token,directory=self.start();state=self.load(client,token);endpoint='/api/5r/batches/'+token+'/a1-trial'
        body=self.body(state);body['key']='../../outside'
        self.assertEqual(client.post(endpoint,json=body).status_code,400)
        self.assertFalse((directory/trial.SIDECAR).exists())
        for environ,headers in [({'REMOTE_ADDR':'192.0.2.2'},{}),({}, {'Origin':'https://other.invalid'}),({}, {'Host':'evil.invalid'})]:
            self.assertEqual(client.post(endpoint,json=self.body(state),environ_overrides=environ,headers=headers).status_code,403)
        self.assertEqual(client.get('/api/5r/batches/not-a-token/a1-trial').status_code,400)
        self.assertEqual(client.post(endpoint,json=self.body(state,'false_positive')).status_code,200)
        response=client.post(endpoint,json=self.body(state))
        self.assertEqual(response.status_code,409)
        loaded=self.load(client,token);self.assertEqual(loaded['stats']['false_positive'],1);self.assertEqual(loaded['revision'],1)

    def test_result_image_and_evidence_tampering_block_reviews(self):
        client,token,directory=self.start();state=self.load(client,token);endpoint='/api/5r/batches/'+token+'/a1-trial'
        for name in ('result.json','reference.png',service.EVIDENCE_FILE):
            with self.subTest(name=name):
                path=directory/'runs/000000'/name;payload=path.read_bytes()
                path.write_bytes(payload+b' changed')
                self.assertEqual(client.get(endpoint).status_code,409)
                self.assertEqual(client.post(endpoint,json=self.body(state)).status_code,409)
                path.write_bytes(payload)
        self.assertFalse((directory/trial.SIDECAR).exists())

    def test_sidecar_write_failure_reports_failure_not_saved(self):
        client,token,directory=self.start();state=self.load(client,token);before=sha(directory/'runs/000000/result.json')
        with patch.object(trial.os,'replace',side_effect=PermissionError('synthetic locked sidecar')):
            response=client.post('/api/5r/batches/'+token+'/a1-trial',json=self.body(state))
        self.assertEqual(response.status_code,503);self.assertEqual(response.json['status'],'unavailable')
        self.assertFalse((directory/trial.SIDECAR).exists())
        self.assertEqual(self.load(client,token)['revision'],0)
        self.assertEqual(sha(directory/'runs/000000/result.json'),before)
        self.assertFalse(list(directory.glob(trial.SIDECAR+'.*.tmp')))

    def test_disabled_and_failed_advice_have_separate_observed_counts(self):
        for enabled,failure,status,attempted,completed in [(False,None,'disabled',0,0),(True,'score','unavailable',1,0),(True,'evidence','unavailable',1,1)]:
            with self.subTest(failure=failure,enabled=enabled):
                client,token,directory=self.start(enabled,failure);state=self.load(client,token)
                self.assertEqual(state['stats']['statuses'][status],1)
                self.assertEqual(state['stats']['score_attempted'],attempted)
                self.assertEqual(state['stats']['score_completed'],completed)
                self.assertEqual(state['stats']['score_failed'],attempted-completed)
                self.assertEqual(state['stats']['suggested_candidates'],0)
                self.assertEqual(state['stats']['elapsed_unknown_photos'],0)
                self.assertGreaterEqual(state['stats']['elapsed_seconds'],0)
                self.assertEqual(read_json(directory/'runs/000000/result.json')['candidates'],self.fixture.result['candidates'])

    def test_missing_historical_time_is_unknown_and_freeze_failure_not_zero(self):
        client,token,directory=self.start();run=directory/'runs/000000'
        result=read_json(run/'result.json');result['entry_review_suggestions'].pop('elapsed_seconds')
        (run/'result.json').write_text(json.dumps(result),encoding='utf8')
        job=read_json(directory/'job.json')
        job['rows'][0]['a1_trial_source']=trial.freeze_source(run,result,'input.png')
        (directory/'job.json').write_text(json.dumps(job),encoding='utf8')
        stats=self.load(client,token)['stats']
        self.assertIsNone(stats['elapsed_seconds']);self.assertIsNone(stats['elapsed_mean_seconds'])
        self.assertEqual(stats['elapsed_known_photos'],0);self.assertEqual(stats['elapsed_unknown_photos'],1)
        job['rows'][0]['a1_trial_source']=dict(status='unavailable',reason='synthetic freeze failure')
        (directory/'job.json').write_text(json.dumps(job),encoding='utf8')
        state=self.load(client,token)
        self.assertEqual(state['stats']['statuses']['source_unavailable'],1)
        self.assertEqual(state['stats']['suggestion_count_unknown_photos'],1)
        self.assertIsNone(state['photos'][0]['suggestions'])
        self.assertIsNone(state['stats']['score_attempted'])
        second=directory/'runs/000001';shutil.copytree(run,second)
        row=copy.deepcopy(job['rows'][0]);row.update(id='000001',file='second.png',
            a1_trial_source=trial.freeze_source(second,result,'input.png'))
        job['rows'].append(row)
        (directory/'job.json').write_text(json.dumps(job),encoding='utf8')
        partial=self.load(client,token)
        self.assertEqual(partial['stats']['total_photos'],2)
        self.assertEqual(partial['stats']['suggestion_count_unknown_photos'],1)
        self.assertEqual(partial['stats']['suggested_candidates'],1)
        self.assertEqual(partial['candidates'][0]['binding']['run_id'],'000001')
        with patch.object(trial,'digest',side_effect=OSError('synthetic source read failure')):
            self.assertEqual(trial.freeze_source(run,result,'input.png')['status'],'unavailable')

    def test_revision_history_corruption_is_not_silently_reset(self):
        client,token,directory=self.start();state=self.load(client,token);endpoint='/api/5r/batches/'+token+'/a1-trial'
        self.assertEqual(client.post(endpoint,json=self.body(state)).status_code,200)
        path=directory/trial.SIDECAR;record=read_json(path);record['history'][0]['decision']='false_positive'
        path.write_text(json.dumps(record),encoding='utf8')
        self.assertEqual(client.get(endpoint).status_code,409)

    @unittest.skipUnless(shutil.which('node'), 'JavaScript behavior check requires Node.js')
    def test_javascript_failed_save_replaces_success_banner_and_reload_clears_history(self):
        script=trial.report_body('a'*32).split('<script>',1)[1].split('</script>',1)[0]
        state=dict(revision=8,source_id='synthetic-source',machine='MPT10',
            stats=dict(total_photos=1,suggestion_photos=1,suggested_candidates=1,
                suggestion_count_unknown_photos=0,reviewed=0,unreviewed=1,correct=0,false_positive=0,
                uncertain=0,elapsed_seconds=.1,elapsed_known_photos=1,elapsed_unknown_photos=0,statuses={},reasons=[]),
            candidates=[dict(key='000000:2',binding={'candidate_id':2},file='synthetic.png',box=[1,1,4,4],
                image_size=[10,10],reference_url='/synthetic-reference',target_url='/synthetic-target',
                decision='unreviewed',notes='')],history=[{'revision':8,'decision':'unreviewed'}])
        harness=r"""
const vm=require('vm'),assert=require('assert');
class N{constructor(tag){this.tag=tag;this.children=[];this.style={};this.textContent='';}
 append(...x){this.children.push(...x)} replaceChildren(...x){this.children=x} setAttribute(){}}
const els=Object.fromEntries(['status','stats','cases','history','reload'].map(k=>[k,new N(k)]));
let state=STATE,failed=false;
const ctx={document:{getElementById:k=>els[k],createElement:t=>new N(t),createElementNS:(n,t)=>new N(t)},
 fetch:async(u,o)=>{if(failed)return{ok:false,json:async()=>({error:'synthetic write/read failure'})};
 if(o.method==='POST'){state.revision++;state.history.push({revision:state.revision});}
 return{ok:true,json:async()=>structuredClone(state)};}};
vm.createContext(ctx);vm.runInContext(SCRIPT,ctx);
(async()=>{await new Promise(setImmediate);
 const button=()=>els.cases.children[0].children.find(n=>n.tag==='button');
 await button().onclick();assert(els.status.textContent.includes('已儲存；版本 9'));
 const card=els.cases.children[0];card.children.find(n=>n.tag==='textarea').value='unsaved note';
 failed=true;await button().onclick();
 assert(els.status.textContent.includes('本次未儲存成功'));
 assert(els.status.textContent.includes('上次已載入版本 9'));
 assert(!els.status.textContent.includes('已儲存；版本'));
 assert(card.children.at(-1).textContent.includes('未儲存成功'));
 assert.equal(card.children.find(n=>n.tag==='textarea').value,'unsaved note');
 assert.equal(button().disabled,false);assert.notEqual(els.history.textContent,'');
 await els.reload.onclick();assert(els.status.textContent.includes('目前不可用'));
 assert.equal(els.history.textContent,'');assert.equal(els.stats.children.length,0);assert.equal(els.cases.children.length,0);
 console.log('PASS JS success -> failed POST -> failed GET: truthful header, preserved unsaved form, cleared stale history');
})().catch(e=>{console.error(e);process.exitCode=1});
""".replace('STATE',json.dumps(state,ensure_ascii=True)).replace('SCRIPT',json.dumps(script,ensure_ascii=True))
        result=subprocess.run(['node','-e',harness],capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn('PASS JS',result.stdout)


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf8'))


if __name__=='__main__':unittest.main()
