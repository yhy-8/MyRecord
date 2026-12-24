"""交互入口（统一单模式，共 /v /c /h /d /name /status 六个命令）。

同步规范：客户端通过一条常驻 SSH 子进程与服务端 `stdio` 会话交互，**同步是全自动、无感知的**。
运行期间后台两个线程：接收线程处理服务端主动推送的变更事件并负责断线自动重连完整对账；
推送线程把本地入队的记录/删除入队即推、失败定期重试。输入线程只写本地 + 入队，不卡顿。
"""

import datetime
import logging
import re
import subprocess
import sys
import threading
import time

from rich.console import Console
from rich.panel import Panel

from . import config, identity, journal
from .sync import SyncClient, SyncError
from .terminal import safe_input


# 记录展示/分组统一时区：epoch 本身是无时区的绝对时间，展示不随运行机器，固定 UTC+8。
_UTC8 = datetime.timezone(datetime.timedelta(hours=8))

today_utc8 = journal.today_utc8


def _banner() -> None:
    console = Console()
    console.print(Panel.fit("[bold]MyRecord 客户端[/bold]", border_style="cyan"))


def _help_text() -> str:
    return (
        "/v [日期]     查看某天本地日记（默认今天）\n"
        "              日期：今天/昨天/-N/MM-DD/YYYY-MM-DD\n"
        "/c            清屏\n"
        "/h            帮助\n"
        "/d            删除本地当天最新一条（离线可用，正文入垃圾桶，联网后自动同步）\n"
        "/name [名字]  查看/设置设备名（自定义并永久保存；不填则显示当前名字）\n"
        "/status       查看服务端今日计数与 AI 自动任务状态\n"
    )


def _show_help() -> None:
    """把帮助文本包装成与开头一致的 Panel 展示。"""
    Console().print(Panel.fit(_help_text(), title="帮助", border_style="cyan"))


# ---------- 终端辅助 ----------


def clear_screen() -> None:
    if sys.platform == "win32":
        subprocess.run(["cls"], shell=True)
    else:
        print("\033c", end="")


def resolve_date(arg: str = "") -> str:
    """解析日期参数（today/昨天/-1/MM-DD/YYYY-MM-DD），默认今天（UTC+8）。"""
    today = datetime.date.fromisoformat(today_utc8())
    value = arg.strip()
    if not value:
        return today.isoformat()
    lower = value.lower()
    aliases = {"today": 0, "今天": 0, "yesterday": 1, "昨天": 1}
    if lower in aliases:
        return (today - datetime.timedelta(days=aliases[lower])).isoformat()
    if value.startswith("-") and value[1:].isdigit():
        return (today - datetime.timedelta(days=int(value[1:]))).isoformat()
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue

    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", value)
    if m:
        try:
            return datetime.date(today.year, int(m.group(1)), int(m.group(2))).isoformat()
        except ValueError:
            pass
    return ""


def show_day(arg: str) -> None:
    """查看本地日记（渲染 Markdown；不提供报告查看）。"""
    from rich.markdown import Markdown

    date = resolve_date(arg)
    if not date:
        Console().print("[yellow][!][/yellow] 无法解析日期。")
        return
    path = journal.day_path(date)
    if not path.exists():
        print(f"（{date} 还没有记录。）")
        return
    Console().print(Markdown(_render_day_markdown(path.read_text(encoding="utf-8"))))


_SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>", re.DOTALL)

_MARKER_COMMENT_RE = re.compile(
    r"^[ \t]*<!--\s*(?:myrecord|agentrecord)[^>]*?-->[ \t]*$\n?",
    re.MULTILINE,
)


def _strip_marker_comments(text: str) -> str:
    return _MARKER_COMMENT_RE.sub("", text)


def _render_day_markdown(text: str) -> str:
    """把 `<summary>` 区域转成 blockquote，并剥离隐藏标记注释行。"""
    text = _strip_marker_comments(text)

    def _to_quote(match: re.Match) -> str:
        summary = match.group(1).strip()
        if not summary:
            return ""
        return "\n".join("> " + line for line in summary.splitlines()) + "\n"

    return _SUMMARY_RE.sub(_to_quote, text)


# ---------- 命令处理 ----------


def _handle_command(client: SyncClient, text: str) -> None:
    """统一命令解析：以 / 开头的输入只按命令处理，未知命令提示而不写入。"""
    cmd, _, arg = text.partition(" ")
    arg = arg.strip()
    handlers = {
        "/c": lambda: clear_screen(),
        "/h": lambda: _show_help(),
        "/v": lambda: show_day(arg),
        "/d": lambda: _handle_delete(client),
        "/status": lambda: _handle_status(client),
        "/name": lambda: _handle_name(arg),
    }
    handler = handlers.get(cmd)
    if handler:
        handler()
    else:
        Console().print(f"[yellow][!][/yellow] 未知命令：{cmd}（输入 /h 查看帮助）。")


def _format_retry_wait(seconds: int | None, retry_at: str = "") -> str:
    """把距下次重试的剩余秒数格式化为可读的中文倒计时。"""
    if seconds is not None:
        if seconds <= 0:
            return "即将重试"
        if seconds < 60:
            return f"约 {seconds} 秒后重试"
        total_minutes = max(1, (seconds + 30) // 60)
        if total_minutes < 60:
            return f"约 {total_minutes} 分钟后重试"
        hours, minutes = divmod(total_minutes, 60)
        if minutes == 0:
            return f"约 {hours} 小时后重试"
        return f"约 {hours} 小时 {minutes} 分钟后重试"
    if retry_at:
        return f"下次重试: {retry_at}"
    return ""


def _print_automation_status(automation: dict) -> None:
    """展示自动任务逐任务状态、已重试次数及距下次重试时长。"""
    tasks = automation.get("tasks") or {}
    if not tasks:
        return
    console = Console()
    labels = {
        "daily_summary": "日总结",
        "weekly_report": "周报",
        "monthly_report": "月报",
    }
    simple_status = {
        "ok": "已完成",
        "empty": "无内容（该周期无记录）",
        "pending": "待生成",
        "running": "正在生成",
        "unconfigured": "未配置（无AI）",
    }
    console.print("自动任务:")
    for task, record in tasks.items():
        if not isinstance(record, dict):
            continue
        st = record.get("status", "")
        label = labels.get(task, task)
        error = str(record.get("error") or "")

        if st == "failed":
            retries = record.get("retries")
            max_retries = record.get("max_retries")
            parts = []
            if isinstance(retries, int) and isinstance(max_retries, int) and max_retries > 0:
                parts.append(f"已重试 {retries}/{max_retries} 次")
            elif isinstance(retries, int):
                parts.append(f"已重试 {retries} 次")
            raw_sec = record.get("next_retry_in_seconds")
            seconds = raw_sec if isinstance(raw_sec, int) and not isinstance(raw_sec, bool) else None
            wait_text = _format_retry_wait(seconds, str(record.get("next_retry_at") or ""))
            if wait_text:
                parts.append(wait_text)
            summary = f"失败（{'，'.join(parts)}）" if parts else "失败（待重试）"
            line = f"  {label}: {summary}"
            if error:
                line += f" — {error}"
            console.print(line)
            continue

        if st == "blocked":
            retries = record.get("retries")
            max_retries = record.get("max_retries")
            if isinstance(retries, int) and isinstance(max_retries, int) and max_retries > 0:
                summary = f"失败（已重试 {retries}/{max_retries} 次，已停止自动重试）"
            else:
                summary = "失败（已停止自动重试）"
            line = f"  {label}: {summary}"
            if error:
                line += f" — {error}"
            console.print(line)
            continue

        line = f"  {label}: {simple_status.get(st, st)}"
        if st == "unconfigured" and error:
            line += f" — {error}"
        console.print(line)


def _handle_status(client: SyncClient) -> None:
    console = Console()
    try:
        status = client.status()
    except SyncError as error:
        console.print(f"[red][!][/red] {error}")
        return
    console.print(f"今日条目: {status.get('entry_count')}   今日已删: {status.get('tombstone_count')}")
    ai = status.get("ai") or {}
    model_name = ai.get("model") or ai.get("current_model")
    if model_name:
        console.print(f"AI 模型: {model_name}")
    _print_automation_status(status.get("automation") or {})


def _handle_name(arg: str) -> None:
    """查看/设置设备名：写入 config.yaml 的 client.device_name（空=回到本机名）。"""
    console = Console()
    if not arg:
        console.print(f"当前设备名：{identity.device_name()}")
        console.print("用法：/name 新名字（1-64 个半角字符：字母/数字/空格/._-）")
        return
    name = identity.normalize_device_name(arg)
    if name is None:
        console.print(
            "[yellow][!][/yellow] 名字不合法：仅限 1-64 个半角字符"
            "（字母/数字/空格/._-），且不能为空。"
        )
        return
    config.set_device_name(name)
    console.print(f"[cyan][*][/cyan] 设备名已设为 {name}（已永久保存，重启后仍生效）。")


def _handle_delete(client: SyncClient) -> None:
    """离线删除本地最新一条：移除本地条目 + 写墓碑 + 正文入本地垃圾桶，并异步同步。"""
    console = Console()
    today = today_utc8()
    entry = journal.latest_local_entry(today)
    if entry is None:
        console.print("[yellow][!][/yellow] 当天暂无记录可删除。")
        return
    if not journal.delete_record(entry):
        console.print("[yellow][!][/yellow] 删除失败（本地未找到该条）。")
        return
    client.enqueue_delete(entry)
    console.print(
        f"[cyan][*][/cyan] 已删除本地最新一条（{entry['entry_id']}），"
        "正文移入垃圾桶，联网后自动同步。"
    )


def _write_record(client: SyncClient, text: str) -> None:
    """本地优先写入：始终先落盘，再非阻塞入队由后台线程推送。"""
    ts_ms = int(datetime.datetime.now().timestamp() * 1000)
    entry = {
        "entry_id": identity.make_entry_id(ts_ms),
        "device_id": identity.device_name(),
        "date": datetime.datetime.fromtimestamp(ts_ms / 1000, tz=_UTC8).date().isoformat(),
        "ts": ts_ms,
        "tag": "",
        "text": text,
    }
    if entry["date"] != today_utc8():
        Console().print(f"[yellow][!][/yellow] 已过期（{entry['date']}），丢弃，不计入今天。")
        return
    journal.append_record(entry)
    client.enqueue(entry)


def _sync_loop(client: SyncClient, synced: bool = False) -> None:
    """后台接收循环：连上即完整对账，随后监听服务端主动推送的变更事件；断线自动重连。"""
    logger = logging.getLogger(__name__)
    while True:
        try:
            if not synced:
                client.run_full_sync()
                synced = True
            event = client.wait_event(timeout=5.0)
            if event is None:
                if not client.is_connected:
                    synced = False
                    time.sleep(5)
                continue
            kind = event.get("event")
            if kind == "today_changed":
                client.apply_push_delta(event.get("data") or {})
            elif kind == "reports_changed":
                client.sync_reports()
                client.sync_history_files()
            elif kind == "disconnected":
                synced = False
                time.sleep(5)
        except Exception as error:  # noqa: BLE001 - 后台线程必须自愈，绝不退出
            logger.debug("sync_loop_reconnect error=%s", error)
            synced = False
            time.sleep(5)


def _report_startup_status(client: SyncClient, status: dict) -> None:
    """按 SSH 配置与连通状态播报启动信息。"""
    console = Console()
    target = status.get("target") or client.target_label
    if status.get("connected"):
        console.print(f"[green][*][/green] 已通过 SSH 连接服务端：{target}（后台持续同步）")
    elif not status.get("configured", True):
        reason = status.get("error") or "请检查 client/config.yaml"
        console.print(f"[yellow][!][/yellow] 未配置 SSH 连接：{reason}")
        console.print("    当前仅本地记录；填好 client/config.yaml 后重启即可自动同步。")
    else:
        reason = f"（{status['error']}）" if status.get("error") else ""
        console.print(f"[red][!][/red] 无法通过 SSH 连接服务端：{target}{reason}")
        console.print("    本地照常记录；后台将自动重连，SSH 恢复后自动同步。")
    console.print(f"[dim]今天：{today_utc8()}（UTC+8，仅今天可写，过期未同步条目作废）[/dim]")


def run_interactive() -> int:
    client = SyncClient()
    try:
        status = client.probe()
        _report_startup_status(client, status)

        synced = False
        if status.get("connected"):
            try:
                client.full_sync()
                print("启动同步完成：本地已与云端对账一致。")
                synced = True
            except SyncError as error:
                Console().print(f"[yellow][!][/yellow] {error}（后台将持续尝试同步）")

        _banner()
        _show_help()

        if status.get("configured", True):
            threading.Thread(
                target=_sync_loop, args=(client, synced), daemon=True
            ).start()
            threading.Thread(target=client.flush_pending_loop, daemon=True).start()

        while True:
            try:
                raw = safe_input(">> ") if sys.stdin.isatty() else input(">> ")
            except (KeyboardInterrupt, EOFError):
                print("系统退出。")
                break
            text = raw.strip()
            if not text:
                continue
            if text.startswith("/"):
                _handle_command(client, text)
                continue
            _write_record(client, text)

        return 0
    finally:
        client.close()
