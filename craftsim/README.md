# craftsim — 工艺品样品包装桌 · 无硬件模拟发货服务

纯 Python 3（无第三方依赖），所有状态都落在磁盘上，行为可重放、可对账。

## 目录

```
craftsim/
  store.py      原子写 JSON 的独立磁盘 (fsync + rename)
  clock.py      确定性逻辑时钟 / ID 分配器
  stations.py   称台 A、B（各自独立磁盘，可离线写、上线回放）+ 本机缓存
  cubby.py      工位装箱缓存（装箱版本 1/2/3 的容量与布局）
  receipt.py    外部回执端（可"真的收下标签但回包丢失"）+ 旧端（可显式关闭未用标签）
  labels.py     标签池（一次性消耗品）
  supplement.py 补寄需求与补寄标签（原包 / 损坏袋各最多一张）
  ledger.py     只追加、哈希链的账本 + 对账器（只报告、不修复）
  case.py       订单收敛主流程（R1–R13）
  state.py      快照与重建
demo/
  demo_cases.py          A–F 六个场景的人读演示（--json 输出审计轨迹）
  convergence_matrix.py  状态收敛矩阵
cases/
  test_core.py           46 个行为测试
  run.py                 无 pytest 环境下的运行器
```

## 运行

```bash
python demo/demo_cases.py            # 六个场景
python demo/demo_cases.py --json     # 另写 demo/audit_trail.json
python demo/convergence_matrix.py    # 旧包判定 × 更正的收敛矩阵
python cases/run.py cases/test_core.py
```

## 关键语义

* **验重**：整数克，落在 `[low_g, high_g]` 闭区间才算合格；**所有袋**都合格才可发。
* **离线称台**：离线写下的读数落在该台自己的磁盘上，标记 `recorded=False`；
  上线后必须显式 `replay_station()` 才进入本机缓存并参与判定（幂等）。
* **提交寄出**：把标签交给外部回执端。回执端可能**真的收下标签**却丢回包。
  因此本地只在收到 `reply="ok"` 时记"有效回执"。
  `reply="lost"` 一律记为**未知**，不得推断已发，也不得推断未发。
* **更正被接受后**立刻向值班员告示旧包是 **已发 / 未发 / 待核**，证据分级：
  `receipt_ok` / `endpoint_status` / `act`（旧端明确关闭未用）/ `none` / `timeout`。
  **超时永远只是"待核"的一种证据，不能作为"未用"的证明。**
* **分支**：
  * 旧包**未发**（未提交、端点调用前失败、或旧端明确关闭未用）→ 新版（revision）
    用自己的**新标签**做**首次发**。
  * 旧包**已发**（有效回执或端点磁盘确认消费）→ **保留实际发出版本**，
    记录补寄需求；补寄必须等**替换袋新验重合格**且**补寄寄出回执**到位才结案。
  * 旧包**待核** → 暂停，任何新版/补寄寄出都被拒；只能等端点给出明确答复。
* **R10**：同一订单不得既首次发新版、又收到旧包实际发出的有效回执。
  旧包结果一旦证实为"已发"，则本订单永不首次发新版；无关订单互不影响。
* **R13**：补寄标签盖在**实际原包**（同一原包只有一张，多个损坏袋共用）
  和**损坏袋**（每袋最多一张）上。

## 状态

订单：`draft / ready / hold_verify / replace_pending / supplement_ready /
reweigh_pending / await_receipt / closed`。（`await_receipt` 保留给“已按端点
磁盘物理发出、但运输回执为有效回执缺失”的显式要求；默认收敛策略允许在
`shipped_unacked` 下结案并留 advisory，若值班员要求严格回执，可把
`_derive_business_state` 中该分支改为返回 `await_receipt`。）
箱：`awaiting_weigh / void_unshipped / blocked_old_unknown / dispatching /
receipt_lost / shipped_unacked / confirmed`。

`shipped_unacked` 表示"端点磁盘证明标签已被消费、但没有收到运输回执"：
物理上已发，订单可以收敛，但缺回执作为**提示项（advisory）**留在对账结果里；
有效回执后来补送达（`receive_late_receipt`）会把它升级为 `confirmed`。

## 接口一览（Sandbox）

| 方法 | 作用 |
|---|---|
| `create_order(oid, [(bag_id, g)])` | 建单，袋的申报重量 |
| `weigh(oid, bag, station, g)` | 验重（在线/离线都写入该台自己的盘） |
| `station_offline/online` `replay_station` | 离线写、上线、显式回放 |
| `build_box(oid, packing_version, role=..., replaced_box_id=...)` | 装箱并分配本箱标签 |
| `submit_dispatch(oid, box, mode=ok/lose/tls_error/refuse)` | 提交寄出（内部按 R1/R7/R8/R10/R11 门禁） |
| `accept_correction(oid, bag, kind=weight/replace, new_grams=...)` | 质检员更正；立即告示旧包状态 |
| `probe_label(box)` / `close_old_label(box)` | 问旧端 / 旧端明确关闭未用旧签 |
| `sync_receipt_status(box, endpoint_reply=consumed/unused/timeout)` | 显式对账（唯一把"未知"变成结论的路径） |
| `receive_late_receipt(box)` | 丢失的有效回执稍后送达 |
| `confirm_replacement_bag` `build_supplement_box(..., batch_need_ids=[...])` | 替换袋新验重、补寄箱（可批量覆盖同原包的多个损坏袋） |
| `snapshot()` / `Sandbox.from_snapshot(root, snap)` | 重启后基于同一批磁盘恢复并重导状态 |
| `report()` | 账本链校验 + 各订单对账结果（findings / advisories） |

## 测试覆盖（46 项，摘要）

验重区间/边界/非整数拒绝；全袋合格门禁；离线写与回放（含重启后不回放不算）；
回包丢失→待核→超时不得推定→显式对账收敛；端点调用前失败=未发；
旧端明确关闭未用→新版新标签首次发；旧包已发→保留版本+补寄需求；
补寄须替换袋新验重合格+寄出回执；同一损坏袋不重复挂补寄标签、同原包共用一张；
同订单禁止“首次发新版 + 旧包有效回执”（含迟到回执送达）；无关订单不受阻；
一次性标签不可复用、不可跨箱；装箱版本容量；账本链与重放确定性；
对账能发现伪造的重复首发包/多目标补寄标签；快照重启后收敛一致。
