"""端到端实测：覆盖（环形回绕）、1 KiB 上限、漏号区间、翻页、
追加失败保留窗口、磁盘预算、kill -9 中断恢复、写入中崩溃、元数据损坏重建，
以及坏槽隔离专项：过期/换槽/可读三拒绝、成功隔离与两类缺号标注、
隔离后 kill -9 重启续读、隔离后绕一整圈、隔离状态下元数据重建、
scripts/corrupt_slot.py 单槽损坏模拟工具。

用法: /tmp/venv/bin/python tests/test_e2e.py
"""
import json
import os
import re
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
sys.path.insert(0, os.path.abspath(APP_DIR))
import logstore  # noqa: E402  仅标准库依赖，供测试直接计算槽位/改写坏槽

PY = sys.executable
BUDGET = 112 * 1024

_passed = 0


def check(cond, msg):
    global _passed
    if not cond:
        raise AssertionError(msg)
    _passed += 1
    print("  ok -", msg)


def corrupt_slot_file(data_dir, seq, byte=0xCC, length=16):
    """把某序号映射槽的载荷头部改坏（CRC 必失败、记录头仍完好），返回物理槽号。"""
    state = logstore.read_meta_state(data_dir)
    slot = logstore.slot_for_seq(seq, state["iso_slot"], state["iso_epoch"])
    path = os.path.join(data_dir, logstore.DATA_FILE)
    off = slot * logstore.SLOT_SIZE + logstore._HEADER.size
    fd = os.open(path, os.O_RDWR)
    try:
        os.pwrite(fd, bytes([byte & 0xFF]) * length, off)
        os.fsync(fd)
    finally:
        os.close(fd)
    return slot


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

    def post_path(self, path, obj):
        body = json.dumps(obj).encode()
        req = urllib.request.Request(self.url(path), data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def get_text(self, path):
        with urllib.request.urlopen(self.url(path), timeout=5) as r:
            return r.status, r.read().decode("utf-8")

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


def t_isolation_rejections_and_marking():
    print("[9] 隔离提交三拒绝（过期/换槽/可读）+ 成功隔离 + 两类缺号分别标注")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        for i in range(1, 71):
            st, j = srv.post(f"SW-R{i % 5}", f"拒绝场景故障{i}")
            assert st == 200
        # 网页冒烟：续读页含槽号列与隔离面板
        st, html = srv.get_text("/")
        check(st == 200 and "坏槽隔离" in html and "物理槽" in html,
              "续读页 200 且含物理槽列与隔离面板")

        # --- 过期隔离：损坏序号10（槽9），再写 71..75 使其滚出窗口 ---
        slot10 = corrupt_slot_file(d, 10)
        check(slot10 == 9, f"序号10初始物理槽=#9（实际#{slot10}）")
        for i in range(71, 76):
            st, j = srv.post("SW-X", f"滚出{i}")
            assert st == 200 and j["seq"] == i
        p = page(srv, 0)
        check(p["window"] == [12, 75], "追加5条后窗口=[12,75]，序号10已滚出")
        st, j = srv.post_path("/isolate", {"seq": 10, "slot": slot10})
        check(st == 409 and j.get("reason") == "expired",
              f"过期隔离被拒 status={st} reason={j.get('reason')}")
        check(srv.get("/isolation")["isolated"] is None, "过期拒绝后无隔离状态")
        check(page(srv, 0)["window"] == [12, 75], "拒绝调用后原窗口保留")

        # --- 换槽/槽号不匹配：损坏窗口内序号40（槽39），故意提交槽40 ---
        slot40 = corrupt_slot_file(d, 40)
        check(slot40 == 39, f"序号40物理槽=#39（实际#{slot40}）")
        p = page(srv, 0, 64)
        e40 = next(e for e in p["entries"] if e["seq"] == 40)
        check(e40.get("corrupt") is True and e40["slot"] == 39,
              "续读页显示序号40损坏且物理槽号39")
        st, j = srv.post_path("/isolate", {"seq": 40, "slot": 40})
        check(st == 409 and j.get("reason") == "slot_changed",
              f"槽号不匹配被拒 status={st} reason={j.get('reason')}")
        check(srv.get("/isolation")["isolated"] is None, "换槽拒绝后仍无隔离")

        # --- 已可正常读取：健康序号50（槽49）---
        st, j = srv.post_path("/isolate", {"seq": 50, "slot": 49})
        check(st == 409 and j.get("reason") == "readable",
              f"可读记录隔离被拒 status={st} reason={j.get('reason')}")
        check(srv.get("/isolation")["isolated"] is None, "可读拒绝后仍无隔离")

        # --- 参数错误 ---
        st, _ = srv.post_path("/isolate", {"seq": 40})
        check(st == 422, "缺少 slot 参数返回 422")
        st, _ = srv.post_path("/isolate", {"seq": "x", "slot": 1})
        check(st == 422, "非整数参数返回 422")

        # --- 成功隔离序号60（槽59）；此时覆盖漏号 [1,11] 与坏槽缺号 [60] 同时存在 ---
        slot60 = corrupt_slot_file(d, 60)
        check(slot60 == 59, f"序号60物理槽=#59（实际#{slot60}）")
        p = page(srv, 0, 64)
        e60 = next(e for e in p["entries"] if e["seq"] == 60)
        check(e60.get("corrupt") is True and e60["slot"] == 59,
              "序号60损坏行带物理槽号59")
        st, j = srv.post_path("/isolate", {"seq": 60, "slot": 59})
        check(st == 200 and j.get("ok") is True and j["seq"] == 60 and j["slot"] == 59,
              f"正确序号+槽号隔离成功: {j}")
        iso = srv.get("/isolation")
        check(iso["isolated"] == {"seq": 60, "slot": 59, "epoch": 76},
              f"/isolation 状态正确: {iso['isolated']}")
        p = page(srv, 0, 64)
        check(p["window"] == [12, 75], "隔离不移动窗口，仍为[12,75]")
        check(p["missed"] == [[1, 11]], f"覆盖漏号=[[1,11]]: {p['missed']}")
        check(p["bad_missing"] == [[60, 60]], f"坏槽缺号=[[60,60]]: {p['bad_missing']}")
        check(p["isolated"] is not None and p["isolated"]["slot"] == 59,
              "分页响应携带 isolated 状态")
        e60 = next(e for e in p["entries"] if e["seq"] == 60)
        check(e60["corrupt"] is True and e60["slot"] == 59,
              "隔离后损坏行仍在且槽号稳定")
        # 本用例前面为“换槽”场景损坏过序号40但未隔离（拒绝后保持损坏），
        # 故窗口内损坏行恰为 {40（未隔离）, 60（已隔离）}，完好 62 条
        corrupt_seqs = sorted(e["seq"] for e in p["entries"] if e.get("corrupt"))
        check(corrupt_seqs == [40, 60], f"窗口内损坏序号恰为[40,60]: {corrupt_seqs}")
        good = [e for e in p["entries"] if not e.get("corrupt")]
        check(len(good) == 62, f"窗口内完好记录 62 条（实际 {len(good)}）")
        check(p["bad_missing"] == [[60, 60]],
              "bad_missing 只标已隔离的序号60，未隔离的损坏行不计入坏槽缺号")

        # --- 每卷限一个槽：再损坏序号55（槽54）并提交 -> already_isolated ---
        corrupt_slot_file(d, 55)
        st, j = srv.post_path("/isolate", {"seq": 55, "slot": 54})
        check(st == 409 and j.get("reason") == "already_isolated",
              f"第二个槽隔离被拒 status={st} reason={j.get('reason')}")
        iso = srv.get("/isolation")
        check(iso["isolated"]["slot"] == 59 and iso["isolated"]["seq"] == 60,
              "拒绝后原隔离状态不变（仍槽#59/序号60）")

        # --- 幂等重放与别名路由 ---
        st, j = srv.post_path("/isolate", {"seq": 60, "slot": 59})
        check(st == 200 and j.get("already") is True, "同一隔离请求重放幂等成功")
        st, j = srv.post_path("/faults/isolate", {"seq": 60, "slot": 59})
        check(st == 200 and j.get("already") is True, "POST /faults/isolate 别名可用")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_isolation_restart_full_circle():
    print("[10] 隔离后 kill -9 重启续读 + 隔离后绕一整圈 + 二次重启续读")
    d = tempfile.mkdtemp()
    srv = Server(d)
    posted = {}
    try:
        for i in range(1, 11):
            st, j = srv.post(f"SW-L{i}", f"生命周期故障{i}")
            assert st == 200 and j["seq"] == i
            posted[i] = f"生命周期故障{i}"
        b = corrupt_slot_file(d, 5)
        check(b == 4, f"损坏序号5 -> 物理槽#4（实际#{b}）")
        p = page(srv, 0)
        e5 = next(e for e in p["entries"] if e["seq"] == 5)
        check(e5.get("corrupt") and e5["slot"] == 4, "隔离前续读页可见损坏槽#4")
        st, j = srv.post_path("/isolate", {"seq": 5, "slot": 4})
        check(st == 200 and j["epoch"] == 11, f"隔离成功且 epoch=11: {j}")

        # 已确认隔离后立即 kill -9：窗口与隔离状态必须一起恢复到提交后
        srv.kill9()
        srv = Server(d)
        iso = srv.get("/isolation")
        check(iso["isolated"] == {"seq": 5, "slot": 4, "epoch": 11},
              f"kill -9 重启后隔离状态完整恢复: {iso['isolated']}")
        check(iso["window"] == [1, 10] and iso["next_seq"] == 11,
              "重启后窗口[1,10]、下一序号11（操作后状态）")
        p = page(srv, 0, 64)
        check(p["window"] == [1, 10] and p["bad_missing"] == [[5, 5]],
              "重启后续读仍把序号5标为坏槽缺号")
        e5 = next(e for e in p["entries"] if e["seq"] == 5)
        check(e5["corrupt"] is True and e5["slot"] == 4, "重启后损坏行与槽号仍在")
        for i in (1, 2, 3, 4, 6, 7, 8, 9, 10):
            e = next(e for e in p["entries"] if e["seq"] == i)
            check(not e.get("corrupt") and e["summary"] == posted[i],
                  f"重启后完好序号{i}内容一致")

        # 隔离后写 80 条（11..90），超过 64 个可用槽 -> 跳过坏槽绕一整圈
        for i in range(11, 91):
            st, j = srv.post(f"SW-C{i % 7}", f"绕圈故障{i}")
            check(st == 200 and j["seq"] == i, f"绕圈写入序号{i}连续分配")
            posted[i] = f"绕圈故障{i}"
        stats = srv.get("/stats")
        check(stats["within_budget"] is True
              and stats["total_disk_bytes"] <= BUDGET,
              f"绕圈后磁盘块合计 {stats['total_disk_bytes']}B ≤ 112KiB")
        check(stats["total_bytes"] <= BUDGET,
              f"绕圈后文件字节合计 {stats['total_bytes']}B ≤ 112KiB")
        check(stats["files"]["faults.dat"]["bytes"] == 65 * (16 + 1040),
              "数据文件恒为 65 槽×1056B=68640B")
        check(stats["isolated"] is not None and stats["isolated"]["slot"] == 4,
              "stats 持续携带隔离状态")
        with open(os.path.join(d, "faults.dat"), "rb") as f:
            f.seek(4 * logstore.SLOT_SIZE + logstore._HEADER.size)
            marker = f.read(16)
        check(marker == b"\xcc" * 16, "坏槽#4 的损坏字节保留至今、从未被写入")

        # 每页 10 条翻完整个窗口 [27,90]
        got, after, all_entries = [], 0, []
        while True:
            p = page(srv, after, limit=10)
            if not p["entries"]:
                break
            all_entries += p["entries"]
            got += [e["seq"] for e in p["entries"]]
            after = p["next_after"]
        check(got == list(range(27, 91)),
              f"绕圈后窗口=[27,90]连续64条（首{got[:3]} 尾{got[-3:]}）")
        check(all(not e.get("corrupt") for e in all_entries),
              "绕圈后窗口内 64 条全部可读、无损坏")
        check(all(e["slot"] != 4 for e in all_entries), "所有记录的物理槽都不是坏槽#4")
        check(all(e["slot"] == logstore.slot_for_seq(e["seq"], 4, 11)
                  for e in all_entries),
              "HTTP 返回槽号与“跳过坏槽”映射公式逐条一致")
        check(all(e["summary"] == posted[e["seq"]] for e in all_entries),
              "绕圈后 64 条内容与录入逐条一致")
        p0 = page(srv, 0, 64)
        check(p0["missed"] == [[1, 26]], f"覆盖漏号=[[1,26]]: {p0['missed']}")
        check(p0["bad_missing"] == [], "坏槽序号5已滚出最近64窗口，不再列坏槽缺号")

        # 再次 kill -9 重启：续读与编号续接
        srv.kill9()
        srv = Server(d)
        p = page(srv, 0, 64)
        check([e["seq"] for e in p["entries"]] == list(range(27, 91)),
              "二次重启后窗口[27,90]仍完整连续")
        check(all(not e.get("corrupt") for e in p["entries"]), "二次重启后无损坏")
        check(srv.get("/isolation")["isolated"]["slot"] == 4,
              "二次重启后隔离仍生效（已确认操作持久）")
        st, j = srv.post("SW-NEW", "重启后续读新条")
        check(st == 200 and j["seq"] == 91, f"重启后编号续接=91（实际 {j.get('seq')}）")
        p = page(srv, 90, 10)
        check([e["seq"] for e in p["entries"]] == [91], "after=90 读到新序号91")
        e91 = p["entries"][0]
        check(not e91.get("corrupt") and e91["summary"] == "重启后续读新条",
              "重启后新条内容正确")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_isolation_meta_rebuild():
    print("[11] 隔离状态下 meta.dat 损坏：扫描槽位重建窗口与隔离")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        for i in range(1, 21):
            st, _ = srv.post(f"SW-M{i}", f"重建故障{i}")
            assert st == 200
        slot8 = corrupt_slot_file(d, 8)
        check(slot8 == 7, f"序号8 -> 物理槽#7（实际#{slot8}）")
        st, j = srv.post_path("/isolate", {"seq": 8, "slot": 7})
        check(st == 200 and j["slot"] == 7, "隔离序号8/槽7成功")
        for i in range(21, 91):   # 70 条，强制跳槽映射绕环
            st, _ = srv.post(f"SW-M{i % 5}", f"重建绕圈{i}")
            assert st == 200
        srv.stop()
        with open(os.path.join(d, "meta.dat"), "wb") as f:
            f.write(b"\xff" * 32)   # 毁掉 v2 元数据
        srv = Server(d)
        try:
            iso = srv.get("/isolation")
            check(iso["isolated"] is not None
                  and iso["isolated"]["slot"] == 7
                  and iso["isolated"]["seq"] == 8,
                  f"元数据毁掉后从槽位重建出隔离状态: {iso['isolated']}")
            p = page(srv, 0, 64)
            check(p["window"] == [27, 90], f"重建后窗口=[27,90]: {p['window']}")
            check([e["seq"] for e in p["entries"]] == list(range(27, 91)),
                  "重建后窗口序号连续")
            check(all(not e.get("corrupt") for e in p["entries"]),
                  "重建后窗口内记录全部可读")
            st, j = srv.post("SW-RB", "重建后续接")
            check(st == 200 and j["seq"] == 91,
                  f"重建后编号续接=91（实际 {j.get('seq')}）")
        finally:
            srv.stop()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def t_corrupt_script():
    print("[12] scripts/corrupt_slot.py 命令行模拟单槽损坏并驱动隔离")
    d = tempfile.mkdtemp()
    srv = Server(d)
    try:
        for i in range(1, 13):
            st, _ = srv.post(f"SW-S{i}", f"脚本场景{i}")
            assert st == 200
        script = os.path.join(os.path.dirname(APP_DIR), "scripts",
                               "corrupt_slot.py")
        out = subprocess.run([sys.executable, script, "--data-dir", d, "--seq", "3"],
                             capture_output=True, text=True, timeout=30)
        check(out.returncode == 0, f"损坏脚本退出码0（stderr: {out.stderr[-200:]}）")
        check("CRC 校验" in out.stdout and "失败" in out.stdout,
              "脚本输出确认载荷 CRC 失败")
        m = re.search(r"物理槽号 slot\s*=\s*#(\d+)", out.stdout)
        check(m is not None, f"脚本输出包含物理槽号（输出尾部: {out.stdout[-300:]}）")
        slot = int(m.group(1))
        check(slot == 2, f"脚本报告序号3对应槽号=#2（实际#{slot}）")
        p = page(srv, 0, 64)
        e3 = next(e for e in p["entries"] if e["seq"] == 3)
        check(e3.get("corrupt") and e3["slot"] == slot,
              "运行中的服务续读立即看到该槽损坏且槽号一致")
        st, j = srv.post_path("/isolate", {"seq": 3, "slot": slot})
        check(st == 200 and j["slot"] == slot and j["seq"] == 3,
              "按脚本给出的序号/槽号隔离成功")
        # 不带 --seq：默认改坏最近一条（序号12，槽11），脚本应正常工作
        out2 = subprocess.run([sys.executable, script, "--data-dir", d],
                              capture_output=True, text=True, timeout=30)
        check(out2.returncode == 0 and "已模拟单槽损坏" in out2.stdout,
              "脚本默认损坏最近一条成功")
    finally:
        srv.stop()
        shutil.rmtree(d, ignore_errors=True)


def t_old_volume_v1_meta():
    print("[13] 旧卷直接可用：基线 v1 元数据（14B）加载、续读、续写并升级 v2")
    d = tempfile.mkdtemp()
    try:
        s = logstore.LogStore(d)
        for i in range(1, 5):
            assert s.append(f"OLD-SW-{i}", f"旧卷记录{i}") == i
        s.close()
        # 把元数据降级为基线版本：<magic H, next_seq Q> + CRC = 14 字节
        import struct as _struct
        import zlib as _zlib
        body = _struct.pack("<H Q", logstore._META_MAGIC, 5)
        with open(os.path.join(d, logstore.META_FILE), "wb") as f:
            f.write(body + _struct.pack("<I", _zlib.crc32(body) & 0xFFFFFFFF))
        check(os.path.getsize(os.path.join(d, logstore.META_FILE)) == 14,
              "已构造 14B 的 v1 meta.dat")
        s2 = logstore.LogStore(d)
        try:
            check(s2.next_seq == 5 and s2.iso_slot == logstore.ISO_NONE,
                  "新代码直接加载 v1 元数据，序号续接位置=5、无隔离")
            p = s2.read_page(0, 64)
            check(p["window"] == [1, 4] and p["isolated"] is None
                  and p["bad_missing"] == [], "v1 旧卷窗口与字段正常")
            check([(e["seq"], e["slot"], e["summary"]) for e in p["entries"]]
                  == [(i, i - 1, f"旧卷记录{i}") for i in range(1, 5)],
                  "旧卷 4 条记录按原 65 槽映射逐条读回")
            check(s2.append("NEW-SW", "新代码续写") == 5, "旧卷上续写序号=5")
            blob = open(os.path.join(d, logstore.META_FILE), "rb").read()
            check(len(blob) == 32, f"首次续写后元数据原子升级为 32B v2（实际 {len(blob)}）")
            st = logstore.read_meta_state(d)
            check(st["next_seq"] == 6 and st["iso_slot"] == logstore.ISO_NONE,
                  "升级后的 v2 元数据状态正确且未带隔离")
        finally:
            s2.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    for fn in (t_basic, t_size_limit, t_window_and_missed,
               t_failed_append_keeps_window, t_disk_budget,
               t_crash_after_commit, t_crash_during_writes,
               t_meta_corruption_rebuild,
               t_isolation_rejections_and_marking,
               t_isolation_restart_full_circle,
               t_isolation_meta_rebuild, t_corrupt_script,
               t_old_volume_v1_meta):
        fn()
    print(f"\n全部通过：{_passed} 项检查")
