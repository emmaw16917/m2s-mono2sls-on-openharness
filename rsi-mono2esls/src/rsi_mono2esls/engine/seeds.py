"""Seed Library Manager: parses and indexes the 6 semi-structured seed Markdown files (100 entries)."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rsi_mono2esls.config_loader import SEEDS_DIR

_HEADING_RE = re.compile(r"^###\s+(SEED-[A-Z0-9_-]+)\s*$")
_FIELD_RE = re.compile(r"^-\s+\*\*(.+?)\*\*[：:]\s*(.*)$")
_BACKTICK_RE = re.compile(r"`([^`]+)`")

FIELD_MAP = {
    "维度标签": "dimensions_raw",
    "服务标签": "services_raw",
    "情境": "context",
    "倾向": "tendency",
    "理由": "rationale",
    "出处": "citations",
    "被取代的旧出处": "superseded_citations",
    "实测校准注记": "calibration_notes",
}


def _extract_tags(raw: str) -> tuple[str, ...]:
    tags = _BACKTICK_RE.findall(raw)
    if tags:
        return tuple(t.strip() for t in tags if t.strip())
    return tuple(p.strip() for p in re.split(r"[、,，/]", raw) if p.strip())


@dataclass(frozen=True)
class SeedEntry:
    seed_id: str
    source_file: str
    dimensions: tuple[str, ...]
    services: tuple[str, ...]
    context: str
    tendency: str
    rationale: str
    citations: str
    superseded_citations: str = ""
    calibration_notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed_id": self.seed_id,
            "source_file": self.source_file,
            "dimensions": list(self.dimensions),
            "services": list(self.services),
            "context": self.context,
            "tendency": self.tendency,
            "rationale": self.rationale,
            "citations": self.citations,
            "superseded_citations": self.superseded_citations,
            "calibration_notes": self.calibration_notes,
        }


def parse_seed_markdown(path: Path) -> list[SeedEntry]:
    lines = path.read_text(encoding="utf-8").splitlines()
    entries: list[SeedEntry] = []
    current_id: str | None = None
    fields: dict[str, list[str]] = {}
    active_key: str | None = None

    def _flush() -> None:
        nonlocal current_id, fields, active_key
        if not current_id:
            return
        joined = {k: "\n".join(v).strip() for k, v in fields.items()}
        entries.append(
            SeedEntry(
                seed_id=current_id,
                source_file=path.name,
                dimensions=_extract_tags(joined.get("dimensions_raw", "")),
                services=_extract_tags(joined.get("services_raw", "")),
                context=joined.get("context", ""),
                tendency=joined.get("tendency", ""),
                rationale=joined.get("rationale", ""),
                citations=joined.get("citations", ""),
                superseded_citations=joined.get("superseded_citations", ""),
                calibration_notes=joined.get("calibration_notes", ""),
            )
        )
        current_id = None
        fields = {}
        active_key = None

    for line in lines:
        m_head = _HEADING_RE.match(line.strip())
        if m_head:
            _flush()
            current_id = m_head.group(1)
            continue
        if current_id is None:
            continue
        if line.startswith("## ") or line.strip() == "---":
            _flush()
            continue
        m_field = _FIELD_RE.match(line)
        if m_field:
            label, rest = m_field.group(1).strip(), m_field.group(2).strip()
            mapped = FIELD_MAP.get(label)
            if mapped:
                active_key = mapped
                fields.setdefault(active_key, [])
                if rest:
                    fields[active_key].append(rest)
            else:
                active_key = None
        elif active_key and line.strip():
            fields[active_key].append(line.strip())

    _flush()
    return entries


@dataclass
class SeedRegistry:
    seeds_dir: Path = field(default_factory=lambda: SEEDS_DIR)
    by_id: dict[str, SeedEntry] = field(default_factory=dict)

    @classmethod
    def load(cls, seeds_dir: Path | None = None) -> "SeedRegistry":
        root = Path(seeds_dir) if seeds_dir else SEEDS_DIR
        reg = cls(seeds_dir=root)
        for md_path in sorted(root.glob("seed-*.md")):
            for entry in parse_seed_markdown(md_path):
                if entry.seed_id in reg.by_id:
                    raise ValueError(f"Duplicate seed ID {entry.seed_id} in {md_path.name}")
                reg.by_id[entry.seed_id] = entry
        return reg

    def __len__(self) -> int:
        return len(self.by_id)

    def get(self, seed_id: str) -> SeedEntry | None:
        return self.by_id.get(seed_id)

    def valid_ids(self) -> set[str]:
        return set(self.by_id.keys())

    def sha256(self) -> str:
        digest = hashlib.sha256()
        for md_path in sorted(self.seeds_dir.glob("seed-*.md")):
            digest.update(md_path.name.encode("utf-8"))
            digest.update(b"\0")
            digest.update(md_path.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()

    def query(
        self,
        dimension: str | None = None,
        service: str | None = None,
        keyword: str | None = None,
        prefix: str | None = None,
    ) -> list[SeedEntry]:
        results: list[SeedEntry] = []
        dim_q = dimension.lower() if dimension else None
        svc_q = service.lower() if service else None
        kw_q = keyword.lower() if keyword else None
        pfx_q = prefix.upper() if prefix else None

        for entry in self.by_id.values():
            if pfx_q and not entry.seed_id.startswith(pfx_q):
                continue
            if dim_q and not any(dim_q in d.lower() for d in entry.dimensions):
                continue
            if svc_q and not any(svc_q in s.lower() for s in entry.services):
                continue
            if kw_q:
                haystack = " ".join([entry.seed_id, entry.context, entry.tendency, entry.rationale]).lower()
                if kw_q not in haystack:
                    continue
            results.append(entry)
        return results

    def append_calibration_note(self, seed_id: str, note: str) -> Path:
        """Append an O6 human-approved calibration note without overwriting original AWS citations."""
        entry = self.by_id.get(seed_id)
        if entry is None:
            raise KeyError(f"Unknown seed_id: {seed_id}")
        md_path = self.seeds_dir / entry.source_file
        lines = md_path.read_text(encoding="utf-8").splitlines()
        out: list[str] = []
        in_target = False
        inserted = False

        for line in lines:
            m_head = _HEADING_RE.match(line.strip())
            if m_head:
                if in_target and not inserted:
                    out.append(f"- **实测校准注记**：{note}")
                    inserted = True
                in_target = m_head.group(1) == seed_id
            elif in_target and (line.startswith("## ") or line.strip() == "---") and not inserted:
                out.append(f"- **实测校准注记**：{note}")
                inserted = True
                in_target = False
            elif in_target and line.startswith("- **实测校准注记**"):
                line = f"{line}；{note}"
                inserted = True
            out.append(line)

        if in_target and not inserted:
            out.append(f"- **实测校准注记**：{note}")

        md_path.write_text("\n".join(out) + "\n", encoding="utf-8")
        # Reload updated entry
        for updated in parse_seed_markdown(md_path):
            self.by_id[updated.seed_id] = updated
        return md_path
