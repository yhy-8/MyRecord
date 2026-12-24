"""单次 Report Agent 直接生成完整周报 / 月报。

输入交给 Agent 的是按天分块的记录流（块首 `[YYYYMMDD]`，块内每行 `行号: 内容`）；Agent 返回纯 JSON
（`summary` + `references`）。中控解析 JSON（必要时先去代码围栏）、校验每个引用（格式、日期、行号范围），
并按校验后的引用生成文末来源表，最后写入头部审计元数据并原子交付报告。
"""

import datetime
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .. import journal, settings
from ..agents import (
    REPORT_SPEC,
    AgentPipelineError,
    invoke_agent,
    is_json_container,
)
from ..ai_client import (
    CONFIG_ERROR_MARKER,
    call_ai,
)
from ..file_lock import FileLock
from ...hub.atomic_write import atomic_write
from .context import (
    _analysis_report_path,
    _existing_logs,
    _log_without_summary,
    _period_records,
    _period_span,
)


logger = logging.getLogger(__name__)
_MAX_AGENT_INPUT_CHARACTERS = 120000
# 每日总结单次生成内的格式修正重试次数（固定有界常数，非配置项）。
_DAILY_SUMMARY_FORMAT_RETRIES = 2

# 报告生成锁被占用（如用户正手动 `python -m server.main report`）时返回的消息。
# 自动任务据此把该情形判为「待生成、稍后重试」，而非一次真实的生成失败。
REPORT_BUSY_MESSAGE = "另一个分析报告正在生成，请稍后重试。"

# 展示/分组统一时区：epoch 是无时区的绝对时间，时间统一按 UTC+8 展示（非配置项）。
_UTC8 = datetime.timezone(datetime.timedelta(hours=8))

# 隐藏技术标记注释行（myrecord-* / agentrecord-*）在文件中仅用于对账/去重，不参与渲染；
# 每日总结提示词只应看到正文（见设计基线 §3.3「AI 只读正文文本」），故注入前剥离这类整行注释。
_MARKER_COMMENT_RE = re.compile(
    r"^[ \t]*<!--\s*(?:myrecord|agentrecord)[^>]*?-->[ \t]*$\n?",
    re.MULTILINE,
)


def _strip_record_markers(content: str) -> str:
    """剥离整行的技术标记注释，只保留可见正文（`**HH:MM [设备名]:** 正文`）。"""
    return _MARKER_COMMENT_RE.sub("", content)


@dataclass
class UsageAccumulator:
    """Accumulate only model calls made by the current report process."""

    usage: dict[str, int] = field(
        default_factory=lambda: {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "cache_miss_tokens": 0,
        }
    )

    def observe(self, telemetry: dict | None) -> None:
        values = telemetry.get("usage", {}) if isinstance(telemetry, dict) else {}
        for key in self.usage:
            self.usage[key] += int(values.get(key, 0) or 0)

    def totals(self) -> dict[str, int]:
        return dict(self.usage)


def _normalize_daily_summary(value: object) -> tuple[str, list[str]]:
    """Remove harmless outer presentation wrappers, then validate the body."""
    if not isinstance(value, str):
        return "", ["总结不是文本"]
    summary = value.strip()
    fenced = re.fullmatch(
        r"```(?:markdown|md|text)?\s*\n?(.*?)\n?```",
        summary,
        re.DOTALL | re.IGNORECASE,
    )
    if fenced:
        summary = fenced.group(1).strip()
    wrapped = re.fullmatch(
        r"<summary>\s*(.*?)\s*</summary>",
        summary,
        re.DOTALL | re.IGNORECASE,
    )
    if wrapped:
        summary = wrapped.group(1).strip()
    lines = summary.splitlines()
    if lines and re.fullmatch(r"\s{0,3}#{1,6}\s+.+", lines[0]):
        summary = "\n".join(lines[1:]).strip()

    errors = []
    if not summary or summary == "(AI 未给出最终回答)":
        errors.append("总结为空")
    if is_json_container(summary):
        errors.append("总结输出了 JSON")
    if "```" in summary:
        errors.append("总结包含代码围栏")
    if re.search(r"</?summary>", summary, re.IGNORECASE):
        errors.append("总结包含非外层 summary 标签")
    if re.search(r"(?m)^\s{0,3}#{1,6}\s+", summary):
        errors.append("总结包含正文内标题")
    return summary, errors


def summarize_diary(date: str, model_config: settings.ModelDict) -> tuple[str, bool]:
    """Generate and safely store one daily summary using the configured thinking mode."""
    try:
        file_path = settings.DIARY_DIR / f"{date}.md"
        if not file_path.exists():
            return f"找不到 {date} 的记录。", False
        original_content = file_path.read_text(encoding="utf-8")
        original_hash = hashlib.sha256(original_content.encode("utf-8")).hexdigest()
        content = _log_without_summary(_strip_record_markers(original_content))
        prompt = f"""[程序日记总结任务]
请总结 {date} 的日记。只输出要写入 <summary> 的 Markdown 正文，不要输出标题、标签、代码围栏或完成提示。

要求：
- 用**短要点分点**呈现（Markdown 无序列表），每条一个独立要点，避免写成一大段连续文字，让排版清晰、阅读舒服。
- 可用加粗主题词作为要点开头引导（例如 **工作**、**健康**、**决定**、**问题**、**进展**），按当天实际情况灵活分组。
- 在完整保留重要信息的前提下简洁概括当天的事件、观点、决定、问题和进展，不逐条复述，不重复或无必要展开。
- 区分用户记录与引用的 AI 内容；AI 内容不能当作用户已经认可的观点。
- 保留重要具体信息，禁止编造、心理诊断和行为指导。

【{date} 原始日记】
{content}"""
        maximum_attempts = _DAILY_SUMMARY_FORMAT_RETRIES + 1
        current_prompt = prompt
        summary = ""
        for attempt in range(1, maximum_attempts + 1):
            response = call_ai(
                current_prompt,
                model_config,
                max_tokens=16384,
            )
            raw_summary, success = response
            if not success:
                return raw_summary, False
            summary, errors = _normalize_daily_summary(raw_summary)
            if not errors:
                break
            problem = "；".join(errors)
            logger.warning(
                "daily_summary_validation_failed date=%s attempt=%s problems=%s",
                date,
                attempt,
                problem,
            )
            if attempt == maximum_attempts:
                return (
                    f"日记总结连续 {maximum_attempts} 次未通过校验: {problem}",
                    False,
                )
            current_prompt = (
                prompt
                + "\n\n【中控格式修正】\n"
                + f"上一响应未通过格式校验：{problem}。"
                + "请重新执行原任务，只输出连续的 Markdown 正文。"
            )
        result = journal.update_summary_for_date(
            date,
            summary,
            expected_content_hash=original_hash,
        )
        if not result.endswith("总结已写入文档顶部。"):
            return result, False
        return summary, True
    except Exception as error:
        logger.error(
            "daily_summary_failed date=%s error_type=%s",
            date,
            error.__class__.__name__,
        )
        return f"日记总结异常: {error}", False


def _call_report_agent(
    task: str,
    input_data: str,
    model_config: settings.ModelDict,
    usage: UsageAccumulator,
    run_id: str,
) -> str:
    logger.info("agent_start run=%s agent=%s", run_id, REPORT_SPEC.name)
    input_size = len(input_data)
    if input_size > _MAX_AGENT_INPUT_CHARACTERS:
        raise AgentPipelineError(
            f"{REPORT_SPEC.name} 输入超过安全上限（{input_size} > "
            f"{_MAX_AGENT_INPUT_CHARACTERS} 字符）"
        )
    try:
        body, telemetry = invoke_agent(
            REPORT_SPEC,
            task,
            input_data,
            model_config,
            call_ai,
        )
    except AgentPipelineError as error:
        usage.observe(error.telemetry)
        logger.warning(
            "agent_failed run=%s agent=%s error_type=%s",
            run_id,
            REPORT_SPEC.name,
            error.__class__.__name__,
        )
        raise
    usage.observe(telemetry)
    logger.info(
        "agent_completed run=%s agent=%s duration_ms=%s total_tokens=%s "
        "cached_tokens=%s cache_miss_tokens=%s",
        run_id,
        REPORT_SPEC.name,
        telemetry.get("duration_ms", 0),
        telemetry.get("usage", {}).get("total_tokens", 0),
        telemetry.get("usage", {}).get("cached_tokens", 0),
        telemetry.get("usage", {}).get("cache_miss_tokens", 0),
    )
    return body


def _report_input(records: list[dict]) -> str:
    """按天分块：块首 `[YYYYMMDD]`，块内每行 `行号: 内容`，作为唯一事实源交给 Report Agent。

    行号即该记录在所属日期文件中的实际行号，与引用来源 `R-YYYYMMDD-行号` 中的行号一致。
    所有块按日期顺序拼接。
    """
    blocks: list[str] = []
    current_date: str | None = None
    lines: list[str] = []
    for record in records:
        date = record.get("date", "")
        line = record.get("line", 0)
        text = record.get("text", "")
        if date != current_date:
            if current_date is not None:
                blocks.append(f"[{current_date.replace('-', '')}]\n" + "\n".join(lines))
            current_date = date
            lines = []
        lines.append(f"{line}: {text}")
    if current_date is not None:
        blocks.append(f"[{current_date.replace('-', '')}]\n" + "\n".join(lines))
    return "\n\n".join(blocks)


_REFERENCE_RE = re.compile(r"^R-\d{8}-\d+(-\d+)?$")


def _parse_reference(source: str) -> tuple[str, int, int] | None:
    """解析 `R-YYYYMMDD-行号` / `R-YYYYMMDD-起始行-结束行`，返回 (日期, 起始, 结束)。"""
    source = source.strip()
    if not _REFERENCE_RE.match(source):
        return None
    parts = source.split("-")
    date = parts[1]
    num = [p for p in parts[2:]]
    if not all(p.isdigit() for p in num):
        return None
    nums = [int(p) for p in num]
    return date, nums[0], nums[-1]


def _strip_json_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        _, _, body = text.partition("\n")
        if body.endswith("```"):
            body = body[:-3]
        return body.strip()
    return text


def _parse_report_response(
    raw: str, records: list[dict]
) -> tuple[str, list[dict]]:
    """解析模型返回的纯 JSON（必要时去除首尾代码围栏），并校验每个引用来源的合法性。

    返回 (summary, references)。无效引用（格式不符 / 日期不在本周期 / 行号越界）被丢弃并记日志。
    """
    text = _strip_json_fences(raw)
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, TypeError) as error:
        raise AgentPipelineError(f"报告输出不是合法 JSON: {error}", response=raw)
    if not isinstance(obj, dict):
        raise AgentPipelineError("报告输出 JSON 顶层不是对象", response=raw)
    summary = obj.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise AgentPipelineError("报告 summary 缺失或不是文本", response=raw)
    references = obj.get("references")
    if not isinstance(references, list):
        references = []
    max_line: dict[str, int] = {}
    for record in records:
        date = record.get("date", "").replace("-", "")
        max_line[date] = max(max_line.get(date, 0), record.get("line", 0))
    kept = []
    for item in references:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source", ""))
        parsed = _parse_reference(source)
        if parsed is None:
            logger.warning("report_reference_invalid source=%s", source)
            continue
        date, start, end = parsed
        if date not in max_line:
            logger.warning("report_reference_date_missing source=%s", source)
            continue
        if start < 1 or start > end or end > max_line[date]:
            logger.warning("report_reference_line_out_of_range source=%s date=%s", source, date)
            continue
        kept.append({"id": item.get("id"), "source": source})
    kept.sort(key=lambda item: item["id"] if isinstance(item["id"], int) else 0)
    return summary.strip(), kept


def _source_table(references: list[dict]) -> str:
    """由中控根据校验后的引用生成文末来源表。

    每个 `[n] R-…` 来源行末尾补两个空格（Markdown 硬换行，与头部元数据行一致），
    否则一行不会被渲染成独立换行（§8.6）。
    """
    lines = ["## 来源"]
    for item in references:
        lines.append(f"[{item['id']}] {item['source']}  ")
    return "\n".join(lines) if references else ""


def _report_task(kind: str) -> str:
    if kind == "weekly":
        return (
            "根据中控提供的本周期完整原始记录流，一次性生成整份周报正文。"
            "覆盖本周做了什么、关注点、进展、问题与想法变化，全部以记录流为唯一事实来源。"
        )
    return (
        "根据中控提供的本周期完整原始记录流，一次性生成整份月报正文。"
        "覆盖本月做了什么、关注点、进展、问题与想法变化，全部以记录流为唯一事实来源。"
    )


def _model_label(model_config: settings.ModelDict) -> str:
    model_id = str(model_config.get("model_id", "")).strip()
    name = str(model_config.get("name", "")).strip()
    return model_id or name or "未标明"


def _duration_label(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    total_seconds = round(seconds)
    minutes, remaining = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分 {remaining} 秒"
    return f"{minutes} 分 {remaining} 秒"


def _token_label(usage: dict[str, int]) -> str:
    prompt = usage.get("prompt_tokens", 0)
    completion = usage.get("completion_tokens", 0)
    total = usage.get("total_tokens", 0) or prompt + completion
    cached = usage.get("cached_tokens", 0)
    cache_miss = usage.get("cache_miss_tokens", 0)
    return (
        f"{total:,}（输入 {prompt:,}，输出 {completion:,}，"
        f"缓存命中 {cached:,}，缓存未命中 {cache_miss:,}）"
    )


def generate_analysis_report(
    kind: str,
    anchor: datetime.date,
    model_config: settings.ModelDict,
) -> tuple[str, bool, Path | None]:
    """单次 Report Agent 直接生成完整周报 / 月报（手动/自动同一流程、同一路径）。"""
    span = _period_span(kind, anchor)
    if span is None:
        return "分析报告只支持 weekly 或 monthly。", False, None
    start, end = span
    report_name = (
        f"{start:%Y-%m-%d} 至 {end:%Y-%m-%d} 分析周报"
        if kind == "weekly"
        else f"{start:%Y年%m月} 分析月报"
    )

    report_path = _analysis_report_path(kind, start, end)
    report_lock = FileLock.acquire(settings.ANALYSIS_DIR / ".report.lock")
    if report_lock is None:
        return REPORT_BUSY_MESSAGE, False, None
    generation_started = time.perf_counter()
    run_id = uuid.uuid4().hex
    usage = UsageAccumulator()
    try:
        logger.info(
            "analysis_started run=%s kind=%s period=%s..%s",
            run_id,
            kind,
            start,
            end,
        )
        logs = _existing_logs(start, end)
        if not logs:
            return (
                f"{start:%Y-%m-%d} 至 {end:%Y-%m-%d} 没有日记记录。",
                False,
                None,
            )
        records = _period_records(logs)
        if not records:
            return "日记中没有可识别的标准记录。", False, None

        input_text = _report_input(records)
        raw_body = _call_report_agent(
            _report_task(kind),
            input_text,
            model_config,
            usage,
            run_id,
        )
        if not raw_body:
            return "报告正文为空。", False, None
        summary, references = _parse_report_response(raw_body, records)
        if not summary:
            return "报告正文为空。", False, None

        source_table = _source_table(references)
        # 每行 > 元数据末尾补两个空格（Markdown 硬换行），否则渲染时挤成一段不换行。
        header_lines = [
            f"> 生成时间：{datetime.datetime.now(tz=_UTC8):%Y-%m-%d %H:%M}  ",
            f"> 使用模型：{_model_label(model_config)}  ",
            f"> 生成耗时：{_duration_label(time.perf_counter() - generation_started)}  ",
            f"> Token 用量：{_token_label(usage.totals())}  ",
            f"> 原始日记范围：{start:%Y-%m-%d} 至 {end:%Y-%m-%d}  ",
            f"> 分析运行：{run_id}  ",
        ]
        final_content = (
            f"# {report_name}\n\n" + "\n".join(header_lines) + "\n\n"
            + summary
            + "\n"
            + (("\n\n" + source_table + "\n") if source_table else "")
        )
        atomic_write(report_path, final_content)
        logger.info("analysis_completed run=%s kind=%s", run_id, kind)
        return summary, True, report_path
    except Exception as error:
        message = str(error) or error.__class__.__name__
        logger.error(
            "analysis_failed run=%s error_type=%s message=%s",
            run_id,
            error.__class__.__name__,
            message,
        )
        return f"分析失败: {message}", False, None
    finally:
        report_lock.release()