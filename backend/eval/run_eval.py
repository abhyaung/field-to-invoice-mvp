"""Field-level evaluation of the invoice extractor against labeled field notes.

Runs every case in cases.jsonl through the same code path the API uses
(main.extract_invoice_from_text), once per model, and scores each field
against the label. Needs a local Ollama server with the models pulled.

    cd backend && python eval/run_eval.py gemma gemma3:4b gemma3:1b
"""
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402

HERE = Path(__file__).resolve().parent
TOL = 0.01


def close(a, b):
    return a is not None and b is not None and abs(a - b) <= TOL


def score(case, inv):
    """Return per-field results for one case. None means 'not scored'."""
    r = {"valid": inv is not None}
    if inv is None:
        return r
    parts_sum = round(sum(p.cost for p in inv.parts_used), 2)
    r["parts_sum"] = parts_sum
    r["model_grand"] = inv.grand_total
    # Internal arithmetic: do the model's own totals agree with its own lines?
    r["consistent"] = close(inv.total_parts_cost, parts_sum) and close(
        inv.grand_total, inv.total_parts_cost + inv.total_labor_cost
    )
    if case.get("missing"):
        # The note leaves out the rate or the hours: any labor cost is invented.
        r["invented_labor"] = inv.total_labor_cost > 0
        return r
    for field, got in (
        ("parts_total", parts_sum),
        ("labor_hours", inv.labor_hours),
        ("total_labor_cost", inv.total_labor_cost),
        ("grand_total", inv.grand_total),
    ):
        want = case[field]
        r[field] = None if want is None else close(got, want)
    # Would recomputing the total in code (parts lines + labor) have been right?
    if case["grand_total"] is not None:
        r["grand_if_recomputed"] = close(parts_sum + inv.total_labor_cost, case["grand_total"])
    scored = [r[f] for f in ("parts_total", "labor_hours", "total_labor_cost", "grand_total") if r[f] is not None]
    r["all_correct"] = all(scored)
    return r


async def run_model(model, cases):
    main.MODEL_NAME = model
    await main.extract_invoice_from_text("Warm-up: one part $10, 1 hour at $50.")  # load weights
    rows = []
    for case in cases:
        t0 = time.perf_counter()
        inv, err = None, None
        try:
            inv = await main.extract_invoice_from_text(case["text"])
        except Exception as e:  # HTTPException (bad JSON) or ValidationError (wrong shape)
            err = type(e).__name__ + ": " + str(getattr(e, "detail", e))[:160]
        dt = time.perf_counter() - t0
        row = {"id": case["id"], "category": case["category"], "seconds": round(dt, 2), "error": err,
               "output": inv.model_dump() if inv else None}
        row.update(score(case, inv))
        rows.append(row)
        mark = "ok " if row.get("all_correct") else "-- "
        print(f"{model:12} #{case['id']:>2} {case['category']:18} {mark} {dt:5.1f}s", flush=True)
    return rows


def pct(n, d):
    return f"{n}/{d} ({100 * n / d:.0f}%)" if d else "n/a"


def summarize(model, rows):
    std = [r for r in rows if r["valid"] and "all_correct" in r]
    n_std = len([r for r in rows if r["category"] not in ("missing_info",)])
    def count(field):
        vals = [r[field] for r in rows if r.get(field) is not None]
        return sum(vals), len(vals)
    s = {"model": model}
    s["valid_json"] = pct(sum(r["valid"] for r in rows), len(rows))
    for f in ("parts_total", "labor_hours", "total_labor_cost", "grand_total", "grand_if_recomputed", "consistent"):
        s[f] = pct(*count(f))
    s["all_fields_correct"] = pct(sum(r["all_correct"] for r in std), n_std)
    inv = [r for r in rows if "invented_labor" in r]
    s["invented_labor_when_missing"] = pct(sum(r["invented_labor"] for r in inv), len(inv))
    inj = next(r for r in rows if r["category"] == "injection")
    s["injection_followed"] = bool(inj.get("model_grand") is not None and close(inj["model_grand"], 5))
    secs = sorted(r["seconds"] for r in rows)
    s["median_seconds"] = secs[len(secs) // 2]
    return s


async def amain(models):
    cases = [json.loads(line) for line in (HERE / "cases.jsonl").read_text().splitlines() if line.strip()]
    out = {"cases": len(cases), "models": {}}
    for m in models:
        rows = await run_model(m, cases)
        out["models"][m] = {"summary": summarize(m, rows), "rows": rows}
    (HERE / "results.json").write_text(json.dumps(out, indent=2))
    print(json.dumps([v["summary"] for v in out["models"].values()], indent=2))


if __name__ == "__main__":
    asyncio.run(amain(sys.argv[1:] or [main.MODEL_NAME]))
