"""A1-minus-A0 manual-review suggestions; never alters formal detections."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from time import perf_counter

import numpy as np
from PIL import Image
from correspondence_geometry import contours
from dino_paired_optimized import adjusted_image, features
from example_audit_policy import PADS, square_crop

VERSION = '5r-a1-entry-suggestions-20261123'
EVIDENCE_FILE = 'a1-entry-suggestions.json'


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def unwrap(pred):
    """Reverse recorded wrappers to the observed pre-example-review prediction."""
    trace = []
    for _ in range(20):
        if not isinstance(pred, dict):
            raise ValueError('入口判斷不是有效紀錄')
        moved = False
        for key, field, active in (
            ('enclosure_rescue5r', 'previous', True),
            ('enclosure_guard5r', 'previous', True),
            ('spatial_review5r', 'previous', pred.get('spatial_review5r', {}).get('accepted', False)),
            ('alarm_review5r', 'baseline', True),
            ('normal_structure_review', 'previous', True),
            ('integrated_contour_review', 'previous', pred.get('integrated_contour_review', {}).get('accepted', False)),
            ('example_crop_review', 'previous', True),
        ):
            evidence = pred.get(key)
            if not isinstance(evidence, dict) or not active:
                continue
            if field not in evidence:
                if key == 'enclosure_guard5r' and evidence.get('supported') is True:
                    continue
                raise ValueError('入口缺少 '+key+'.'+field)
            if not isinstance(evidence[field], dict):
                raise ValueError('入口紀錄無效 '+key+'.'+field)
            trace.append(key+'.'+field)
            pred = evidence[field]
            moved = True
            break
        if moved:
            continue
        if ('local_object5r' in pred or not isinstance(pred.get('correspondence_experiment'), dict)
                or not isinstance(pred.get('paired_evidence', {}).get('target'), dict)
                or 'filter_recommendation' not in pred):
            raise ValueError('入口溯源不足，不能由最終判斷猜測')
        return pred, trace
    raise ValueError('入口紀錄巢狀深度超限')


def checked_box(box, shape):
    if len(box) != 4 or any(type(v) is not int for v in box):
        raise ValueError('候選座標不是整數原框')
    x,y,w,h = box
    if not (w>0 and h>0 and 0<=x<x+w<=shape[1] and 0<=y<y+h<=shape[0]):
        raise ValueError('候選座標越界')
    return list(box)


def score(snapshot, array, box, pad, bank):
    """Same 47+65 arithmetic as example_audit_policy._score, explicit bank."""
    image = adjusted_image(snapshot.manifest, square_crop(array, box, pad))
    vector = features(snapshot.manifest, snapshot.session, image)
    sims = [(bank[:, :, 0] @ vector[0]).max(axis=1), bank[:, 0, 1] @ vector[1]]
    margins = [float(np.sort(s[:47])[-3:].mean()-np.sort(s[47:])[-3:].mean()) for s in sims]
    if not np.isfinite(margins).all():
        raise ValueError('複核分數不是有限值')
    return dict(screw_margin=sum(margins)/2, whole_margin=margins[0], local_margin=margins[1],
                input_sha256=hashlib.sha256(image.tobytes()).hexdigest())


def review(snapshot, reference, target, box, bank):
    views = []
    for pad in PADS:
        ref = score(snapshot, reference, box, pad, bank)
        views.append(dict(pad=pad, reference=ref))
        if ref['screw_margin'] >= 0:
            return dict(keep=False, views=views, exact_short_circuit=True,
                        uncomputed_views=True, target_scores_computed=False)
    for view in views:
        view['target'] = score(snapshot, target, box, view['pad'], bank)
    pair = {}
    for side in ('reference','target'):
        values = {k:float(np.mean([v[side][k] for v in views]))
                  for k in ('screw_margin','whole_margin','local_margin')}
        pair[side] = dict(values, label='screw' if values['screw_margin']>=0 else 'non_screw')
    return dict(keep=pair['target']['screw_margin']>=0, pair=pair, views=views,
                exact_short_circuit=False, uncomputed_views=False, target_scores_computed=True)


def write_evidence(directory, evidence):
    path = Path(directory)/EVIDENCE_FILE
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf8',dir=directory,
                prefix=EVIDENCE_FILE+'.',suffix='.tmp',delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(evidence,stream,ensure_ascii=False,indent=2,allow_nan=False)
        os.replace(temporary,path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return sha(path)


class EntryReview:
    def __init__(self, enabled=False):
        self.set_enabled(enabled)

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError('entry_review_suggestions_enabled 必須為布林值')
        self.enabled = enabled

    def status(self):
        return dict(version=VERSION,enabled=self.enabled,mode='suggestion_only',
                    scope='A1_minus_A0_original_box',automatic_alarm=False,
                    persistence='runtime_only_restart_uses_config')

    def apply(self, snapshot, result, directory, review_bank, *, enabled=None):
        started = perf_counter()
        attempted = completed = 0
        mode = self.enabled if enabled is None else enabled
        if type(mode) is not bool:
            raise ValueError('建議模式必須為布林值')
        updated = copy.deepcopy(result)
        evidence = dict(version=VERSION,enabled=mode,mode='suggestion_only',
                        scope='A1_minus_A0_original_box',automatic_alarm=False,
                        original_results_preserved=True,rows=[],suggested_candidate_ids=[])
        if not mode:
            updated['entry_review_suggestions'] = dict(evidence,status='disabled',
                score_attempted=0,score_completed=0,score_failed=0,
                elapsed_seconds=perf_counter()-started,
                timing_scope='A1_apply_only_including_copy_validation_and_evidence_IO_excluding_base_detection_and_human_review')
            return updated
        directory = Path(directory).resolve()
        try:
            if review_bank.shape != (112,8,2,384) or not np.isfinite(review_bank).all():
                raise ValueError('47＋65複核圖庫無效')
            baseline_name = result['local_review5r']['baseline_file']
            if not isinstance(baseline_name,str) or not re.fullmatch(r'baseline-4r-[a-f0-9]{16}\.json',baseline_name):
                raise ValueError('缺少本次正式基線檔案')
            baseline_path = (directory/baseline_name).resolve()
            if baseline_path.parent != directory:
                raise ValueError('基線檔案不在本次輸出目錄')
            payload = baseline_path.read_bytes()
            digest = hashlib.sha256(payload).hexdigest()
            if baseline_name != 'baseline-4r-'+digest[:16]+'.json':
                raise ValueError('本次基線SHA不符')
            baseline = json.loads(payload.decode('utf8'))
            old_candidates = baseline['candidates']+baseline['filtered_candidates']
            old = {c['id']:c for c in old_candidates}
            if len(old) != len(old_candidates):
                raise ValueError('基線候選ID重複')
            all_candidates = result['candidates']+result['filtered_candidates']
            if len({c['id'] for c in all_candidates}) != len(all_candidates):
                raise ValueError('正式候選ID重複')
            arrays = []
            for name in ('reference.png','aligned.png'):
                with Image.open(directory/name) as image:
                    arrays.append(np.asarray(image.convert('L'),np.float32)/255)
            reference,target = arrays
            if reference.shape != target.shape:
                raise ValueError('對位圖尺寸不符')
            evidence.update(baseline_file=baseline_name,baseline_sha256=digest,
                reference_sha256=sha(directory/'reference.png'),aligned_sha256=sha(directory/'aligned.png'),
                snapshot_identity=snapshot.identity,model_sha256=snapshot.manifest['sha256'],
                review_bank_sha256=hashlib.sha256(review_bank.tobytes()).hexdigest())
            for index,candidate in enumerate(result['filtered_candidates']):
                box = checked_box([candidate[k] for k in ('x','y','w','h')],target.shape)
                row = dict(candidate_id=candidate['id'],source_index=index,original_box=box,
                           evaluated=False,suggested=False)
                evidence['rows'].append(row)
                if candidate.get('recovery') == 'r4_visible_part':
                    row['reason'] = 'visible_part_gate';continue
                prior = old.get(candidate['id'])
                if prior is not None:
                    if ([prior[k] for k in ('x','y','w','h')] != box
                            or prior.get('recovery') != candidate.get('recovery')):
                        raise ValueError('本次候選與基線的框或來源不符')
                    pred,trace = unwrap(prior['classification'])
                    row['route_source'] = 'verified_baseline_4r'
                elif candidate.get('recovery') == '5r_enclosure':
                    pred,trace = unwrap(candidate['classification'])
                    row['route_source'] = 'new_5r_enclosure_wrapper_chain'
                else:
                    raise ValueError('候選缺少可驗證的上游入口')
                row['unwrap_trace'] = trace
                guards = dict(filter_not_keep=pred['filter_recommendation']!='keep',
                    target_non_screw=pred['paired_evidence']['target'].get('label')=='non_screw',
                    no_r4_rules=not pred.get('r4_experiment',{}).get('rules'),
                    no_overkill_rules=not pred.get('overkill_pilot',{}).get('rules'))
                row['guards'] = guards
                if not all(guards.values()):
                    row['reason']='shared_guards_failed';continue
                meta = pred['correspondence_experiment']
                if meta.get('recheck') == 'complete_contour':
                    row['reason']='A0_existing_entry_not_new_A1';continue
                if meta.get('original_decision') == 'keep' or meta.get('recheck') == 'shared_contrast_reference':
                    row['reason']='not_original_contour_branch';continue
                if (meta.get('original_decision') not in ('exclude','non_screw_suggestion')
                        or any(not isinstance(meta.get('original_pair',{}).get(side),dict) for side in ('reference','target'))
                        or not all(isinstance(meta.get(k),(int,float)) and np.isfinite(meta[k])
                                   for k in ('reference_std','target_std'))):
                    raise ValueError('輪廓分支證據不足')
                shared = all(meta['original_pair'][s].get('label')=='screw' for s in ('reference','target')) and meta['reference_std']<.025 and meta['target_std']>.12
                if shared:
                    row['reason']='shared_contrast_branch';continue
                canonical = pred['canonical_object']
                extent = checked_box(canonical.get('previous_box',canonical['box']),target.shape)
                row['canonical_for_contours'] = extent
                if max(extent[2:])>32:
                    row['reason']='canonical_size_gate';continue
                found = contours(target,dict(zip(('x','y','w','h'),extent)))
                row['contours'] = found
                if not any(g['coverage']>=.5 and max(g['box'][2:])<=32 for g in found):
                    row['reason']='contour_coverage_or_size_gate';continue
                row['A1_new_entry'] = True
                attempted += 1
                checked = review(snapshot,reference,target,box,review_bank)
                completed += 1
                row.update(evaluated=True,suggested=checked['keep'],secondary_47_65=checked,
                           reason='manual_review_suggestion' if checked['keep'] else 'paired_rule_not_supported')
                if checked['keep']:
                    evidence['suggested_candidate_ids'].append(candidate['id'])
            evidence['status'] = 'completed'
        except Exception as error:
            evidence.update(status='unavailable',reason=str(error),rows=[],suggested_candidate_ids=[])
        summary = {k:v for k,v in evidence.items() if k!='rows'}
        summary['evaluated'] = sum(row.get('evaluated',False) for row in evidence['rows'])
        try:
            digest = write_evidence(directory,evidence)
            summary.update(evidence_file=EVIDENCE_FILE,evidence_sha256=digest)
        except Exception as error:
            summary.update(status='unavailable',reason='建議證據無法寫入：'+str(error),
                           suggested_candidate_ids=[],evaluated=0)
        summary.update(score_attempted=attempted,score_completed=completed,
                       score_failed=attempted-completed,elapsed_seconds=perf_counter()-started,
                       timing_scope='A1_apply_only_including_copy_validation_and_evidence_IO_excluding_base_detection_and_human_review')
        updated['entry_review_suggestions'] = summary
        return updated


def register_routes(app, engine):
    from flask import jsonify, request
    @app.get('/api/5r/entry-review-suggestions')
    def entry_review_status():
        with engine.lock:
            return jsonify(engine.entry_review.status())

    @app.post('/api/5r/entry-review-suggestions')
    def entry_review_switch():
        body = request.get_json(silent=True)
        if request.remote_addr not in ('127.0.0.1','::1'):
            return jsonify(error='請由本機設定建議模式'),403
        if request.headers.get('Origin') not in (None,request.host_url.rstrip('/')):
            return jsonify(error='請由本站設定頁操作'),403
        if not isinstance(body,dict) or set(body)!={'enabled'} or type(body['enabled']) is not bool:
            return jsonify(error='enabled 必須為 true 或 false'),400
        engine.set_entry_review_enabled(body['enabled'])
        return entry_review_status()

    @app.get('/5r/entry-review-suggestions')
    def entry_review_page():
        return ('<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><title>A1人工複核建議</title>'
                '<body><h1>A1新增入口：人工複核建議</h1><p>僅在原排除候選顯示建議，不新增警報、不刪除警報。'
                '此開關只作用於目前服務；重啟後回到站台設定。既有批次沿用開始時模式。</p>'
                '<p id="state">讀取中</p><button onclick="setMode(true)">啟用建議</button> '
                '<button onclick="setMode(false)">關閉建議</button><p><a href="/5r/batch">資料夾完整檢測</a></p>'
                '<script>const url="/api/5r/entry-review-suggestions";'
                'async function show(r){const s=await r.json();document.getElementById("state").textContent='
                's.error||(s.enabled?"已啟用：正式判定不變":"已關閉");}'
                'async function setMode(enabled){await show(await fetch(url,{method:"POST",'
                'headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled})}));}'
                'fetch(url).then(show);</script></body></html>')
