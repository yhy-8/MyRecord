# MyRecord

MyRecord 是一个**本地优先、多设备云端同步**的个人记录与周期回顾工具。你像写日记一样自由记录，
不需要预先分类，也不会把记录过程变成与 AI 的对话。

项目为**服务端中枢 + 客户端薄端**两段架构，**仅通过 SSH 交互、零额外端口暴露**：

- **服务端（`server/`）**：数据中枢与云端 AI —— 条目合并/对账/垃圾桶、每日总结、自然周报、自然月报与每周自动备份。**不监听任何网络端口**；常驻进程只跑 AI 调度与备份，同步由客户端通过 SSH 调起 `stdio` 子命令完成。模型密钥只存服务端（单一模型配置）。
- **客户端（`client/`）**：薄记录端 —— 写当天日记、本地缓存一天、通过本机 `ssh` 管道实时双向同步、查看与 6 个常用命令；不保存模型密钥、不做本地 AI、无需自签证书或 token。

两端严格分离、各自独立部署（只共享极少的原子写入与日记格式，各自内置一份，互不导入）；以启动命令决定运行角色（`python -m server.main run` / `python -m client`）。

## 目录结构

| 目录 | 内容 |
|---|---|
| `server/` | 服务端中枢与云端 AI（详见 [`server/README.md`](./server/README.md)） |
| `client/` | 客户端薄端（详见 [`client/README.md`](./client/README.md)） |
| `Docs/` | 设计基线与部署等权威说明 |
| `tests/` | 仓库级测试 |

## 快速开始

两端均由 GitHub Actions 产出**单文件 zipapp**（无需拷贝源码、无需 `.venv` / `pip install`）：

服务端（`MyRecord-server.pyz`，详见 [`server/README.md`](./server/README.md)）：

```bash
# 下载 MyRecord-server 产物（MyRecord-server.pyz + config.yaml）放到任意目录（如 /home/myrecord）
# 编辑 config.yaml 填入单一 model.api_key
sudo python3 /home/myrecord/MyRecord-server.pyz deploy   # 一键写入并启动单个后台 systemd（零 .venv）
```

> 服务端无需任何额外 SSH 配置、不暴露任何端口。部署摘要会打印服务目录路径（`remote_dir`），填入客户端即可。

客户端（`MyRecord.pyz`，全平台通用：Windows / Linux / macOS / Termux，详见 [`client/README.md`](./client/README.md)）：

```bash
# 下载 MyRecord-client 产物（MyRecord.pyz + config.yaml），按需选 config 或 direct 模式并填 remote_dir
python3 MyRecord.pyz
```

## 数据与安全（要点）

- **原始日记是唯一事实源**；总结、报告、自动任务状态都是可重建的派生数据。
- 删除即写墓碑占位（tombstone）、正文移入单文件垃圾桶 `Records/trash.md`，不做硬删除。
- **纯 SSH 传输、零端口暴露**：加密与鉴权全部交给 OpenSSH；AI 无工具权限，完全接触不到 SSH 与传输层。
- **模型密钥只在服务端** `config.yaml`（已 gitignore），不入数据空间、不入日志。

安全、备份与设计规则详见 [`Docs/设计基线.md`](./Docs/设计基线.md)。

## 文档

| 文档 | 内容 |
|---|---|
| [`Docs/设计基线.md`](./Docs/设计基线.md) | **唯一权威设计基线**：架构、SSH 同步、存储、日志、云端 AI、自动化退避重试、备份 |
| [`Docs/代码结构.md`](./Docs/代码结构.md) | 代码模块职责与数据流 |
| [`Docs/部署指南.md`](./Docs/部署指南.md) | 简明部署步骤（服务端 + 客户端 SSH 配置 + 备份） |
| [`server/README.md`](./server/README.md) / [`client/README.md`](./client/README.md) | 两端各自模块职责与命令 |

## 测试

```bash
python -m compileall -q server client tests
python -m unittest discover -s tests
```
