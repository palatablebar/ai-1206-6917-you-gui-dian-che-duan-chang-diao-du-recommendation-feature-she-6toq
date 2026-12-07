# 契约与接口规范 (`tram_depot_feats`)

## 1. 联锁特征跨代契约 (`v1` / `v2` / `v3`)

| 版本 | 关键输入字段 | 转换规则 | 规范输出字段 |
|---|---|---|---|
| `v1` | `turnout_position` (`0/1/2`), `aspect_signal` (`R/Y/G`), `speed_limit_kph` | 映射离散位姿与信号严重度；缺失轴计差补 `0.0` | `position_code`, `aspect_severity`, `speed_bin`, `axle_balance_bin` |
| `v2` | `turnout_position` (`NORMAL/REVERSE/MID`), `aspect_signal` (`STOP/CAUTION/PROCEED/SHUNT`), `speed_band` | 按规范编码映射严重度并对齐速度分箱 | `position_code`, `aspect_severity`, `speed_bin`, `axle_balance_bin` |
| `v3` | 全量规范字段 + `shunt_mode` + `axle_counter_delta` + `config_hash` | 校验 `config_hash` 并直接执行分箱与归一化 | `position_code`, `aspect_severity`, `speed_bin`, `axle_balance_bin` |

## 2. 特征时间戳与车号规范

- 车号 `tram_id` 执行 NFKC 规范化与零宽字符清理，保留原始前导零字符串（如 `"0042"` 不转换为整数）。
- 决策时刻 `decision_ts` 与事件时刻 `event_ts` 统一解析为 UTC 时间戳，严格满足 `event_ts <= decision_ts`。
- 禁止传入特征聚合的未来标签字段：`future_on_time_rate`、`realized_punctuality_label`、`next_departure_delay_sec`、`post_dispatch_on_time`。

## 3. 信号断流三级兜底与 OOD 门限

- `L1_LIVE`：信号流在线、心跳延迟 `<= 90s` 且通过物理界限与马氏能量阈值检测（`ood_energy <= 16.0`）。
- `L2_NEIGHBOR`：实时流失效或超期时，读取同一 `config_hash` 下近邻股道在 `<= 600s` 内的有效缓存。
- `L3_BASELINE`：近邻缓存缺失或失效时，回退至 `configs/depot_baseline_stats.json` 中对应股道或 `DEFAULT` 段场历史基线。
- `OOD_REJECTED`：传感器读数出现非有限数、越界物理值或高能量偏离时触发显式拒判并记录原因。

## 4. HTTP API 端点

- `GET /healthz`：健康探针与当前激活契约版本摘要。
- `GET /api/contract/active`：查询当前激活契约版本、`config_hash` 与血缘 DAG。
- `POST /api/contract/upgrade`：携带 `expected_version` 升级契约并广播失效下游缓存。
- `POST /api/contract/rollback`：携带 `expected_version` 回切至指定历史版本。
- `POST /api/features/frame`：组装单趟电车调度特征帧（响应内嵌 `dispatch_score` 评分块）。
- `POST /api/features/batch`：对多趟电车变长序列执行掩码隔离动态拼批组装（每帧内嵌 `dispatch_score`）。
- `POST /api/dispatch/score`：直接返回单趟车的调度评分结果（`status` / `score` / `availability_score` / `reasons`）。
- `POST /api/dispatch/batch`：批量返回每趟车评分结果与 `status_counts`，单车与批量共用同一评分策略。
- `POST /api/stats/welford/fit`：按指定截止时间戳拟合历史 Welford 统计量。
- `POST /api/drift/evaluate`：运行离线 PSI 漂移与断流率评估。
- `GET /api/audit/ledger`：查询哈希链台账与完整性校验结果。
- `POST /api/audit/export`：原子 `os.replace` 导出台账 JSON 快照。

## 5. 调度评分与三态分流 (`dispatch_scoring`)

每趟车在特征帧组装完成后由统一的 `DispatchScorer` 给出百分制调度评分 `score`（以及 `score_01`、`availability_score`、`confidence` 与分项因子），并输出三态裁决 `status`：

| 状态 | 中文标签 | 触发条件（按优先级） | 调度含义 |
|---|---|---|---|
| `NORMAL` | 正常 | `L1_LIVE` 实时流、无 OOD 判定、联锁信号/锁闭安全、时序通道覆盖完整、无哨兵清洗 | 可直接进入自动排序调度 |
| `DEGRADED` | 降级 | 命中 `L2_NEIGHBOR`/`L3_BASELINE` 兜底、原始读数 OOD 但已使用有效兜底、部分时序通道缺失或存在哨兵清洗、道岔处于过渡/反位等谨慎姿态 | 仍给出降级分参与排序，但按档位置信度折扣并记录原因 |
| `MANUAL_REVIEW` | 待人工确认 | `OOD_REJECTED` 传感器拒判；信号为 STOP/R/未知严重度；进路未锁闭；特征覆盖率过低；有历史事件的车断流且道岔位置健康度低于阈值 | 不进入自动排序，转人工确认 |

硬性不变量：

- **OOD 禁正常分**：只要 mux 判定传感器分布外（`tier=OOD_REJECTED` 或 `ood_rejected/ood_reasons/ood_energy` 表明 OOD），单车 `/api/dispatch/score`、`/api/features/frame` 与批量 `/api/dispatch/batch`、`/api/features/batch` 的任何结果都不得为 `NORMAL`；单车与批量走同一个评分 choke point，不存在路径旁路。
- **历史事件 + 断流的可用评分**：当 `stream_guard.kept_event_count > 0`（或请求携带 `historical_events/incident_history` 等）且 mux 进入兜底档位时，`signal_mux.resolved_features` 的五路兜底信号（`headway_sec/dwell_sec/turnout_temp_c/axle_voltage_v/track_circuit_ma`）与 `interlocking.position_code`（连同 `aspect_severity`、`lock_integrity`）均作为显式因子进入 `availability_score` 与总分；结果 `factors` 中回显实际参与的兜底数值、来源股道与道岔编码，`participants` 列出证据字段。
- **降级而非停评**：兜底/部分特征场景不整帧失败，而是计算带置信度折扣的降级分，避免“整帧停评拖住调度”与“沿用残缺特征导致排序失真”两个极端；证据过薄或安全门触发时才升级人工。
- **重试审计幂等**：请求携带 `request_id`（或 `idempotency_key/request_key/client_request_id` 等）时，hub 以 `req:<key>` 作为去重键；未携带显式键时退化为对规范化请求体的 SHA-256 内容指纹 `fp:<fingerprint>`（显式键优先）。去重登记保存在内存与 SQLite 表 `dispatch_request_dedup` 中，记录首次审计的 `audit_seq/frame_id`；同一请求在单车与批量之间重试（或重复调用、批内重复项）只追加一条哈希链审计记录，重试响应带 `deduped=true` 与原始 `audit_seq`，重启进程后仍生效；内容不同的请求（即使车号相同）各自审计。

评分阈值与权重集中在 `configs/tram_feature_policy.json` 的 `dispatch_scoring` 段，可随契约策略调整。CLI 提供 `score` 与 `score-batch --request-file` 两个入口。
