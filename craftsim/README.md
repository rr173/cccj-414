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
  loan.py       展务库借展周转：到库登记 / 预约排期 / 领样 / 归还 / 营业日
  state.py      快照与重建
demo/
  demo_cases.py          A–F 六个场景的人读演示（--json 输出审计轨迹）
  loan_demo.py           借展周转三场景（领样影响他单 / 逾期 / 分件归还）
  convergence_matrix.py  状态收敛矩阵
cases/
  test_core.py           46 个行为测试
  test_loan.py           25 个借展周转测试
  run.py                 无 pytest 环境下的运行器
```

## 运行

```bash
python3 demo/demo_cases.py            # 六个场景
python3 demo/demo_cases.py --json     # 另写 demo/audit_trail.json
python3 demo/loan_demo.py             # 借展周转三个场景
python3 demo/convergence_matrix.py    # 旧包判定 × 更正的收敛矩阵
python3 cases/run.py cases/test_core.py
python3 cases/run.py cases/test_loan.py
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

## 借展周转（loan.py，展务库）

样品实际寄出并到达展务库后，由独立的 `LoanDesk`（自带磁盘 `loan_desk/`、
进程锁与请求号幂等）管理到库后的借展周转。原有寄出 / 对账流程完全不变。

### 关键语义

* **到库登记**：只接受**已确认实际寄出的首发箱**（`confirmed`，或端点磁盘
  证实消费的 `shipped_unacked`；含以更正版实际首发的箱，其 role 为
  first/revision）。整箱一次登记，为每个袋指定样品编号与品类；每袋只能
  入库一次，样品编号全库唯一，整箱成功后才可借展。
* **预约**：借展人给开始日、归还日和若干展位，每个展位列出可接受品类。
  一件实物从开始日到归还日前一天 `[start, return)` 服务同一展位；同一件
  不能覆盖重叠占用（区间首尾相接不算重叠）。
* **排期顺序**：每次影响排期的操作（提交 / 取消 / 领样 / 归还 / 推进营业日）
  后，按预约登记先后（`seq`）逐单判断：只有此前已排上的预约**仍同时满足**、
  且本单所有展位都能满足时才排上，否则候补。未领单可在重排中**换样**。
* **失约**：营业日由库管单向推进；已排上的预约跨过开始日仍未领样即失约，
  其规划占用立即释放。
* **领样**：只在开始日办理，**整单交接**，库管提交每展位实际交出的样品。
  样品必须实际在库且品类匹配展位；交出后此前已排上的其他预约仍须可满足，
  否则整单拒绝且不留任何部分交接。交接回执（实际样品、借展单、出库日）
  一经写出不可被后续重排改动。
* **归还**：按原回执**分件归还**，只有该笔借展尚未归还的样品可办理；归还
  当天即可再次借出。
* **逾期**：规划未来预约时，已借出样品按约定归还日估算可用（归还日当天起
  可排）。到归还日仍未实际收到的，立即从规划可用量移除（`overdue`），直到
  实际归还；已交出的样品继续显示在原借展回执与未归还清单上。

### 接口一览（Sandbox 委托 LoanDesk；写操作均带 request_no）

| 方法 | 作用 |
|---|---|
| `register_arrival(box, [{bag_id,sample_id,category}], request_no)` | 整箱到库登记 |
| `submit_loan(borrower, start, return, [{booth_id,categories}], request_no)` | 提交预约并立即重排 |
| `cancel_loan(loan_id, request_no)` | 取消未领预约 |
| `pickup_loan(loan_id, [{booth_id,sample_id}], request_no)` | 开始日整单领样，写交接回执 |
| `return_loan_samples(loan_id, [sample_id], request_no)` | 按回执分件归还 |
| `advance_business_day(request_no, steps=1)` | 单向推进营业日（失约 / 逾期判定） |
| `list_loans(status=None)` / `loan_status(loan_id)` | 查各单已排上 / 候补 |
| `list_handover_receipts(include_returned=True)` | 查交接回执 |
| `unreturned_samples()` / `list_warehouse_samples()` | 查未归还样品 / 全库样品 |
| `loan_audit()` / `report()["loan"]` | 借展不变量审计 |

**幂等**：写操作用请求号重送——同号同内容返回原结果，同号改内容拒绝。
所有变更在一把进程锁内校验后单次原子落盘（tmp+fsync+rename），重启后
`Sandbox.from_snapshot` 经由同一磁盘恢复，请求号记录一并保留。

## 借展测试覆盖（25 项，摘要）

首发箱到库门禁（未发 / 回执丢失待核 / 已证实寄出 / 更正版首发可登记 / 补寄箱
拒绝）；整箱登记、样品编号唯一、每袋一次入库；登记先后的严格排期优先级与
候补；品类匹配、区间重叠与首尾相接；多展位整体分配（二分图匹配）；领样只在
开始日、整单、品类匹配；实际领样触发未领单换样；会使已排上他单不可满足的
交接整单拒绝且无部分交接；回执不受后续重排影响；跨开始日失约释放占用；逾期
移出规划可用量、实际归还后恢复并当天可再借；分件归还与重复归还拒绝；请求号
同内容幂等（含重复重送结果一致）/ 改内容拒绝 / 失败不占用请求号（含重启后）；
并发写一致顺序；重启可查；审计能发现被篡改的排期与在外样品状态。
