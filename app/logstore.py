"""崩溃安全的定长槽位环形日志存储。

设计要点
--------
* 逻辑窗口 = 最近 64 条已提交记录；物理槽位 = 65 个（窗口 64 + 1 个空闲槽）。
  追加永远写入当前空闲槽，已提交的 64 个槽位在写期间绝不被触碰，
  因此"追加失败/中途掉电保留原窗口"。
* 提交协议（顺序不能变）：
    1. pwrite 新记录到空闲槽；
    2. fsync 数据文件；
    3. 写 meta.tmp -> fsync -> rename 覆盖 meta.dat -> fsync 目录。
  rename 是原子的，所以崩溃后元数据要么是追加前、要么是提交后的版本，
  恢复出来的窗口必然是二者之一的完整窗口。
* 槽位映射 slot(seq) = (seq - 1) % 65。任意 64 个连续序号占满 64 个不同槽位，
  唯一空闲的槽位恰好是 slot(next_seq)，即下一次追加的目标。
* 每条记录带 magic + 序号 + CRC32，读时校验；元数据也带 CRC，
  元数据损坏时退回扫描全部槽位重建窗口。

磁盘占用（apparent / 按 4KiB 块取整）
  faults.dat  65 * (16 + 1040) = 68640 B  -> 69632 B
  meta.dat    14 B                        ->  4096 B
  meta.tmp    14 B（仅提交瞬间存在）        ->  4096 B
  合计约 67 KiB（块取整后约 76 KiB），低于 112 KiB 预算。
"""

import os
import struct
import threading
import time
import zlib

WINDOW = 64                 # 对外开放续读的最近条数
SLOTS = WINDOW + 1          # 物理槽位数（多 1 个空闲槽用于崩溃安全追加）
MAX_FIELD_BYTES = 1024      # 设备号 + 故障摘要合计上限（1 KiB）

_HEADER = struct.Struct("<H Q H I")   # magic, seq, payload_len, crc32
_MAGIC = 0x4653                       # 'FS'
_PAYLOAD_CAP = 1040                   # ts(8) + dev_len(2) + 1024 = 1034，取整
SLOT_SIZE = _HEADER.size + _PAYLOAD_CAP
DATA_FILE = "faults.dat"

_META_BODY = struct.Struct("<H Q")    # magic, next_seq
_META_MAGIC = 0x4D54                  # 'MT'
META_FILE = "meta.dat"
META_TMP = "meta.tmp"

_DISK_BUDGET = 112 * 1024             # 日志+元数据+临时文件合计上限


class LogStore:
    def __init__(self, directory):
        self.dir = directory
        os.makedirs(self.dir, exist_ok=True)
        self._lock = threading.Lock()
        self._data_path = os.path.join(self.dir, DATA_FILE)
        self._meta_path = os.path.join(self.dir, META_FILE)
        # 清理上次提交中途可能残留的临时文件
        try:
            os.unlink(os.path.join(self.dir, META_TMP))
        except FileNotFoundError:
            pass
        new_file = not os.path.exists(self._data_path)
        self._fd = os.open(self._data_path, os.O_RDWR | os.O_CREAT, 0o600)
        if new_file:
            os.ftruncate(self._fd, SLOTS * SLOT_SIZE)
        self.next_seq = self._load_meta()

    # ---------- 元数据 ----------

    def _load_meta(self):
        try:
            with open(self._meta_path, "rb") as f:
                blob = f.read()
            body, crc = blob[:-4], blob[-4:]
            if len(body) == _META_BODY.size and \
                    zlib.crc32(body) == struct.unpack("<I", crc)[0]:
                magic, nxt = _META_BODY.unpack(body)
                if magic == _META_MAGIC and nxt >= 1:
                    return nxt
        except (OSError, ValueError, struct.error):
            pass
        return self._rebuild_from_slots()

    def _rebuild_from_slots(self):
        """元数据缺失/损坏时的兜底：扫描槽位，取完整连续窗口的最大末尾序号。"""
        valid = set()
        for k in range(SLOTS):
            hdr = os.pread(self._fd, _HEADER.size, k * SLOT_SIZE)
            if len(hdr) < _HEADER.size:
                continue
            magic, seq, plen, crc = _HEADER.unpack(hdr)
            if magic != _MAGIC or plen > _PAYLOAD_CAP or (seq - 1) % SLOTS != k:
                continue
            payload = os.pread(self._fd, plen, k * SLOT_SIZE + _HEADER.size)
            if len(payload) == plen and zlib.crc32(payload) == crc:
                valid.add(seq)
        hi = 0
        for s in sorted(valid, reverse=True):
            lo = max(1, s - WINDOW + 1)
            if all(x in valid for x in range(lo, s + 1)):
                hi = s
                break
        return hi + 1

    def _commit_meta(self, next_seq):
        body = _META_BODY.pack(_META_MAGIC, next_seq)
        blob = body + struct.pack("<I", zlib.crc32(body))
        tmp = os.path.join(self.dir, META_TMP)
        with open(tmp, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._meta_path)   # 原子提交点
        dirfd = os.open(self.dir, os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)

    # ---------- 追加 ----------

    def append(self, device, summary):
        """追加一条记录，返回分配的序号。失败抛异常，原窗口不变。"""
        dev_b = device.encode("utf-8")
        sum_b = summary.encode("utf-8")
        if len(dev_b) + len(sum_b) > MAX_FIELD_BYTES:
            raise ValueError("设备号+故障摘要合计超过 1 KiB")
        payload = struct.pack("<q H", int(time.time()), len(dev_b)) + dev_b + sum_b
        with self._lock:
            seq = self.next_seq
            rec = _HEADER.pack(_MAGIC, seq, len(payload), zlib.crc32(payload))
            slot = (seq - 1) % SLOTS
            # 1. 写空闲槽（已提交的 64 个槽位不受影响）
            os.pwrite(self._fd, rec + payload, slot * SLOT_SIZE)
            # 2. 落盘后再提交元数据
            os.fsync(self._fd)
            # 3. 原子提交；这步成功才算追加被确认
            self._commit_meta(seq + 1)
            self.next_seq = seq + 1
            return seq

    # ---------- 读取 ----------

    def _read_slot(self, seq):
        off = ((seq - 1) % SLOTS) * SLOT_SIZE
        hdr = os.pread(self._fd, _HEADER.size, off)
        if len(hdr) < _HEADER.size:
            return {"seq": seq, "corrupt": True}
        magic, s, plen, crc = _HEADER.unpack(hdr)
        if magic != _MAGIC or s != seq or plen > _PAYLOAD_CAP:
            return {"seq": seq, "corrupt": True}
        payload = os.pread(self._fd, plen, off + _HEADER.size)
        if len(payload) != plen or zlib.crc32(payload) != crc:
            return {"seq": seq, "corrupt": True}
        try:
            ts, dlen = struct.unpack("<q H", payload[:10])
            device = payload[10:10 + dlen].decode("utf-8")
            summary = payload[10 + dlen:].decode("utf-8")
        except (struct.error, UnicodeDecodeError):
            return {"seq": seq, "corrupt": True}
        return {"seq": seq, "ts": ts, "device": device, "summary": summary}

    def read_page(self, after, limit):
        """按同一窗口返回一页：after 之后最多 limit 条 + 因覆盖漏掉的区间。"""
        limit = max(1, min(WINDOW, limit))
        after = max(0, after)
        with self._lock:
            hi = self.next_seq - 1
            lo = max(1, hi - WINDOW + 1)
            missed = []
            start = after + 1
            if start < lo:
                missed.append([start, lo - 1])   # 这些序号已被覆盖，无法补读
                start = lo
            entries = []
            end = min(hi, start + limit - 1)
            for seq in range(start, end + 1):
                entries.append(self._read_slot(seq))
            next_after = entries[-1]["seq"] if entries else after
            return {
                "window": [lo, hi],       # 本页所依据的窗口
                "missed": missed,         # 因覆盖漏掉的序号区间
                "entries": entries,
                "next_after": next_after, # 翻下一页时填入的 after
            }

    # ---------- 统计 ----------

    def stats(self):
        files = {}
        total_apparent = 0
        total_blocks = 0
        for name in (DATA_FILE, META_FILE, META_TMP):
            p = os.path.join(self.dir, name)
            try:
                st = os.stat(p)
            except FileNotFoundError:
                continue
            files[name] = {"bytes": st.st_size, "disk_bytes": st.st_blocks * 512}
            total_apparent += st.st_size
            total_blocks += st.st_blocks * 512
        with self._lock:
            hi = self.next_seq - 1
            lo = max(1, hi - WINDOW + 1)
        return {
            "window": [lo, hi],
            "next_seq": self.next_seq,
            "files": files,
            "total_bytes": total_apparent,
            "total_disk_bytes": total_blocks,
            "disk_budget_bytes": _DISK_BUDGET,
            "within_budget": total_blocks <= _DISK_BUDGET,
        }

    def close(self):
        os.close(self._fd)
