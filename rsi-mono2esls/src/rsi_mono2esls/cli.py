"""Command-line entrypoint for rsi-mono2esls."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from rsi_mono2esls.coord import harness
from rsi_mono2esls.coord.board import TaskBoard
from rsi_mono2esls.coord.dispatcher import EXIT_DONE, EXIT_ERROR, Dispatcher
from rsi_mono2esls.coord.events import EventLog
from rsi_mono2esls.coord.flow import HybridMigrationFlow
from rsi_mono2esls.coord.handler import Casebook
from rsi_mono2esls.engine.o6_ledger import O6Ledger
from rsi_mono2esls.engine.seeds import SeedRegistry


def _cmd_validate_seeds(_args: argparse.Namespace) -> int:
    reg = SeedRegistry.load()
    by_file: dict[str, int] = {}
    for entry in reg.by_id.values():
        by_file[entry.source_file] = by_file.get(entry.source_file, 0) + 1
    payload = {
        "total_seeds": len(reg),
        "seeds_sha256": reg.sha256(),
        "by_file": by_file,
        "harness_stamp": harness.stamp(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return EXIT_DONE if len(reg) == 100 else EXIT_ERROR


def _cmd_status(args: argparse.Namespace) -> int:
    board = TaskBoard(Path(args.ws).resolve() / "coord")
    if not board.exists():
        print(f"No initialized task board in {args.ws}", file=sys.stderr)
        return EXIT_ERROR
    for task_id, info in board.tasks().items():
        variant = (info.get("spec") or {}).get("variant") or "-"
        print(f"{task_id:20} variant={variant:4} status={info['status']}")
    return EXIT_DONE


def _cmd_resolve(args: argparse.Namespace) -> int:
    ws = Path(args.ws).resolve()
    coord = ws / "coord"
    board, events = TaskBoard(coord), EventLog(coord / "events.jsonl")
    if board.status(args.task) != "needs_human":
        print(f"{args.task} is {board.status(args.task)}, not needs_human", file=sys.stderr)
        return EXIT_ERROR
    if args.accept:
        board.close(args.task, comment=f"human: {args.comment}")
        events.append("human_accept", task=args.task, comment=args.comment)
    else:
        board.set_status(args.task, "open", comment=f"human: {args.comment}")
        events.append("round_start", task=args.task, cause="human", mode="rerun")
        if args.feedback:
            events.append("feedback", task=args.task, source="human", text=args.feedback)
        events.append("human_reopen", task=args.task, comment=args.comment)

    journal = Casebook(coord, events).journal
    if not journal.exists():
        journal.write_text("# 异常处理记录\n\n", encoding="utf-8")
    decision_label = "接受" if args.accept else "重做"
    with journal.open("a", encoding="utf-8") as fh:
        fh.write(f"## 人的决定（任务 {args.task}，{time.strftime('%Y-%m-%d %H:%M')}）\n\n- 决定：{decision_label}\n- 说明：{args.comment}\n\n")
    print(f"{args.task}: {'accepted' if args.accept else 'reopened'}")
    return EXIT_DONE


def _cmd_rework(args: argparse.Namespace) -> int:
    ws = Path(args.ws).resolve()
    dispatcher = Dispatcher(ws, template=args.template)
    if dispatcher.board.status(args.task) != "closed":
        print(f"{args.task} is not closed", file=sys.stderr)
        return EXIT_ERROR
    mode = "recheck" if args.recheck else "rerun"
    dispatcher.request_rework(args.task, args.feedback or args.comment, reason="human", by="human", mode=mode)
    dispatcher.events.append("human_rework", task=args.task, comment=args.comment, mode=mode)
    return EXIT_DONE


def _cmd_o6_review(args: argparse.Namespace) -> int:
    ledger = O6Ledger(Path(args.ledger_dir).resolve())
    if args.list_only:
        proposals = ledger.detect_promotion_candidates()
        print(json.dumps([p.to_dict() for p in proposals], ensure_ascii=False, indent=2))
        return EXIT_DONE
    if not args.proposal_id:
        print("--proposal-id is required unless --list is set", file=sys.stderr)
        return EXIT_ERROR
    reg = SeedRegistry.load()
    res = ledger.review_proposal(args.proposal_id, approve=args.approve, registry=reg, comment=args.comment)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_DONE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rsi-mono2esls")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("validate-seeds", help="Verify the 100-entry Seed Library and print harness stamp")

    p_run = sub.add_parser("run", help="Start or resume an A-E hybrid migration pipeline run")
    p_run.add_argument("--ws", required=True)
    p_run.add_argument("--monolith")
    p_run.add_argument("--template", default="hybrid_ae")
    p_run.add_argument("--mode", choices=("benchmark", "user"), default="benchmark")
    p_run.add_argument("--scenario", choices=("steady", "bursty"), default=None)
    p_run.add_argument("--max-workers", type=int, default=1)
    p_run.add_argument("--poll", type=float, default=2.0)
    p_run.add_argument("--no-handler", action="store_true")
    p_run.add_argument("--stop-after", default=None)
    p_run.add_argument(
        "--fast-eval",
        action="store_true",
        help="Use 45-60s live AWS open-loop windows per load point instead of >=10 min paper benchmark windows",
    )

    p_status = sub.add_parser("status", help="Show task board status")
    p_status.add_argument("--ws", required=True)

    p_resolve = sub.add_parser("resolve", help="Resolve a needs_human gate")
    p_resolve.add_argument("--ws", required=True)
    p_resolve.add_argument("--task", required=True)
    grp = p_resolve.add_mutually_exclusive_group(required=True)
    grp.add_argument("--accept", action="store_true")
    grp.add_argument("--reopen", action="store_true")
    p_resolve.add_argument("--comment", required=True)
    p_resolve.add_argument("--feedback", default="")

    p_rework = sub.add_parser("rework", help="Send a closed task back for rework")
    p_rework.add_argument("--ws", required=True)
    p_rework.add_argument("--task", required=True)
    p_rework.add_argument("--template", default="hybrid_ae")
    p_rework.add_argument("--comment", required=True)
    p_rework.add_argument("--feedback", default="")
    p_rework.add_argument("--recheck", action="store_true")

    p_o6 = sub.add_parser("o6-review", help="List or approve/reject cross-app O6 Seed update proposals")
    p_o6.add_argument("--ledger-dir", required=True)
    p_o6.add_argument("--list", dest="list_only", action="store_true")
    p_o6.add_argument("--proposal-id", default="")
    p_o6.add_argument("--approve", action="store_true")
    p_o6.add_argument("--comment", default="")

    args = parser.parse_args(argv)
    if args.cmd == "validate-seeds":
        return _cmd_validate_seeds(args)
    if args.cmd == "status":
        return _cmd_status(args)
    if args.cmd == "resolve":
        return _cmd_resolve(args)
    if args.cmd == "rework":
        return _cmd_rework(args)
    if args.cmd == "o6-review":
        return _cmd_o6_review(args)

    flow = HybridMigrationFlow(mode=args.mode, target_scenario=args.scenario, fast_eval=args.fast_eval)
    dispatcher = Dispatcher(
        ws=args.ws,
        monolith=args.monolith,
        template=args.template,
        flow=flow,
        max_workers=args.max_workers,
        poll_s=args.poll,
        handler=not args.no_handler,
        stop_after=args.stop_after,
    )
    return dispatcher.run()


if __name__ == "__main__":
    sys.exit(main())
