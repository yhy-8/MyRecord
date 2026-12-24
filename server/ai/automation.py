"""自动任务调度：单循环文件判定 + 固定 24 次阶梯退避重试。

设计极简化：
- 三种任务（昨日总结 / 上周周报 / 上月月报）互不依赖，每 60 秒轮询直接检查实际文件
  （无需 15 分钟扫描 + 1 分钟执行双层状态机）；
- `ok` / `empty` / `pending` / `unconfigured` 始终按磁盘文件与当前配置实时推导；
  `.automation-state.json` 仅持久化运行态（`running`）与失败重试态（`failed` / `blocked`）；
- 服务端仅挂单个后台调度进程：启动时调用 `clear_stale_running()` 清除上次异常中断残留的
  `running` 标记，不再需要依赖猜测性的超时阈值；
- 失败重试策略固定内置（60 秒粒度）：`1分 → 5分 → 15分 → 30分 → 每小时 × 20`，
  共 **24 次重试**，总跨度 **20 小时 51 分钟**（保守超过 20 小时）。
"""

import datetime
import json
import logging
import re
from pathlib import Path

from .. import config as server_config
from ..hub import render as _format
from ..hub.atomic_write import atomic_write
from .file_lock import FileLock
from .reports import (
    REPORT_BUSY_MESSAGE,
    existing_logs,
    generate_analysis_report,
    report_path,
    summarize_diary,
)


logger = logging.getLogger(__name__)

# 固定阶梯退避（分钟）：1 + 5 + 15 + 30 + 20 * 60 = 1251 分钟 = 20 小时 51 分钟（共 24 次重试）。
RETRY_BACKOFF_MINUTES: tuple[int, ...] = (1, 5, 15, 30) + (60,) * 20
MAX_RETRIES: int = len(RETRY_BACKOFF_MINUTES)

_TASKS = ("daily_summary", "weekly_report", "monthly_report")
_UTC8 = datetime.timezone(datetime.timedelta(hours=8))
_STATE_FILE = ".automation-state.json"


def _now() -> datetime.datetime:
    """当前 UTC+8 墙钟时间（naive，与既有状态文件格式一致）。"""
    return datetime.datetime.now(tz=_UTC8).replace(tzinfo=None)


def _now_text(dt: datetime.datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _resolve_context(
    records_dir: Path | None,
    analysis_dir: Path | None,
    raw_config: dict | None,
) -> tuple[Path, Path, dict]:
    if records_dir is not None and analysis_dir is not None and raw_config is not None:
        return Path(records_dir), Path(analysis_dir), raw_config
    loaded = server_config.load()
    paths = loaded["paths"]
    return (
        Path(records_dir) if records_dir is not None else paths["records_dir"],
        Path(analysis_dir) if analysis_dir is not None else paths["analysis_dir"],
        raw_config if raw_config is not None else loaded["raw"],
    )


# ---------- 状态文件（仅持久化 running / failed / blocked） ----------


def _load_state(analysis_dir: Path) -> dict:
    path = analysis_dir / _STATE_FILE
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}


def _save_state(analysis_dir: Path, state: dict) -> None:
    atomic_write(analysis_dir / _STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))


def clear_stale_running(*, analysis_dir: Path | None = None) -> None:
    """后台调度进程启动时调用：清除上次异常崩溃/重启残留的 `running` 标记。"""
    base = (
        Path(analysis_dir)
        if analysis_dir is not None
        else server_config.load()["paths"]["analysis_dir"]
    )
    state = _load_state(base)
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        return
    changed = False
    for task in list(tasks):
        rec = tasks.get(task)
        if isinstance(rec, dict) and rec.get("status") == "running":
            tasks.pop(task, None)
            changed = True
    if changed:
        _save_state(base, state)


def purge_empty_placeholder_days(*, records_dir: Path | None = None) -> None:
    """启动时清除空占位日记文件（正文无任何记录/墓碑标记；严格跳过 `trash.md`）。"""
    directory = (
        Path(records_dir)
        if records_dir is not None
        else server_config.load()["paths"]["records_dir"]
    )
    if not directory.is_dir():
        return
    for path in directory.glob("*.md"):
        if path.stem == "trash":
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        body = re.sub(r"<summary>.*?</summary>", "", content, flags=re.DOTALL)
        is_placeholder = not (
            re.search(r"myrecord-(?:time|device|tombstone-time):", body)
            or re.search(r"\*\*\d{2}:\d{2}", body)
        )
        if is_placeholder:
            try:
                path.unlink()
                logger.info("purged_empty_placeholder date=%s", path.stem)
            except OSError:
                pass


# ---------- 目标周期与磁盘产物判定 ----------


def _task_target(task: str, now: datetime.datetime) -> dict[str, str]:
    today = now.date()
    if task == "daily_summary":
        day = today - datetime.timedelta(days=1)
        return {"start": day.isoformat(), "end": day.isoformat()}
    if task == "weekly_report":
        end = today - datetime.timedelta(days=today.weekday() + 1)
        start = end - datetime.timedelta(days=6)
        return {"start": start.isoformat(), "end": end.isoformat()}
    end = today.replace(day=1) - datetime.timedelta(days=1)
    start = end.replace(day=1)
    return {"start": start.isoformat(), "end": end.isoformat()}


def _target_key(target: dict[str, str]) -> str:
    return f"{target['start']}|{target['end']}"


def _file_state(
    task: str,
    target: dict[str, str],
    records_dir: Path,
    analysis_dir: Path,
) -> str:
    """严格以磁盘文件判定任务现状：``empty``（无记录）/ ``done``（已有产物）/ ``missing``（待生成）。"""
    if task == "daily_summary":
        path = records_dir / f"{target['start']}.md"
        if not path.exists():
            return "empty"
        try:
            summary = _format.extract_summary(path.read_text(encoding="utf-8")).strip()
        except OSError:
            return "done"
        return "missing" if summary in {"", "(无)", "(无总结)", _format.DEFAULT_SUMMARY} else "done"

    kind = "weekly" if task == "weekly_report" else "monthly"
    start = datetime.date.fromisoformat(target["start"])
    end = datetime.date.fromisoformat(target["end"])
    if not existing_logs(start, end, records_dir=records_dir):
        return "empty"
    path = report_path(kind, start, end, analysis_dir=analysis_dir)
    return "missing" if not path.exists() else "done"


def _model_ready(raw_config: dict) -> tuple[bool, str, server_config.ModelDict | None]:
    try:
        model = server_config.get_model(raw_config)
    except Exception as error:
        return False, f"模型配置无效: {error}", None
    if not server_config.is_valid_http_url(model.get("api_url")):
        detail = "为空" if not str(model.get("api_url") or "").strip() else "无效"
        return False, f"模型 api_url {detail}", None
    if not str(model.get("api_key") or "").strip():
        return False, "模型 api_key 为空", None
    return True, "", model


def _retry_due(record: dict, now: datetime.datetime) -> bool:
    when = str(record.get("next_retry_at") or "")
    if not when:
        return True
    try:
        return now >= datetime.datetime.fromisoformat(when)
    except ValueError:
        return True


def _record_failure(
    prev: dict | None,
    task: str,
    message: str,
    now: datetime.datetime,
    tkey: str,
) -> dict:
    attempts = int((prev or {}).get("attempts", 0) or 0) + 1
    retries_done = attempts - 1
    if retries_done >= MAX_RETRIES:
        record = {
            "status": "blocked",
            "error": message,
            "attempts": attempts,
            "retries": MAX_RETRIES,
            "max_retries": MAX_RETRIES,
            "next_retry_at": "",
            "target_key": tkey,
        }
    else:
        delay = RETRY_BACKOFF_MINUTES[retries_done]
        record = {
            "status": "failed",
            "error": message,
            "attempts": attempts,
            "retries": retries_done,
            "max_retries": MAX_RETRIES,
            "next_retry_at": _now_text(now + datetime.timedelta(minutes=delay)),
            "target_key": tkey,
        }
    logger.warning(
        "automation_task_failed task=%s retries=%s max_retries=%s",
        task,
        min(retries_done, MAX_RETRIES),
        MAX_RETRIES,
    )
    return record


def _run_generation(
    task: str,
    target: dict[str, str],
    model: server_config.ModelDict,
    records_dir: Path,
    analysis_dir: Path,
) -> tuple[str, bool]:
    if task == "daily_summary":
        return summarize_diary(target["start"], model, records_dir=records_dir)
    kind = "weekly" if task == "weekly_report" else "monthly"
    message, success, _ = generate_analysis_report(
        kind,
        datetime.date.fromisoformat(target["start"]),
        model,
        records_dir=records_dir,
        analysis_dir=analysis_dir,
    )
    return message, success


# ---------- 每分钟单循环调度 ----------


def run_due_automatic_tasks(
    *,
    records_dir: Path | None = None,
    analysis_dir: Path | None = None,
    raw_config: dict | None = None,
) -> None:
    """每分钟调度入口：直接按磁盘文件与重试计划执行所有到期缺失任务。"""
    rec_dir, ana_dir, raw = _resolve_context(records_dir, analysis_dir, raw_config)
    automation = raw.get("automation", {}) if isinstance(raw, dict) else {}
    if not isinstance(automation, dict):
        logger.error("automation_configuration_invalid")
        return
    if automation.get("enabled", True) is not True:
        return

    lock = FileLock.acquire(ana_dir / ".automation.lock")
    if lock is None:
        return
    try:
        state = _load_state(ana_dir)
        tasks_state = state.setdefault("tasks", {})
        if not isinstance(tasks_state, dict):
            tasks_state = {}
            state["tasks"] = tasks_state
        state["last_check_started_at"] = _now_text(_now())

        for task in _TASKS:
            if automation.get(task, True) is not True:
                tasks_state.pop(task, None)
                continue
            task_now = _now()
            target = _task_target(task, task_now)
            tkey = _target_key(target)
            prev = tasks_state.get(task)
            if not isinstance(prev, dict) or prev.get("target_key") not in (None, tkey):
                tasks_state.pop(task, None)
                prev = None

            fs = _file_state(task, target, rec_dir, ana_dir)
            if fs in {"done", "empty"}:
                tasks_state.pop(task, None)
                continue

            if prev and prev.get("status") in {"blocked", "running"}:
                continue

            ready, _reason, model = _model_ready(raw)
            if not ready or model is None:
                tasks_state.pop(task, None)
                continue

            if prev and prev.get("status") == "failed" and not _retry_due(prev, task_now):
                continue

            tasks_state[task] = {
                "status": "running",
                "started_at": _now_text(task_now),
                "target_key": tkey,
                "attempts": int((prev or {}).get("attempts", 0) or 0),
                "retries": int((prev or {}).get("retries", 0) or 0),
                "max_retries": MAX_RETRIES,
            }
            _save_state(ana_dir, state)
            logger.info("automation_task_start task=%s", task)
            try:
                message, success = _run_generation(task, target, model, rec_dir, ana_dir)
            except Exception as error:
                message, success = f"任务执行异常: {error}", False

            done_now = _now()
            if success:
                tasks_state.pop(task, None)
                logger.info("automation_task_completed task=%s", task)
            elif message == REPORT_BUSY_MESSAGE:
                # 报告锁被手动任务占用：恢复原状态，不消耗重试次数。
                if prev:
                    tasks_state[task] = prev
                else:
                    tasks_state.pop(task, None)
                logger.info("automation_task_deferred_busy task=%s", task)
            else:
                tasks_state[task] = _record_failure(prev, task, message, done_now, tkey)
            _save_state(ana_dir, state)

        state["last_check_completed_at"] = _now_text(_now())
        _save_state(ana_dir, state)
    except Exception as error:
        logger.error("automation_cycle_failed error_type=%s", error.__class__.__name__)
    finally:
        lock.release()


# ---------- 实时状态快照（供 /status） ----------


def automation_status_snapshot(
    analysis_dir: Path | None = None,
    *,
    records_dir: Path | None = None,
    raw_config: dict | None = None,
) -> dict:
    """实时推导各自动任务状态（磁盘文件权威 + 持久化运行/失败状态 + 服务端倒计时）。"""
    rec_dir, ana_dir, raw = _resolve_context(records_dir, analysis_dir, raw_config)
    automation = raw.get("automation", {}) if isinstance(raw, dict) else {}
    if not isinstance(automation, dict):
        automation = {}
    state = _load_state(ana_dir)
    persisted = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    now = _now()
    ready, reason, _model = _model_ready(raw)
    tasks: dict[str, dict] = {}

    if automation.get("enabled", True) is True:
        for task in _TASKS:
            if automation.get(task, True) is not True:
                continue
            target = _task_target(task, now)
            tkey = _target_key(target)
            fs = _file_state(task, target, rec_dir, ana_dir)
            if fs == "done":
                tasks[task] = {"status": "ok", "retries": 0, "max_retries": MAX_RETRIES}
                continue
            if fs == "empty":
                tasks[task] = {"status": "empty", "retries": 0, "max_retries": MAX_RETRIES}
                continue

            rec = persisted.get(task)
            if isinstance(rec, dict) and rec.get("target_key") in (None, tkey):
                st = rec.get("status")
                if st == "running":
                    tasks[task] = {"status": "running", "retries": int(rec.get("retries", 0) or 0), "max_retries": MAX_RETRIES}
                    continue
                if st in {"failed", "blocked"}:
                    entry = {
                        "status": st,
                        "error": str(rec.get("error") or ""),
                        "retries": int(rec.get("retries", 0) or 0),
                        "max_retries": int(rec.get("max_retries") or MAX_RETRIES),
                    }
                    when = str(rec.get("next_retry_at") or "")
                    if st == "failed" and when:
                        entry["next_retry_at"] = when
                        try:
                            remaining = max(0, int((datetime.datetime.fromisoformat(when) - now).total_seconds()))
                            entry["next_retry_in_seconds"] = remaining
                        except ValueError:
                            pass
                    tasks[task] = entry
                    continue

            if not ready:
                tasks[task] = {
                    "status": "unconfigured",
                    "error": reason,
                    "retries": 0,
                    "max_retries": MAX_RETRIES,
                }
            else:
                tasks[task] = {"status": "pending", "retries": 0, "max_retries": MAX_RETRIES}

    return {
        "last_check_started_at": state.get("last_check_started_at", ""),
        "last_check_completed_at": state.get("last_check_completed_at", ""),
        "tasks": tasks,
    }
