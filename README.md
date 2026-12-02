# 交换机故障本地留存网页（含坏槽隔离）

网关与中心失联期间，在网关侧单进程留存新发生的交换机故障，恢复后由中心续读。
日志为崩溃安全的定长槽位环形存储：最近 64 个序号构成续读窗口、65 个物理槽
（64 窗口 + 1 空闲槽）。当某个日志槽损坏又来不及换卷时，值班员可在续读页
看到损坏记录的**物理槽号**，凭**序号 + 槽号**提交隔离（每卷限一个槽）；
隔离与窗口状态在同一个原子元数据提交中生效，重启后保持；新日志序号连续编号、
写入跳过坏槽；续读分别标注**坏槽缺号**与**覆盖漏号**。

## 运行

```bash
docker compose up --build      # 打开 http://localhost:8000 （含 /healthz 健康检查）
```

无 Docker 时也可直接跑（在 `app/` 目录下）：

```bash
python3 -m venv /tmp/venv && /tmp/venv/bin/pip install -r app/requirements.txt
DATA_DIR=./data /tmp/venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1
```

> 本验证环境无 Docker 守护进程（也无用户命名空间），Docker Compose 未在本机
> 实际 `up`；compose YAML 已解析校验，容器启动命令与 e2e 测试中实测的
> `uvicorn main:app --workers 1` 完全一致。详见文末“未完成 / 注意事项”。

## 接口

| 接口 | 说明 |
|---|---|
| `POST /faults` | 录入 `{device, summary}`，两项 UTF-8 字节合计 ≤ 1024（1 KiB），返回分配的序号 `{seq}` |
| `GET /faults?after=N&limit=L` | 续读：按同一窗口返回 N 之后最多 L 条（L≤64）。每条记录新增 `slot`（物理槽号，损坏行也带）；响应新增 `bad_missing`（窗口内因坏槽隔离缺失的序号区间）与 `isolated`（本卷隔离状态）；`missed` 仍为因覆盖滚出窗口的漏号区间，`window`、`next_after` 不变 |
| `POST /isolate` | 提交隔离 `{seq, slot}`（兼容别名 `POST /faults/isolate`、`POST /isolation`；字段名也接受 `sequence`/`slot_no`/`physical_slot` 等）。成功 200；被规则拒绝返回 409 与 `reason`：`expired`（已滚出窗口）、`slot_changed`（槽号与序号映射不符）、`readable`（记录已可正常读取）、`already_isolated`（本卷已隔离过一个槽）；参数错误 422。同一 `(seq,slot)` 重放幂等返回 `already:true` |
| `GET /isolation` | 当前 `{next_seq, window, isolated:{seq,slot,epoch}|null, slots, usable_slots}` |
| `GET /stats` | 窗口、下一序号、隔离状态、各文件字节数/磁盘块数、112 KiB 预算校验 |
| `GET /` | 值班员网页：录入表单（实时字节计数）+ 续读表（**物理槽列**、损坏红标与“隔离此槽”按钮、覆盖漏号/坏槽缺号分区显示）+ 隔离提交面板与当前隔离状态 |
| `GET /healthz` | 健康检查 |

## 坏槽隔离的存储语义（`app/logstore.py`）

- **提交前校验（全部在进程锁内）**：本卷尚无隔离 → `seq` 必须落在当前窗口
  `[lo,hi]`（否则 `expired`）→ 提交的 `slot` 必须等于该序号在原 65 槽映射下的
  槽号 `(seq-1) % 65`（否则 `slot_changed`）→ 该槽记录必须 CRC/结构校验失败
  （否则 `readable`）。任一不满足都不写任何状态，原窗口原样保留。
- **原子生效**：元数据升级为 v2 体
  `<magic H, next_seq Q, iso_epoch Q, iso_slot H, iso_seq Q>` + CRC（共 32 B），
  仍走 `meta.tmp → fsync → rename meta.dat → fsync 目录` 单提交点。
  `next_seq`（窗口位置）与隔离三元组在同一个 rename 里，崩溃后只能恢复到
  隔离前（meta v1/旧 v2）或隔离后（新 v2）的完整状态；已确认（rename 完成）的
  隔离重启后仍生效。旧版 14 B meta（v1）与无隔离的旧数据卷可直接打开使用。
- **槽位映射**：隔离点记 `epoch = 当时 next_seq`，坏槽号 `b` 永久跳过。
  - `seq < epoch`（隔离前已写记录）：仍用 `slot=(seq-1)%65`，旧记录槽位不动；
  - `seq ≥ epoch`：沿排除 `b` 后的 64 个可用槽环分配，锚点为隔离时的空闲槽
    `(epoch-1)%65`，公式
    `U[(idx_U((epoch-1)%65) + seq-epoch) % 64]`，`U` 为 0..64 去掉 `b`。
    环转满后每次追加恰好覆盖窗口最老一条的槽，坏槽 `b` 永远不被写入。
- **缺号标注**：被隔离绑定的序号 `iso_seq`（隔离时损坏那条）在仍处于最近 64
  序号窗口内时，出现在 `bad_missing=[[q,q]]`，续读表中对应行为 `corrupt` 且
  带稳定槽号；因回绕滚出窗口的序号仍由 `missed`（覆盖漏号区间）报告。
  写满 100 条再隔离窗口内记录时，`missed=[[1,36]]` 与 `bad_missing=[[q,q]]`
  同时出现、分类清晰。
- **元数据损坏兜底**：meta 不可读时扫描 65 槽，先按原映射重建；若发现跳槽映射
  痕迹，则暴力拟合 `(iso_slot, epoch)`（损坏槽 + 完好记录的 `(seq→slot)`
  一致性），连同隔离状态一起重建。
- **磁盘封顶不变**：`faults.dat` 恒为 65×1056 B = 68640 B；meta 32 B、
  meta.tmp 32 B（仅提交瞬间）。实测块占用 73728 B（18×4 KiB），
  含 tmp 也仅约 80 KiB，远低于 112 KiB（114688 B）预算；`/stats` 实时校验。

## 本地模拟单槽损坏的办法

### 方式一：一键自动化实测（推荐）

```bash
/tmp/venv/bin/python tests/test_e2e.py     # 13 组场景、272 项检查全部通过
```

其中 `[9]`–`[12]` 为隔离专项：三拒绝 + 成功隔离 + 两类缺号、
kill -9 重启续读、隔离后绕一整圈、隔离态元数据重建、损坏脚本本身；
`[13]` 验证基线 v1 元数据旧卷直接加载并升级。

### 方式二：用脚本 + curl 手工演练（本机直跑 uvicorn）

```bash
# 终端 A：起服务（Docker 则 docker compose up --build，端口同为 8000）
DATA_DIR=./data /tmp/venv/bin/python -m uvicorn main:app --app-dir app \
    --host 127.0.0.1 --port 8000 --workers 1

# 终端 B：录入 70 条
for i in $(seq 1 70); do curl -s -X POST localhost:8000/faults \
  -H 'Content-Type: application/json' \
  -d "{\"device\":\"SW-$((i%7))\",\"summary\":\"故障$i\"}" >/dev/null; done

# 模拟序号 60 所在物理槽损坏（默认改写载荷头 16 字节，CRC 必失败、头仍可读）
python3 scripts/corrupt_slot.py --data-dir ./data --seq 60
#   输出会给出：物理槽号 #59、序号 60、CRC 失败，并打印可直接复制的 curl。
#   也可 --slot 59 直接指定槽、--byte 0x5A 改填充、--header 改记录头。

# 续读页 http://localhost:8000/ 会看到序号 60 / 槽 #59 的红色损坏行；
# 或用接口核对后提交隔离：
curl -s 'localhost:8000/faults?after=0&limit=64' | python3 -m json.tool
curl -s -X POST localhost:8000/isolate -H 'Content-Type: application/json' \
  -d '{"seq":60,"slot":59}'
```

脚本只改数据槽、不碰元数据，服务运行中即可执行；请只对专用演示数据目录使用。
完整人工演练脚本留痕于验证过程（`/tmp/manual_demo.sh` 的输出见下）。

**用 Docker Compose 时**，数据在命名卷 `faultdata`（容器内 `/data`），
把脚本拷进容器执行损坏，再从宿主机经映射端口提交隔离即可：

```bash
docker compose up --build -d
for i in $(seq 1 70); do curl -s -X POST localhost:8000/faults \
  -H 'Content-Type: application/json' \
  -d "{\"device\":\"SW-$((i%7))\",\"summary\":\"故障$i\"}" >/dev/null; done
docker compose cp scripts/corrupt_slot.py faultlog:/tmp/corrupt_slot.py
docker compose exec faultlog python /tmp/corrupt_slot.py --data-dir /data --seq 60
# 按脚本输出的槽号（序号60 对应槽 #59）从宿主机提交：
curl -s -X POST localhost:8000/isolate -H 'Content-Type: application/json' \
  -d '{"seq":60,"slot":59}'
docker compose restart faultlog     # 验证重启后隔离与窗口仍在
curl -s localhost:8000/isolation
```

## 已实测结果（2026-12-02，本机 Python 3.11 + 依赖按 `app/requirements.txt` 安装）

`tests/test_e2e.py` 全量运行 **13 组、272 项检查全部通过**
（`[7]` 崩溃并发组按崩溃前已确认条数做逐条校验，总数随调度在 ±若干 内浮动；
最后三次完整运行分别为 246（12 组时）、271、272）。原有 8 组基线场景
（编号/1 KiB 边界/窗口漏号/翻页/失败保留窗口/预算/kill -9 提交后不丢/
写入中崩溃/元数据重建）在新引擎上全部保持通过；`[13]` 另验证把 `meta.dat`
降级为基线 14 B v1 格式后，新代码可直接加载旧卷、逐条读回 4 条记录、
续写序号 5 并把元数据原子升级为 32 B v2。

题目要求的三项核对均有真实运行证据：

1. **过期隔离被拒**（用例 `[9]` 与人工演练第 2 段）：写 70 条后窗口 [7,70]；
   损坏序号 10 的槽 #9，再写 71–75 使窗口变为 [12,75]（序号 10 已滚出，
   其槽位被序号 75 正常覆盖）；`POST /isolate {seq:10,slot:9}` 实测返回
   `409 {"reason":"expired","error":"序号 10 已滚出当前窗口 [12, 75]…"}`，
   `GET /isolation` 为 `isolated:null`，窗口仍 [12,75]。
   同组还实测：错误槽号 `{40,40}` → `409 slot_changed`（正确槽 #39）；
   健康记录 `{50,49}` → `409 readable`；缺参/非整数 → 422；
   第二个不同槽 → `409 already_isolated`；同一请求重放 → 200 `already:true`。
2. **隔离后绕一整圈**（用例 `[10]`）：全新目录写 10 条，损坏序号 5（槽 #4）
   并隔离（`epoch=11`）；**先 kill -9 重启**确认状态恢复；随后写 80 条
   （序号 11–90，超过 64 个可用槽）。实测终态窗口 `[27,90]` 共 64 条序号
   连续、全部可读无损坏；每条返回槽号与跳过 #4 的映射公式逐条一致且无一为 #4；
   翻页（每页 10）可取完整窗口；坏槽 #4 载荷处的 `0xCC` 标记 80 次写入后
   原样保留（证明坏槽从未被写）；`/stats` 块占用 73728 B、`within_budget=true`；
   `missed=[[1,26]]`、`bad_missing=[]`（序号 5 已滚出窗口）。
   人工 curl 演练的另一组几何（隔离槽 #59、写至序号 155）终态槽集合恰为
   `[0..58,60..64]`（64 个可用槽整环），`slot59 present? False`，
   坏槽标记 `cccccccccccccccc` 完好。
3. **重启续读**（用例 `[10]` 两次 kill -9 + 人工演练第 5、7 段）：
   隔离提交后立即 `SIGKILL` 并同目录重启，`GET /isolation` 实测恢复为
   `{seq:5,slot:4,epoch:11}`、窗口 [1,10]、`bad_missing=[[5,5]]`、
   损坏行仍为槽 #4，其余 9 条内容一致；绕圈后第二次 kill -9 重启，
   窗口 [27,90] 仍完整，随后录入返回序号 91（人工组返回 156），
   `after=90` 能读到新条。用例 `[11]` 额外验证：隔离并绕环后毁掉 `meta.dat`
   （写 32 个 0xff），重启从槽位拟合重建出隔离 `{slot:7,seq:8}`、
   窗口 [27,90] 与续接序号 91。
4. **模拟工具自测**（用例 `[12]`）：以子进程运行
   `scripts/corrupt_slot.py --data-dir <tmp> --seq 3`，退出码 0、输出
   “载荷 CRC 校验 = 失败”和槽号 #2；运行中的服务立即在 `/faults` 显示
   序号 3 损坏/槽 #2，并据此隔离成功；默认参数损坏最近一条同样成功。
5. **网页冒烟**：`GET /` 200，页面含物理槽列、隔离面板与“隔离此槽”按钮；
   浏览器端渲染逻辑随接口字段一起在测试中校验了关键标记。

## 未完成 / 注意事项

- **Docker 未在本沙箱实跑**：环境内没有 `docker`/`podman` 等运行时、
  无 `/var/run/docker.sock`，且用户命名空间被禁用（`unshare -U` 失败），
  GitHub 上的 Compose 独立二进制下载也被网络中断。已完成：compose YAML 解析、
  字段/结构核对、`app/.dockerignore`、Dockerfile 与 `app/requirements.txt`
  中固定版本在本机 Python 3.11 实际安装成功，且容器 CMD 的同一条 uvicorn
  启动命令被 12 组 e2e 以单 worker 实测。请在有 Docker 的主机执行
  `docker compose up --build` 做最终容器验证（预期 `/healthz` 200、
  命名卷 `faultdata` 持久化）。
- 未做认证/鉴权，假定部署在网关侧受信网络；如需暴露应加反向代理与访问控制。
- 单进程设计，不能多 worker 运行（进程内锁保证一致性；Dockerfile/compose
  均固定 `--workers 1`）。
- 隔离后物理上只剩 64 个好槽对应 64 序号窗口：越过原“空闲槽”相位后，
  追加按严格 64 槽环覆盖窗口最老槽（这是“每卷废一个槽”的几何必然）。
  隔离操作本身与普通追加的原子提交协议不变，已确认的追加/隔离在 kill -9
  重启后均一致；但极端情况下若在一次 `pwrite` 覆盖最老槽的中途掉电，
  该最老记录可能撕裂（元数据回滚到追加前窗口）——基线“写期间绝不触碰已提交
  槽”的额外空闲槽保护在隔离后不再存在。题目要求的“窗口和隔离状态一起恢复
  到操作前或提交后”针对隔离提交，已由同一 meta 原子 rename 保证。
- meta 损坏后的隔离重建是基于槽位内容的拟合兜底，覆盖“一个坏槽 + 正常绕写”
  的常见情形（有用例 `[11]`）；若 meta 与多个槽同时物理损坏，超出可自动
  重建范围，需人工换卷。
- 时间戳为服务器本地 Unix 秒，未做时钟回拨防护（序号不依赖时钟，不影响正确性）。
- 极端情况（整盘坏块、文件系统不保证 rename 原子性）超出设计假设。
