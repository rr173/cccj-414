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
  case.py       订单收敛主流程（R1–R13）+ 借展/押金 Sandbox 委托
  loan.py       展务库借展周转：到库登记 / 预约排期 / 领样 / 归还 / 营业日
                + 借展押金担保账户（开户 / 出资 / 范围覆盖 / 退款 / 赔付扣款）
                + 事故隔离与放行（登记封存 / 补证 / 现场验净 / 借展门禁）
  accident.py   事故的纯推理层：把固定操作清单 + 已知先后关系枚举成完整顺序，
                逐件样品判定确定串色 / 可能串色 / 确定洁净，并给出两条见证顺序
  state.py      快照与重建
demo/
  demo_cases.py          A–F 六个场景的人读演示（--json 输出审计轨迹）
  loan_demo.py           借展周转三场景（领样影响他单 / 逾期 / 分件归还）
  deposit_demo.py        押金结算可复跑财务案例（同额两出资退款对比 + 赔付后担保核对）
  convergence_matrix.py  状态收敛矩阵
  accident_demo.py       事故隔离与放行可复跑案例（同一份接触记录补先后证据后
                         改变可领出的样品；--json 写 accident_audit.json）
cases/
  test_core.py           46 个行为测试
  test_loan.py           25 个借展周转测试
  test_deposit.py        25 个押金担保结算测试（含与穷举参考一致的扣款算法对照、多进程并发）
  run.py                 无 pytest 环境下的运行器
```

## 运行

```bash
python3 demo/demo_cases.py            # 六个场景
python3 demo/demo_cases.py --json     # 另写 demo/audit_trail.json
python3 demo/loan_demo.py             # 借展周转三个场景
python3 demo/deposit_demo.py          # 押金结算财务案例（内置断言；--json 写 deposit_audit.json）
python3 demo/convergence_matrix.py    # 旧包判定 × 更正的收敛矩阵
python3 cases/run.py cases/test_core.py
python3 cases/run.py cases/test_loan.py
python3 cases/run.py cases/test_deposit.py
python3 cases/run.py cases/test_accident.py   # 25 项
python3 demo/accident_demo.py
python3 demo/accident_demo.py --json      # 另写 demo/accident_audit.json
# 一次性跑全部 121 个测试:
python3 cases/run.py cases/test_core.py cases/test_loan.py cases/test_deposit.py cases/test_accident.py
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
| `pickup_loan(loan_id, [{booth_id,sample_id}], request_no)` | 开始日整单领样，写交接回执（担保单额外校验上限与覆盖） |
| `return_loan_samples(loan_id, [sample_id], request_no, compensations=None)` | 按回执分件归还；担保单传每件最终赔付（分）即触发押金扣款结算 |
| `advance_business_day(request_no, steps=1)` | 单向推进营业日（失约 / 逾期判定） |
| `list_loans(status=None)` / `loan_status(loan_id)` | 查各单已排上 / 候补 |
| `list_handover_receipts(include_returned=True)` | 查交接回执 |
| `unreturned_samples()` / `list_warehouse_samples()` | 查未归还样品 / 全库样品 |
| `loan_audit()` / `report()["loan"]` | 借展不变量审计 |

**幂等**：写操作用请求号重送——同号同内容返回原结果，同号改内容拒绝。
所有变更在一把进程内锁 + 磁盘 `flock` 内校验后，每次写操作在锁内从磁盘
重读权威文档再做单次原子落盘（tmp+fsync+rename），重启后
`Sandbox.from_snapshot` 经由同一磁盘恢复，请求号记录一并保留；线程与多进程
并发都等价于某个逐笔办理顺序，实物状态与对应款项在同一份文档里一次提交，
不会只办成一边。

## 借展押金结算（担保账户，loan deposit guarantee）

同一轮巡展的数笔借展可由不同赞助方共同出押金，且有的赞助方只为其中几笔
担保。`LoanDesk` 在原借展流程之上增加**担保账户**层；所有款项本地模拟、
一律**整数分**记账（金额参数拒绝浮点数与布尔值）。未纳入账户的借展流程
完全不变。

### 生命周期与硬规则

1. **开户 `open_guarantee_account(loan_ids, caps, request_no)`**：领样前把一组
   **未跨过开始日**（`start_day >= today`）的 `scheduled`/`waitlist` 预约纳入
   同一账户；同时登记账户可担保的样品编号与每件**正整数赔付上限**（分）。
   样品须已到库登记；每单只能加入一个账户（`Loan.account_id` 反查）；
   **开户后成员组与上限表固定**，没有增删/改上限的入口。
2. **登记出资 `register_contribution(account_id, contrib_id, sponsor,
   amount_cents, loan_ids, request_no)`**：逐笔登记账户内**唯一**出资编号、
   出资方（即退款收款方）、正整数金额与**固定担保范围**（一个或多个账户成员
   借展单）。同一出资款可在范围内分给多单，一单也可由多笔款共同担保；范围
   登记后不可改。
3. **领样门禁**：账户内预约仍走原 `pickup_loan` 整单交接；额外要求——
   * 实际交出的每件样品都必须在账户上限表中，否则整单拒绝、无回执、无部分交接；
   * 以每件上限为该单的赔付需求，用**范围约束最大流**判定：账户内各笔出资的
     `剩余 = 登记额 − 已退 − 已扣赔付` 能否在各自担保范围的边上，同时覆盖
     **本次新交出的全部样品 + 账户内此前尚未归还的全部样品**。
   可行即交接；`HandoverReceipt` 快照 `account_id` 与当时上限。未领样预约
   不在任何回执上，因此不占款。覆盖安排每次实时求解，**担保留额可在合资格
   出资间重新安排**（查询接口返回一套可行分配，仅作对账展示，不作冻结）。
4. **退款 `refund_contribution(account_id, contrib_id, amount_cents,
   request_no)`**：把指定金额退回原出资方并写 `RefundRecord`（含收款方）。
   退款后对当前在外件重跑范围覆盖流，不满足则**整笔拒绝**并给出该笔当前
   单独最大安全退款额；即使账户总余额足够，也逐笔考虑其担保范围。
   `contribution_status(...)["max_refundable_cents"]` 用二分求该笔单独最多
   能退的整数分。
5. **赔付归还 `return_loan_samples(loan_id, ids, request_no,
   compensations={sid: 最终赔付分})`**（或 `settle_guaranteed_return(loan_id,
   [{"sample_id","compensation"}], request_no)`）：库管给出本次收回样品与每件
   最终赔付额，完好件填 `0`，且 `0 <= 赔付 <= 该件上限`。归还后该件上限占用
   立即释放，赔付从担保该单的出资中**实际扣除**（`DeductionLine` 逐笔留痕，
   汇总回 `contrib.deducted`），并要求剩余余额仍覆盖其余在外件。
6. **扣款优先级（确定性）**：同一笔归还内，槽位顺序为
   **样品编号字典序升序 → 该单合资格出资的登记序号 `seq` 升序**。每个槽位
   的扣款以"该件尚未支付赔付额"和"该出资剩余"为上限，取**仍能付清本批全部
   赔付且保住其余在外担保的最大值**：以联合可行性流（本批赔付需求只能走尚未
   确定的优先槽位边；其余在外件上限走全部范围边；出资余额为源容量）为预言机，
   先取一个可行锚点流，再在投影整数区间上二分上界。该贪心结果与小规模实例的
   全穷举字典序最大向量在 `cases/test_deposit.py` 的随机对照测试中完全一致
   （另在 `/tmp` 原型做过 9000+ 随机实例核对）。
7. **追溯与查询**：
   * `list_guarantee_accounts()` / `guarantee_account(aid)`：账户全貌、上限、
     各出资剩余/已退/已扣/最大可退、当前覆盖与可行分配；
   * `contribution_status(aid, cid)`：单笔出资余额、单独最大可退、退款与
     扣款明细；
   * `list_contribution_refunds(aid=None)`：已退金额与收款方；
   * `receipt_guarantee_query(receipt_id)`：凭交接回执查每件在外担保（上限）
     与已扣赔付的来源（出资编号、金额、优先级、归还单）。
   归还始终追溯原交接回执；同一实物归还后再次借出，按新交接回执单独计算。
8. **审计**：`LoanDesk.audit()` 增加账户成员/反查一致性、上限与金额正整数、
   `登记额 = 已退 + 已扣 + 剩余`、退款/扣款流水汇总、每笔归还"赔付额 = 各
   扣款来源之和"、以及当前范围覆盖可行性等不变量；`sb.report()["ok"]` 一并
   包含。

### 接口一览（Sandbox 委托；写操作均带 request_no）

| 方法 | 作用 |
|---|---|
| `open_guarantee_account(loan_ids, caps, request_no)` | 开户：固定成员组 + 样品赔付上限（分） |
| `register_contribution(aid, cid, sponsor, amount_cents, loan_ids, request_no)` | 登记一笔固定范围出资 |
| `refund_contribution(aid, cid, amount_cents, request_no)` | 提前退款；覆盖不足整笔拒绝 |
| `return_loan_samples(loan_id, ids, request_no, compensations=...)` | 归还并按优先级结算赔付扣款 |
| `settle_guaranteed_return(loan_id, items, request_no)` | 上一行的 `[{"sample_id","compensation"}]` 形式 |
| `guarantee_account(aid)` / `list_guarantee_accounts()` | 账户与覆盖全貌 |
| `contribution_status(aid, cid)` | 出资剩多少钱、单独最多退多少、流水 |
| `list_contribution_refunds(aid=None)` | 已退金额与收款方 |
| `receipt_guarantee_query(receipt_id)` | 凭回执查在外担保与扣款来源 |

财务入口另有同义名 `open_deposit_account / register_deposit_contribution /
refund_deposit / deposit_account / deposit_status / list_deposit_refunds /
receipt_deposit_query`（`LoanDesk` 上同名别名亦可直接调用）。

### 可复跑财务案例

`python3 demo/deposit_demo.py` 在全新临时磁盘上演出并以断言核对：

* 五件样品、三笔同窗口借展组成一个账户；C1（5000 分，担保甲+乙，且是乙展
  S2 上限 4000 的唯一担保款）、C2（12000 分，仅担保甲）、C3（4000 分，仅
  担保丙 S4 上限 3000）。领样后各笔单独最大可退为 C1=1000、C2=2000、
  C3=1000。
* **同一金额 1500 分从两笔不同出资退款**：从 C1 退被整笔拒绝（提示最大安全
  1000），从 C2 退成功（剩余 10500，退款后仍覆盖全部在外件）——账户总余额
  足够也不能跨范围调剂。
* 甲展归还 S1（最终赔付 1000）与 S3（4000）：按优先级 S1 的 1000 扣 C1；
  C1 剩余 4000 必须留给独保的 S2，故 S3 的 4000 最大安全扣款在 C1 槽位为 0，
  改由 C2 承担。赔付后其余在外件 S2(4000)+S4(3000)=7000 仍足额覆盖；
  重启后款项/实物一致、请求号重放原结果。

`cases/test_deposit.py`（25 项）覆盖开户/出资门禁、范围覆盖原子拒绝、同额
退款对比、最大安全拆分、字典序×登记序、分件归还来源汇总、零赔付、再借新
回执、请求号幂等/改内容拒绝/失败不占号、重启恢复、线程并发线性化，以及
**6 个独立进程对同一磁盘并发退款**（24 笔 100 分请求在 C3 的 1000 分安全
退款边界上恰好 10 笔成功、14 笔拒绝，新进程读到的终态与审计一致）；扣款
贪心另与小规模实例的全穷举字典序最大向量随机对照一致。

## 事故隔离与放行（accident.py + loan.py，巡展工装沾色事故）

巡展工装沾到颜料后，经手样品可能串色。事故登记在封存时固定一宗事故，之后只
能补充先后证据；隔离与放行直接作用于借展排期和实际领样门禁。

### 关键语义

* **登记封存 `register_accident`**：一宗事故 = 一件起初带颜料的工装（案内编号）
  + 同一天、封存前实际发生的操作（最多 12 条）+ 已知操作先后关系。每条操作有
  自己的编号，`contact` 是「一个样品与一件工装接触」，`clean` 是「对一个样品或
  工装验净」。样品用既有到库编号，工装用案内编号。除起初带颜料的那件工装外，
  其余对象起初洁净。**登记时的排列顺序不算证据**；`day` 只能是当天或更早，
  封存后操作清单固定，之后只能 `add_accident_orderings` 补充先后关系。
* **串色传播模型**：走完一个完整操作顺序时，接触只要一方带颜料，接触后双方都
  带颜料；验净使指定对象从该时点起洁净，直到再次沾染。确定 = **所有**符合现有
  证据的完整操作顺序都有同一结论。每件样品判为 `certain_contaminated` 确定串色、
  `possible` 可能串色、`certain_clean` 确定洁净。
* **两条见证顺序**：对 `possible` 的样品，报告分别给出一条封存时串色、一条封存
  时洁净的完整操作顺序，供质检员复核；封存时的判定与见证顺序以
  `sealed_verdicts` / `sealed_witnesses` 留在事故记录上。
* **补证**：`add_accident_orderings` 追加关系，逐次重算判定。新增关系若与原证据
  无法同时成立（成环 / 无完整顺序）则**整次拒绝**，一条也不写入；后补证据可以
  改变事故判定与可领出的样品。
* **隔离门禁**：判定为确定串色或可能串色的样品
  * 从借展排期中移除（`_match_booths` 不再选它），
  * 库管实际领样 `pickup_loan` 整单拒绝，
  * 若已借出：`list_isolated_out_samples()` 列出当前持有人与实际交接回执；
    借出样品**可以照原规则归还**，但归还本身不解除隔离；交接回执不被改写。
* **放行**：样品实际在库时，质检员可按事故登记一次现场验净
  `field_clean_sample`，解除**该事故**的隔离，同时保留封存时的判定和证据。
  `list_isolated_out_samples` / `sample_loanability` 的隔离来源逐宗列出；仍有另一
  宗事故要求隔离的样品仍不可借。补证使样品确定洁净时自动恢复借用。
* **排期重排**：隔离或放行变化后，借展排期按**原预约优先级**（登记先后 `seq`）
  重排，不改写已发出的交接回执；`loan_scheduled` 事件记录换样与重新排上。
* **查询入口**：`accident_status(aid)` 每件样品的判定 + 两条见证顺序；
  `list_accidents()`；`isolation_report()` 当前隔离与来源；
  `sample_loanability(sid)` 库管能否实际领出；`list_detained_samples()` 在库但被
  隔离的样品；`list_isolated_out_samples()` 已借出但仍需隔离的样品。
* **持久化与并发**：事故记录与隔离状态写进 `LoanDesk` 的**同一份权威文档**
  （原子落盘），在原有进程锁 + 磁盘 `flock` 内单次提交；写操作沿用请求号规则，
  重启后判定、隔离和排期一致，并发办理等价于某个逐笔顺序。

### 接口一览（Sandbox 委托；写操作均带 request_no）

| 方法 | 作用 |
|---|---|
| `register_accident(initial_painted_tooling, operations, request_no, *, registered_by, orderings=None, day=None)` | 登记并封存一宗事故，返回各样品判定与见证顺序 |
| `add_accident_orderings(accident_id, orderings, request_no)` | 补充先后关系；与原证据不兼容则整次拒绝 |
| `field_clean_sample(accident_id, sample_ids, actor, request_no)` | 质检员现场验净（须实际在库），解除该事故隔离 |
| `accident_status(accident_id)` / `list_accidents()` | 事故判定、见证顺序、封存判定、现场验净回执 |
| `isolation_report()` | 案中每件样品当前是否须隔离及隔离来源 |
| `sample_loanability(sample_id)` | 库管查询：能否实际领出，不能则给出拦截事故 |
| `list_isolated_out_samples()` | 需隔离却已借出的样品：持有人 + 交接回执 |
| `list_detained_samples()` | 因隔离从排期移除、仍在库的样品 |

判定为 `accident.py::analyze` 的纯函数：以（已执行操作集，沾染状态位集）
为状态做广度优先枚举，至多 12 条操作时状态空间很小；同一函数也产出每件样品的
两条见证顺序，封存判定与补证后的重算结果都可复跑。

### 可复跑案例

`python3 demo/accident_demo.py` 在全新临时磁盘上演出：同一份接触记录
（工装验净 + 三次接触）在**不补充**先后关系时三件样品都只是可能串色、全部从
排期移除；补上「先接触 S1、再验净、再接触 S2/S3」后，S1 确定串色继续隔离，
S2/S3 确定洁净恢复借用，排期按原预约优先级重排；再演示已借出样品的持有人与
回执、归还不解除隔离、现场验净只解除本事故（另一宗事故仍隔离）、以及不兼容补
证整次拒绝。`--json` 另写 `demo/accident_audit.json`。


## 借展测试覆盖（25 项，摘要）

首发箱到库门禁（未发 / 回执丢失待核 / 已证实寄出 / 更正版首发可登记 / 补寄箱
拒绝）；整箱登记、样品编号唯一、每袋一次入库；登记先后的严格排期优先级与
候补；品类匹配、区间重叠与首尾相接；多展位整体分配（二分图匹配）；领样只在
开始日、整单、品类匹配；实际领样触发未领单换样；会使已排上他单不可满足的
交接整单拒绝且无部分交接；回执不受后续重排影响；跨开始日失约释放占用；逾期
移出规划可用量、实际归还后恢复并当天可再借；分件归还与重复归还拒绝；请求号
同内容幂等（含重复重送结果一致）/ 改内容拒绝 / 失败不占用请求号（含重启后）；
并发写一致顺序；重启可查；审计能发现被篡改的排期与在外样品状态。
