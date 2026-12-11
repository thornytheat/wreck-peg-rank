# 数据契约与接口规范

## 1. 领域实体与字段约束

### 1.1 舱木样件与 PEG 候选方案 (`TimberPlanRecord`)

| 字段 | 类型 | 物理含义与边界 |
| :--- | :--- | :--- |
| `specimen_id` | `str` | 沉船舱木样件唯一编号（空字符串视为填充空槽） |
| `plan_code` | `str` | PEG 加固方案编码（如 `PEG-400-A`、`PEG-1500-B`） |
| `tank_slot` | `str` | 文保浸泡槽位号（如 `TANK-01-S03`） |
| `desalt_hours` | `float` | 脱盐后进入浸泡时间点（小时），裁剪窗口默认 `[24.0, 720.0)` |
| `max_moisture_pct` | `float \| None` | 最大含水率（%），合法区间 `[40.0, 750.0]` |
| `basic_density_g_cm3` | `float \| None` | 基本密度（g/cm³），合法区间 `[0.06, 1.15]` |
| `peg_molecular_weight` | `float \| None` | PEG 平均分子量（Da），常见 `400 / 1500 / 4000` |
| `bath_temp_c` | `float \| None` | 浴液温度（°C），安全区间 `[15.0, 75.0]` |
| `bath_conc_pct` | `float \| None` | 浴液浓度（%），安全区间 `[2.0, 70.0]` |
| `soak_duration_h` | `float \| None` | 预计浸泡周期（小时） |
| `chloride_ppm` | `float \| None` | 残留氯离子浓度（ppm），上限 `1200.0` |
| `volume_dm3` | `float` | 样件体积（dm³），`<= 0` 视为无效空槽 |
| `thickness_mm` | `float` | 舱木截面厚度（mm），`>= 180.0` 触发龙骨厚材识别 |
| `is_keel_hardwood` | `bool` | 是否古船龙骨硬木珍贵样件 |
| `is_padding` | `bool` | 是否微批补齐占位记录（不参与统计、梯度与排名） |
| `target_retention` | `float` | 实验观测尺寸稳定率标签（范围 `[0.0, 1.0]`） |
| `rule_epoch` | `str` | 绑定的加固规则代次标识（如 `peg-v2.1`） |

### 1.2 数值与等价不变量

1. **空槽零污染**：向任意批次插入任意数量的 `is_padding=True` 或空编号占位项后，归一化统计量、有效样本计数、累积梯度、更新后权重与排序清单必须完全一致。
2. **五态执行等价**：同一有效样件集合分别以单条逐一提交、固定微批切分、整批一次提交、随机乱序排列、多槽分片独立归约后再合并五种方式执行，最终累积梯度、更新后权重及重排结果最大残差不超过 `1e-11`，且方案排序完全一致。
3. **极端数值稳健性**：特征输入含缺失哨兵（`-999.0`、`-9999.0`、`NaN`、`Inf`、`None`）、极大/极小尺度（`1e120`、`1e-120`）或零方差列时，标准化输出保持有限浮点数；大偏移量（`1e9 + delta`）二阶矩归约无有效位抵消失真。
4. **规则代次隔离**：不同 `rule_epoch` 的批次不得混入同一梯度累加器；切换至新代次时自动清零未落盘旧累加器并记录换代计数。
5. **同分稳定排序**：候选方案得分差在 `1e-12` 以内时，按 `(plan_code ASC, specimen_id ASC, tank_slot ASC)` 确定性打破平局。

## 2. SQLite WAL 持久化契约 (`hull_archive`)

- 开启 `PRAGMA journal_mode=WAL`、`PRAGMA busy_timeout=5000` 与 `PRAGMA foreign_keys=ON`。
- **批次幂等**：相同 `batch_id` 且载荷摘要相同直接返回既有回执，不重复步进权重；相同 `batch_id` 但摘要不同抛出冲突错误。
- **乐观锁**：权重检查点以 `revision` 递增版本控制，陈旧修订号更新抛出乐观锁冲突异常。
- **迟到槽位撤回**：按 `shard_id` 原子标记撤回并回滚至基线检查点，仅重放剩余有效槽位，输出权重与从未摄入该槽位时等价。

## 3. HTTP JSON API 契约

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /healthz` | 返回服务存活状态与当前档案统计摘要（含榜/复测/漂移基线计数） |
| `GET /routes` | 返回所有可用 API 路由定义 |
| `POST /wreck/peg/rank` | 提交舱木与 PEG 候选方案批次，返回精排清单、更新后权重、批次幂等回执、残差对账与**逐件榜** |
| `GET /wreck/archive` | 查询规则代次、最新检查点修订号、已归档批次与有效/撤回槽位状态、榜版本计数 |
| `GET /wreck/boards` | 查询某代次当前逐件榜、不可变榜版本历史；`board_id` 取旧榜快照；`specimen_id` 取单件跨版本榜史（别名 `/wreck/specimen-boards`） |
| `GET /wreck/board-reconciliation` | 以 `old_board_id`（可选 `new_board_id`，缺省对当前榜）对账两版榜的推荐迁移与评分残差 |
| `POST /wreck/shards/retract` | 按 `shard_id` 撤回故障或污染浸泡槽并回滚重算排序权重，同时发布新榜版本 |
| `POST /wreck/retests` | 提交晚到复测（`retest_id` 幂等、`items` 观测），登记复测台账、按覆盖值重放有效槽位、发布新榜并返回旧榜对账（别名 `/wreck/retest`、`/wreck/peg/retest`） |
| `POST /wreck/drift/baseline` | 按 `probe_id`/`tank_slot`/`probe_key` 登记探头零点漂移基线（偏移/观测-参考/阈值/状态），立即用当前权重重投影并发布新榜（别名 `/wreck/drift/calibrate`、`/wreck/probe-drift`） |
| `POST /wreck/boards/reconcile` | 同上对账能力的 JSON body 版本 |
| `POST /wreck/rules` | 注册或切换加固规则代次配置 |

## 3.1 三期契约：逐件出榜、牌号温区与漂移/晚到复测

1. **每件舱木单独出榜**：`specimen_board` 按 `specimen_id` 分组，组内沿用 `(score 量子桶, plan_code ASC, specimen_id ASC, tank_slot ASC)` 的确定性次序并给出 `board_rank`；榜集合按 `specimen_id ASC` 输出。每件榜的 `recommendation` 是组内第一个同时满足以下条件的方案：衰减闸门 `gate_weight > 0`、读数信任状态属于可靠族、浴温落在该方案牌号温区闭区间内。无合格方案时 `recommendation=null` 且 `recommendation_status="blocked_no_reliable_eligible_plan"`。
2. **牌号温区闸门**：牌号由 `plan_code` 中的 PEG 分子量数字令牌（兼容 `PEG-0400` 前导零）或 `peg_molecular_weight`（±2% 容差）解析到 `config/peg_grades.json` 的 `grades`；`bath_temp_c` 必须落在 `[min_temp_c, max_temp_c]`（含边界）。越界方案保留在榜中并标记 `grade_temp_in_range=false` 与 `ineligibility_reasons=["grade_temp_out_of_range"]`，但不能成为推荐；温度缺失/哨兵不臆造越界。
3. **读数可靠性与探头漂移**：信任状态规范为 `reliable / drifted / pending_retest`（兼容 `reading_status`、`trust_status`、中文“漂移/可靠/待复测”及 `retest_confirmed/retest_corrected` 等别名）。裁决优先级：晚到复测结论 > 记录自带声明（含 `drift_detected`、`drift_offset_c` 超阈）> 持久化探头/槽位漂移基线 > 默认可靠。漂移基线按 `probe:{probe_id}` 或 `slot:{tank_slot}` 建键，`|zero_offset| > threshold`（默认取 `timber_limits.json:probe_drift_zero_threshold=3.0`）判漂移。可靠性是跨规则代次的物理事实，所有代次的榜投影与复测重放都 consulted 同一台账；梯度累加与检查点仍严格按 `rule_epoch` 隔离。
4. **晚到复测生效语义**：`POST /wreck/retests` 以 `retest_id` + 载荷摘要幂等（同 id 不同摘要抛 `BatchConflictError`/HTTP 409）。复测项可带修正测量值（`bath_temp_c` 等 11 个特征字段）与 `verdict/reading_status`；生效时把覆盖叠加到档案中该代次全部有效槽位的原始记录副本（冻结记录不改写，旧榜可对账），按提交顺序逐槽位重放微批归约与步进，经乐观锁原子推进检查点并发布新榜版本；权重与“从一开始就摄入修正后记录并按同序分批”的整批结果一致。仅判定漂移而无修正值时，权重不变、推荐层立即剔除失准方案。
5. **旧榜可对账、并发不复活**：每次批次提交、复测、漂移登记、槽位撤回都在 `board_snapshots` 写入不可变榜版本（`board_id` 确定性、`board_version` 单调、内容 SHA-256 摘要、父榜 id），`current_boards` 指向当前榜；批次/复测回执只存 `board_ref`，重放时从榜快照水合完整榜。`reconcile_boards` 输出每件标本推荐键迁移、原因（如 `reading_drifted`、`grade_temp_out_of_range`）、条目次序变化与评分残差。管线级 `RLock` 串行化高层级读改写，存储层以 SQLite 事务 + 检查点乐观锁兜底；复测重放遇陈旧修订号自动重试，并发换版/重复复测不会把已被复测或漂移基线否定的推荐带回当前榜。
6. **中断续跑与乱序等价**：批次以 `batch_id`+摘要幂等，中断后重提返回既有回执并水合榜；复测/撤回从 SQLite 槽位账本全量重放。`conserve_audit.verify_board_equivalence` 在整批/单条/微批/乱序/分片/中断续跑（把待归约定点缓冲转入新累加器后续跑）六态下比较权重、逐件推荐键、榜内完整次序与榜摘要，最大残差 ≤ `1e-11` 且摘要唯一。新增榜/信任/对账路径全部 O(N log N) 以内、流式复用既有定点归约，不新增第三方依赖；端到端耗时与 `tracemalloc` 峰值内存相对基线的增幅保持在两成以内（仓库自带 `bench` 基准路径行为不变）。

## 4. 二期契约演进预留

- `TimberPlanRecord` 预留阶段序列标识与遗址编号扩展位，便于后续接入多阶段 PEG 阶梯升温曲线与跨馆联邦档案同步。
- `hull_archive` 检查点快照结构已采用 JSON 序列化权重与元数据扩展槽，可在不破坏既有 SQLite 表结构的前提下兼容后续新增特征维度与在线探头漂移基线。
