"""端到端实测：覆盖（环形回绕）、1 KiB 上限、漏号区间、翻页、
追加失败保留窗口、磁盘预算、kill -9 中断恢复、写入中崩溃、元数据损坏重建。

用法: /tmp/venv/bin/python tests/test_e2e.py
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error

APP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
PY = sys.executable
BUDGET = 112 * 1024

_passed = 0


def check(cond, msg):
    global _passed
    if not cond:
        raise AssertionError(msg)
    _passed += 1
    print("  ok -", msg)


class Server:
    _port = 8870

    def __init__(self, data_dir):
        Server._port += 1
        self.port = Server._port
        self.data_dir = data_dir
        self.log = tempfile.NamedTemporaryFile(delete=False, suffix=".log")
        env = dict(os.environ, DATA_DIR=data_dir)
        self.proc = subprocess.Popen(
            [PY, "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
             "--port", str(self.port), "--workers", "1"],
            cwd=APP_DIR, env=env, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                self.get("/healthz")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("server did not start, log:\n" +
                               open(self.log.name).read())

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path):
        with urllib.request.urlopen(self.url(path), timeout=5) as r:
            return json.loads(r.read())

    def post(self, device, summary):
        body = json.dumps({"device": device, "summary": summary}).encode()
        req = urllib.request.Request(self.url("/faults"), data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def kill9(self):
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait()

    def stop(self):
        self.proc.terminate()
        self.proc.wait()


def page(srv, after, limit=64):
    return srv.get(f"/faults?after={after}&limit={limit}")


def t_basic():
    print("[1] 基本录入与连续编号")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        for i in range(1, 4):
            st, j = srv.post(f"SW-{i}", f"端口{i} down")
            check(st == 200 and j["seq"] == i, f"第{i}条序号={i}")
        p = page(srv, 0)
        check(p["window"] == [1, 3], "窗口=[1,3]")
        check(p["missed"] == [], "无漏号")
        check([e["seq"] for e in p["entries"]] == [1, 2, 3], "续读返回1..3")
        check(p["entries"][1]["device"] == "SW-2" and "端口2" in p["entries"][1]["summary"],
              "内容可完整读回")
        check(p["next_after"] == 3, "next_after=3")
        check(page(srv, 3)["entries"] == [], "读到末尾后返回空页")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_size_limit():
    print("[2] 1 KiB 上限与空值校验")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        # 精确构造：device 1B + summary 1023B = 1024B
        st, j = srv.post("D", "x" * 1023)
        check(st == 200, "合计正好1024字节可录入")
        st, j = srv.post("D", "x" * 1024)
        check(st == 422, "合计1025字节被拒")
        st, j = srv.post("界" * 300, "y" * 124)    # 900+124=1024
        check(st == 200, "多字节字符按UTF-8字节计：900+124=1024可录入")
        st, j = srv.post("界" * 300, "y" * 125)    # 1025
        check(st == 422, "多字节：900+125=1025被拒")
        st, j = srv.post("", "abc")
        check(st == 422, "空设备号被拒")
        st, j = srv.post("SW-1", "")
        check(st == 422, "空摘要被拒")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_window_and_missed():
    print("[3] 64 条窗口、覆盖漏号区间、翻页")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        posted = {}
        for i in range(1, 101):
            st, j = srv.post(f"SW-{i % 7}", f"故障{i}")
            assert st == 200
            posted[j["seq"]] = (f"SW-{i % 7}", f"故障{i}")
        p = page(srv, 0)
        check(p["window"] == [37, 100], "写100条后窗口=[37,100]")
        check(p["missed"] == [[1, 36]], "after=0 漏号区间=[1,36]")
        seqs = [e["seq"] for e in p["entries"]]
        check(seqs == list(range(37, 101)), "窗口内37..100连续可读")
        check(all((e["device"], e["summary"]) == posted[e["seq"]] for e in p["entries"]),
              "回绕后内容仍逐条正确")
        p = page(srv, 10)
        check(p["missed"] == [[11, 36]], "after=10 漏号=[11,36]")
        check(p["entries"][0]["seq"] == 37, "after=10 首条=37")
        p = page(srv, 36)
        check(p["missed"] == [], "after=36 无漏号")
        check(p["entries"][0]["seq"] == 37, "after=36 首条=37")
        check(page(srv, 100)["entries"] == [], "after=100 空页")
        # 翻页：同一窗口下逐页取完
        got, after = [], 0
        while True:
            p = page(srv, after, limit=10)
            if not p["entries"]:
                break
            got += [e["seq"] for e in p["entries"]]
            after = p["next_after"]
        check(got == list(range(37, 101)), "每页10条翻页可连续取完整个窗口")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_failed_append_keeps_window():
    print("[4] 追加失败保留原窗口")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        for i in range(1, 6):
            srv.post(f"SW-{i}", f"故障{i}")
        before = page(srv, 0)
        srv.post("D", "x" * 2000)   # 超限
        srv.post("", "y")           # 空设备号
        after = page(srv, 0)
        check(after["window"] == before["window"] == [1, 5], "非法追加后窗口不变")
        check([e["seq"] for e in after["entries"]] == [1, 2, 3, 4, 5],
              "非法追加后记录不变")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_disk_budget():
    print("[5] 磁盘占用预算 112 KiB")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        big = "x" * 500
        for i in range(1, 201):     # 充分回绕，文件应仍封顶
            srv.post(f"SW-{i}", big)
        st = srv.get("/stats")
        check(st["total_bytes"] <= BUDGET,
              f"文件字节合计 {st['total_bytes']} ≤ {BUDGET}")
        check(st["total_disk_bytes"] <= BUDGET,
              f"磁盘块合计 {st['total_disk_bytes']} ≤ {BUDGET}")
        check(st["within_budget"] is True, "within_budget=true")
        check(st["files"]["faults.dat"]["bytes"] == 65 * (16 + 1040),
              "数据文件恒为 65 槽×1056B=68640B")
        check(st["window"] == [137, 200], "写200条后窗口=[137,200]")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_crash_after_commit():
    print("[6] kill -9 后已确认追加不丢失")
    d = tempfile.mkdtemp()
    srv = Server(d)
    posted = {}
    for i in range(1, 81):
        st, j = srv.post("SW-9", f"故障{i}")
        posted[j["seq"]] = f"故障{i}"
    srv.kill9()
    srv = Server(d)   # 同一数据目录重启
    try:
        p = page(srv, 0)
        check(p["window"] == [17, 80], "重启后窗口=[17,80]（最近64条）")
        check(all(e["summary"] == posted[e["seq"]] for e in p["entries"]),
              "重启后已确认记录逐条可读且内容一致")
        st, j = srv.post("SW-9", "故障81")
        check(st == 200 and j["seq"] == 81, "重启后编号续接=81")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_crash_during_writes():
    print("[7] 写入进行中 kill -9：恢复出完整窗口，已确认不丢")
    d = tempfile.mkdtemp()
    srv = Server(d)
    acked = {}
    stop_flag = threading.Event()

    def writer():
        i = 0
        while not stop_flag.is_set():
            i += 1
            try:
                st, j = srv.post("SW-CR", f"并发故障{i}")
                if st == 200:
                    acked[j["seq"]] = f"并发故障{i}"
            except Exception:
                break

    t = threading.Thread(target=writer)
    t.start()
    time.sleep(0.4)
    srv.kill9()
    t.join()
    stop_flag.set()
    check(len(acked) > 0, f"崩溃前已确认 {len(acked)} 条")
    srv = Server(d)
    try:
        p = page(srv, 0)
        lo, hi = p["window"]
        seqs = [e["seq"] for e in p["entries"]]
        check(seqs == list(range(lo, hi + 1)), "恢复后窗口内序号连续")
        check(not any(e.get("corrupt") for e in p["entries"]), "恢复后无损坏记录")
        check(hi >= max(acked), "恢复后 hi ≥ 最大已确认序号")
        for s, summ in acked.items():
            if s >= lo:
                e = p["entries"][s - lo]
                check(e["summary"] == summ, f"已确认序号{s}内容未丢")
        st, j = srv.post("SW-CR", "恢复后第一条")
        check(j["seq"] == hi + 1, "恢复后编号续接")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_meta_corruption_rebuild():
    print("[8] 元数据损坏时从槽位重建窗口")
    d = tempfile.mkdtemp()
    srv = Server(d)
    for i in range(1, 11):
        srv.post("SW-M", f"故障{i}")
    srv.stop()
    with open(os.path.join(d, "meta.dat"), "wb") as f:
        f.write(b"\xff" * 14)   # 毁掉元数据
    srv = Server(d)
    try:
        p = page(srv, 0)
        check(p["window"] == [1, 10], "重建后窗口=[1,10]")
        check([e["summary"] for e in p["entries"]] == [f"故障{i}" for i in range(1, 11)],
              "重建后10条内容完整")
        st, j = srv.post("SW-M", "故障11")
        check(j["seq"] == 11, "重建后编号续接=11")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    for fn in (t_basic, t_size_limit, t_window_and_missed,
               t_failed_append_keeps_window, t_disk_budget,
               t_crash_after_commit, t_crash_during_writes,
               t_meta_corruption_rebuild):
        fn()
    print(f"\n全部通过：{_passed} 项检查")
