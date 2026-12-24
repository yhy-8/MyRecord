# MyRecord

MyRecord 是一个**本地优先、多设备云端同步**的个人记录与周期回顾工具。像写日记一样自由记录，无需预先分类，也不会把记录过程变成与 AI 的对话。

项目采用**服务端中枢 + 客户端薄端**两段架构，仅通过 SSH 交互、零网络端口暴露：

- **服务端（`server/` → `MyRecord-server.pyz`）**：数据中枢与云端 AI —— 条目合并、对账、垃圾桶、每日总结、自然周报、自然月报与每周自动备份。
- **客户端（`client/` → `MyRecord.pyz`）**：薄记录端 —— 写当天日记、本地缓存当天、通过本机 `ssh` 管道实时双向同步、查看与 6 个常用命令。

## 界面预览

```text
$ python3 MyRecord.pyz
[*] 已通过 SSH 连接服务端：ssh myrecord（后台持续同步）
今天：2026-08-16（UTC+8，仅今天可写，过期未同步条目作废）
启动同步完成：本地已与云端对账一致。
╭─────────────────╮
│ MyRecord 客户端 │
╰─────────────────╯
╭──────────────────────────────────── 帮助 ────────────────────────────────────╮
│ /v [日期]     查看某天本地日记（默认今天）                                   │
│               日期：今天/昨天/-N/MM-DD/YYYY-MM-DD                            │
│ /c            清屏                                                           │
│ /h            帮助                                                           │
│ /d            删除本地当天最新一条（离线可用，正文入垃圾桶，联网后自动同步） │
│ /name [名字]  查看/设置设备名（自定义并永久保存；不填则显示当前名字）        │
│ /status       查看服务端今日计数与 AI 自动任务状态                           │
╰──────────────────────────────────────────────────────────────────────────────╯
>> 早上把同步流程梳理完，顺手跑了一遍全量测试。
>> 下午去公园散步，理清了接下来的计划。
>> /status
今日条目: 2   今日已删: 0
AI 模型: deepseek-chat
自动任务:
  日总结: 已完成
  周报: 待生成
  月报: 已完成
>> /v -1
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃                                  2026-08-15                                  ┃
┗━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┛

▌  • 进展：完成客户端与服务端联调，双端同步稳定。
▌  • 生活：晚上跑步五公里，状态不错。

────────────────────────────────────────────────────────────────────────────────

                                   原始记录流

09:15 [MK8]: 开始整理服务端部署流程，精简掉多余配置。

20:40 [vivo]: 晚上去操场跑了五公里，配速比上周稳。

>>
```

## 快速开始

两端均由 GitHub Actions 产出单文件 zipapp，直接由 Python ≥ 3.10 运行：

服务端（`MyRecord-server.pyz`，详见 [`server/README.md`](./server/README.md)）：

```bash
# 下载 MyRecord-server 产物（MyRecord-server.pyz + config.yaml）放到任意目录（如 /home/myrecord）
# 编辑 config.yaml 填入 model.api_key
sudo python3 /home/myrecord/MyRecord-server.pyz deploy   # 写入并启动单个后台 systemd 服务
```

客户端（`MyRecord.pyz`，支持 Windows / Linux / macOS / Android Termux，详见 [`client/README.md`](./client/README.md)）：

```bash
# 下载 MyRecord-client 产物（MyRecord.pyz + config.yaml），选择 config 或 direct 模式并填 remote_dir
python3 MyRecord.pyz
```

## 目录结构

| 目录 | 内容 |
|---|---|
| `server/` | 服务端中枢与云端 AI（详见 [`server/README.md`](./server/README.md)） |
| `client/` | 客户端薄端（详见 [`client/README.md`](./client/README.md)） |
| `Docs/` | 设计基线、代码结构与部署指南 |
| `tests/` | 仓库级测试 |

## 文档

| 文档 | 内容 |
|---|---|
| [`Docs/设计基线.md`](./Docs/设计基线.md) | 权威设计基线：架构、SSH 同步、存储、日志、云端 AI、自动化重试与备份 |
| [`Docs/代码结构.md`](./Docs/代码结构.md) | 代码模块职责与数据流 |
| [`Docs/部署指南.md`](./Docs/部署指南.md) | 服务端部署、客户端 SSH 配置与数据备份 |
| [`server/README.md`](./server/README.md) / [`client/README.md`](./client/README.md) | 两端模块职责与命令 |

## 测试

```bash
python -m compileall -q server client tests
python -m unittest discover -s tests
```
