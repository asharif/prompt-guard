"""app.py — the HTTP shell: Config, App, build_app, main.

`Config` loads guard.json + PG_* env (validated), `App` holds the two routes
(/score + /health), `build_app` is the composition root (Guard construction →
load → self-test → App), `main` is the uvicorn launcher.

Dependency direction: app.py → guard.py → classifier.py + deterministic.py.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .classifier import DEFAULT_MODEL_ID
from .guard import Guard, GuardError, load_canaries

log = logging.getLogger("prompt-guard")

DEFAULT_THRESHOLD = 0.5
DEFAULT_CACHE_SIZE = 1024
DEFAULT_MAX_TOKENS = 32_768  # ~16 windows; worst-case work bound, not truncation


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

@dataclass
class Config:
    port: int = 8090
    threshold: float = DEFAULT_THRESHOLD
    device: str = "auto"          # auto | mps | cpu
    model_id: str = DEFAULT_MODEL_ID
    cache_size: int = DEFAULT_CACHE_SIZE
    max_tokens: int = DEFAULT_MAX_TOKENS
    rules_enabled: bool = True

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Config":
        """Load guard.json (defaults when missing), with PG_* env precedence.

        Malformed file values and malformed env values are logged + skipped —
        the process never crashes on a bad config.
        """
        cfg = cls()
        # Default: ./guard.json (the repo-local config in dev). Env vars win.
        path = Path(path) if path else Path("guard.json")
        if path.exists():
            try:
                raw = json.loads(path.read_text())
                if isinstance(raw, dict):
                    cls._apply_file(cfg, raw)
                else:
                    log.warning("guard.json is not an object — using defaults")
            except Exception as e:
                log.warning("guard.json unreadable (%s); using defaults", e)
        cls._apply_env(cfg)
        return cfg

    @classmethod
    def _apply_file(cls, cfg: "Config", raw: dict) -> None:
        for k in ("port", "cache_size", "max_tokens"):
            if k not in raw:
                continue
            v = raw[k]
            if isinstance(v, bool) or not isinstance(v, int):
                log.warning("guard.json %s is not an int (%r); keeping default", k, v)
                continue
            setattr(cfg, k, v)
        if "threshold" in raw:
            v = raw["threshold"]
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                log.warning("guard.json threshold is not a number (%r); keeping default", v)
            elif not math.isfinite(v) or not (0.0 <= v <= 1.0):
                log.warning("guard.json threshold %r out of range [0, 1]; keeping default", v)
            else:
                cfg.threshold = float(v)
        for k in ("device", "model_id"):
            if k not in raw:
                continue
            v = raw[k]
            if not isinstance(v, str) or not v:
                log.warning("guard.json %s is not a string (%r); keeping default", k, v)
                continue
            setattr(cfg, k, v)
        if "rules_enabled" in raw:
            v = raw["rules_enabled"]
            if isinstance(v, bool):
                cfg.rules_enabled = v
            else:
                log.warning("guard.json rules_enabled is not a bool (%r); keeping default", v)

    @classmethod
    def _apply_env(cls, cfg: "Config") -> None:
        if os.environ.get("PG_PORT"):
            try:
                cfg.port = int(os.environ["PG_PORT"])
            except ValueError:
                log.warning("PG_PORT=%r is not an int; keeping default", os.environ["PG_PORT"])
        if os.environ.get("PG_THRESHOLD"):
            try:
                v = float(os.environ["PG_THRESHOLD"])
                if not math.isfinite(v) or not (0.0 <= v <= 1.0):
                    raise ValueError("out of range")
                cfg.threshold = v
            except ValueError:
                log.warning("PG_THRESHOLD=%r invalid; keeping default", os.environ["PG_THRESHOLD"])
        if os.environ.get("PG_DEVICE"):
            cfg.device = os.environ["PG_DEVICE"].lower()
        if os.environ.get("PG_MODEL_ID"):
            cfg.model_id = os.environ["PG_MODEL_ID"]
        if os.environ.get("PG_CACHE_SIZE"):
            try:
                cfg.cache_size = int(os.environ["PG_CACHE_SIZE"])
            except ValueError:
                log.warning("PG_CACHE_SIZE=%r is not an int; keeping default", os.environ["PG_CACHE_SIZE"])
        if os.environ.get("PG_MAX_TOKENS"):
            try:
                cfg.max_tokens = int(os.environ["PG_MAX_TOKENS"])
            except ValueError:
                log.warning("PG_MAX_TOKENS=%r is not an int; keeping default", os.environ["PG_MAX_TOKENS"])
        if os.environ.get("PG_RULES_ENABLED"):
            cfg.rules_enabled = os.environ["PG_RULES_ENABLED"].lower() not in ("0", "false", "off")


# --------------------------------------------------------------------------
# App — the two routes, nothing else
# --------------------------------------------------------------------------

@dataclass
class App:
    cfg: Config
    guard: Guard
    fastapi: FastAPI = field(init=False)

    def __post_init__(self):
        self.fastapi = FastAPI(title="prompt-guard")
        self.fastapi.add_api_route("/score", self.score, methods=["POST"])
        self.fastapi.add_api_route("/health", self.health, methods=["GET"])

    async def score(self, request: Request):
        # Async handler for the body read (starlette makes Request.json() a
        # coroutine); the model forward inside is sync and serialized by the
        # classifier's lock, so the event loop still stays responsive.
        try:
            body = await request.json()
        except Exception:
            # 422 = malformed *request* (caller bug), not a model failure.
            # status lets the caller distinguish it from the blocking
            # GUARD_ERROR 500 — the pi extension must not treat a 422 as an injection.
            return JSONResponse(status_code=422, content={
                "verdict": "GUARD_ERROR", "status": 422,
                "error": "request body must be a JSON object with a 'text' string"})
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str):
            return JSONResponse(status_code=422, content={
                "verdict": "GUARD_ERROR", "status": 422,
                "error": "'text' must be a string"})
        stage = body.get("stage") if isinstance(body, dict) else None
        if stage:
            log.info("score: stage=%s text_len=%d", stage, len(text))
        t0 = time.perf_counter()
        try:
            # Run in a worker thread: MPS sync stalls a thread, not the loop.
            r = await anyio.to_thread.run_sync(self.guard.score_text, text)
        except GuardError as e:
            return JSONResponse(status_code=500, content={
                "verdict": "GUARD_ERROR", "status": 500, "error": str(e),
                "ms": round((time.perf_counter() - t0) * 1000, 3)})
        r["threshold"] = self.cfg.threshold
        r["device"] = self.guard.device
        return JSONResponse(status_code=200, content=r)

    def health(self):
        # Re-run the canaries so /health always reflects the live model.
        canary = self.guard.run_selftest()
        ok = self.guard.model_loaded and canary.get("all_correct", False)
        return {
            "ok": ok,
            "model_loaded": self.guard.model_loaded,
            "device": self.guard.device,
            "model_id": self.cfg.model_id,
            "num_labels": 2 if self.guard.model_loaded else 0,
            "uptime_s": round(time.time() - self.guard.started, 3),
            "canary": canary,
        }


def build_app(cfg: Config | None = None) -> App:
    cfg = cfg or Config.load()
    guard = Guard(cfg=cfg, canaries=load_canaries())
    guard.load()
    guard.run_selftest()
    return App(cfg=cfg, guard=guard)


def main() -> None:
    """guard entrypoint ([project.scripts]): `uv run guard`."""
    import uvicorn
    logging.basicConfig(level=os.environ.get("PG_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    _app = build_app()
    cfg = _app.cfg
    log.info("prompt-guard serving on 127.0.0.1:%d (device=%s, threshold=%s) — Ctrl+C to stop",
             cfg.port, _app.guard.device, cfg.threshold)
    uvicorn.run(_app.fastapi, host="127.0.0.1", port=cfg.port, log_level="warning")


if __name__ == "__main__":
    main()
