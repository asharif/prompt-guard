"""prompt-guard — local, fail-closed prompt-injection guard for pi.

A uv-localized Python 3.12 sidecar that scores untrusted text with
Patronus Wolf Defender Small (ModernBert, 141M) and serves POST /score +
GET /health on 127.0.0.1:8090.

Layout: classifier.py (the pluggable backend — Classifier Protocol +
WolfDefenderClassifier) → guard.py (fail-closed scoring orchestration) →
app.py (Config + App + build_app + main). deterministic.py is the
model-independent pre-filter; selftest.py is the standalone canary runner.
"""

__version__ = "0.1.0"
