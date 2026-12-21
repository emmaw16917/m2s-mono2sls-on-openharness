from __future__ import annotations

import shutil
from pathlib import Path

from rsi_mono2esls.config_loader import SEEDS_DIR
from rsi_mono2esls.engine.seeds import SeedRegistry


def test_all_100_seeds_parsed_cleanly() -> None:
    reg = SeedRegistry.load()
    assert len(reg) == 100
    assert len(reg.sha256()) == 64

    expected_prefixes = {
        "SEED-DECOMP-": 15,
        "SEED-COMP-": 20,
        "SEED-INTER-": 16,
        "SEED-DATA-": 15,
        "SEED-ENTRY-": 14,
        "SEED-TUNE-": 20,
    }
    for prefix, count in expected_prefixes.items():
        hits = reg.query(prefix=prefix)
        assert len(hits) == count, f"{prefix} expected {count}, got {len(hits)}"

    for entry in reg.by_id.values():
        assert entry.dimensions, f"{entry.seed_id} missing dimensions"
        assert entry.services, f"{entry.seed_id} missing services"
        assert entry.context, f"{entry.seed_id} missing context"
        assert entry.tendency, f"{entry.seed_id} missing tendency"
        assert entry.rationale, f"{entry.seed_id} missing rationale"
        assert entry.citations, f"{entry.seed_id} missing citations"

    # Multi-line bullet tendency check (SEED-TUNE-05)
    tune05 = reg.get("SEED-TUNE-05")
    assert tune05 is not None
    assert "SnapStart" in tune05.tendency and "Provisioned Concurrency" in tune05.tendency


def test_append_calibration_note_preserves_original_citations(tmp_path: Path) -> None:
    tmp_seeds = tmp_path / "seeds"
    shutil.copytree(SEEDS_DIR, tmp_seeds)
    reg = SeedRegistry.load(tmp_seeds)

    before = reg.get("SEED-COMP-05")
    assert before is not None
    orig_cite = before.citations

    reg.append_calibration_note("SEED-COMP-05", "bookstore/acmeair 实测确认 I/O 密集下活跃 CPU 占比 < 18%")
    after = reg.get("SEED-COMP-05")
    assert after is not None
    assert after.citations == orig_cite
    assert "活跃 CPU 占比 < 18%" in after.calibration_notes
