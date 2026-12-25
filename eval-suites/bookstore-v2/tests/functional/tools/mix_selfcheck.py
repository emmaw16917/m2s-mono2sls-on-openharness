import json
import collections
from pathlib import Path

ws = Path(r"D:\Emma\MyLab\Mono2SLs\rsi-mono2esls\runs\bookstore-bench-v2")
prof = json.loads((ws / "storage" / "workload_profile.json").read_text(encoding="utf-8"))
target = {c["category_id"]: c["weight"] for c in prof["categories"]}
report = {}
for label in ("L2",):
    sc = json.loads((ws / "loadtest" / "rendered" / f"scenarios_{label}.json").read_text(encoding="utf-8"))
    wsum = collections.defaultdict(float)
    for s in sc:
        wsum[s["category_id"]] += float(s.get("weight", 1.0))
    tot = sum(wsum.values())
    print(f"--- {label}: entries={len(sc)} weight_total={tot:.6f}")
    worst = 0.0
    for cid, tw in target.items():
        got = wsum.get(cid, 0.0) / tot
        dev = abs(got - tw)
        worst = max(worst, dev)
        print(f"  {cid:20s} target {tw:.4f} rendered {got:.4f} dev {dev:.4f}")
    print("  max_abs_dev =", round(worst, 6))
    report[label] = {"max_abs_dev": worst}
