#!/usr/bin/env python3
"""本地模拟“单个日志槽损坏”。

用途
----
在不依赖真实坏盘的情况下，把 faults.dat 中某个物理槽的记录内容改坏
（默认改写载荷开头 16 字节，CRC32 校验必然失败；记录头 magic/序号保持完好，
因此续读页仍能显示该记录的序号和物理槽号，并标红“损坏”）。

用法（在仓库根目录）
--------------------
  # 1) 起服务（另开一个终端；可用 Docker Compose 或直接 uvicorn）
  DATA_DIR=./data /tmp/venv/bin/python -m uvicorn main:app --app-dir app \\
      --host 127.0.0.1 --port 8000 --workers 1

  # 2) 先录入若干条日志（示例 70 条，让窗口回绕）
  for i in $(seq 1 70); do curl -s -X POST localhost:8000/faults \\
      -H 'Content-Type: application/json' \\
      -d "{\"device\":\"SW-$((i%7))\",\"summary\":\"故障$i\"}" >/dev/null; done

  # 3) 模拟损坏：默认改坏“最近一条”（序号 next_seq-1）所在槽
  python3 scripts/corrupt_slot.py --data-dir ./data

  #    或指定序号 / 直接指定物理槽：
  python3 scripts/corrupt_slot.py --data-dir ./data --seq 60
  python3 scripts/corrupt_slot.py --data-dir ./data --slot 59 --byte 0x5A

  # 4) 在续读页 http://localhost:8000/ 查看红色“损坏”行及其物理槽号，
  #    或用接口查看：
  curl -s 'localhost:8000/faults?after=0&limit=64' | python3 -m json.tool

  # 5) 凭序号 + 槽号提交隔离（槽号以脚本输出 / 页面为准）：
  curl -s -X POST localhost:8000/isolate -H 'Content-Type: application/json' \\
      -d '{"seq":60,"slot":59}'

注意
----
* 本脚本会真实改写数据文件，只应对专用 DATA_DIR（测试/演示目录）使用；
  不要对生产数据目录运行。
* 服务运行期间也可以改：读取每次都 pwrite/pread 最新内容，改完立即生效；
  但不要在提交元数据的瞬间运行（脚本只改数据槽、不碰 meta，影响可忽略）。
* 想完全自动地跑通“损坏 -> 拒绝/成功隔离 -> 绕一整圈 -> 重启续读”，
  直接运行：/tmp/venv/bin/python tests/test_e2e.py（含隔离专项用例）。
"""

import argparse
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# 原生仓库布局：<repo>/scripts/corrupt_slot.py -> <repo>/app/logstore.py；
# 容器内可能被 docker cp 到 /tmp 而应用在 /srv，再兜底当前工作目录。
for _cand in (os.path.join(HERE, "..", "app"), "/srv", os.getcwd()):
    if os.path.exists(os.path.join(_cand, "logstore.py")):
        sys.path.insert(0, os.path.abspath(_cand))
        break

import logstore  # noqa: E402  仅依赖标准库


def main():
    ap = argparse.ArgumentParser(description="模拟 faults.dat 中单个物理槽损坏")
    ap.add_argument("--data-dir", default=os.environ.get("DATA_DIR", "./data"),
                    help="日志数据目录（默认 ./data 或环境变量 DATA_DIR）")
    ap.add_argument("--seq", type=int, default=None,
                    help="要损坏的记录序号；默认最近一条（next_seq-1）")
    ap.add_argument("--slot", type=int, default=None,
                    help="直接指定物理槽号 0..64（给出后忽略 --seq 映射）")
    ap.add_argument("--payload-offset", type=int, default=0,
                    help="相对载荷起点的改写偏移（默认 0，即载荷头部）")
    ap.add_argument("--length", type=int, default=16,
                    help="改写字节数（默认 16）")
    ap.add_argument("--byte", type=lambda x: int(x, 0), default=0xCC,
                    help="填充字节，支持 0xCC 形式（默认 0xCC）")
    ap.add_argument("--header", action="store_true",
                    help="改坏记录头而非载荷（默认改载荷，头中的序号/槽号仍可读）")
    args = ap.parse_args()

    data_dir = os.path.abspath(args.data_dir)
    data_path = os.path.join(data_dir, logstore.DATA_FILE)
    if not os.path.exists(data_path):
        print(f"找不到 {data_path}：请先用该 DATA_DIR 启动服务并录入日志。",
              file=sys.stderr)
        return 2

    state = logstore.read_meta_state(data_dir)
    next_seq = state["next_seq"]
    iso_slot = state["iso_slot"]
    iso_epoch = state["iso_epoch"]

    if args.slot is not None:
        slot = args.slot
        if not (0 <= slot < logstore.SLOTS):
            print(f"槽号必须在 0..{logstore.SLOTS - 1} 之间", file=sys.stderr)
            return 2
        seq = None
        # 反查该槽当前/历史对应的序号仅用于提示
        for s in range(max(1, next_seq - logstore.WINDOW), next_seq):
            if logstore.slot_for_seq(s, iso_slot, iso_epoch) == slot:
                seq = s
                break
    else:
        seq = args.seq if args.seq is not None else next_seq - 1
        if seq < 1 or seq >= next_seq:
            print(f"序号 {seq} 不在已写入范围 1..{next_seq - 1}", file=sys.stderr)
            return 2
        slot = logstore.slot_for_seq(seq, iso_slot, iso_epoch)

    if iso_slot != logstore.ISO_NONE and slot == iso_slot:
        print(f"槽 #{slot} 已经是本卷隔离的坏槽（iso_seq={state['iso_seq']}），"
              f"无需再次模拟。", file=sys.stderr)
        return 2

    slot_base = slot * logstore.SLOT_SIZE
    if args.header:
        write_off = slot_base
        write_len = min(args.length, logstore._HEADER.size)
        target = "记录头"
    else:
        write_off = slot_base + logstore._HEADER.size + args.payload_offset
        write_len = args.length
        target = f"载荷偏移 {args.payload_offset}"

    pattern = bytes([args.byte & 0xFF]) * write_len
    fd = os.open(data_path, os.O_RDWR)
    try:
        os.pwrite(fd, pattern, write_off)
        os.fsync(fd)
    finally:
        os.close(fd)

    # 读回校验：确认该槽现在 CRC 失败（即续读会判损坏）
    fd = os.open(data_path, os.O_RDONLY)
    try:
        hdr = os.pread(fd, logstore._HEADER.size, slot_base)
        magic, hseq, plen, crc = logstore._HEADER.unpack(hdr)
        payload = os.pread(fd, plen, slot_base + logstore._HEADER.size)
        crc_ok = (len(payload) == plen and
                  (logstore.zlib.crc32(payload) & 0xFFFFFFFF) == crc)
    finally:
        os.close(fd)

    print("=" * 64)
    print(f"已模拟单槽损坏：{data_path}")
    print(f"  物理槽号 slot      = #{slot}（偏移 {slot_base} B）")
    print(f"  对应记录序号 seq   = {seq if seq is not None else '(由槽位反查未命中)'}")
    print(f"  改写位置           = {target}，{write_len} 字节，填充 0x{args.byte:02X}")
    print(f"  头 magic/序号      = 0x{magic:04X} / {hseq}（"
          f"{'完好' if magic == logstore._MAGIC else '已破坏'}）")
    print(f"  载荷 CRC 校验      = {'仍通过（异常！）' if crc_ok else '失败 -> 续读将标为损坏'}")
    if iso_slot != logstore.ISO_NONE:
        print(f"  当前卷已有隔离槽   = #{iso_slot}（序号 {state['iso_seq']}）；"
              f"每卷限一个，再次隔离会被拒绝。")
    print("-" * 64)
    if seq is not None:
        print("下一步：")
        print(f"  1) 打开 http://localhost:8000/ 续读页，应看到序号 {seq}、"
              f"物理槽 #{slot} 的红色损坏行；")
        print(f"  2) 提交隔离（序号与槽号必须同时正确）：")
        print(f"     curl -s -X POST http://localhost:8000/isolate \\")
        print(f"       -H 'Content-Type: application/json' \\")
        print(f"       -d '{{\"seq\": {seq}, \"slot\": {slot}}}'")
    else:
        print("下一步：在续读页确认该损坏行显示的序号与槽号，再 POST /isolate。")
    print("=" * 64)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
