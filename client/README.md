# MyRecord 客户端（薄端）

本地优先的记录客户端：写当天日记、通过本机 `ssh` 管道实时同步到服务端中枢、查看与常用命令。
**不保存模型密钥、不做本地 AI、无需自签证书或 token**。客户端与服务端严格分离、各自独立部署。

## 交互入口

在包含 `client/` 目录的那一层执行：

```bash
python -m client
```

> **全平台通用单文件客户端**见 [.github/workflows/build.yml](../.github/workflows/build.yml)
> （产物 `MyRecord-client`，含 `MyRecord.pyz` + `config.yaml`）：
> Windows / Linux / macOS / Android Termux 共用同一个 `MyRecord.pyz`（纯 Python，内置 `pyyaml` 与 `rich`，无需拷贝源码、无需 `pip install`），直接 `python MyRecord.pyz` 或 `./MyRecord.pyz` 运行；
> `config.yaml`、`../Records`、`../AnalysisReports` 均以 `MyRecord.pyz` 同级目录为基准（**不再生成任何 `state.json` 或 `outbox.json` 辅助文件**）。

## 同步模型（纯 SSH stdio 整日 CRDT 状态同步）

1. **启动即探测并完整同步**：通过本机 `ssh` 拉起服务端 `stdio` 会话，连通后自动执行今天整日 CRDT 合并（`sync_today`）、按 SHA-256 清单对账历史日/垃圾桶与报告。
2. **运行期间自动同步**：维护**一条常驻 SSH 子进程**（同步一问一答，无服务端主动推送），后台仅 1 个同步线程：启动离线或断线时定时重连并完整对账；在线空闲时零流量，有新记录或离线 `/d` 删除落盘后立即同步今天集合。输入线程只写本地 + 唤醒后台，绝不阻塞输入。
3. **只写“今天”（UTC+8，固定非配置项）**：本地 `Records/<今天>.md`（与 `trash.md`）即全部本地状态，无需 `outbox.json`；跨零点未同步的旧内容次日由历史日哈希对账自动以云端覆盖作废。

## 配置

复制 `client/config.example.yaml` 为 `client/config.yaml`（已 gitignore），按需二选一填写：

- **`mode: "config"`**：复用本地 `~/.ssh/config`，只需填写 `ssh.config.host`（主机别名）与 `ssh.remote_dir`。
- **`mode: "direct"`**：强制 `-F none` 不依赖 `~/.ssh/config`，显式填写 `ssh.direct.{host, port, user, identity}` 与 `ssh.remote_dir`。
- **`ssh.remote_dir`**：服务器上**实际的服务所在目录**路径（存放 `MyRecord-server.pyz` 或源码 `main.py` 的文件夹，如 `/home/myrecord`；单文件部署支持任意目录名，也可直接填 `MyRecord-server.pyz` 路径）。

## 命令（共 6 个）

```text
/v [日期]     查看某天本地日记（默认今天；日期：今天/昨天/-N/MM-DD/YYYY-MM-DD）
/c            清屏
/h            帮助
/d            删除本地当天最新一条（离线可用，正文入垃圾桶，联网后自动同步）
/name [名字]  查看/设置设备名（自定义并永久保存；不填则显示当前名字）
/status       查看服务端今日计数与 AI 自动任务状态
```

`/status` 中失败任务会明确展示**已重试次数**与**距下次重试时长**（固定阶梯退避：1分→5分→15分→30分→每小时，共 24 次，总跨度 20 小时 51 分钟）。

## 代码总览

| 文件 | 职责 |
|---|---|
| `__main__.py` | 入口：`python -m client` → `run_interactive()` |
| `config.py` / `config.example.yaml` | SSH 双模式配置（`config`/`direct`）、设备名、数据目录 |
| `identity.py` | 设备名（本机名或 `/name` 自定义）与毫秒时间戳 `make_entry_id` |
| `atomic_write.py` / `render.py` / `file_lock.py` | 客户端自带的原子写、日记格式渲染与文件锁 |
| `journal.py` | 本地日记写入（只今天）、离线删除最新一条、今天整日状态读取与合并、垃圾桶 |
| `sync.py` | 常驻 `SSHTransport`（JSON-Lines 管道 + stderr 排障分类）与 `SyncClient`（CRDT `sync_today`） |
| `cli.py` | 交互主循环与 6 个命令路由 |
| `terminal.py` | 跨平台逐字符 Unicode 感知终端输入 |
