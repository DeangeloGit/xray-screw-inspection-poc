"""Local A1 trial reviews in a separate revisioned sidecar; no detection writes."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile

DECISIONS = ('unreviewed','correct','false_positive','uncertain')
EVIDENCE = 'a1-entry-suggestions.json'
SIDECAR = 'a1-trial-reviews.json'


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def identity(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False).encode('utf8')).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf8'))


def contained(base, relative):
    base=Path(base).resolve();path=(base/relative).resolve()
    if not path.is_relative_to(base):
        raise ValueError('來源路徑超出本批次')
    return path


def freeze_source(directory, result, input_file):
    """Record source digests in job metadata before exposing a finished batch."""
    try:
        from PIL import Image
        directory=Path(directory).resolve()
        names=['result.json','reference.png','aligned.png',input_file]
        advice=result.get('entry_review_suggestions',{})
        if advice.get('evidence_file'):
            if advice['evidence_file']!=EVIDENCE:
                raise ValueError('建議證據檔名無效')
            names.append(EVIDENCE)
        hashes={name:digest(contained(directory,name)) for name in names}
        if EVIDENCE in hashes and hashes[EVIDENCE]!=advice.get('evidence_sha256'):
            raise ValueError('建議證據SHA不符')
        with Image.open(directory/'aligned.png') as image:
            size=list(image.size)
        return dict(status='ready',files=hashes,input_file=input_file,image_size=size)
    except Exception as error:
        # Failure of optional trial bookkeeping never changes the photo's alarm.
        return dict(status='unavailable',reason='試用來源無法固定：'+str(error))


def atomic_save(path, value):
    path=Path(path);temporary=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf8',dir=path.parent,
                prefix=SIDECAR+'.',suffix='.tmp',delete=False) as stream:
            temporary=Path(stream.name)
            json.dump(value,stream,ensure_ascii=False,indent=2,allow_nan=False)
            stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
    finally:
        if temporary is not None:temporary.unlink(missing_ok=True)


class Conflict(ValueError):
    pass


class TrialStore:
    def __init__(self, root, lock):
        self.root=Path(root).resolve();self.lock=lock

    def _load(self, token):
        if not isinstance(token,str) or not re.fullmatch('[a-f0-9]{32}',token):
            raise ValueError('批次識別碼無效')
        directory=contained(self.root,token)
        job=read(contained(directory,'job.json'))
        if job.get('id')!=token or job.get('state')!='done':
            raise Conflict('批次尚未完成或識別不符')
        candidates=[];photos=[];bindings={};source_rows=[];seen=set()
        for row in job['rows']:
            run_id=row['id']
            if not isinstance(run_id,str) or not re.fullmatch(r'\d{6}',run_id) or run_id in seen:
                raise ValueError('照片識別碼無效或重複')
            seen.add(run_id)
            if row['status']!='done':
                photos.append(dict(id=run_id,status='detection_error',reason=row.get('error','檢測未完成'),
                                   suggestions=None,elapsed_seconds=None,score_attempted=None,score_completed=None,score_failed=None))
                continue
            frozen=row.get('a1_trial_source')
            if not isinstance(frozen,dict) or frozen.get('status')!='ready':
                reason=frozen.get('reason','此批次沒有固定的試用來源；舊批次不可補猜') if isinstance(frozen,dict) else '此批次沒有固定的試用來源；舊批次不可補猜'
                photos.append(dict(id=run_id,file=row['file'],status='source_unavailable',reason=reason,
                                   suggestions=None,elapsed_seconds=None,score_attempted=None,score_completed=None,score_failed=None))
                source_rows.append(dict(id=run_id,source=frozen));continue
            run=contained(directory,'runs/'+run_id)
            files=frozen['files']
            for filename in ('result.json','reference.png','aligned.png',frozen['input_file']):
                if filename not in files:raise ValueError('試用來源清單缺件')
            for filename,expected in files.items():
                if Path(filename).name!=filename or digest(contained(run,filename))!=expected:
                    raise Conflict('來源SHA已變更，停止此批次人工記錄：'+run_id+'/'+filename)
            if files[frozen['input_file']]!=row['source_sha256']:
                raise Conflict('來源照片SHA與批次不符')
            result=read(run/'result.json');advice=result.get('entry_review_suggestions',{})
            status=advice.get('status','unknown')
            if status not in ('disabled','completed','unavailable'):status='unknown'
            suggested=advice.get('suggested_candidate_ids',[])
            if not isinstance(suggested,list) or len(set(suggested))!=len(suggested):
                raise ValueError('建議候選清單無效')
            if status!='completed' and suggested:raise ValueError('未完成建議不得人工確認')
            seconds=advice.get('elapsed_seconds')
            seconds=seconds if type(seconds) in (int,float) and math.isfinite(seconds) and seconds>=0 else None
            counts={key:advice.get(key) if type(advice.get(key)) is int and advice[key]>=0 else None
                    for key in ('score_attempted','score_completed','score_failed')}
            photo=dict(id=run_id,file=row['file'],status=status,reason=advice.get('reason'),
                       suggestions=len(suggested) if status!='unknown' else None,elapsed_seconds=seconds,
                       timing_scope=advice.get('timing_scope'),**counts)
            photos.append(photo);source_rows.append(dict(id=run_id,source=frozen))
            if not suggested:continue
            if advice.get('evidence_file')!=EVIDENCE or files.get(EVIDENCE)!=advice.get('evidence_sha256'):
                raise Conflict('建議證據未固定或SHA不符')
            evidence=read(run/EVIDENCE)
            if (evidence.get('status')!='completed' or evidence.get('suggested_candidate_ids')!=suggested
                    or evidence.get('reference_sha256')!=files['reference.png']
                    or evidence.get('aligned_sha256')!=files['aligned.png']):
                raise Conflict('建議證據與結果／圖片不符')
            evidence_rows=[r for r in evidence['rows'] if r.get('suggested') is True]
            if len(evidence_rows)!=len(suggested) or {r['candidate_id'] for r in evidence_rows}!=set(suggested):
                raise ValueError('建議證據候選覆蓋不符')
            for item in evidence_rows:
                index=item['source_index']
                if type(index) is not int or not 0<=index<len(result['filtered_candidates']):
                    raise ValueError('建議來源索引無效')
                candidate=result['filtered_candidates'][index]
                box=[candidate[k] for k in ('x','y','w','h')]
                if (type(candidate['id']) is not int or item['candidate_id']!=candidate['id']
                        or item['original_box']!=box or item.get('evaluated') is not True):
                    raise Conflict('建議候選ID或原框不符')
                key=run_id+':'+str(candidate['id'])
                binding=dict(batch_id=token,run_id=run_id,candidate_id=candidate['id'],source_index=index,
                    original_box=box,result_sha256=files['result.json'],evidence_sha256=files[EVIDENCE],
                    reference_sha256=files['reference.png'],target_sha256=files['aligned.png'],
                    source_sha256=row['source_sha256'])
                if key in bindings:raise ValueError('建議鍵重複')
                bindings[key]=binding
                candidates.append(dict(key=key,binding=binding,file=row['file'],box=box,
                    image_size=frozen['image_size'],decision='unreviewed',notes='',
                    reference_url=f'/5r/batches/{token}/runs/{run_id}/reference.png',
                    target_url=f'/5r/batches/{token}/runs/{run_id}/aligned.png'))
        source_id=identity(dict(batch_id=token,machine=job['machine'],rows=source_rows,job_sha256=digest(directory/'job.json')))
        path=contained(directory,SIDECAR)
        record=read(path) if path.exists() else dict(schema=1,batch_id=token,source_id=source_id,revision=0,history=[])
        if record.get('schema')!=1 or record.get('batch_id')!=token or record.get('source_id')!=source_id:
            raise Conflict('人工記錄所綁來源已變更')
        if type(record.get('revision')) is not int or record['revision']!=len(record.get('history',[])):
            raise Conflict('人工記錄版本不完整')
        current={};previous_hash=None
        for number,event in enumerate(record['history'],1):
            payload={k:v for k,v in event.items() if k!='sha256'}
            if (event.get('revision')!=number or event.get('previous_sha256')!=previous_hash
                    or event.get('sha256')!=identity(payload) or event.get('key') not in bindings
                    or event.get('binding')!=bindings.get(event.get('key'))
                    or event.get('decision') not in DECISIONS or not isinstance(event.get('notes'),str)):
                raise Conflict('人工修訂紀錄不完整或來源不符')
            previous_hash=event['sha256'];current[event['key']]=event
        for candidate in candidates:
            if candidate['key'] in current:
                event=current[candidate['key']]
                candidate.update(decision=event['decision'],notes=event['notes'],last_revision=event['revision'])
        states=Counter(c['decision'] for c in candidates);statuses=Counter(p['status'] for p in photos)
        known=[p['elapsed_seconds'] for p in photos if p['elapsed_seconds'] is not None]
        stats=dict(total_photos=len(job['rows']),suggestion_photos=sum((p['suggestions'] or 0)>0 for p in photos),
            suggestion_count_unknown_photos=sum(p['suggestions'] is None for p in photos),
            suggested_candidates=len(candidates),reviewed=sum(states[s] for s in ('correct','false_positive','uncertain')),
            **{s:states[s] for s in DECISIONS},statuses={s:statuses[s] for s in ('disabled','completed','unavailable','unknown','detection_error','source_unavailable')},
            elapsed_known_photos=len(known),elapsed_unknown_photos=len(photos)-len(known),
            elapsed_seconds=sum(known) if known else None,
            elapsed_mean_seconds=sum(known)/len(known) if known else None,
            reasons=[dict(id=p['id'],status=p['status'],reason=p['reason']) for p in photos if p.get('reason')])
        for key in ('score_attempted','score_completed','score_failed'):
            values=[p[key] for p in photos if p[key] is not None]
            stats[key]=sum(values) if values else None
            stats[key+'_unknown_photos']=len(photos)-len(values)
        view=dict(status='ready',batch_id=token,source_id=source_id,revision=record['revision'],machine=job['machine']['name'],
            stats=stats,per_machine={job['machine']['name']:stats},photos=photos,candidates=candidates,
            history=record['history'],formal_results_changed=False)
        return view,record,path,bindings

    def load(self,token):
        with self.lock:return self._load(token)[0]

    def submit(self,token,body):
        if not isinstance(body,dict) or set(body)!={'key','decision','notes','expected_revision','source_id'}:
            raise ValueError('請提供候選、狀態、備註與目前版本')
        if (body['decision'] not in DECISIONS or not isinstance(body['key'],str)
                or not isinstance(body['notes'],str) or len(body['notes'])>2000
                or type(body['expected_revision']) is not int or body['expected_revision']<0):
            raise ValueError('人工記錄格式無效')
        with self.lock:
            view,record,path,bindings=self._load(token)
            if body['source_id']!=view['source_id'] or body['expected_revision']!=record['revision']:
                raise Conflict('資料或修訂版本已更新，請重新載入後再確認')
            if body['key'] not in bindings:raise ValueError('此候選不在本批次可審建議中')
            event=dict(revision=record['revision']+1,key=body['key'],binding=bindings[body['key']],
                decision=body['decision'],notes=body['notes'],updated_at=datetime.now(timezone.utc).isoformat(),
                previous_sha256=record['history'][-1]['sha256'] if record['history'] else None)
            event['sha256']=identity(event)
            record['history'].append(event);record['revision']+=1
            atomic_save(path,record)
            return self._load(token)[0]


def register_routes(app,root,lock):
    from flask import jsonify,request
    from urllib.parse import urlsplit
    store=TrialStore(root,lock)
    def local_request():
        if request.remote_addr not in ('127.0.0.1','::1') or urlsplit(request.host_url).hostname not in ('localhost','127.0.0.1','::1'):
            return False
        origin=request.headers.get('Origin')
        return origin is None or origin==request.host_url.rstrip('/')
    @app.route('/api/5r/batches/<token>/a1-trial',methods=['GET','POST'])
    def a1_trial_api(token):
        if not local_request():return jsonify(status='unavailable',error='僅限本機同源人工複核'),403
        try:
            data=store.load(token) if request.method=='GET' else store.submit(token,request.get_json(silent=True))
            return jsonify(data)
        except Conflict as error:return jsonify(status='unavailable',error=str(error)),409
        except (ValueError,TypeError,KeyError,IndexError) as error:return jsonify(status='unavailable',error=str(error)),400
        except OSError as error:return jsonify(status='unavailable',error='本機記錄讀寫失敗，未回報儲存成功：'+str(error)),503


def report_body(token):
    token=token if isinstance(token,str) and re.fullmatch('[a-f0-9]{32}',token) else ''
    return '''<h1>A1新批次人工確認與試用統計</h1><p><a href="index.html">返回正式完整結果</a></p>
<p>只記錄本機建議的人工判斷，不新增警報、不改分類或人工真值。不確定與未確認分開；候選數不是螺絲數，沒有估算漏檢率。</p>
<p>A1耗時只含附加建議步驟（驗證、取圖、評分、證據讀寫），不含原檢測或人工審查。舊結果沒有時間就顯示未知。</p>
<button id="reload">重新載入</button><p id="status" role="status">請由原本的本機服務開啟此報告。</p><section id="stats"></section><div id="cases"></div><details><summary>修訂紀錄</summary><pre id="history"></pre></details>
<script>
const token=TOKEN,api='/api/5r/batches/'+token+'/a1-trial';
const labels={unreviewed:'未確認',correct:'正確',false_positive:'誤報',uncertain:'不確定'};
const node=(tag,text)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;return n;};
async function call(method,body){const r=await fetch(api,{method,headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});const d=await r.json();if(!r.ok)throw new Error(d.error||'無法讀寫');return d;}
function image(c,url,label){const figure=node('figure'),ns='http://www.w3.org/2000/svg';figure.append(node('figcaption',label));const svg=document.createElementNS(ns,'svg');const [x,y,w,h]=c.box;svg.setAttribute('viewBox',[x-24,y-24,w+48,h+48].join(' '));svg.style.width='100%';const im=document.createElementNS(ns,'image');im.setAttribute('href',url);im.setAttribute('width',c.image_size[0]);im.setAttribute('height',c.image_size[1]);svg.append(im);const rect=document.createElementNS(ns,'rect');for(const [k,v] of Object.entries({x,y,width:w,height:h,fill:'none',stroke:'red','stroke-width':.7}))rect.setAttribute(k,v);svg.append(rect);figure.append(svg);return figure;}
function render(d){const s=d.stats;document.getElementById('status').textContent='已載入本機紀錄；版本 '+d.revision+'。正式結果未改。';const stat=document.getElementById('stats');stat.replaceChildren(node('h2',d.machine+'：本批次'),node('p','總照片 '+s.total_photos+'；建議照片 '+s.suggestion_photos+'；已知建議候選 '+s.suggested_candidates+'；建議量未知 '+s.suggestion_count_unknown_photos+' 張；已審 '+s.reviewed+'；未確認 '+s.unreviewed+'；正確 '+s.correct+'；誤報 '+s.false_positive+'；不確定 '+s.uncertain),node('p','A1附加耗時 '+(s.elapsed_seconds===null?'未知':s.elapsed_seconds.toFixed(3)+' 秒')+'；已知 '+s.elapsed_known_photos+' 張／未知 '+s.elapsed_unknown_photos+' 張'),node('pre',JSON.stringify({各狀態:s.statuses,不可用原因:s.reasons},null,2)));const list=document.getElementById('cases');list.replaceChildren();for(const c of d.candidates){const card=node('article');card.append(node('h2',c.file+' #'+c.binding.candidate_id),node('p','新增人工複核建議；正式仍排除，未升警報。'));const pair=node('div');pair.className='pair';pair.append(image(c,c.reference_url,'參照圖'),image(c,c.target_url,'待測圖'));card.append(pair);const select=node('select');for(const [value,label] of Object.entries(labels)){const option=node('option',label);option.value=value;select.append(option);}select.value=c.decision;const notes=node('textarea');notes.value=c.notes;notes.maxLength=2000;notes.placeholder='備註（選填）';const save=node('button','儲存人工判斷'),message=node('p');save.onclick=async()=>{save.disabled=true;message.textContent='儲存中';document.getElementById('status').textContent='本次正在儲存；畫面資料為上次已載入版本 '+d.revision+'。';try{const next=await call('POST',{key:c.key,decision:select.value,notes:notes.value,expected_revision:d.revision,source_id:d.source_id});render(next);document.getElementById('status').textContent='已儲存；版本 '+next.revision+'。正式結果未改。';}catch(error){message.textContent='未儲存成功：'+error.message;document.getElementById('status').textContent='本次未儲存成功：'+error.message+'；畫面資料仍為上次已載入版本 '+d.revision+'，尚未包含本次修改。';}finally{save.disabled=false;}};card.append(select,notes,save,message);list.append(card);}if(!d.candidates.length)list.append(node('p','此批次沒有可確認的A1建議。請同時查看停用／不可用狀態，不把沒有建議當作零漏檢。'));document.getElementById('history').textContent=JSON.stringify(d.history,null,2);}
async function load(){try{if(!token)throw new Error('此頁缺少新批次識別，請由服務的新批次報告開啟');render(await call('GET'));}catch(error){document.getElementById('status').textContent='目前不可用：'+error.message;document.getElementById('stats').replaceChildren();document.getElementById('cases').replaceChildren();document.getElementById('history').textContent='';}}
document.getElementById('reload').onclick=load;load();
</script>'''.replace('TOKEN',json.dumps(token))
