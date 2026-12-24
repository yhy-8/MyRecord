# MyRecord 服务端（中枢 + 云端 AI，零端口监听）

数据中枢与云端 AI：条目合并/对账/垃圾桶、每日总结、自然周报、自然月报与每周自动备份。
**不监听任何网络端口、不需要 TLS 证书或 token、服务端不做任何额外 SSH 配置**。模型密钥只存服务端（单一模型配置）。

## 安装与启动

服务端实际部署的就是本文件夹（默认名为 `server`，可按需重命名）。在其上一级目录执行：

```bash
cp server/config.example.yaml server/config.yaml   # 填入单一 model.api_key
sudo python -m server.main deploy                  # 自建 venv + 装依赖 + 启动后台 AI/备份 systemd
```

前台临时调试（仅跑后台 AI 调度与备份，无网络端口）：

```bash
pip install -r server/requirements.txt
python -m server.main run
```

## 子命令

```text
python -m server.main run                                              启动后台 AI 调度与每周自动备份（无端口监听）
python -m server.main stdio                                            SSH 同步会话入口（stdin/stdout JSON-Lines，由客户端 SSH 自动调用）
python -m server.main import --records 路径                            整文件导入既有 Records
python -m server.main report --kind weekly|monthly --date YYYY-MM-DD   手动生成周/月报（同流程，直接覆盖）
python -m server.main deploy                                           一键安装并启动 systemd 后台服务（需 root）
```

## 配置（单一模型 + 固定退避重试）

- `server.data_dir`：数据空间路径（默认 `./data`）。
- `model`：**单一模型对象**（`name` / `model_id` / `api_url` / `api_key` / `json_mode` / `reasoning_effort`）；所有 AI 任务（日总结/周报/月报）统一按 `reasoning_effort` 控制 thinking（模板默认 `"high"`，留空则关闭/不下发），不再支持多模型切换。
- `automation`：自动任务开关（`enabled` / `daily_summary` / `weekly_report` / `monthly_report`）。
- **重试策略固定内置（非配置项）**：60 秒调度粒度，按 `1分 → 5分 → 15分 → 30分 → 之后每 1 小时` 阶梯退避，共 **24 次重试**，总跨度 **20 小时 51 分钟**（保守覆盖 20 小时以上）。

## 代码总览

| 文件 | 职责 |
|---|---|
| `main.py` | CLI：`run` / `stdio` / `import` / `report` / `deploy` |
| `config.py` / `config.example.yaml` | 数据目录与单模型运行配置模板 |
| `hub/stdio.py` | 单线程 SSH stdio JSON-Lines 同步会话（无后台推送线程） |
| `hub/store.py` | 权威存储：`Records/<今天>.md` 整文件即唯一事实源（无内存缓存、无 `state.json`），跨进程 `.journal.lock` 互斥 |
| `hub/render.py` / `hub/atomic_write.py` | 日记格式渲染/解析与原子写 |
| `hub/backup.py` | 内置每周自动备份调度（子进程执行 `deploy/backup.sh`） |
| `ai/` | 云端 AI（单模型配置、OpenAI 兼容请求、单次 Report Agent、固定阶梯退避自动化调度、有界日志） |
