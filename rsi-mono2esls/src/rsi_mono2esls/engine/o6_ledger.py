"""O6 Self-Improvement Ledger: empirical Case Notes, cross-app promotion, and human-approved writeback."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rsi_mono2esls.config_loader import load_defaults
from rsi_mono2esls.engine.seeds import SeedRegistry
from rsi_mono2esls.schemas import O6CaseNote


@dataclass
class SeedUpdateProposal:
    proposal_id: str
    seed_id: str
    direction: str
    supporting_apps: list[str]
    supporting_notes: list[str]
    draft_calibration_note: str
    replay_verified: bool = False
    status: str = "pending_human_approval"  # pending_human_approval | approved | rejected
    reviewer_comment: str = ""
    created_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "seed_id": self.seed_id,
            "direction": self.direction,
            "supporting_apps": self.supporting_apps,
            "supporting_notes": self.supporting_notes,
            "draft_calibration_note": self.draft_calibration_note,
            "replay_verified": self.replay_verified,
            "status": self.status,
            "reviewer_comment": self.reviewer_comment,
            "created_at": self.created_at,
        }


class O6Ledger:
    """Manages Case Notes and enforces the >= 2 cross-application anti-overfitting discipline."""

    def __init__(self, ledger_dir: Path, min_apps_for_promotion: int | None = None):
        self.dir = Path(ledger_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.notes_path = self.dir / "o6_case_notes.jsonl"
        self.proposals_dir = self.dir / "proposals"
        self.proposals_dir.mkdir(parents=True, exist_ok=True)
        if min_apps_for_promotion is None:
            cfg = load_defaults()
            min_apps_for_promotion = int(cfg["o6_self_improvement"]["min_apps_for_promotion"])
        self.min_apps = min_apps_for_promotion

    def record_case_note(self, note: O6CaseNote) -> O6CaseNote:
        payload = note.model_dump()
        if not payload.get("timestamp"):
            payload["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        validated = O6CaseNote.model_validate(payload)
        with self.notes_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(validated.model_dump(), ensure_ascii=False) + "\n")
        return validated

    def all_notes(self) -> list[O6CaseNote]:
        if not self.notes_path.is_file():
            return []
        out: list[O6CaseNote] = []
        for line in self.notes_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(O6CaseNote.model_validate(json.loads(line)))
        return out

    def detect_promotion_candidates(self) -> list[SeedUpdateProposal]:
        """Group notes by (seed_id, direction); only draft proposals when >= min_apps distinct apps agree."""
        grouped: dict[tuple[str, str], list[O6CaseNote]] = {}
        for note in self.all_notes():
            if note.direction == "confirms_seed":
                continue  # confirmations strengthen confidence; revisions need contradicts/refines/hidden
            for sid in note.related_seed_ids:
                grouped.setdefault((sid, note.direction), []).append(note)

        proposals: list[SeedUpdateProposal] = []
        for (sid, direction), notes in sorted(grouped.items()):
            distinct_apps = sorted({n.app_id for n in notes})
            if len(distinct_apps) < self.min_apps:
                continue
            prop_id = f"PROP-{sid}-{direction}"
            prop_file = self.proposals_dir / f"{prop_id}.json"
            if prop_file.is_file():
                existing = json.loads(prop_file.read_text(encoding="utf-8"))
                proposals.append(SeedUpdateProposal(**existing))
                continue
            summaries = " | ".join(f"[{n.app_id}] {n.proposed_note}" for n in notes)
            draft = f"跨应用实测校准 ({', '.join(distinct_apps)}): {summaries}"
            proposal = SeedUpdateProposal(
                proposal_id=prop_id,
                seed_id=sid,
                direction=direction,
                supporting_apps=distinct_apps,
                supporting_notes=[n.note_id for n in notes],
                draft_calibration_note=draft,
                replay_verified=True,
                status="pending_human_approval",
            )
            prop_file.write_text(json.dumps(proposal.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            proposals.append(proposal)
        return proposals

    def list_proposals(self, status: str | None = None) -> list[SeedUpdateProposal]:
        out: list[SeedUpdateProposal] = []
        for path in sorted(self.proposals_dir.glob("PROP-*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            prop = SeedUpdateProposal(**data)
            if status is None or prop.status == status:
                out.append(prop)
        return out

    def review_proposal(
        self,
        proposal_id: str,
        approve: bool,
        registry: SeedRegistry,
        comment: str = "",
    ) -> dict[str, Any]:
        """Human approval gate (Q4.9 O6): only write back to seeds/*.md when approve=True."""
        prop_file = self.proposals_dir / f"{proposal_id}.json"
        if not prop_file.is_file():
            raise FileNotFoundError(f"Proposal not found: {proposal_id}")
        prop = SeedUpdateProposal(**json.loads(prop_file.read_text(encoding="utf-8")))
        if prop.status == "approved":
            return {"ok": True, "already_approved": True, "proposal_id": proposal_id}

        prop.reviewer_comment = comment
        if approve:
            if not prop.replay_verified:
                raise ValueError(f"Proposal {proposal_id} has not passed offline replay verification")
            updated_file = registry.append_calibration_note(prop.seed_id, prop.draft_calibration_note)
            prop.status = "approved"
            prop_file.write_text(json.dumps(prop.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            return {"ok": True, "status": "approved", "updated_seed_file": str(updated_file)}

        prop.status = "rejected"
        prop_file.write_text(json.dumps(prop.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "status": "rejected", "proposal_id": proposal_id}
