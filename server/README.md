# MyRecord 服务端（中枢 + 云端 AI，零端口监听）

数据中枢与云端 AI：条目合并/对账/垃圾桶、每日总结、自然周报、自然月报与每周自动备份。
**不监听任何网络端口、不需要 TLS 证书或 token、服务端不做任何额外 SSH 配置**。模型密钥只存服务端（单一模型配置）。

## 安装与启动

### 方式 1：单文件 `MyRecord-server.pyz`（推荐，零 `.venv`、零 `pip`）

下载 GitHub Actions 产物 `MyRecord-server`（内含 `MyRecord-server.pyz` 与 `config.yaml` 模板），放进服务器任意目录（如 `/home/myrecord`，目录名可含 `-` 等任意合法字符）：

```bash
# 编辑同级 config.yaml 填入单一 model.api_key
sudo python3 /home/myrecord/MyRecord-server.pyz deploy   # 写入并启动单个后台 AI/备份 systemd
```

升级只需覆盖新的 `MyRecord-server.pyz` 并重启 `myrecord-server` 服务即可。

### 方式 2：从源码运行与部署

服务端源码目录默认名为 `server`（若重命名须为合法 Python 包名，不含 `-`），仅需安装唯一依赖 `pyyaml`：

```bash
pip install -r server/requirements.txt             # 仅 pyyaml
cp server/config.example.yaml server/config.yaml   # 填入单一 model.api_key
python3 -m server run                              # 前台调试
sudo python3 -m server.main deploy                 # 可选：用当前解释器注册 systemd
```

## 子命令

以下子命令均支持 `python3 MyRecord-server.pyz <子命令>` 或 `python3 -m server <子命令>`：

```text
run                                              启动后台 AI 调度与每周自动备份（无端口监听）
stdio                                            SSH 同步会话入口（stdin/stdout JSON-Lines，由客户端 SSH 自动调用）
backup [--dir 备份目录] [--keep 7]               立即用内置 tarfile 打包备份整个 data 目录（默认保留最近 7 份）
import --records 路径                            整文件导入既有 Records
report --kind weekly|monthly --date YYYY-MM-DD   手动生成周/月报（同流程，直接覆盖）
deploy [--user 用户名]                           一键安装并启动 systemd 后台服务（需 root）
```

## 配置（单一模型 + 固定退避重试）

- `server.data_dir`：数据空间路径（默认 `./data`）。
- `model`：**单一模型对象**（`name` / `model_id` / `api_url` / `api_key` / `json_mode` / `reasoning_effort`）；所有 AI 任务（日总结/周报/月报）统一按 `reasoning_effort` 控制 thinking（模板默认 `"high"`，留空则关闭/不下发），不再支持多模型切换。
- `automation`：自动任务开关（`enabled` / `daily_summary` / `weekly_report` / `monthly_report`）。
- **重试策略固定内置（非配置项）**：60 秒调度粒度，按 `1分 → 5分 → 15分 → 30分 → 之后每 1 小时` 阶梯退避，共 **24 次重试**，总跨度 **20 小时 51 分钟**（保守覆盖 20 小时以上）。

## 代码总览

| 文件 | 职责 |
|---|---|
| `__main__.py` / `main.py` | 入口与 CLI：`run` / `stdio` / `backup` / `import` / `report` / `deploy` |
| `config.py` / `config.example.yaml` | 服务端唯一配置源（运行根目录推导、数据目录、单一模型校验与诊断） |
| `hub/stdio.py` | 单线程 SSH stdio JSON-Lines 同步会话（`sync_today` 等 7 个正交操作） |
| `hub/store.py` | `Records/` 唯一写入者：单锁整日 CRDT 合并（`sync_today`）+ AI 总结写入（`update_summary`） |
| `hub/render.py` / `hub/atomic_write.py` | 日记格式渲染/解析与原子写 |
| `hub/backup.py` | 纯 Python 标准库 `tarfile` 内置每周自动备份与手动备份（零外部 shell 脚本） |
| `ai/ai_client.py` | 纯标准库 OpenAI 兼容 HTTP 请求（系统 CA 证书、分离连接/读取超时、错误分类） |
| `ai/reports.py` | 原始记录流提取、每日总结、单次周/月报生成与引用校验 |
| `ai/automation.py` | 单循环文件判定调度与固定 24 次阶梯退避（实时推导状态） |
| `ai/file_lock.py` / `ai/logging_config.py` | 跨进程文件锁与有界滚动日志 |
