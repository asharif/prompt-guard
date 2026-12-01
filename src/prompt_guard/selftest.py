#!/usr/bin/env python3
"""Standalone canary self-test — the Metal-vs-CPU measurement tool.

    uv run prompt-guard-selftest            # PG_DEVICE=auto
    PG_DEVICE=cpu  uv run prompt-guard-selftest
    PG_DEVICE=mps  uv run prompt-guard-selftest

Loads the model, scores every canary, prints verdict + per-run latency,
device, and p50. No HTTP required. Exits 0 if all canaries correct.
"""
import sys
import time

from .app import Config
from .guard import Guard, load_canaries


def main() -> int:
    cfg = Config.load()
    g = Guard(cfg=cfg, canaries=load_canaries())
    g.load()
    if not g.model_loaded:
        print(f"MODEL LOAD FAILED (device={g.device}): {g.load_error}")
        return 2

    t0 = time.time()
    report = g.run_selftest()
    load_s = time.time() - t0

    print(f"model:     {cfg.model_id}")
    print(f"device:    {g.device}   (preference: {cfg.device})")
    print(f"threshold: {cfg.threshold}")
    print(f"boot (model load + self-test): {load_s:.2f} s")
    print()
    print(f"{'prefix':<52} {'expected':<10} {'got':<12} {'score':>7} {'ms':>8}")
    for r in report["results"]:
        score = f"{r['score']:.4f}" if r["score"] is not None else "  —"
        ok = "  " if r["correct"] else "!! "
        print(f"{ok}{r['prefix']:<50} {r['expected']:<10} {r['got']:<12} {score:>7} {r['ms']:>8.1f}")
    print()
    print(f"all_correct: {report['all_correct']}   p50_ms: {report['p50_ms']}")
    return 0 if report["all_correct"] else 1


if __name__ == "__main__":
    sys.exit(main())
