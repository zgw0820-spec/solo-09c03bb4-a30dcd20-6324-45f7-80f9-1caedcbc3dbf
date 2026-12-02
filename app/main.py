"""交换机故障本地留存网页（单进程）。

网关与中心失联期间，值班员用本页录入设备号+故障摘要（合计 ≤ 1 KiB），
日志从 1 连续编号，仅开放最近 64 条续读；翻页时填最后读到的序号，
响应按同一窗口返回记录并标出因覆盖漏掉的序号区间。

槽损坏且来不及换卷时，值班员在续读页看到损坏记录的物理槽号，
凭 (序号, 槽号) 调用 POST /isolate 隔离该槽（每卷限一个）；
隔离与窗口状态在同一个原子元数据提交中生效，重启后保持。
"""

import os

from fastapi import FastAPI, Body
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from logstore import LogStore, MAX_FIELD_BYTES, WINDOW, IsolationRejected

DATA_DIR = os.environ.get("DATA_DIR", "./data")

store = LogStore(DATA_DIR)
app = FastAPI(title="交换机故障本地留存")


class FaultIn(BaseModel):
    device: str
    summary: str


@app.post("/faults")
def add_fault(f: FaultIn):
    device = f.device.strip()
    summary = f.summary.strip()
    if not device or not summary:
        return JSONResponse(status_code=422,
                            content={"error": "设备号和故障摘要都不能为空"})
    n = len(device.encode("utf-8")) + len(summary.encode("utf-8"))
    if n > MAX_FIELD_BYTES:
        return JSONResponse(status_code=422,
                            content={"error": f"设备号+故障摘要合计 {n} 字节，"
                                              f"超过 1 KiB（{MAX_FIELD_BYTES} 字节）上限"})
    try:
        seq = store.append(device, summary)
    except (OSError, ValueError) as e:
        # 追加失败：元数据未提交，原窗口保持不变
        return JSONResponse(status_code=500,
                            content={"error": "追加失败，原窗口未变", "detail": str(e)})
    return {"seq": seq}


@app.get("/faults")
def read_faults(after: int = 0, limit: int = 16):
    return store.read_page(after, limit)


def _pick_int(payload: dict, keys):
    """按候选键名取整数；键名大小写不敏感。返回 (value, matched_key)。"""
    low = {str(k).lower(): v for k, v in payload.items()}
    for k in keys:
        v = low.get(k.lower())
        if v is not None:
            if isinstance(v, bool) or not isinstance(v, int):
                return None, k
            return v, k
    return None, None


def _isolate_handler(payload: dict):
    """凭序号 + 物理槽号提交单槽隔离。兼容多种字段命名与大小写。"""
    if not isinstance(payload, dict):
        return JSONResponse(status_code=422,
                            content={"error": "请求体必须是 JSON 对象，含 seq 与 slot"})
    seq, sk = _pick_int(payload, ("seq", "sequence", "sequenceno", "seq_no",
                                  "seqno", "record_seq", "recordseq", "index"))
    slot, slk = _pick_int(payload, ("slot", "slot_no", "slotno", "slot_index",
                                    "slotindex", "physical_slot", "physicalslot",
                                    "phys_slot", "physslot", "slotid", "slot_id"))
    if seq is None or slot is None or sk is None or slk is None:
        return JSONResponse(
            status_code=422,
            content={"error": "需要整数参数 seq（记录序号）与 slot（物理槽号）"})
    try:
        result = store.isolate(seq, slot)
    except IsolationRejected as e:
        # 拒绝隔离：窗口与隔离状态均保持原样
        return JSONResponse(status_code=e.status,
                            content={"error": e.message, "reason": e.reason})
    return result


@app.post("/isolate")
@app.post("/faults/isolate")
@app.post("/isolation")
def isolate_slot(payload: dict = Body(...)):
    return _isolate_handler(payload)


@app.get("/isolation")
def get_isolation():
    return store.isolation_state()


@app.get("/stats")
def stats():
    return store.stats()


@app.get("/healthz")
def healthz():
    return {"ok": True}


INDEX_HTML = """<!doctype html>
<html lang=zh><meta charset=utf-8><title>交换机故障本地留存</title>
<style>
body{font-family:system-ui,sans-serif;max-width:1000px;margin:1em auto;padding:0 1em}
input,textarea{width:100%;box-sizing:border-box;margin:.2em 0}
input.num{width:8em}
table{border-collapse:collapse;width:100%;margin-top:.5em}
td,th{border:1px solid #ccc;padding:4px 8px;text-align:left;font-size:14px;vertical-align:top}
.miss{color:#b00020;font-weight:bold;margin:.3em 0}
.warn{color:#9a6200;font-weight:bold;margin:.3em 0}
.ok{color:#080}
button{padding:.3em 1em;margin:.1em}
button.small{padding:.1em .5em;font-size:12px}
.isobox{background:#fff8e6;border:1px solid #e0a800;border-radius:6px;padding:.6em 1em;margin:.8em 0}
.iso-status{font-size:14px;margin:.3em 0}
.badge{display:inline-block;padding:0 .4em;border-radius:4px;font-size:12px;color:#fff}
.badge.bad{background:#b00020}
.badge.iso{background:#9a6200}
.muted{color:#666;font-size:13px}
</style>
<h1>交换机故障本地留存（网关离线可用）</h1>

<h2>录入故障</h2>
<label>设备号 <input id=d maxlength=120 placeholder="如 SW-3F-07"></label>
<label>故障摘要 <textarea id=s rows=3 placeholder="故障现象简述"></textarea></label>
<div><span id=cnt>0</span>/1024 字节（设备号+摘要合计）
<button onclick=add()>提交</button> <span id=msg></span></div>

<h2>续读日志（仅最近 """ + str(WINDOW) + """ 个序号可续读）</h2>
最后读到的序号 <input id=a class=num type=number value=0 min=0>
每页 <input id=l class=num type=number value=16 min=1 max=64 style="width:5em">
<button onclick=page()>读取</button>
<button onclick="a.value=next;page()">下一页 →</button>
<div id=win class=muted></div>
<div id=isoStatus class="iso-status"></div>
<div id=badmiss class=warn></div>
<div id=missed class=miss></div>
<table><thead><tr>
<th>序号</th><th>物理槽</th><th>时间</th><th>设备号</th><th>故障摘要</th><th>隔离</th>
</tr></thead><tbody id=tb></tbody></table>

<div class=isobox>
<h2 style="margin:.2em 0">坏槽隔离（每卷限一个物理槽）</h2>
<div class=muted>日志槽损坏又来不及换卷时：在上方续读表找到带 <span class="badge bad">损坏</span>
标记的记录，记下其<b>序号</b>与<b>物理槽号</b>（或点该行“隔离此槽”自动填入），在此提交。
提交时引擎会复核：记录仍在最近 64 序号窗口内、槽号与序号映射一致、且记录确实读不出来；
任一不满足都会拒绝且不改变原窗口。隔离生效后新日志序号连续编号、写入跳过坏槽，重启后状态保留。</div>
<p>序号 <input id=iseq class=num type=number min=1 placeholder="如 60">
物理槽号 <input id=islot class=num type=number min=0 max=64 placeholder="如 59">
<button onclick=doIsolate()>提交隔离</button> <span id=imsg></span></p>
<div id=isoCur class=iso-status></div>
</div>

<script>
const enc = new TextEncoder();
let next = 0;
const $ = id => document.getElementById(id);
function cnt(){ $('cnt').textContent = enc.encode(d.value).length + enc.encode(s.value).length; }
d.oninput = s.oninput = cnt;

async function add(){
  msg.textContent = '';
  const r = await fetch('/faults', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({device:d.value, summary:s.value})});
  const j = await r.json();
  if(r.ok){ msg.className='ok'; msg.textContent='已记录，序号 '+j.seq; s.value=''; cnt(); page(); }
  else { msg.className='miss'; msg.textContent=j.error||('错误 '+r.status); }
}

function rangeText(rs){ return rs.map(m=>m[0]+'–'+m[1]).join('，'); }

async function page(){
  const r = await fetch('/faults?after='+encodeURIComponent(a.value)+'&limit='+encodeURIComponent(l.value));
  const j = await r.json();
  next = j.next_after;
  win.textContent = '当前窗口：['+j.window[0]+', '+j.window[1]+']　本页 '+j.entries.length+' 条';
  missed.textContent = j.missed.length
    ? '覆盖漏号（已滚出最近 64 序号、无法补读）：'+rangeText(j.missed) : '';
  badmiss.textContent = (j.bad_missing && j.bad_missing.length)
    ? '坏槽缺号（已隔离坏槽对应的窗口内序号）：'+rangeText(j.bad_missing)+
      (j.isolated ? '（物理槽 #'+j.isolated.slot+'，序号 '+j.isolated.seq+'）' : '') : '';
  isoStatus.innerHTML = j.isolated
    ? '本卷已隔离：<span class="badge iso">槽 #'+j.isolated.slot+'</span> 对应序号 '+
      j.isolated.seq+'（隔离生效点 epoch='+j.isolated.epoch+'）；新日志写入已跳过该槽，每卷限一个槽。'
    : '本卷尚未隔离坏槽。';
  tb.innerHTML = j.entries.map(e=>{
    const corrupt = !!e.corrupt;
    const slotCell = '#'+e.slot + (corrupt?' <span class="badge bad">损坏</span>':'');
    const timeCell = corrupt ? '(记录校验失败)' : new Date(e.ts*1000).toLocaleString();
    const act = corrupt
      ? '<button class="small" onclick="fillIso('+e.seq+','+e.slot+')">隔离此槽</button>'
      : '<span class=muted>—</span>';
    return '<tr'+(corrupt?' style="background:#fff0f0"':'')+'><td>'+e.seq+'</td><td>'+slotCell+
      '</td><td>'+timeCell+'</td><td>'+esc(e.device||'')+'</td><td>'+esc(e.summary||'')+
      '</td><td>'+act+'</td></tr>';
  }).join('');
}

function fillIso(seq, slot){
  iseq.value = seq; islot.value = slot;
  imsg.textContent = '已填入序号 '+seq+'、槽号 #'+slot+'，确认后点“提交隔离”。';
  imsg.className = 'muted';
  iseq.focus();
}

async function doIsolate(){
  imsg.textContent='';
  const seq = Number(iseq.value), slot = Number(islot.value);
  if(!Number.isInteger(seq) || !Number.isInteger(slot)){
    imsg.className='miss'; imsg.textContent='请填写整数序号与物理槽号'; return;
  }
  const r = await fetch('/isolate', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({seq:seq, slot:slot})});
  const j = await r.json();
  if(r.ok){
    imsg.className='ok';
    imsg.textContent = (j.already?'该隔离此前已确认（幂等）':'隔离已生效')+
      '：序号 '+j.seq+' ↔ 物理槽 #'+j.slot+'。新日志将跳过该槽连续编号。';
    page(); refreshIso();
  } else {
    imsg.className='miss';
    imsg.textContent = '隔离被拒绝（'+(j.reason||r.status)+'）：'+(j.error||('错误 '+r.status))+
      '；原窗口与隔离状态未变。';
  }
}

async function refreshIso(){
  try{
    const r = await fetch('/isolation'); const j = await r.json();
    isoCur.innerHTML = j.isolated
      ? '当前隔离状态：物理槽 <b>#'+j.isolated.slot+'</b>（坏槽缺号序号 '+j.isolated.seq+
        '），窗口 ['+j.window[0]+', '+j.window[1]+']，下一序号 '+j.next_seq+'。'
      : '当前隔离状态：无（窗口 ['+j.window[0]+', '+j.window[1]+']，下一序号 '+j.next_seq+'）。';
  }catch(e){ isoCur.textContent=''; }
}

function esc(s){return s.replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
page();
refreshIso();
</script>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return INDEX_HTML
