"""交换机故障本地留存网页（单进程）。

网关与中心失联期间，值班员用本页录入设备号+故障摘要（合计 ≤ 1 KiB），
日志从 1 连续编号，仅开放最近 64 条续读；翻页时填最后读到的序号，
响应按同一窗口返回记录并标出因覆盖漏掉的序号区间。
"""

import os

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from logstore import LogStore, MAX_FIELD_BYTES, WINDOW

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


@app.get("/stats")
def stats():
    return store.stats()


@app.get("/healthz")
def healthz():
    return {"ok": True}


INDEX_HTML = """<!doctype html>
<html lang=zh><meta charset=utf-8><title>交换机故障本地留存</title>
<style>
body{font-family:system-ui,sans-serif;max-width:920px;margin:1em auto;padding:0 1em}
input,textarea{width:100%;box-sizing:border-box;margin:.2em 0}
table{border-collapse:collapse;width:100%;margin-top:.5em}
td,th{border:1px solid #ccc;padding:4px 8px;text-align:left;font-size:14px}
.miss{color:#b00020;font-weight:bold}
.ok{color:#080}
button{padding:.3em 1em}
.num{width:7em}
</style>
<h1>交换机故障本地留存（网关离线可用）</h1>

<h2>录入故障</h2>
<label>设备号 <input id=d maxlength=120 placeholder="如 SW-3F-07"></label>
<label>故障摘要 <textarea id=s rows=3 placeholder="故障现象简述"></textarea></label>
<div><span id=cnt>0</span>/1024 字节（设备号+摘要合计）
<button onclick=add()>提交</button> <span id=msg></span></div>

<h2>续读日志（仅最近 """ + str(WINDOW) + """ 条可续读）</h2>
最后读到的序号 <input id=a class=num type=number value=0 min=0>
每页 <input id=l class=num type=number value=16 min=1 max=64 style="width:5em">
<button onclick=page()>读取</button>
<button onclick="a.value=next;page()">下一页 →</button>
<div id=win></div>
<div id=missed class=miss></div>
<table><thead><tr><th>序号</th><th>时间</th><th>设备号</th><th>故障摘要</th></tr></thead>
<tbody id=tb></tbody></table>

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

async function page(){
  const r = await fetch('/faults?after='+encodeURIComponent(a.value)+'&limit='+encodeURIComponent(l.value));
  const j = await r.json();
  next = j.next_after;
  win.textContent = '当前窗口：['+j.window[0]+', '+j.window[1]+']　本页 '+j.entries.length+' 条';
  missed.textContent = j.missed.length
    ? '因覆盖漏掉的序号区间：'+j.missed.map(m=>m[0]+'–'+m[1]).join('，') : '';
  tb.innerHTML = j.entries.map(e=>'<tr><td>'+e.seq+'</td><td>'+
    (e.corrupt?'(损坏)':new Date(e.ts*1000).toLocaleString())+'</td><td>'+
    esc(e.device||'')+'</td><td>'+esc(e.summary||'')+'</td></tr>').join('');
}
function esc(s){return s.replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
page();
</script>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return INDEX_HTML
