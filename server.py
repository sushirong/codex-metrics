"""Codex 桌面端用量面板 MCP 服务。

本模块提供一个零第三方依赖的 stdio MCP 服务，供 Codex 桌面 App 通过
MCP Apps 机制加载本地用量面板。服务只读取本机 Codex 会话元数据和
rollout 日志，不修改任何会话文件，也不访问网络。

数据来源：
1. ``~/.codex/state_5.sqlite``：读取最近会话及其 rollout 文件路径。
2. ``~/.codex/sessions/**/rollout-*.jsonl``：增量读取 token 统计、上下文
   用量、任务起止时间和步骤完成事件。

说明：
- TPS 是根据任务耗时和输出 token 计算的端到端近似值，包含工具调用等待时间，
  不等同于模型纯解码速度。
- 缓存命中率按会话累计 ``cached_input_tokens / input_tokens`` 计算。
- 额度信息仅在会话日志提供 ``rate_limits`` 时显示，否则显示为空。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


# MCP 服务标识，写入 initialize 响应和桌面端状态栏。
SERVER_NAME = "codex-metrics"
SERVER_VERSION = "1.0.0"

# 与 Codex 桌面 App 兼容的 MCP 协议版本。
MCP_PROTOCOL_VERSION = "2025-06-18"

# MCP App 资源 URI，桌面端通过该 URI 读取 HTML 面板。
UI_URI = "ui://codex-metrics/dashboard.html"

# Codex 数据目录，优先读取 CODEX_HOME 环境变量，便于测试或多环境隔离。
CODEX_HOME = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
STATE_DB_PATH = CODEX_HOME / "state_5.sqlite"
SESSION_INDEX_PATH = CODEX_HOME / "session_index.jsonl"
SESSIONS_DIR = CODEX_HOME / "sessions"

# 面板 HTML 与服务脚本放在同一目录，便于整体移动或卸载。
DASHBOARD_PATH = Path(__file__).with_name("dashboard.html")

# 限制 threadId 字符集，防止把外部参数拼进文件路径时产生路径穿越。
THREAD_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

# 读取会话列表和标题的缓存时间，避免面板每秒刷新都重复扫描 SQLite。
THREAD_CACHE_SECONDS = 2.0
INDEX_CACHE_SECONDS = 10.0


def debug_log(message: str) -> None:
    """在显式开启调试时向标准错误输出诊断信息。

    参数：
        message: 需要记录的诊断文本，不应包含用户消息内容或凭证。

    返回：
        无返回值。

    异常：
        本函数不主动抛出异常；标准错误写入失败时由调用方忽略。
    """

    if os.environ.get("CODEX_METRICS_DEBUG") == "1":
        try:
            sys.stderr.write(f"[codex-metrics] {message}\n")
            sys.stderr.flush()
        except OSError:
            # 诊断日志失败不能影响 MCP 主通道，因此这里只做静默降级。
            pass


def parse_iso_time_ms(value: Any) -> int | None:
    """把 ISO 8601 时间字符串转换为 Unix 毫秒时间戳。

    参数：
        value: 可能来自 JSONL 的 ``timestamp`` 字段，通常是 UTC ISO 字符串。

    返回：
        转换成功时返回毫秒时间戳；字段为空或格式不合法时返回 ``None``。

    异常：
        不向调用方抛出异常，解析失败会返回 ``None``。
    """

    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return int(parsed.timestamp() * 1000)


def normalize_epoch_ms(value: Any) -> int:
    """兼容秒、毫秒和微秒三种时间戳单位并统一为毫秒。

    参数：
        value: SQLite 或 JSON 中读到的时间戳，可能是整数、浮点数或字符串。

    返回：
        统一后的 Unix 毫秒时间戳；无法解析时返回 0。

    异常：
        不向调用方抛出异常。
    """

    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if not number:
        return 0
    absolute = abs(number)
    if absolute > 10**14:
        return int(number / 1000)
    if absolute > 10**11:
        return int(number)
    if absolute > 10**9:
        return int(number * 1000)
    return int(number)


def collapse_text(value: Any, limit: int = 80) -> str:
    """压缩空白并截断文本，避免超长会话标题撑破面板。

    参数：
        value: 原始文本，允许为 ``None``。
        limit: 返回文本的最大字符数，必须为正整数。

    返回：
        压缩空白后的单行文本；空值时返回空字符串。

    异常：
        不向调用方抛出异常。
    """

    if value is None:
        return ""
    text = " ".join(str(value).split())
    if limit > 0 and len(text) > limit:
        return text[: max(1, limit - 1)].rstrip() + "…"
    return text


def safe_int(value: Any) -> int:
    """把可能为空或字符串的数字转换为整数。

    参数：
        value: 需要转换的原始值。

    返回：
        转换成功时返回整数；空值或非法值返回 0。

    异常：
        不向调用方抛出异常。
    """

    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def format_compact_number(value: Any) -> str:
    """把 token 数量格式化为适合文本摘要的紧凑形式。

    参数：
        value: token 数量。

    返回：
        例如 ``12.3K``、``2.96M``；空值返回 ``--``。

    异常：
        不向调用方抛出异常。
    """

    if value is None:
        return "--"
    number = float(safe_int(value))
    if abs(number) >= 1_000_000_000:
        return f"{number / 1_000_000_000:.2f}B"
    if abs(number) >= 1_000_000:
        return f"{number / 1_000_000:.2f}M"
    if abs(number) >= 1_000:
        return f"{number / 1_000:.1f}K"
    return str(int(number))


@dataclass
class ThreadSummary:
    """最近会话的摘要信息。

    字段说明：
        thread_id: Codex 会话唯一标识。
        title: 用户可读的会话标题，最多保留 80 个字符。
        updated_at_ms: 最近更新时间，统一为 Unix 毫秒时间戳。
        rollout_path: 该会话对应的 JSONL 文件绝对路径。
    """

    thread_id: str
    title: str
    updated_at_ms: int
    rollout_path: Path

    def to_dict(self) -> dict[str, Any]:
        """转换为 MCP 工具可直接返回的字典。

        返回：
            仅包含面板需要的公开字段，不暴露完整文件路径。
        """

        return {
            "thread_id": self.thread_id,
            "title": self.title,
            "updated_at_ms": self.updated_at_ms,
        }


class RolloutTracker:
    """增量解析单个 Codex rollout JSONL 文件。

    该对象只保留统计元数据，不保存用户消息、工具输出或推理正文。
    每次 ``update`` 只读取文件新增字节，适合面板每秒轮询。
    """

    def __init__(self, path: Path) -> None:
        """创建 rollout 解析器。

        参数：
            path: rollout JSONL 文件路径。
        """

        self.path = path
        self.offset = 0
        self.partial_line = b""
        self.thread_id: str | None = None
        self.cwd: str | None = None
        self.model: str | None = None
        self.model_context_window = 0
        self.total_token_usage: dict[str, Any] | None = None
        self.last_token_usage: dict[str, Any] | None = None
        self.thread_token_usage: dict[str, Any] | None = None
        self.turn_token_usage: dict[str, Any] | None = None
        self.last_turn_usage_turn_id: str | None = None
        self.last_response_usage: dict[str, Any] | None = None
        self.rate_limits: dict[str, Any] | None = None
        self.last_event_epoch_ms: int | None = None
        self.last_usage_timestamp_ms: int | None = None
        self.current_turn_id: str | None = None
        self.completed_turn_id: str | None = None
        self.task_status = "idle"
        self.task_started_by_id: dict[str, dict[str, Any]] = {}
        self.task_complete_by_id: dict[str, dict[str, Any]] = {}
        self.turn_order: list[str] = []
        self.step_counts: dict[str, int] = {}
        self.recent_token_records: deque[dict[str, Any]] = deque(maxlen=200)

    def reset(self) -> None:
        """清空解析状态，用于文件被截断或重写后的恢复。"""

        self.offset = 0
        self.partial_line = b""
        self.thread_id = None
        self.cwd = None
        self.model = None
        self.model_context_window = 0
        self.total_token_usage = None
        self.last_token_usage = None
        self.thread_token_usage = None
        self.turn_token_usage = None
        self.last_turn_usage_turn_id = None
        self.last_response_usage = None
        self.rate_limits = None
        self.last_event_epoch_ms = None
        self.last_usage_timestamp_ms = None
        self.current_turn_id = None
        self.completed_turn_id = None
        self.task_status = "idle"
        self.task_started_by_id.clear()
        self.task_complete_by_id.clear()
        self.turn_order.clear()
        self.step_counts.clear()
        self.recent_token_records.clear()

    def update(self) -> None:
        """读取 rollout 文件的新增内容并更新统计状态。

        返回：
            无返回值。

        异常：
            文件无法读取时抛出 ``OSError``，由上层决定是否展示旧数据。
        """

        try:
            file_size = self.path.stat().st_size
        except OSError:
            raise
        if file_size < self.offset:
            # 文件被截断或替换时从头重建，避免继续按旧偏移读取。
            self.reset()
        if file_size == self.offset:
            return

        with self.path.open("rb") as handle:
            handle.seek(self.offset)
            remaining = file_size - self.offset
            while remaining > 0:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                self.offset += len(chunk)
                self._consume_bytes(chunk)

    def _consume_bytes(self, chunk: bytes) -> None:
        """按换行切分字节块并解析完整 JSONL 行。

        参数：
            chunk: 从 rollout 文件新读取的字节块。

        返回：
            无返回值。
        """

        buffer = self.partial_line + chunk
        lines = buffer.split(b"\n")
        self.partial_line = lines.pop() if lines else b""
        for raw_line in lines:
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                event = json.loads(raw_line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                # 单行损坏不应终止整个会话解析，跳过该行继续处理后续事件。
                continue
            if isinstance(event, dict):
                self._consume_event(event)

    def _consume_event(self, event: dict[str, Any]) -> None:
        """处理单条 rollout 事件，只提取用量和任务统计字段。

        参数：
            event: 已解析的 JSONL 事件对象。

        返回：
            无返回值。
        """

        timestamp_ms = parse_iso_time_ms(event.get("timestamp"))
        if timestamp_ms is not None:
            self.last_event_epoch_ms = timestamp_ms

        event_type = event.get("type")
        payload = event.get("payload")
        if not isinstance(payload, dict):
            payload = {}

        if event_type == "session_meta":
            thread_id = payload.get("id")
            if isinstance(thread_id, str) and thread_id:
                self.thread_id = thread_id
            cwd = payload.get("cwd")
            if isinstance(cwd, str) and cwd:
                self.cwd = cwd
            return

        if event_type == "turn_context":
            model = payload.get("model")
            if isinstance(model, str) and model:
                self.model = model
            return

        if event_type == "token_usage_record":
            self._consume_token_usage_record(payload, timestamp_ms)
            return

        if event_type != "event_msg":
            return

        payload_type = payload.get("type")
        if payload_type == "task_started":
            self._consume_task_started(payload)
        elif payload_type == "task_complete":
            self._consume_task_complete(payload)
        elif payload_type == "token_count":
            self._consume_token_count(payload)
        elif payload_type == "item_completed":
            self._consume_item_completed(payload)

    def _consume_task_started(self, payload: dict[str, Any]) -> None:
        """处理任务开始事件，记录当前轮次和起始时间。

        参数：
            payload: ``task_started`` 事件负载。

        返回：
            无返回值。
        """

        turn_id = payload.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            return
        if turn_id not in self.task_started_by_id:
            self.turn_order.append(turn_id)
        self.task_started_by_id[turn_id] = {
            "turn_id": turn_id,
            "started_at": payload.get("started_at"),
            "model_context_window": payload.get("model_context_window"),
        }
        self.current_turn_id = turn_id
        self.task_status = "working"
        self.step_counts.setdefault(turn_id, 0)
        model_context_window = safe_int(payload.get("model_context_window"))
        if model_context_window > 0:
            self.model_context_window = model_context_window

    def _consume_task_complete(self, payload: dict[str, Any]) -> None:
        """处理任务完成事件，记录耗时和首 token 时间。

        参数：
            payload: ``task_complete`` 事件负载。

        返回：
            无返回值。
        """

        turn_id = payload.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            return
        self.task_complete_by_id[turn_id] = {
            "turn_id": turn_id,
            "started_at": payload.get("started_at"),
            "completed_at": payload.get("completed_at"),
            "duration_ms": payload.get("duration_ms"),
            "time_to_first_token_ms": payload.get("time_to_first_token_ms"),
        }
        self.completed_turn_id = turn_id
        if self.current_turn_id == turn_id:
            self.task_status = "idle"

    def _consume_token_count(self, payload: dict[str, Any]) -> None:
        """处理 token_count 事件，更新上下文和累计用量。

        参数：
            payload: ``token_count`` 事件负载。

        返回：
            无返回值。
        """

        info = payload.get("info")
        if isinstance(info, dict):
            total_usage = info.get("total_token_usage")
            if isinstance(total_usage, dict):
                self.total_token_usage = total_usage
            last_usage = info.get("last_token_usage")
            if isinstance(last_usage, dict):
                self.last_token_usage = last_usage
            window_size = safe_int(info.get("model_context_window"))
            if window_size > 0:
                self.model_context_window = window_size
        rate_limits = payload.get("rate_limits")
        if isinstance(rate_limits, dict):
            self.rate_limits = rate_limits

    def _consume_item_completed(self, payload: dict[str, Any]) -> None:
        """处理步骤完成事件，累计当前轮次步骤数。

        参数：
            payload: ``item_completed`` 事件负载。

        返回：
            无返回值。
        """

        turn_id = payload.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            turn_id = self.current_turn_id
        if not turn_id:
            return
        self.step_counts[turn_id] = self.step_counts.get(turn_id, 0) + 1

    def _consume_token_usage_record(
        self,
        payload: dict[str, Any],
        timestamp_ms: int | None,
    ) -> None:
        """处理单次模型响应用量记录。

        参数：
            payload: ``token_usage_record`` 事件负载。
            timestamp_ms: 事件发生时间，单位毫秒。

        返回：
            无返回值。
        """

        thread_id = payload.get("thread_id")
        if isinstance(thread_id, str) and thread_id:
            self.thread_id = thread_id
        model = payload.get("model")
        if isinstance(model, str) and model:
            self.model = model

        usage = payload.get("usage")
        if isinstance(usage, dict):
            self.last_response_usage = usage
        turn_usage = payload.get("turn_token_usage")
        if isinstance(turn_usage, dict):
            self.turn_token_usage = turn_usage
        thread_usage = payload.get("thread_token_usage")
        if isinstance(thread_usage, dict):
            self.thread_token_usage = thread_usage

        turn_id = payload.get("turn_id")
        if isinstance(turn_id, str) and turn_id:
            self.last_turn_usage_turn_id = turn_id
            if self.current_turn_id is None:
                self.current_turn_id = turn_id
            output_tokens = 0
            total_tokens = 0
            if isinstance(usage, dict):
                output_tokens = safe_int(usage.get("output_tokens"))
                total_tokens = safe_int(usage.get("total_tokens"))
            self.recent_token_records.append(
                {
                    "turn_id": turn_id,
                    "timestamp_ms": timestamp_ms,
                    "output_tokens": output_tokens,
                    "total_tokens": total_tokens,
                }
            )
        if timestamp_ms is not None:
            self.last_usage_timestamp_ms = timestamp_ms

    def _display_turn_id(self) -> str | None:
        """选择面板应展示的轮次。

        返回：
            当前轮次优先；没有当前轮次时返回最近完成轮次或最后一个已知轮次。
        """

        if self.current_turn_id:
            return self.current_turn_id
        if self.completed_turn_id:
            return self.completed_turn_id
        if self.turn_order:
            return self.turn_order[-1]
        if self.recent_token_records:
            return self.recent_token_records[-1].get("turn_id")
        return None

    def _turn_output_tokens(self, turn_id: str | None) -> int:
        """计算指定轮次的累计输出 token。

        参数：
            turn_id: 需要统计的轮次 ID。

        返回：
            该轮次累计输出 token；无法确定时返回 0。
        """

        if not turn_id:
            return 0
        if (
            self.last_turn_usage_turn_id == turn_id
            and isinstance(self.turn_token_usage, dict)
        ):
            return safe_int(self.turn_token_usage.get("output_tokens"))
        return sum(
            safe_int(record.get("output_tokens"))
            for record in self.recent_token_records
            if record.get("turn_id") == turn_id
        )

    def _compute_tps(self, turn_id: str | None) -> tuple[float | None, str | None, int | None]:
        """计算端到端近似 TPS 和 TTFT。

        参数：
            turn_id: 需要计算的轮次 ID。

        返回：
            三元组 ``(tps, mode, ttft_ms)``。``mode`` 为 ``live`` 或
            ``last_turn``；没有可用时间数据时返回 ``None``。
        """

        if not turn_id:
            return None, None, None
        output_tokens = self._turn_output_tokens(turn_id)
        if output_tokens <= 0:
            return None, None, None

        started = self.task_started_by_id.get(turn_id, {})
        started_at = started.get("started_at")
        if self.task_status == "working" and started_at is not None:
            try:
                elapsed_seconds = max(0.1, time.time() - float(started_at))
            except (TypeError, ValueError):
                elapsed_seconds = 0.0
            if elapsed_seconds > 0:
                return output_tokens / elapsed_seconds, "live", None

        complete = self.task_complete_by_id.get(turn_id)
        if not complete:
            return None, None, None

        duration_ms = safe_int(complete.get("duration_ms"))
        if duration_ms <= 0:
            completed_at = complete.get("completed_at")
            if completed_at is not None and started_at is not None:
                try:
                    duration_ms = int((float(completed_at) - float(started_at)) * 1000)
                except (TypeError, ValueError):
                    duration_ms = 0
        if duration_ms <= 0:
            return None, None, safe_int(complete.get("time_to_first_token_ms")) or None

        tps = output_tokens / (duration_ms / 1000.0)
        ttft_ms = safe_int(complete.get("time_to_first_token_ms")) or None
        return tps, "last_turn", ttft_ms

    def _context_snapshot(self) -> dict[str, Any]:
        """构造上下文窗口使用情况。

        返回：
            包含 ``used_tokens``、``window_size`` 和 ``used_percent`` 的字典。
        """

        last_usage = self.last_token_usage or self.last_response_usage or {}
        used_tokens = safe_int(last_usage.get("total_tokens"))
        if used_tokens <= 0:
            used_tokens = safe_int(last_usage.get("input_tokens")) + safe_int(
                last_usage.get("output_tokens")
            )
        window_size = self.model_context_window
        if window_size <= 0:
            started = self.task_started_by_id.get(self._display_turn_id() or "", {})
            window_size = safe_int(started.get("model_context_window"))
        used_percent = (
            (used_tokens / window_size) * 100.0 if window_size > 0 and used_tokens > 0 else None
        )
        return {
            "used_tokens": used_tokens if used_tokens > 0 else None,
            "window_size": window_size if window_size > 0 else None,
            "used_percent": round(used_percent, 2) if used_percent is not None else None,
        }

    def _token_snapshot(self) -> dict[str, Any]:
        """构造会话累计 token 明细和缓存命中率。

        返回：
            包含输入、缓存、输出和总 token 的字典。
        """

        usage = (
            self.thread_token_usage
            or self.total_token_usage
            or self.last_response_usage
            or {}
        )
        input_tokens = safe_int(usage.get("input_tokens"))
        cached_input_tokens = safe_int(usage.get("cached_input_tokens"))
        cache_write_input_tokens = safe_int(usage.get("cache_write_input_tokens"))
        output_tokens = safe_int(usage.get("output_tokens"))
        reasoning_output_tokens = safe_int(usage.get("reasoning_output_tokens"))
        total_tokens = safe_int(usage.get("total_tokens"))
        if total_tokens <= 0:
            total_tokens = input_tokens + output_tokens
        uncached_input_tokens = max(0, input_tokens - cached_input_tokens)
        cache_hit_percent = (
            round((cached_input_tokens / input_tokens) * 100.0, 2)
            if input_tokens > 0
            else None
        )
        return {
            "input": input_tokens,
            "cached_input": cached_input_tokens,
            "cache_write_input": cache_write_input_tokens,
            "uncached_input": uncached_input_tokens,
            "output": output_tokens,
            "reasoning_output": reasoning_output_tokens,
            "total": total_tokens,
            "cache_hit_percent": cache_hit_percent,
        }

    def _quota_snapshot(self) -> dict[str, Any]:
        """提取额度窗口信息。

        返回：
            包含 ``primary``、``secondary`` 和 ``credits`` 的字典；没有数据时为
            对应字段为 ``None``。
        """

        rate_limits = self.rate_limits or {}
        primary = rate_limits.get("primary")
        secondary = rate_limits.get("secondary")
        credits = rate_limits.get("credits")
        return {
            "primary": primary if isinstance(primary, dict) else None,
            "secondary": secondary if isinstance(secondary, dict) else None,
            "credits": credits if isinstance(credits, (dict, int, float, str)) else None,
        }

    def snapshot(self) -> dict[str, Any]:
        """生成供桌面端面板展示的完整统计快照。

        返回：
            包含状态、轮次、步骤、TPS、上下文、token、缓存和额度的字典。
        """

        turn_id = self._display_turn_id()
        tps, tps_mode, ttft_ms = self._compute_tps(turn_id)
        turn_count = len(self.task_started_by_id)
        if turn_count <= 0 and self.recent_token_records:
            turn_count = len(
                {
                    record.get("turn_id")
                    for record in self.recent_token_records
                    if record.get("turn_id")
                }
            )
        status = (
            "working"
            if turn_id
            and turn_id in self.task_started_by_id
            and turn_id not in self.task_complete_by_id
            else "idle"
        )
        token_snapshot = self._token_snapshot()
        return {
            "thread_id": self.thread_id,
            "model": self.model or "unknown",
            "status": status,
            "turn_count": turn_count,
            "step_count": self.step_counts.get(turn_id or "", 0),
            "current_turn_id": turn_id,
            "tps": round(tps, 1) if tps is not None else None,
            "tps_mode": tps_mode,
            "ttft_ms": ttft_ms,
            "context": self._context_snapshot(),
            "tokens": token_snapshot,
            "cache_hit_percent": token_snapshot.get("cache_hit_percent"),
            "quota": self._quota_snapshot(),
            "updated_at_ms": self.last_event_epoch_ms
            or self.last_usage_timestamp_ms
            or int(time.time() * 1000),
        }


class MetricsService:
    """管理 Codex 会话查询和 rollout 解析器缓存。"""

    def __init__(self) -> None:
        """初始化线程缓存、路径缓存和 rollout 解析器映射。"""

        self.trackers: dict[Path, RolloutTracker] = {}
        self.thread_cache: list[ThreadSummary] = []
        self.thread_cache_time = 0.0
        self.session_names: dict[str, str] = {}
        self.session_names_time = 0.0
        self.rollout_path_cache: dict[str, Path] = {}

    def _open_state_db(self) -> sqlite3.Connection | None:
        """以只读方式打开 Codex 状态数据库。

        返回：
            成功时返回 SQLite 连接；数据库不存在或无法打开时返回 ``None``。

        异常：
            不向调用方抛出异常。
        """

        if not STATE_DB_PATH.exists():
            return None
        try:
            connection = sqlite3.connect(
                f"file:{STATE_DB_PATH.as_posix()}?mode=ro",
                uri=True,
                timeout=1.0,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA busy_timeout = 1000")
            return connection
        except sqlite3.Error as exc:
            debug_log(f"无法打开状态数据库: {exc}")
            return None

    def _load_session_index_names(self) -> dict[str, str]:
        """读取 session_index.jsonl 中的会话标题映射。

        返回：
            会话 ID 到用户可读标题的字典；文件不存在时返回空字典。
        """

        now = time.monotonic()
        if self.session_names and now - self.session_names_time < INDEX_CACHE_SECONDS:
            return self.session_names
        names: dict[str, str] = {}
        try:
            with SESSION_INDEX_PATH.open("r", encoding="utf-8", errors="replace") as handle:
                for raw_line in handle:
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        item = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    thread_id = item.get("id")
                    thread_name = item.get("thread_name")
                    if isinstance(thread_id, str) and isinstance(thread_name, str):
                        cleaned = collapse_text(thread_name)
                        if cleaned:
                            names[thread_id] = cleaned
        except OSError:
            names = {}
        self.session_names = names
        self.session_names_time = now
        return names

    def _find_rollout_path(self, thread_id: str) -> Path | None:
        """在 sessions 目录中按线程 ID 查找 rollout 文件。

        参数：
            thread_id: 已校验的会话 ID。

        返回：
            找到时返回文件路径；未找到时返回 ``None``。
        """

        cached = self.rollout_path_cache.get(thread_id)
        if cached is not None and cached.exists():
            return cached
        if not THREAD_ID_PATTERN.fullmatch(thread_id):
            return None
        try:
            for candidate in SESSIONS_DIR.rglob(f"*{thread_id}*.jsonl"):
                if candidate.is_file():
                    self.rollout_path_cache[thread_id] = candidate
                    return candidate
        except OSError as exc:
            debug_log(f"扫描 sessions 目录失败: {exc}")
        return None

    def _resolve_rollout_path(self, thread_id: str) -> Path | None:
        """优先从状态数据库解析 rollout 路径，失败时回退到目录扫描。

        参数：
            thread_id: 已校验的会话 ID。

        返回：
            找到时返回文件路径；未找到时返回 ``None``。
        """

        cached = self.rollout_path_cache.get(thread_id)
        if cached is not None and cached.exists():
            return cached
        connection = self._open_state_db()
        if connection is not None:
            try:
                row = connection.execute(
                    "SELECT rollout_path FROM threads WHERE id = ? LIMIT 1",
                    (thread_id,),
                ).fetchone()
                if row is not None:
                    raw_path = row["rollout_path"]
                    if isinstance(raw_path, str) and raw_path:
                        path = Path(raw_path)
                        if path.exists():
                            self.rollout_path_cache[thread_id] = path
                            return path
            except sqlite3.Error as exc:
                debug_log(f"查询 rollout 路径失败: {exc}")
            finally:
                connection.close()
        return self._find_rollout_path(thread_id)

    def _list_threads_from_index(
        self,
        limit: int,
        names: dict[str, str],
    ) -> list[ThreadSummary]:
        """在状态数据库不可用时从 session_index.jsonl 构造会话列表。

        参数：
            limit: 最多返回的会话数量。
            names: 会话标题映射。

        返回：
            按更新时间倒序排列的会话摘要列表。
        """

        latest_by_id: dict[str, dict[str, Any]] = {}
        try:
            with SESSION_INDEX_PATH.open("r", encoding="utf-8", errors="replace") as handle:
                for raw_line in handle:
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        item = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(item, dict):
                        continue
                    thread_id = item.get("id")
                    if not isinstance(thread_id, str) or not THREAD_ID_PATTERN.fullmatch(thread_id):
                        continue
                    previous = latest_by_id.get(thread_id)
                    updated_at_ms = parse_iso_time_ms(item.get("updated_at")) or 0
                    if previous is None or updated_at_ms >= previous.get("updated_at_ms", 0):
                        latest_by_id[thread_id] = {
                            "thread_id": thread_id,
                            "title": names.get(thread_id)
                            or collapse_text(item.get("thread_name"))
                            or "未命名会话",
                            "updated_at_ms": updated_at_ms,
                        }
        except OSError as exc:
            debug_log(f"读取 session_index.jsonl 失败: {exc}")
            return []

        summaries: list[ThreadSummary] = []
        for item in sorted(
            latest_by_id.values(),
            key=lambda entry: entry.get("updated_at_ms", 0),
            reverse=True,
        ):
            rollout_path = self._find_rollout_path(item["thread_id"])
            if rollout_path is None:
                continue
            summaries.append(
                ThreadSummary(
                    thread_id=item["thread_id"],
                    title=item["title"],
                    updated_at_ms=item["updated_at_ms"],
                    rollout_path=rollout_path,
                )
            )
            if len(summaries) >= limit:
                break
        return summaries

    def list_threads(self, limit: int = 30) -> list[ThreadSummary]:
        """列出最近的 Codex 会话。

        参数：
            limit: 最多返回的会话数量，自动限制在 1 到 100 之间。

        返回：
            按最近更新时间倒序排列的会话摘要列表。
        """

        limit = max(1, min(safe_int(limit) or 30, 100))
        now = time.monotonic()
        if (
            self.thread_cache
            and now - self.thread_cache_time < THREAD_CACHE_SECONDS
            and len(self.thread_cache) >= limit
        ):
            return self.thread_cache[:limit]

        names = self._load_session_index_names()
        summaries: list[ThreadSummary] = []
        connection = self._open_state_db()
        if connection is not None:
            try:
                rows = connection.execute(
                    """
                    SELECT id, title, updated_at, rollout_path
                    FROM threads
                    WHERE archived = 0
                      AND rollout_path IS NOT NULL
                      AND rollout_path <> ''
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                for row in rows:
                    thread_id = row["id"]
                    raw_path = row["rollout_path"]
                    if (
                        not isinstance(thread_id, str)
                        or not THREAD_ID_PATTERN.fullmatch(thread_id)
                        or not isinstance(raw_path, str)
                        or not raw_path
                    ):
                        continue
                    rollout_path = Path(raw_path)
                    title = (
                        names.get(thread_id)
                        or collapse_text(row["title"])
                        or "未命名会话"
                    )
                    summaries.append(
                        ThreadSummary(
                            thread_id=thread_id,
                            title=title,
                            updated_at_ms=normalize_epoch_ms(row["updated_at"]),
                            rollout_path=rollout_path,
                        )
                    )
                    self.rollout_path_cache[thread_id] = rollout_path
            except sqlite3.Error as exc:
                debug_log(f"查询会话列表失败: {exc}")
            finally:
                connection.close()

        if not summaries:
            summaries = self._list_threads_from_index(limit, names)
        if not summaries and self.thread_cache:
            # 数据库和索引暂时不可读时保留上一次成功结果，避免面板突然空白。
            return self.thread_cache[:limit]
        self.thread_cache = summaries
        self.thread_cache_time = now
        return summaries[:limit]

    def _get_thread_title(self, thread_id: str) -> str:
        """获取单个会话的展示标题。

        参数：
            thread_id: 会话 ID。

        返回：
            用户可读标题；无法获取时返回会话 ID。
        """

        names = self._load_session_index_names()
        if thread_id in names:
            return names[thread_id]
        connection = self._open_state_db()
        if connection is not None:
            try:
                row = connection.execute(
                    "SELECT title FROM threads WHERE id = ? LIMIT 1",
                    (thread_id,),
                ).fetchone()
                if row is not None:
                    title = collapse_text(row["title"])
                    if title:
                        return title
            except sqlite3.Error as exc:
                debug_log(f"查询会话标题失败: {exc}")
            finally:
                connection.close()
        return thread_id

    def _find_latest_rollout(self) -> Path | None:
        """在没有任何会话索引时选择最近的 rollout 文件。

        返回：
            找到时返回文件路径；sessions 目录为空或不可读时返回 ``None``。
        """

        try:
            candidates = list(SESSIONS_DIR.rglob("*.jsonl"))
        except OSError as exc:
            debug_log(f"扫描最近 rollout 失败: {exc}")
            return None
        if not candidates:
            return None
        # 文件名包含会话开始时间，排序后可避免依赖可能未更新的文件 mtime。
        return max(candidates, key=lambda path: path.name)

    def get_metrics(self, thread_id: str | None = None) -> dict[str, Any]:
        """读取指定会话或最近会话的实时统计快照。

        参数：
            thread_id: 可选会话 ID；为空时自动选择最近更新的会话。

        返回：
            成功时包含 ``ok: True`` 和完整指标；失败时包含 ``ok: False`` 和
            ``error`` 说明。
        """

        resolved_id: str | None = None
        if thread_id is not None and str(thread_id).strip():
            candidate = str(thread_id).strip()
            if not THREAD_ID_PATTERN.fullmatch(candidate):
                return {"ok": False, "error": "无效的 threadId。"}
            resolved_id = candidate
        else:
            recent_threads = self.list_threads(limit=1)
            if recent_threads:
                resolved_id = recent_threads[0].thread_id

        rollout_path: Path | None = None
        if resolved_id:
            rollout_path = self._resolve_rollout_path(resolved_id)
        else:
            rollout_path = self._find_latest_rollout()

        if rollout_path is None:
            return {
                "ok": False,
                "error": "未找到 Codex 会话数据，请先在桌面 App 中打开一个会话。",
            }

        tracker = self.trackers.get(rollout_path)
        if tracker is None:
            tracker = RolloutTracker(rollout_path)
            self.trackers[rollout_path] = tracker
        try:
            tracker.update()
        except OSError as exc:
            debug_log(f"读取 rollout 失败: {exc}")
            if tracker.last_event_epoch_ms is None:
                return {
                    "ok": False,
                    "error": "读取会话日志失败，请确认 Codex 会话仍在运行。",
                }

        metrics = tracker.snapshot()
        metrics["ok"] = True
        metrics["thread_id"] = resolved_id or metrics.get("thread_id")
        if metrics["thread_id"]:
            metrics["thread_title"] = self._get_thread_title(str(metrics["thread_id"]))
        else:
            metrics["thread_title"] = "未命名会话"
        return metrics


def build_metrics_summary(metrics: dict[str, Any]) -> str:
    """生成用于工具结果文本摘要的中文说明。

    参数：
        metrics: ``MetricsService.get_metrics`` 返回的指标字典。

    返回：
        一行中文摘要，供不渲染 HTML 的客户端显示。
    """

    if not metrics.get("ok"):
        return str(metrics.get("error") or "无法读取 Codex 用量。")
    context = metrics.get("context") or {}
    tokens = metrics.get("tokens") or {}
    used_percent = context.get("used_percent")
    cache_percent = metrics.get("cache_hit_percent")
    tps = metrics.get("tps")
    parts = [
        f"上下文 {used_percent:.1f}%" if isinstance(used_percent, (int, float)) else "上下文 --",
        f"会话 token {format_compact_number(tokens.get('total'))}",
        f"缓存命中 {cache_percent:.1f}%"
        if isinstance(cache_percent, (int, float))
        else "缓存命中 --",
        f"TPS ≈ {tps:.1f}" if isinstance(tps, (int, float)) else "TPS --",
        f"{safe_int(metrics.get('turn_count'))} 轮 / 当前 {safe_int(metrics.get('step_count'))} 步",
    ]
    return "；".join(parts) + "。"


def load_dashboard_html() -> str:
    """读取桌面端面板 HTML。

    返回：
        面板 HTML 字符串。

    异常：
        HTML 文件缺失或不可读时抛出 ``RuntimeError``，保留原始异常链。
    """

    try:
        return DASHBOARD_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"无法读取面板文件: {DASHBOARD_PATH}") from exc


class RpcError(Exception):
    """表示可安全返回给 MCP 客户端的 JSON-RPC 错误。"""

    def __init__(self, code: int, message: str) -> None:
        """创建 JSON-RPC 错误。

        参数：
            code: JSON-RPC 标准错误码。
            message: 面向客户端的错误说明。
        """

        super().__init__(message)
        self.code = code
        self.message = message


def build_tool_definitions() -> list[dict[str, Any]]:
    """构造 MCP 工具列表。

    返回：
        包含面板入口、指标查询和会话列表查询的工具定义列表。
    """

    ui_meta = {
        "ui": {"resourceUri": UI_URI},
        "ui/resourceUri": UI_URI,
        "openai/outputTemplate": UI_URI,
        "openai/ui": {
            "entrypoints": [
                {"type": "global", "greeting": "Codex 用量"},
                {"type": "thread"},
            ],
            "availableDisplayModes": ["inline", "fullscreen"],
            "preferredDisplayMode": "fullscreen",
        },
    }
    return [
        {
            "name": "show_codex_metrics",
            "title": "Codex 用量面板",
            "description": "打开 Codex 桌面端用量面板，显示上下文、token、缓存命中率、TPS 和额度。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "threadId": {
                        "type": "string",
                        "description": "可选：指定要查看的会话 ID；不传则自动跟随最近会话。",
                    }
                },
                "additionalProperties": False,
            },
            "annotations": {
                "title": "Codex 用量面板",
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            },
            "_meta": ui_meta,
        },
        {
            "name": "get_codex_metrics",
            "title": "读取 Codex 用量",
            "description": "读取当前或指定 Codex 会话的上下文、token、缓存命中率、TPS 和额度。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "threadId": {
                        "type": "string",
                        "description": "可选：指定要读取的会话 ID。",
                    }
                },
                "additionalProperties": False,
            },
            "annotations": {
                "title": "读取 Codex 用量",
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            },
        },
        {
            "name": "list_codex_threads",
            "title": "列出 Codex 会话",
            "description": "列出最近的 Codex 会话，供用量面板选择要跟随的会话。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "description": "最多返回的会话数量，默认 30。",
                    }
                },
                "additionalProperties": False,
            },
            "annotations": {
                "title": "列出 Codex 会话",
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            },
        },
    ]


def tool_result_from_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    """把指标字典包装为 MCP tools/call 结果。

    参数：
        metrics: 指标服务返回的字典。

    返回：
        包含文本摘要和结构化内容的 MCP 工具结果。
    """

    return {
        "content": [{"type": "text", "text": build_metrics_summary(metrics)}],
        "structuredContent": metrics,
        "isError": not bool(metrics.get("ok")),
    }


def handle_tool_call(
    service: MetricsService,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """分发 MCP tools/call 请求。

    参数：
        service: 指标服务实例。
        name: 工具名称。
        arguments: 工具参数。

    返回：
        MCP 工具结果。

    异常：
        工具名未知时抛出 ``RpcError``。
    """

    thread_id = arguments.get("threadId")
    if thread_id is not None and not isinstance(thread_id, str):
        raise RpcError(-32602, "threadId 必须是字符串。")

    if name in {"show_codex_metrics", "get_codex_metrics"}:
        metrics = service.get_metrics(thread_id)
        return tool_result_from_metrics(metrics)

    if name == "list_codex_threads":
        limit = arguments.get("limit", 30)
        threads = [summary.to_dict() for summary in service.list_threads(limit=limit)]
        payload = {"threads": threads}
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"找到 {len(threads)} 个最近会话。",
                }
            ],
            "structuredContent": payload,
            "isError": False,
        }

    raise RpcError(-32601, f"未知工具: {name}")


def handle_request(
    request: dict[str, Any],
    service: MetricsService,
) -> Any:
    """处理单条 MCP JSON-RPC 请求或通知。

    参数：
        request: 已解析的 JSON-RPC 对象。
        service: 指标服务实例。

    返回：
        请求对应的结果；通知返回 ``None``。

    异常：
        协议错误或业务错误时抛出 ``RpcError``。
    """

    method = request.get("method")
    if not isinstance(method, str):
        raise RpcError(-32600, "Invalid Request")
    params = request.get("params")
    if not isinstance(params, dict):
        params = {}

    if method == "initialize":
        return {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
            },
        }

    if method == "ping":
        return {}

    if method == "tools/list":
        return {"tools": build_tool_definitions()}

    if method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            raise RpcError(-32602, "tools/call 缺少 name。")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise RpcError(-32602, "tools/call 的 arguments 必须是对象。")
        return handle_tool_call(service, tool_name, arguments)

    if method == "resources/list":
        return {
            "resources": [
                {
                    "uri": UI_URI,
                    "name": "Codex Metrics 面板",
                    "description": "Codex 桌面端用量状态面板",
                    "mimeType": "text/html;profile=mcp-app",
                }
            ]
        }

    if method == "resources/templates/list":
        return {"resourceTemplates": []}

    if method == "resources/read":
        uri = params.get("uri")
        if uri != UI_URI:
            raise RpcError(-32602, f"未知资源 URI: {uri}")
        return {
            "contents": [
                {
                    "uri": UI_URI,
                    "mimeType": "text/html;profile=mcp-app",
                    "text": load_dashboard_html(),
                    "_meta": {
                        "openai/ui": {
                            "availableDisplayModes": ["inline", "fullscreen"],
                            "preferredDisplayMode": "fullscreen",
                        },
                        "openai/widgetPrefersBorder": False,
                        "openai/widgetMinFrameHeight": 0,
                    },
                }
            ]
        }

    if method == "prompts/list":
        return {"prompts": []}

    if method == "logging/setLevel":
        return {}

    if method.startswith("notifications/"):
        # MCP 通知不需要响应；包括 initialized、cancelled、progress 等。
        return None

    raise RpcError(-32601, f"Method not found: {method}")


def write_message(message: dict[str, Any]) -> None:
    """向标准输出写入一条 UTF-8 JSON-RPC 消息。

    参数：
        message: 完整 JSON-RPC 响应或通知对象。

    返回：
        无返回值。

    异常：
        标准输出关闭时抛出 ``OSError``，由主循环结束进程。
    """

    data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(data + b"\n")
    sys.stdout.buffer.flush()


def error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    """构造 JSON-RPC 错误响应。

    参数：
        request_id: 原始请求 ID；解析失败时可为 ``None``。
        code: JSON-RPC 错误码。
        message: 错误说明。

    返回：
        标准 JSON-RPC 错误响应字典。
    """

    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def main() -> int:
    """运行 stdio MCP 主循环。

    返回：
        进程退出码；正常退出返回 0。

    异常：
        标准输入输出被关闭时结束循环；不向调用方抛出业务异常。
    """

    service = MetricsService()
    for raw_line in sys.stdin.buffer:
        if not raw_line.strip():
            continue
        try:
            request = json.loads(raw_line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            write_message(error_response(None, -32700, f"Parse error: {exc.msg}"))
            continue
        if not isinstance(request, dict):
            write_message(error_response(None, -32600, "Invalid Request"))
            continue

        has_id = "id" in request
        request_id = request.get("id")
        try:
            result = handle_request(request, service)
            if has_id:
                write_message(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": result,
                    }
                )
        except RpcError as exc:
            if has_id:
                write_message(error_response(request_id, exc.code, exc.message))
        except Exception as exc:  # noqa: BLE001 - 防止单次请求异常终止整个 MCP 服务
            debug_log(f"未处理异常: {exc!r}")
            if has_id:
                write_message(error_response(request_id, -32603, f"Internal error: {exc}"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
