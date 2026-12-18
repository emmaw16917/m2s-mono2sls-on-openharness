"""CloudWatch 1-min metrics & Lambda REPORT log parser (C6, C7, Q2, E4)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_REPORT_RE = re.compile(
    r"REPORT\s+RequestId:\s+(?P<req_id>[\w-]+)\s+"
    r"Duration:\s+(?P<duration>[\d.]+)\s+ms\s+"
    r"Billed Duration:\s+(?P<billed>[\d.]+)\s+ms\s+"
    r"Memory Size:\s+(?P<mem_size>\d+)\s+MB\s+"
    r"Max Memory Used:\s+(?P<max_mem>\d+)\s+MB"
    r"(?:\s+Init Duration:\s+(?P<init>[\d.]+)\s+ms)?"
)


@dataclass(frozen=True)
class LambdaReportSummary:
    invocations: int
    cold_starts: int
    cold_start_ratio: float
    total_billed_gb_seconds: float
    init_gb_seconds: float
    p50_duration_ms: float
    p99_duration_ms: float
    max_memory_used_mb: int
    p50_init_ms: float = 0.0
    p99_init_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "invocations": self.invocations,
            "cold_starts": self.cold_starts,
            "cold_start_ratio": round(self.cold_start_ratio, 6),
            "total_billed_gb_seconds": round(self.total_billed_gb_seconds, 6),
            "init_gb_seconds": round(self.init_gb_seconds, 6),
            "p50_duration_ms": round(self.p50_duration_ms, 3),
            "p99_duration_ms": round(self.p99_duration_ms, 3),
            "p50_init_ms": round(self.p50_init_ms, 3),
            "p99_init_ms": round(self.p99_init_ms, 3),
            "max_memory_used_mb": self.max_memory_used_mb,
        }


def parse_lambda_report_lines(lines: list[str]) -> LambdaReportSummary:
    """Parse CloudWatch Lambda REPORT lines, including INIT duration billing & p50/p99 INIT latency (Q2 / E4 / V2-OPT-1)."""
    durations: list[float] = []
    init_durations: list[float] = []
    cold = 0
    total_gb_s = 0.0
    init_gb_s = 0.0
    max_mem = 0

    for line in lines:
        m = _REPORT_RE.search(line)
        if not m:
            continue
        dur = float(m.group("duration"))
        billed_ms = float(m.group("billed"))
        mem_mb = int(m.group("mem_size"))
        used_mb = int(m.group("max_mem"))
        init_str = m.group("init")

        durations.append(dur)
        max_mem = max(max_mem, used_mb)
        mem_gb = mem_mb / 1024.0
        exec_gb_s = mem_gb * (billed_ms / 1000.0)

        if init_str is not None:
            cold += 1
            init_ms = float(init_str)
            init_durations.append(init_ms)
            i_gbs = mem_gb * (init_ms / 1000.0)
            init_gb_s += i_gbs
            # Lambda bills INIT duration (if not already folded into Billed Duration, track explicitly)
            if billed_ms < dur + init_ms - 1.0:
                exec_gb_s += i_gbs

        total_gb_s += exec_gb_s

    n = len(durations)
    if n == 0:
        return LambdaReportSummary(0, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0.0, 0.0)

    ordered = sorted(durations)
    p50 = ordered[n // 2]
    p99 = ordered[min(n - 1, max(0, int(0.99 * n)))]

    p50_init = 0.0
    p99_init = 0.0
    if init_durations:
        init_ordered = sorted(init_durations)
        m_init = len(init_ordered)
        p50_init = init_ordered[m_init // 2]
        p99_init = init_ordered[min(m_init - 1, max(0, int(0.99 * m_init)))]

    return LambdaReportSummary(
        invocations=n,
        cold_starts=cold,
        cold_start_ratio=cold / n,
        total_billed_gb_seconds=total_gb_s,
        init_gb_seconds=init_gb_s,
        p50_duration_ms=p50,
        p99_duration_ms=p99,
        max_memory_used_mb=max_mem,
        p50_init_ms=p50_init,
        p99_init_ms=p99_init,
    )
