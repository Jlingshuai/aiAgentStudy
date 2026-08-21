"""
数据分析会话状态的进程内隔离存储

原实现把 session_id 写在共享的工具实例上，再用它去索引类级 DataFrame 字典：
两个并发请求会互相覆盖 session_id，A 用户可能读到 B 用户的数据；Planner 不传
session_id 时，所有任务还会落进同一个 "default" 键。这里把作用域改成显式参数，
并为每个作用域配一把锁，串行化同一会话上的读写。

进程内缓存本身仍不适合 K8s 多副本（Pod 重启即丢，下一次请求可能落到别的 Pod）。
按 job 落对象存储、交给异步 Worker 属于后续阶段，本模块只负责消除串用与竞态。
"""
from __future__ import annotations

import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, Iterator, List, Optional

# 作用域会用于拼产物目录，而 session_id 可能来自请求体，需要限制字符集防止路径穿越
_UNSAFE_PATH_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_MAX_SEGMENT_LENGTH = 64


def path_segment(value: str) -> str:
    """把任意字符串收敛成安全的单层目录名或文件名片段"""
    segment = _UNSAFE_PATH_CHARS.sub("_", value or "")[:_MAX_SEGMENT_LENGTH]
    return segment or "unknown"


@dataclass(frozen=True)
class DataScope:
    """数据作用域：租户 + 会话，由服务端上下文派生，不接受工具入参"""

    tenant_id: str
    session_id: str

    @property
    def key(self) -> str:
        return f"{self.tenant_id}/{self.session_id}"

    def artifact_dir(self, base_dir: str) -> str:
        """作用域专属产物目录，避免不同会话覆盖同名图表"""
        return os.path.join(
            base_dir, path_segment(self.tenant_id), path_segment(self.session_id)
        )


@dataclass
class ChartRecord:
    """一次可视化产出的图表，报告据此引用，而不是去猜固定文件名"""

    chart_type: str
    file_path: str
    column: Optional[str] = None


@dataclass
class AnalysisSession:
    """单个作用域下的分析状态"""

    scope: DataScope
    frame: Any = None
    source_file: Optional[str] = None
    charts: List[ChartRecord] = field(default_factory=list)
    updated_at: datetime = field(default_factory=datetime.now)

    def load(self, frame: Any, source_file: str) -> None:
        """载入新数据源，数据与来源文件一起更新，旧图表按新数据作废"""
        self.frame = frame
        self.source_file = source_file
        self.charts = []
        self.updated_at = datetime.now()

    def replace_frame(self, frame: Any) -> None:
        """清洗等变换后回写数据"""
        self.frame = frame
        self.updated_at = datetime.now()

    def record_charts(self, charts: Iterable[ChartRecord]) -> None:
        self.charts = list(charts)
        self.updated_at = datetime.now()

    def chart_of(self, chart_type: str) -> Optional[ChartRecord]:
        for chart in self.charts:
            if chart.chart_type == chart_type:
                return chart
        return None


class DataSessionStore:
    """按作用域隔离的分析会话存储"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._sessions: Dict[str, AnalysisSession] = {}
        self._locks: Dict[str, threading.RLock] = {}

    @contextmanager
    def scoped(self, scope: DataScope) -> Iterator[AnalysisSession]:
        """独占该作用域并返回其分析状态

        锁在整个操作期间持有：pandas 的原地修改不是线程安全的，同一会话上的并发
        清洗会写坏数据。不同作用域使用不同的锁，彼此不阻塞。
        """
        with self._lock_for(scope):
            yield self._session_for(scope)

    def _lock_for(self, scope: DataScope) -> threading.RLock:
        with self._guard:
            lock = self._locks.get(scope.key)
            if lock is None:
                lock = threading.RLock()
                self._locks[scope.key] = lock
            return lock

    def _session_for(self, scope: DataScope) -> AnalysisSession:
        with self._guard:
            session = self._sessions.get(scope.key)
            if session is None:
                session = AnalysisSession(scope=scope)
                self._sessions[scope.key] = session
            return session


data_session_store = DataSessionStore()
