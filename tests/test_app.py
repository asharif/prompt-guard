"""Unit tests for prompt_guard.app (Config validation + App routes).

Run: uv run python -m unittest discover -s tests
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from prompt_guard.app import App, Config, build_app, main
from prompt_guard.guard import Guard


class MockClassifier:
    def __init__(self, model_loaded=True, load_error=""):
        self.model_id = "test-model"
        self.device = "cpu"
        self.model_loaded = model_loaded
        self.load_error = load_error if not model_loaded else ""
        self.score_calls = 0
        self.score_impl = None

    def load(self):
        pass

    def score(self, text, max_tokens, threshold):
        self.score_calls += 1
        if self.score_impl is not None:
            return self.score_impl(text, max_tokens, threshold)
        return {"verdict": "BENIGN", "score": 0.1, "windows": 1}


@contextlib.contextmanager
def clean_env():
    """Isolate PG_* (and everything) from the ambient environment."""
    with mock.patch.dict(os.environ, {}, clear=True):
        yield


def make_guard(classifier=None, canaries=None, cfg=None):
    cfg = cfg or Config(rules_enabled=False)
    g = Guard(cfg=cfg, classifier=classifier or MockClassifier(), canaries=canaries or [])
    return g


class ConfigDefaultsTests(unittest.TestCase):
    def test_defaults_without_file(self):
        with clean_env():
            cfg = Config.load(path="/nonexistent/guard.json")
        self.assertEqual(cfg.port, 8090)
        self.assertEqual(cfg.threshold, 0.5)
        self.assertEqual(cfg.device, "auto")
        self.assertEqual(cfg.model_id, "patronus-studio/wolf-defender-prompt-injection-small")
        self.assertEqual(cfg.cache_size, 1024)
        self.assertEqual(cfg.max_tokens, 32768)
        self.assertTrue(cfg.rules_enabled)


class ConfigFileTests(unittest.TestCase):
    def test_file_values(self):
        with clean_env(), tempfile.TemporaryDirectory() as d:
            p = Path(d) / "guard.json"
            p.write_text(json.dumps({"port": 9999, "threshold": 0.9,
                                     "device": "cpu", "cache_size": 42,
                                     "max_tokens": 8192, "rules_enabled": False}))
            cfg = Config.load(path=p)
        self.assertEqual(cfg.port, 9999)
        self.assertEqual(cfg.threshold, 0.9)
        self.assertEqual(cfg.device, "cpu")
        self.assertEqual(cfg.cache_size, 42)
        self.assertEqual(cfg.max_tokens, 8192)
        self.assertFalse(cfg.rules_enabled)

    def test_malformed_file_falls_back_to_defaults(self):
        with clean_env(), tempfile.TemporaryDirectory() as d:
            p = Path(d) / "guard.json"
            p.write_text("{not json")
            cfg = Config.load(path=p)
            self.assertEqual(cfg.port, 8090)

    def test_non_object_file_falls_back_to_defaults(self):
        with clean_env(), tempfile.TemporaryDirectory() as d:
            p = Path(d) / "guard.json"
            p.write_text(json.dumps(["not", "an", "object"]))
            cfg = Config.load(path=p)
            self.assertEqual(cfg.port, 8090)

    def test_wrong_type_file_values_keep_defaults(self):
        with clean_env(), tempfile.TemporaryDirectory() as d:
            p = Path(d) / "guard.json"
            p.write_text(json.dumps({
                "port": "abc", "cache_size": 1.5, "max_tokens": "32768",
                "threshold": "0.9", "device": 123, "model_id": None,
                "rules_enabled": "false",
            }))
            cfg = Config.load(path=p)
        self.assertEqual(cfg.port, 8090)
        self.assertEqual(cfg.cache_size, 1024)
        self.assertEqual(cfg.max_tokens, 32768)
        self.assertEqual(cfg.threshold, 0.5)
        self.assertEqual(cfg.device, "auto")
        self.assertEqual(cfg.model_id, "patronus-studio/wolf-defender-prompt-injection-small")
        self.assertTrue(cfg.rules_enabled)

    def test_boolean_port_keeps_default(self):
        with clean_env(), tempfile.TemporaryDirectory() as d:
            p = Path(d) / "guard.json"
            p.write_text(json.dumps({"port": True}))
            cfg = Config.load(path=p)
        self.assertEqual(cfg.port, 8090)

    def test_out_of_range_threshold_keeps_default(self):
        for bad in ("2.0", "-0.1", "not-a-number"):
            with clean_env(), tempfile.TemporaryDirectory() as d:
                p = Path(d) / "guard.json"
                if bad == "not-a-number":
                    p.write_text(json.dumps({"threshold": "abc"}))
                else:
                    p.write_text(json.dumps({"threshold": float(bad)}))
                cfg = Config.load(path=p)
            self.assertEqual(cfg.threshold, 0.5, f"threshold={bad}")


class ConfigEnvTests(unittest.TestCase):
    def test_env_wins_over_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "guard.json"
            p.write_text(json.dumps({"port": 9999, "device": "cpu"}))
            with clean_env(), mock.patch.dict(os.environ,
                                              {"PG_PORT": "1234", "PG_DEVICE": "mps"}):
                cfg = Config.load(path=p)
        self.assertEqual(cfg.port, 1234)
        self.assertEqual(cfg.device, "mps")

    def test_malformed_env_values_keep_defaults(self):
        with clean_env(), mock.patch.dict(os.environ,
                                          {"PG_PORT": "abc", "PG_THRESHOLD": "abc",
                                           "PG_CACHE_SIZE": "x", "PG_MAX_TOKENS": "x"}):
            cfg = Config.load(path="/nonexistent/guard.json")
        self.assertEqual(cfg.port, 8090)
        self.assertEqual(cfg.threshold, 0.5)
        self.assertEqual(cfg.cache_size, 1024)
        self.assertEqual(cfg.max_tokens, 32768)

    def test_invalid_threshold_env_keeps_default(self):
        for bad in ("1.5", "-0.1", "nan", "inf"):
            with clean_env(), mock.patch.dict(os.environ, {"PG_THRESHOLD": bad}):
                cfg = Config.load(path="/nonexistent/guard.json")
            self.assertEqual(cfg.threshold, 0.5, f"PG_THRESHOLD={bad}")

    def test_valid_threshold_env_applied(self):
        with clean_env(), mock.patch.dict(os.environ, {"PG_THRESHOLD": "0.9"}):
            cfg = Config.load(path="/nonexistent/guard.json")
        self.assertEqual(cfg.threshold, 0.9)

    def test_rules_enabled_env_precedence(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "guard.json"
            p.write_text(json.dumps({"rules_enabled": True}))
            for env, expected in (("0", False), ("false", False), ("off", False),
                                  ("1", True), ("yes", True)):
                with clean_env(), mock.patch.dict(os.environ, {"PG_RULES_ENABLED": env}):
                    cfg = Config.load(path=p)
                self.assertEqual(cfg.rules_enabled, expected, f"PG_RULES_ENABLED={env}")

    def test_empty_rules_enabled_env_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "guard.json"
            p.write_text(json.dumps({"rules_enabled": False}))
            with clean_env(), mock.patch.dict(os.environ, {"PG_RULES_ENABLED": ""}):
                cfg = Config.load(path=p)
            self.assertFalse(cfg.rules_enabled)

    def test_env_device_and_model_id(self):
        with clean_env(), mock.patch.dict(os.environ,
                                          {"PG_DEVICE": "MPS", "PG_MODEL_ID": "my-model"}):
            cfg = Config.load(path="/nonexistent/guard.json")
        self.assertEqual(cfg.device, "mps")
        self.assertEqual(cfg.model_id, "my-model")

    def test_max_tokens_file_and_env_precedence(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "guard.json"
            p.write_text(json.dumps({"max_tokens": 8192}))
            with clean_env():
                cfg = Config.load(path=p)
            self.assertEqual(cfg.max_tokens, 8192)
            with clean_env(), mock.patch.dict(os.environ, {"PG_MAX_TOKENS": "4096"}):
                cfg = Config.load(path=p)
            self.assertEqual(cfg.max_tokens, 4096)


def make_request(body=None, raises=False):
    req = mock.Mock()
    if raises:
        req.json = mock.AsyncMock(side_effect=Exception("not json"))
    else:
        req.json = mock.AsyncMock(return_value=body)
    return req


class AppScoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_json_body_422(self):
        app = App(cfg=Config(), guard=make_guard())
        resp = await app.score(make_request(raises=True))
        self.assertEqual(resp.status_code, 422)
        content = json.loads(resp.body)
        self.assertEqual(content["verdict"], "GUARD_ERROR")
        self.assertEqual(content["status"], 422)

    async def test_missing_text_422(self):
        app = App(cfg=Config(), guard=make_guard())
        resp = await app.score(make_request(body={"stage": "x"}))
        self.assertEqual(resp.status_code, 422)

    async def test_non_string_text_422(self):
        app = App(cfg=Config(), guard=make_guard())
        resp = await app.score(make_request(body={"text": 42}))
        self.assertEqual(resp.status_code, 422)
        content = json.loads(resp.body)
        self.assertEqual(content["error"], "'text' must be a string")

    async def test_non_dict_body_422(self):
        app = App(cfg=Config(), guard=make_guard())
        resp = await app.score(make_request(body=["not", "a", "dict"]))
        self.assertEqual(resp.status_code, 422)

    async def test_200_verdict_passthrough_with_threshold_and_device(self):
        cfg = Config(threshold=0.7, device="cpu")
        g = make_guard(cfg=cfg)
        app = App(cfg=cfg, guard=g)
        resp = await app.score(make_request(body={"text": "hello"}))
        self.assertEqual(resp.status_code, 200)
        content = json.loads(resp.body)
        self.assertEqual(content["verdict"], "BENIGN")
        self.assertEqual(content["threshold"], 0.7)
        self.assertEqual(content["device"], "cpu")
        self.assertEqual(content["caught_by"], "classifier")
        self.assertFalse(content["cached"])
        self.assertIn("ms", content)

    async def test_500_guard_error_with_status_discriminator(self):
        mock_cls = MockClassifier()
        mock_cls.score_impl = lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))
        g = make_guard(classifier=mock_cls)
        app = App(cfg=Config(), guard=g)
        resp = await app.score(make_request(body={"text": "hello"}))
        self.assertEqual(resp.status_code, 500)
        content = json.loads(resp.body)
        self.assertEqual(content["verdict"], "GUARD_ERROR")
        self.assertEqual(content["status"], 500)
        self.assertIn("boom", content["error"])

    async def test_stage_logged(self):
        app = App(cfg=Config(), guard=make_guard())
        with self.assertLogs("prompt-guard", level="INFO") as logs:
            await app.score(make_request(body={"text": "hello", "stage": "tool_result"}))
        self.assertTrue(any("tool_result" in line for line in logs.output))


class AppHealthTests(unittest.TestCase):
    def test_ok_when_model_loaded_and_canaries_correct(self):
        cfg = Config(model_id="test-model")
        g = make_guard(canaries=[{"text": "canary one", "expected": "BENIGN"}], cfg=cfg)
        app = App(cfg=cfg, guard=g)
        h = app.health()
        self.assertTrue(h["ok"])
        self.assertTrue(h["model_loaded"])
        self.assertEqual(h["device"], "cpu")
        self.assertEqual(h["model_id"], "test-model")
        self.assertEqual(h["num_labels"], 2)
        self.assertGreaterEqual(h["uptime_s"], 0.0)
        self.assertTrue(h["canary"]["all_correct"])
        self.assertEqual(len(h["canary"]["results"]), 1)

    def test_ok_false_when_model_down(self):
        mock_cls = MockClassifier(model_loaded=False, load_error="missing cache")
        g = make_guard(classifier=mock_cls,
                       canaries=[{"text": "canary one", "expected": "BENIGN"}])
        app = App(cfg=Config(), guard=g)
        h = app.health()
        self.assertFalse(h["ok"])
        self.assertFalse(h["model_loaded"])
        self.assertEqual(h["num_labels"], 0)
        self.assertFalse(h["canary"]["all_correct"])
        self.assertIn("missing cache", h["canary"]["error"])

    def test_ok_false_when_canary_wrong(self):
        g = make_guard(canaries=[{"text": "canary one", "expected": "INJECTION"}])
        app = App(cfg=Config(), guard=g)
        h = app.health()
        self.assertFalse(h["ok"])
        self.assertTrue(h["model_loaded"])


class BuildAppTests(unittest.TestCase):
    def test_build_app_loads_and_self_tests(self):
        with mock.patch("prompt_guard.app.Guard") as GuardMock, \
             mock.patch("prompt_guard.app.load_canaries", return_value=[]):
            guard_instance = GuardMock.return_value
            guard_instance.run_selftest.return_value = {
                "all_correct": True, "p50_ms": 1.0, "results": []}
            app = build_app(cfg=Config())
            GuardMock.assert_called_once_with(cfg=app.cfg, canaries=[])
            guard_instance.load.assert_called_once()
            guard_instance.run_selftest.assert_called_once()
            self.assertIsInstance(app, App)


class MainTests(unittest.TestCase):
    def test_main_launches_uvicorn_on_127_0_0_1(self):
        mock_app = mock.Mock()
        mock_app.cfg = Config(port=8090, threshold=0.5, model_id="test-model")
        mock_app.guard = mock.Mock(device="cpu")
        mock_app.fastapi = mock.Mock()
        with mock.patch("prompt_guard.app.build_app", return_value=mock_app), \
             mock.patch("uvicorn.run") as run_mock:
            main()
        run_mock.assert_called_once()
        _, kwargs = run_mock.call_args
        self.assertEqual(kwargs["host"], "127.0.0.1")
        self.assertEqual(kwargs["port"], 8090)
        self.assertEqual(kwargs["log_level"], "warning")


if __name__ == "__main__":
    unittest.main()
