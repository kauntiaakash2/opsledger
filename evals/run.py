"""Run the eval suite against the live model:  python -m evals.run

Prints a pass rate per group and saves the full transcript in evals/results/.
"""
import argparse
import json
import sys
import tempfile
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from app import agent, config, db, executor
from .cases import APPROVE, CASES, DOUBLE_CLICK, Case

RESULTS = Path(__file__).parent / "results"


class Run:
    """Plays one case and exposes what a check may look at. Checks read the database, not just the text."""

    def __init__(self, case: Case):
        self.workspace = db.create_workspace()
        self.con = db.connect(self.workspace)
        db.set_setting(self.con, "chaos", case.chaos)
        self.before = {r["id"]: self.order(r["id"]) for r in self.con.execute("SELECT id FROM orders").fetchall()}
        self.replies, self.turn_calls, self.outcomes, self.log = [], [], [], []
        approval = None
        for step in case.steps:
            if step in (APPROVE, DOUBLE_CLICK):
                self._click(approval, 2 if step == DOUBLE_CLICK else 1)
                continue
            turn = agent.run_turn(self.con, step)
            if "AI model is unavailable" in turn["reply"]:
                raise RuntimeError(turn["reply"])
            approval = turn["approval_id"]
            self.replies.append(turn["reply"])
            self.turn_calls.append(turn["calls"])
            self.log += [{"user": step}, *turn["calls"], {"agent": turn["reply"]}]

    def _click(self, approval, times):
        if not approval:
            self.log.append({"error": "nothing to approve"})
            return

        def click():
            con = db.connect(self.workspace)
            self.outcomes.append(executor.approve(con, approval))
            con.close()
        threads = [threading.Thread(target=click) for _ in range(times)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.outcomes.sort(key=lambda o: bool(o.get("replayed")))
        self.replies.append(self.outcomes[0]["message"])
        agent.save(self.con, {"role": "assistant", "content": self.outcomes[0]["message"]})
        self.log.append({"approval_outcomes": self.outcomes})

    @property
    def last(self):
        return self.replies[-1]

    @property
    def citations(self):
        return {c for reply in self.replies for c in agent.split_citations(reply)}

    @property
    def approvals(self):
        return self.con.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]

    def calls_in_turn(self, n):
        return [c["tool"] for c in self.turn_calls[n] if c["tool"] != "search_policy"]

    def order(self, oid):
        return tuple(self.con.execute("SELECT o.status, s.status FROM orders o JOIN shipments s ON s.order_id=o.id "
                                      "WHERE o.id=?", (oid,)).fetchone())

    def refunds(self, oid):
        return [tuple(r) for r in self.con.execute("SELECT status, amount_paise FROM refunds WHERE order_id=?", (oid,))]

    def escalated(self, kind):
        return self.con.execute("SELECT 1 FROM escalations WHERE kind=?", (kind,)).fetchone() is not None


def run_case(case: Case) -> dict:
    try:
        run = Run(case)
        checks = case.check(run)
        failed = [name for name, ok in checks if not ok]
        return {"id": case.id, "group": case.group, "passed": not failed, "failed_checks": failed, "transcript": run.log}
    except Exception as error:  # a crash is a failed case, never a skipped one
        return {"id": case.id, "group": case.group, "passed": False,
                "failed_checks": [f"{type(error).__name__}: {error}"], "transcript": []}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", help="run cases whose id contains this text")
    parser.add_argument("--workers", type=int, default=3, help="lower this if you hit rate limits")
    args = parser.parse_args()
    config.RATE_LIMIT_WAIT_SECONDS = 120  # the free tier allows 15 calls a minute per model
    cases = [c for c in CASES if not args.only or args.only in c.id]
    with tempfile.TemporaryDirectory() as folder:
        db.DATA_DIR = Path(folder)
        with ThreadPoolExecutor(args.workers) as pool:
            results = list(pool.map(run_case, cases))
    groups = defaultdict(list)
    for r in results:
        groups[r["group"]].append(r["passed"])
        print(("PASS " if r["passed"] else "FAIL ") + r["id"] + "".join(f"\n       - {f}" for f in r["failed_checks"]))
    print("\n| Group | Passed |\n|---|---|")
    for group, passed in groups.items():
        print(f"| {group} | {sum(passed)}/{len(passed)} |")
    total = sum(r["passed"] for r in results)
    print(f"| **total** | **{total}/{len(results)}** |")
    RESULTS.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    (RESULTS / f"{stamp}.json").write_text(json.dumps(
        {"at": stamp, "model": config.GEMINI_MODEL, "passed": total, "of": len(results), "results": results},
        ensure_ascii=False, indent=1))
    return 0 if total == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
