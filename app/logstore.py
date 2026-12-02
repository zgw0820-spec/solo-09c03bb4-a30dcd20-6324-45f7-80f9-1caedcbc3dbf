"""崩溃安全的定长槽位环形日志存储（支持单槽损坏隔离）。

设计要点
--------
* 逻辑窗口 = 最近 64 条已提交记录；物理槽位 = 65 个（窗口 64 + 1 个空闲槽）。
  追加永远写入当前空闲槽，已提交的 64 个槽位在写期间绝不被触碰，
  因此"追加失败/中途掉电保留原窗口"。
* 提交协议（顺序不能变）：
    1. pwrite 新记录到目标槽；
    2. fsync 数据文件；
    3. 写 meta.tmp -> fsync -> rename 覆盖 meta.dat -> fsync 目录。
  rename 是原子的，所以崩溃后元数据要么是操作前、要么是提交后的版本。
  元数据同时携带 next_seq（窗口位置）与隔离状态（iso_slot/iso_seq/iso_epoch），
  二者在同一个 rename 提交点里，因此"窗口和隔离状态一起恢复到操作前或提交后"。
* 常规槽位映射 slot(seq) = (seq - 1) % 65。任意 64 个连续序号占满 64 个不同槽位，
  唯一空闲的槽位恰好是 slot(next_seq)，即下一次追加的目标。
* 坏槽隔离（每卷至多一个物理槽）：
    值班员凭 (序号 seq, 物理槽号 slot) 提交隔离；引擎校验
      - seq 仍在当前窗口 [lo, hi] 内（否则"已滚出窗口"，过期拒绝）；
      - slot 与该 seq 当前映射到的物理槽一致（否则"换了槽"，拒绝）；
      - 该槽记录确实读不出来（CRC/结构失败；若已可正常读取则拒绝）；
      - 本卷尚未隔离过槽（每卷限一个）。
    校验通过后，隔离状态与窗口在同一次 meta 原子提交中生效。
  隔离生效点记为 epoch = 当时的 next_seq（第一条受新映射管辖的序号）。
  隔离前的旧序号仍走原 65 槽映射（旧卷直接可用、旧记录槽位不变）；
  从 epoch 起，序号沿"排除坏槽 b 后的 64 个可用槽"构成的环连续分配：
      U = [0..64] 中去掉 b（按物理环顺序）
      slot(seq) = U[(idx_U((epoch-1) % 65) + seq - epoch) % 64]   (seq >= epoch)
  该锚点正是隔离时的空闲槽，所以前若干次追加仍写在空闲/已滚出槽上；
  环转满后新映射恰好每次覆盖窗口中最老一条的槽（64 槽环），坏槽 b 永远不写。
  被隔离的那条序号 iso_seq 是窗口内唯一的"坏槽缺号"；因回绕滚出窗口的序号
  仍由 read_page 的 missed（覆盖漏号区间）标出，两类缺号分别报告。
* 每条记录带 magic + 序号 + CRC32；元数据带 CRC。元数据损坏时扫描全部槽位，
  先按原映射重建；若发现跳过坏槽的新映射痕迹，则拟合 (iso_slot, epoch) 重建
  隔离状态与窗口。

磁盘占用（apparent / 按 4KiB 块取整）
  faults.dat  65 * (16 + 1040) = 68640 B  -> 69632 B
  meta.dat    32 B（v2 状态体 + CRC）       ->  4096 B
  meta.tmp    32 B（仅提交瞬间存在）         ->  4096 B
  合计 apparent 约 67.1 KiB，块取整后约 76 KiB（tmp 在写时约 80 KiB），
  低于 112 KiB 预算；/stats 实时校验。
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

# 元数据 v1：<magic H, next_seq Q> + CRC，共 14 B（旧卷格式，仍可直接读）
_META_BODY_V1 = struct.Struct("<H Q")
# 元数据 v2：<magic H, next_seq Q, iso_epoch Q, iso_slot H, iso_seq Q> + CRC，共 32 B
_META_BODY_V2 = struct.Struct("<H Q Q H Q")
_META_MAGIC = 0x4D54                  # 'MT'
ISO_NONE = 0xFFFF                     # iso_slot 的"未隔离"取值（槽号 0..64）
META_FILE = "meta.dat"
META_TMP = "meta.tmp"

_DISK_BUDGET = 112 * 1024             # 日志+元数据+临时文件合计上限


class IsolationRejected(Exception):
    """隔离提交被业务规则拒绝；reason 为机器可读原因，status 为 HTTP 状态码。"""

    def __init__(self, reason, message, status=409):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status = status


# ---------- 纯映射 / 元数据辅助（脚本与测试也可直接复用） ----------

def parse_meta_blob(blob):
    """解析 meta.dat 字节；CRC/格式不对返回 None。返回状态 dict。"""
    if not blob or len(blob) < 4:
        return None
    body, crc_bytes = blob[:-4], blob[-4:]
    try:
        crc_stored = struct.unpack("<I", crc_bytes)[0]
    except struct.error:
        return None
    if zlib.crc32(body) & 0xFFFFFFFF != crc_stored:
        return None
    try:
        if len(body) == _META_BODY_V1.size:
            magic, nxt = _META_BODY_V1.unpack(body)
            if magic != _META_MAGIC or nxt < 1:
                return None
            return {"next_seq": nxt, "iso_epoch": 0,
                    "iso_slot": ISO_NONE, "iso_seq": 0}
        if len(body) == _META_BODY_V2.size:
            magic, nxt, epoch, iso_slot, iso_seq = _META_BODY_V2.unpack(body)
            if magic != _META_MAGIC or nxt < 1:
                return None
            if iso_slot == ISO_NONE:
                if epoch != 0 or iso_seq != 0:
                    return None
            elif not (0 <= iso_slot < SLOTS and epoch >= 1 and iso_seq >= 1
                      and iso_seq < epoch <= nxt):
                return None
            return {"next_seq": nxt, "iso_epoch": epoch,
                    "iso_slot": iso_slot, "iso_seq": iso_seq}
    except struct.error:
        return None
    return None


def build_meta_blob(next_seq, iso_epoch=0, iso_slot=ISO_NONE, iso_seq=0):
    body = _META_BODY_V2.pack(_META_MAGIC, next_seq, iso_epoch, iso_slot, iso_seq)
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def read_meta_state(directory):
    """供模拟脚本/测试读取当前元数据状态；meta 缺失时返回初始状态。"""
    path = os.path.join(directory, META_FILE)
    try:
        with open(path, "rb") as f:
            blob = f.read()
    except FileNotFoundError:
        return {"next_seq": 1, "iso_epoch": 0,
                "iso_slot": ISO_NONE, "iso_seq": 0}
    state = parse_meta_blob(blob)
    if state is None:
        raise ValueError(f"{path} 无法解析（CRC 或格式损坏）")
    return state


def usable_slots(iso_slot):
    """排除坏槽后的物理槽环（按 0..64 物理顺序）。"""
    if iso_slot == ISO_NONE:
        return tuple(range(SLOTS))
    return tuple(k for k in range(SLOTS) if k != iso_slot)


def slot_for_seq(seq, iso_slot=ISO_NONE, iso_epoch=0):
    """序号 -> 物理槽号。

    未隔离或序号早于隔离生效点 epoch 时走原 65 槽映射；
    否则走排除 iso_slot 的 64 槽环（锚点为 epoch 当时的空闲槽）。
    """
    if iso_slot != ISO_NONE and iso_epoch and seq >= iso_epoch:
        usable = usable_slots(iso_slot)
        anchor = (iso_epoch - 1) % SLOTS
        idx0 = usable.index(anchor)   # 锚点必不是坏槽
        return usable[(idx0 + (seq - iso_epoch)) % (SLOTS - 1)]
    return (seq - 1) % SLOTS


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
        state = self._load_meta()
        self.next_seq = state["next_seq"]
        self.iso_epoch = state["iso_epoch"]
        self.iso_slot = state["iso_slot"]
        self.iso_seq = state["iso_seq"]

    # ---------- 元数据 ----------

    def _load_meta(self):
        try:
            with open(self._meta_path, "rb") as f:
                blob = f.read()
        except OSError:
            return self._rebuild_state()
        state = parse_meta_blob(blob)
        if state is not None:
            return state
        return self._rebuild_state()

    def _scan_slots(self):
        """扫描全部物理槽。

        返回 (records, damaged)：
          records: {seq: slot}  完整校验通过的记录；
          damaged: [(slot, header_seq|None)]   magic 在但记录校验失败的槽。
        """
        records = {}
        damaged = []
        for k in range(SLOTS):
            hdr = os.pread(self._fd, _HEADER.size, k * SLOT_SIZE)
            if len(hdr) < _HEADER.size:
                continue
            try:
                magic, seq, plen, crc = _HEADER.unpack(hdr)
            except struct.error:
                continue
            if magic != _MAGIC or plen > _PAYLOAD_CAP:
                continue
            payload = os.pread(self._fd, plen, k * SLOT_SIZE + _HEADER.size)
            if len(payload) == plen and zlib.crc32(payload) & 0xFFFFFFFF == crc:
                records[seq] = k
            else:
                damaged.append((k, seq if 1 <= seq <= (1 << 64) - 1 else None))
        return records, damaged

    def _fit_isolation(self, records, damaged):
        """元数据丢失时，用槽位内容拟合 (iso_slot, iso_epoch, iso_seq)。

        正确模型下每条完好记录的 (seq -> slot) 都必须与映射公式一致。
        拟合失败返回 None。
        """
        if not records:
            return None
        h_max = max(records)
        dmg_slots = [k for k, _ in damaged]
        dmg_seq = {k: q for k, q in damaged}
        b_candidates = dmg_slots if dmg_slots else list(range(SLOTS))
        best = None  # (score_key, b, epoch)
        for b in b_candidates:
            for epoch in range(1, h_max + 2):
                score = 0
                try:
                    for s, k in records.items():
                        if slot_for_seq(s, b, epoch) == k:
                            score += 1
                except ValueError:
                    # 锚点恰好落在候选坏槽上，该模型非法
                    continue
                key = (score, 0 if b in dmg_slots else 1, -epoch)
                if best is None or key > best[0]:
                    best = (key, b, epoch)
        if best is None:
            return None
        (score, _b_pref, _e_pref), b, epoch = best
        if score != len(records):
            return None
        iso_seq = dmg_seq.get(b) or self._derive_iso_seq(b, epoch)
        if not iso_seq:
            return None
        return {"iso_slot": b, "iso_epoch": epoch, "iso_seq": iso_seq}

    @staticmethod
    def _derive_iso_seq(b, epoch):
        """由坏槽号 b 与隔离生效点 epoch，反推窗口内被隔离的序号 q。"""
        for q in range(max(1, epoch - WINDOW + 1), epoch):
            if (q - 1) % SLOTS == b:
                return q
        return 0

    def _rebuild_state(self):
        """元数据缺失/损坏时的兜底：扫描槽位重建窗口与隔离状态。"""
        records, damaged = self._scan_slots()
        if not records:
            return {"next_seq": 1, "iso_epoch": 0,
                    "iso_slot": ISO_NONE, "iso_seq": 0}
        # 有损坏槽时，先尝试拟合“坏槽隔离 + 跳槽映射”模型
        if damaged:
            iso = self._fit_isolation(records, damaged)
            if iso is not None:
                known_max = max(max(records), iso["iso_seq"])
                return {"next_seq": known_max + 1, **iso}
        # 试原 65 槽映射（旧卷 / 无隔离）
        if all(k == (s - 1) % SLOTS for s, k in records.items()):
            return {"next_seq": max(records) + 1, "iso_epoch": 0,
                    "iso_slot": ISO_NONE, "iso_seq": 0}
        # 最后兜底：取最长连续完好序号尾（基线算法）
        valid = set(records)
        hi = 0
        for s in sorted(valid, reverse=True):
            lo = max(1, s - WINDOW + 1)
            if all(x in valid for x in range(lo, s + 1)):
                hi = s
                break
        return {"next_seq": hi + 1, "iso_epoch": 0,
                "iso_slot": ISO_NONE, "iso_seq": 0}

    def _commit_meta(self, next_seq, iso_epoch=0, iso_slot=ISO_NONE, iso_seq=0):
        blob = build_meta_blob(next_seq, iso_epoch, iso_slot, iso_seq)
        tmp = os.path.join(self.dir, META_TMP)
        with open(tmp, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._meta_path)   # 原子提交点（窗口 + 隔离状态一起生效）
        dirfd = os.open(self.dir, os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)

    # ---------- 窗口 / 映射 ----------

    def _window_locked(self):
        hi = self.next_seq - 1
        lo = max(1, hi - WINDOW + 1)
        return lo, hi

    def _slot_for(self, seq):
        return slot_for_seq(seq, self.iso_slot, self.iso_epoch)

    def isolation_state(self):
        with self._lock:
            lo, hi = self._window_locked()
            iso = None
            if self.iso_slot != ISO_NONE:
                iso = {"seq": self.iso_seq, "slot": self.iso_slot,
                       "epoch": self.iso_epoch}
            return {"next_seq": self.next_seq, "window": [lo, hi],
                    "isolated": iso, "slots": SLOTS,
                    "usable_slots": SLOTS - (1 if iso else 0)}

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
            slot = self._slot_for(seq)
            if slot == self.iso_slot:   # 映射保证不会发生，双保险
                raise OSError(f"下一序号 {seq} 的目标槽 {slot} 是已隔离坏槽")
            rec = _HEADER.pack(_MAGIC, seq, len(payload),
                               zlib.crc32(payload) & 0xFFFFFFFF)
            # 1. 写目标槽（已提交窗口的槽位不受影响；隔离后按 64 槽环覆盖最老槽）
            os.pwrite(self._fd, rec + payload, slot * SLOT_SIZE)
            # 2. 落盘后再提交元数据
            os.fsync(self._fd)
            # 3. 原子提交；这步成功才算追加被确认（隔离状态原样带上）
            self._commit_meta(seq + 1, self.iso_epoch,
                               self.iso_slot, self.iso_seq)
            self.next_seq = seq + 1
            return seq

    # ---------- 坏槽隔离 ----------

    def isolate(self, seq, slot):
        """凭序号 + 物理槽号提交单槽隔离。

        成功返回隔离信息；被规则拒绝时抛 IsolationRejected（原窗口与状态不变）。
        重复提交同一 (seq, slot) 视为幂等成功（重试/重启后重放）。
        """
        with self._lock:
            # 已隔离过槽：同一条请求幂等返回；不同槽一律拒绝（每卷限一个）
            if self.iso_slot != ISO_NONE:
                if seq == self.iso_seq and slot == self.iso_slot:
                    lo, hi = self._window_locked()
                    return {"ok": True, "already": True, "seq": self.iso_seq,
                            "slot": self.iso_slot, "epoch": self.iso_epoch,
                            "window": [lo, hi]}
                raise IsolationRejected(
                    "already_isolated",
                    f"本卷已隔离物理槽 #{self.iso_slot}（对应序号 {self.iso_seq}），"
                    f"每卷限隔离一个槽，不能再隔离槽 #{slot}")

            lo, hi = self._window_locked()
            if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1 \
                    or not (lo <= seq <= hi):
                raise IsolationRejected(
                    "expired",
                    f"序号 {seq} 已滚出当前窗口 [{lo}, {hi}]，"
                    f"无法凭它隔离槽位（请在续读页刷新后用窗口内的损坏记录提交）")

            expected = slot_for_seq(seq, ISO_NONE, 0)   # 隔离前一律原映射
            if not isinstance(slot, int) or isinstance(slot, bool) \
                    or not (0 <= slot < SLOTS) or slot != expected:
                raise IsolationRejected(
                    "slot_changed",
                    f"序号 {seq} 当前对应的物理槽是 #{expected}，"
                    f"提交的槽号 #{slot} 不匹配：记录可能已换槽或槽号填写有误")

            entry = self._read_slot_locked(seq)
            if not entry.get("corrupt"):
                raise IsolationRejected(
                    "readable",
                    f"序号 {seq}（物理槽 #{slot}）当前校验通过、可正常读取，"
                    f"无需隔离；仅损坏槽允许隔离")

            # 原子提交：next_seq（窗口位置）不变，隔离状态一并写入同一个 meta
            epoch = self.next_seq
            self._commit_meta(self.next_seq, epoch, slot, seq)
            self.iso_epoch = epoch
            self.iso_slot = slot
            self.iso_seq = seq
            return {"ok": True, "already": False, "seq": seq, "slot": slot,
                    "epoch": epoch, "window": [lo, hi]}

    def isolate_slot(self, seq, slot):
        """`isolate` 的语义别名，便于外部按“隔离槽”命名调用。"""
        return self.isolate(seq, slot)

    # ---------- 读取 ----------

    def _read_slot_locked(self, seq):
        slot = self._slot_for(seq)
        off = slot * SLOT_SIZE
        hdr = os.pread(self._fd, _HEADER.size, off)
        if len(hdr) < _HEADER.size:
            return {"seq": seq, "slot": slot, "corrupt": True}
        try:
            magic, s, plen, crc = _HEADER.unpack(hdr)
        except struct.error:
            return {"seq": seq, "slot": slot, "corrupt": True}
        if magic != _MAGIC or s != seq or plen > _PAYLOAD_CAP:
            return {"seq": seq, "slot": slot, "corrupt": True}
        payload = os.pread(self._fd, plen, off + _HEADER.size)
        if len(payload) != plen or zlib.crc32(payload) & 0xFFFFFFFF != crc:
            return {"seq": seq, "slot": slot, "corrupt": True}
        try:
            ts, dlen = struct.unpack("<q H", payload[:10])
            device = payload[10:10 + dlen].decode("utf-8")
            summary = payload[10 + dlen:].decode("utf-8")
        except (struct.error, UnicodeDecodeError):
            return {"seq": seq, "slot": slot, "corrupt": True}
        return {"seq": seq, "slot": slot, "corrupt": False, "ts": ts,
                "device": device, "summary": summary}

    def _read_slot(self, seq):
        with self._lock:
            return self._read_slot_locked(seq)

    def read_page(self, after, limit):
        """按同一窗口返回一页：after 之后最多 limit 条 + 两类缺号标注。"""
        limit = max(1, min(WINDOW, limit))
        after = max(0, after)
        with self._lock:
            lo, hi = self._window_locked()
            missed = []          # 因覆盖（回绕）漏掉的序号区间
            start = after + 1
            if start < lo:
                missed.append([start, lo - 1])
                start = lo
            entries = []
            end = min(hi, start + limit - 1)
            for seq in range(start, end + 1):
                entries.append(self._read_slot_locked(seq))
            next_after = entries[-1]["seq"] if entries else after
            # 坏槽缺号：被隔离槽绑定的序号仍处在最近 64 序号窗口内时单独标出
            bad_missing = []
            isolated = None
            if self.iso_slot != ISO_NONE:
                isolated = {"seq": self.iso_seq, "slot": self.iso_slot,
                            "epoch": self.iso_epoch}
                if lo <= self.iso_seq <= hi:
                    bad_missing.append([self.iso_seq, self.iso_seq])
            return {
                "window": [lo, hi],       # 本页所依据的窗口
                "missed": missed,         # 因覆盖漏掉的序号区间
                "bad_missing": bad_missing,  # 因坏槽隔离缺失的序号区间（窗口内）
                "isolated": isolated,     # 当前卷的隔离状态（每卷至多一个槽）
                "isolated_slot": self.iso_slot if self.iso_slot != ISO_NONE else None,
                "isolated_seq": self.iso_seq if self.iso_slot != ISO_NONE else None,
                "entries": entries,       # 每条含物理槽号 slot；损坏条 corrupt=true
                "next_after": next_after,  # 翻下一页时填入的 after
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
            lo, hi = self._window_locked()
            isolated = None
            if self.iso_slot != ISO_NONE:
                isolated = {"seq": self.iso_seq, "slot": self.iso_slot,
                            "epoch": self.iso_epoch}
        return {
            "window": [lo, hi],
            "next_seq": self.next_seq,
            "isolated": isolated,
            "slots": SLOTS,
            "usable_slots": SLOTS - (1 if isolated else 0),
            "files": files,
            "total_bytes": total_apparent,
            "total_disk_bytes": total_blocks,
            "disk_budget_bytes": _DISK_BUDGET,
            "within_budget": total_blocks <= _DISK_BUDGET,
        }

    def close(self):
        os.close(self._fd)
