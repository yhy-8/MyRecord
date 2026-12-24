"""云端 AI 总结与周期报告：原始日记提取、每日总结、单次周/月报生成与引用校验。

设计约束：
- 原始日记是唯一事实源：周报/月报仅读取本周期 `Records/YYYY-MM-DD.md` 原始记录流，
  绝不读取每日总结或旧报告；
- 所有 AI 任务（每日总结、周报、月报）统一遵从 `model.reasoning_effort`；
- 报告单次请求返回纯 JSON（`summary` + `references`），中控做确定性引用校验、
  生成文末 `## 来源` 表与头部审计元数据，并原子写盘（无多 Agent 外壳、无 AI 审核循环）。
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

from .. import config as server_config
from ..hub import render as _format
from ..hub.atomic_write import atomic_write
from ..hub.store import Store
from .ai_client import (
    OUTPUT_FILTERED_MARKER,
    OUTPUT_TRUNCATED_MARKER,
    call_ai,
    response_telemetry,
)
from .file_lock import FileLock


logger = logging.getLogger(__name__)

_MAX_REPORT_INPUT_CHARS = 120_000
_DAILY_SUMMARY_FORMAT_RETRIES = 2
_DAILY_SUMMARY_MAX_TOKENS = 16384
_REPORT_MAX_TOKENS = 65536

# 报告锁被占用（如手动 `report` 正在运行）时的固定文案；自动调度据此顺延而非记为失败。
REPORT_BUSY_MESSAGE = "另一个分析报告正在生成，请稍后重试。"

_UTC8 = datetime.timezone(datetime.timedelta(hours=8))

_MARKER_COMMENT_RE = re.compile(
    r"^[ \t]*<!--\s*(?:myrecord|agentrecord)[^>]*?-->[ \t]*$\n?",
    re.MULTILINE,
)
_REFERENCE_RE = re.compile(r"^R-\d{8}-\d+(-\d+)?$")


class ReportError(RuntimeError):
    """一次报告生成未能完成。"""

    def __init__(self, message: str, *, response: str = "", telemetry: dict | None = None):
        super().__init__(message)
        self.response = response
        self.telemetry = telemetry or {}


def is_json_container(text: str) -> bool:
    """判断整个文本是否为 JSON 对象或数组。"""
    try:
        value = json.loads(text.strip())
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(value, (dict, list))


@dataclass
class UsageAccumulator:
    """累计当前报告生成过程的 Token 用量。"""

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


# ---------- 周期范围、原始记录流与报告路径 ----------


def _date_span(start: datetime.date, end: datetime.date) -> list[str]:
    dates: list[str] = []
    current = start
    while current <= end:
        dates.append(current.isoformat())
        current += datetime.timedelta(days=1)
    return dates


def existing_logs(
    start: datetime.date,
    end: datetime.date,
    *,
    records_dir: Path | None = None,
) -> list[tuple[str, str]]:
    """读取时间范围内存在的原始日记文件。"""
    base = records_dir if records_dir is not None else server_config.load()["paths"]["records_dir"]
    logs: list[tuple[str, str]] = []
    for date in _date_span(start, end):
        path = base / f"{date}.md"
        if path.exists():
            logs.append((date, path.read_text(encoding="utf-8")))
    return logs


def period_span(kind: str, anchor: datetime.date) -> tuple[datetime.date, datetime.date] | None:
    """返回 `anchor` 所在自然周（周一至周日）或自然月的 [start, end]。"""
    if kind == "weekly":
        start = anchor - datetime.timedelta(days=anchor.weekday())
        return start, start + datetime.timedelta(days=6)
    if kind == "monthly":
        start = anchor.replace(day=1)
        next_month = (start.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
        return start, next_month - datetime.timedelta(days=1)
    return None


def report_path(
    kind: str,
    start: datetime.date,
    end: datetime.date,
    *,
    analysis_dir: Path | None = None,
) -> Path:
    base = (
        analysis_dir
        if analysis_dir is not None
        else server_config.load()["paths"]["analysis_dir"]
    )
    if kind == "weekly":
        return base / "Weekly" / f"{start:%Y-%m-%d}_to_{end:%Y-%m-%d}.md"
    return base / "Monthly" / f"{start:%Y-%m}.md"


def period_records(logs: list[tuple[str, str]]) -> list[dict]:
    """解析时间范围内的完整原始记录流（跳过 `<summary>` 区域），保留 1-based 文件行号。"""
    records: list[dict] = []
    for date, content in logs:
        summary_spans = [
            (m.start(0), m.end(0))
            for m in re.finditer(r"<summary>.*?</summary>", content, re.DOTALL)
        ]
        for match in _format.RECORD_PATTERN.finditer(content):
            if any(s <= match.start() < e for s, e in summary_spans):
                continue
            tag = (match.group(2) or "").strip()
            text = match.group(3).strip()
            text = re.sub(
                rf"^{re.escape(_format.ESCAPED_RECORD_MARKER)}\s*$",
                _format.RECORD_MARKER,
                text,
                flags=re.MULTILINE,
            )
            line = content[: match.start()].count("\n") + 1
            records.append(
                {
                    "source_id": f"R-{date.replace('-', '')}-{line}",
                    "date": date,
                    "time": match.group(1),
                    "line": line,
                    "tag": tag,
                    "text": text,
                }
            )
    return records


def _log_without_summary(content: str) -> str:
    return re.sub(
        r"<summary>.*?</summary>",
        "<summary>（已省略）</summary>",
        content,
        count=1,
        flags=re.DOTALL,
    )


def _strip_record_markers(content: str) -> str:
    return _MARKER_COMMENT_RE.sub("", content)


# ---------- 每日总结 ----------


def _normalize_daily_summary(value: object) -> tuple[str, list[str]]:
    """剥离无害的外层包装，再校验每日总结正文。"""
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

    errors: list[str] = []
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


def summarize_diary(
    date: str,
    model_config: server_config.ModelDict,
    *,
    records_dir: Path | None = None,
) -> tuple[str, bool]:
    """生成某日总结并安全写回顶部 `<summary>`（带内容哈希防陈旧覆盖与格式修正重试）。"""
    try:
        base = (
            records_dir
            if records_dir is not None
            else server_config.load()["paths"]["records_dir"]
        )
        file_path = base / f"{date}.md"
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
        max_attempts = _DAILY_SUMMARY_FORMAT_RETRIES + 1
        current_prompt = prompt
        summary = ""
        for attempt in range(1, max_attempts + 1):
            raw_summary, success = call_ai(
                current_prompt,
                model_config,
                max_tokens=_DAILY_SUMMARY_MAX_TOKENS,
            )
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
            if attempt == max_attempts:
                return f"日记总结连续 {max_attempts} 次未通过校验: {problem}", False
            current_prompt = (
                prompt
                + "\n\n【中控格式修正】\n"
                + f"上一响应未通过格式校验：{problem}。"
                + "请重新执行原任务，只输出连续的 Markdown 正文。"
            )
        result = Store(base).update_summary(
            date,
            summary,
            expected_content_hash=original_hash,
        )
        if not result.endswith("总结已写入文档顶部。"):
            return result, False
        return summary, True
    except Exception as error:
        logger.error("daily_summary_failed date=%s error_type=%s", date, error.__class__.__name__)
        return f"日记总结异常: {error}", False


# ---------- 周期报告（周报 / 月报） ----------


def _format_report_input(records: list[dict]) -> str:
    """按天分块：`[YYYYMMDD]` + `行号: 内容`。"""
    blocks: list[str] = []
    current_date: str | None = None
    lines: list[str] = []
    for record in records:
        date = record.get("date", "")
        if date != current_date:
            if current_date is not None:
                blocks.append(f"[{current_date.replace('-', '')}]\n" + "\n".join(lines))
            current_date = date
            lines = []
        lines.append(f"{record.get('line', 0)}: {record.get('text', '')}")
    if current_date is not None:
        blocks.append(f"[{current_date.replace('-', '')}]\n" + "\n".join(lines))
    return "\n\n".join(blocks)


def _build_report_prompt(kind: str, input_data: str) -> str:
    period_label = "本周" if kind == "weekly" else "本月"
    report_label = "周报" if kind == "weekly" else "月报"
    return f"""[程序周期报告任务]
你是 MyRecord 的周期报告生成引擎，一次性整理本周期原始记录并生成完整{report_label}。
只能使用本次输入，不能读写文件、数据库或调用工具；头部审计元数据、文末来源表与文件持久化都由中控完成。

【任务要求】
根据中控提供的本周期完整原始记录流，一次性生成整份{report_label}正文。
覆盖{period_label}做了什么、关注点、进展、问题与想法变化，全部以记录流为唯一事实来源。
保持简洁，避免重复、套话与无必要展开，不省略重要信息；禁止编造、心理诊断和行为教练式指示；
区分用户记录与引用的 AI 内容。

【引用规则（所有标点为英文半角）】
- 正文引用具体信息时在句末标注编号，例如“完成了某项工作。[1]”，编号从 1 开始。
- 在 references 数组中列出每个编号对应的来源：
  - 单行：`R-YYYYMMDD-行号`（如 `R-20260816-1`）
  - 多行连续：`R-YYYYMMDD-起始行-结束行`（如 `R-20260816-2-3`）
- 只引用输入中实际出现的行号，不得编造；按 id 升序排列。

【JSON 输出格式】
只输出一个纯 JSON 对象，不要任何额外文字或 Markdown 代码围栏：
{{
  "summary": "包含引用编号的 Markdown 报告正文",
  "references": [
    {{"id": 1, "source": "R-20260816-1"}},
    {{"id": 2, "source": "R-20260816-2-3"}}
  ]
}}

【中控提供的原始记录（按天分块：块首 [YYYYMMDD]，块内每行 行号: 内容）】
{input_data}"""


def _parse_reference(source: str) -> tuple[str, int, int] | None:
    source = source.strip()
    if not _REFERENCE_RE.match(source):
        return None
    parts = source.split("-")
    nums = [int(p) for p in parts[2:]]
    return parts[1], nums[0], nums[-1]


def _strip_json_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        _, _, body = text.partition("\n")
        if body.endswith("```"):
            body = body[:-3]
        return body.strip()
    return text


def _parse_report_response(raw: str, records: list[dict]) -> tuple[str, list[dict]]:
    """解析模型返回的纯 JSON（允许剥离外层代码围栏）并校验每条引用。"""
    text = _strip_json_fences(raw)
    try:
        obj = json.loads(text)
    except (json.JSONDecodeError, TypeError) as error:
        raise ReportError(f"报告输出不是合法 JSON: {error}", response=raw)
    if not isinstance(obj, dict):
        raise ReportError("报告输出 JSON 顶层不是对象", response=raw)
    summary = obj.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ReportError("报告 summary 缺失或不是文本", response=raw)
    references = obj.get("references")
    if not isinstance(references, list):
        references = []
    max_line: dict[str, int] = {}
    for record in records:
        date = record.get("date", "").replace("-", "")
        max_line[date] = max(max_line.get(date, 0), record.get("line", 0))
    kept: list[dict] = []
    for item in references:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        if isinstance(raw_id, bool):
            ref_id = None
        elif isinstance(raw_id, int):
            ref_id = raw_id
        elif isinstance(raw_id, str) and raw_id.strip().isdigit():
            ref_id = int(raw_id.strip())
        else:
            ref_id = None
        if ref_id is None or ref_id < 1:
            logger.warning("report_reference_id_invalid id=%r", raw_id)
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
        kept.append({"id": ref_id, "source": source})
    kept.sort(key=lambda item: item["id"])
    return summary.strip(), kept


def _source_table(references: list[dict]) -> str:
    if not references:
        return ""
    lines = ["## 来源", *(f"[{item['id']}] {item['source']}  " for item in references)]
    return "\n".join(lines)


def _model_label(model_config: server_config.ModelDict) -> str:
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
    model_config: server_config.ModelDict,
    *,
    records_dir: Path | None = None,
    analysis_dir: Path | None = None,
) -> tuple[str, bool, Path | None]:
    """单次模型调用生成完整周报 / 月报（手动与自动调度共用同一路径，直接覆盖）。"""
    span = period_span(kind, anchor)
    if span is None:
        return "分析报告只支持 weekly 或 monthly。", False, None
    start, end = span
    report_name = (
        f"{start:%Y-%m-%d} 至 {end:%Y-%m-%d} 分析周报"
        if kind == "weekly"
        else f"{start:%Y年%m月} 分析月报"
    )

    paths = server_config.load()["paths"] if (records_dir is None or analysis_dir is None) else {}
    rec_dir = records_dir if records_dir is not None else paths["records_dir"]
    ana_dir = analysis_dir if analysis_dir is not None else paths["analysis_dir"]

    target_path = report_path(kind, start, end, analysis_dir=ana_dir)
    report_lock = FileLock.acquire(ana_dir / ".report.lock")
    if report_lock is None:
        return REPORT_BUSY_MESSAGE, False, None

    started = time.perf_counter()
    run_id = uuid.uuid4().hex
    usage = UsageAccumulator()
    try:
        logger.info("analysis_started run=%s kind=%s period=%s..%s", run_id, kind, start, end)
        logs = existing_logs(start, end, records_dir=rec_dir)
        if not logs:
            return f"{start:%Y-%m-%d} 至 {end:%Y-%m-%d} 没有日记记录。", False, None
        records = period_records(logs)
        if not records:
            return "日记中没有可识别的标准记录。", False, None

        input_text = _format_report_input(records)
        if len(input_text) > _MAX_REPORT_INPUT_CHARS:
            raise ReportError(
                f"report 输入超过安全上限（{len(input_text)} > {_MAX_REPORT_INPUT_CHARS} 字符）"
            )

        response = call_ai(
            _build_report_prompt(kind, input_text),
            model_config,
            structured_output=False,
            max_tokens=_REPORT_MAX_TOKENS,
        )
        raw_text, success = response
        telemetry = response_telemetry(response)
        usage.observe(telemetry)
        if not success:
            if OUTPUT_TRUNCATED_MARKER in raw_text or OUTPUT_FILTERED_MARKER in raw_text:
                raise ReportError("report 输出未完整交付", response=raw_text, telemetry=telemetry)
            raise ReportError(f"report 调用失败: {raw_text}", response=raw_text, telemetry=telemetry)

        raw_body = raw_text.strip()
        if not raw_body:
            return "报告正文为空。", False, None
        summary, references = _parse_report_response(raw_body, records)
        if not summary:
            return "报告正文为空。", False, None

        source_table = _source_table(references)
        header_lines = [
            f"> 生成时间：{datetime.datetime.now(tz=_UTC8):%Y-%m-%d %H:%M}  ",
            f"> 使用模型：{_model_label(model_config)}  ",
            f"> 生成耗时：{_duration_label(time.perf_counter() - started)}  ",
            f"> Token 用量：{_token_label(usage.totals())}  ",
            f"> 原始日记范围：{start:%Y-%m-%d} 至 {end:%Y-%m-%d}  ",
            f"> 分析运行：{run_id}  ",
        ]
        final_content = (
            f"# {report_name}\n\n"
            + "\n".join(header_lines)
            + "\n\n"
            + summary
            + "\n"
            + (("\n\n" + source_table + "\n") if source_table else "")
        )
        atomic_write(target_path, final_content)
        logger.info(
            "analysis_completed run=%s kind=%s total_tokens=%s",
            run_id,
            kind,
            usage.totals()["total_tokens"],
        )
        return summary, True, target_path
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
