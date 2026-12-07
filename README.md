> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 有轨电车段场调度特征组装与信号断流兜底服务 (`tram_depot_feats`)

基于 Python 3.11 纯标准库实现的轨道交通有轨电车段场调度推荐特征引擎，解决线上调度特征的时间穿越防护、联锁契约跨代兼容、信号机/应答器断流三级兜底与动态批打包一致性问题。

## 核心模块

- `depot_stream_guard`：严格执行 `event_ts <= decision_ts` 时间窗口截断，剥离未来发车正点率标签，并保护车号前导零与空值哨兵。
- `turnout_schema_bridge`：支持道岔/股道联锁特征 `v1 -> v2 -> v3` 跨代映射、分箱对齐及 `config_hash` 失效校验。
- `headway_welford_stat`：单趟 Welford 在线均值/方差统计拟合与标准化，严格隔离历史训练时间窗并对零方差通道安全归零。
- `signal_outage_mux`：信号机/应答器断流三级降级切换（实时流 -> 近邻股道缓存 -> 段场历史基线）与异常物理传感器 OOD 拒判。
- `tram_batch_packer`：动态 Padding 掩码隔离批打包，保证单条推理与动态拼批输出差异 `< 1e-6`。
- `tram_contract_vault`：特征契约版本升版与回切，SQLite WAL `BEGIN IMMEDIATE` 乐观锁、特征血缘 DAG 环路检测及 `config_hash` 广播失效。
- `depot_feat_audit`：特征帧契约血缘与兜底切换哈希链台账，支持同目录临时文件 + `os.replace` 原子 JSON 导出。
- `tram_drift_probe`：离线特征 PSI 分布漂移、断流率与安全正例评估探针。
- `dispatch_scoring`：每趟车调度评分与 `NORMAL`/`DEGRADED`/`MANUAL_REVIEW` 三态分流；OOD 单车/批量均禁正常分，历史事件车断流时兜底信号与道岔位置参与可用评分，并按 `request_id` 对单车/批量重试做审计幂等去重。

## 快速运行

```bash
PYTHONPATH=src python3 -m tram_depot_feats.cli demo
PYTHONPATH=src python3 -m tram_depot_feats.cli degraded
PYTHONPATH=src python3 -m tram_depot_feats.cli score
PYTHONPATH=src python3 -m tram_depot_feats.cli serve --host 0.0.0.0 --port 8000
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

调度评分端点：`POST /api/dispatch/score`（单车）与 `POST /api/dispatch/batch`（批量）；既有 `/api/features/frame`、`/api/features/batch` 的响应帧也内嵌 `dispatch_score` 三态评分块。同一 `request_id` 在单车与批量之间重试只记录一条审计。

## 容器部署

```bash
docker compose up --build
```

服务默认监听容器 `8000` 端口并映射至宿主机 `19417` 端口，健康检查端点为 `GET /healthz`。
