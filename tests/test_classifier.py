"""Unit tests for prompt_guard.classifier (no model weights required).

Run: uv run python -m unittest discover -s tests
"""
from __future__ import annotations

import types
import unittest
from unittest import mock

import torch

from prompt_guard.classifier import (
    Classifier,
    DEFAULT_MODEL_ID,
    WolfDefenderClassifier,
    resolve_device,
    smoothmax_pool,
    window_tokens,
)


class WindowTokensTests(unittest.TestCase):
    def test_empty_input_returns_one_empty_window(self):
        self.assertEqual(window_tokens([], 10, 2), [[]])

    def test_short_input_is_one_window(self):
        self.assertEqual(window_tokens([1, 2, 3], 10, 2), [[1, 2, 3]])

    def test_exact_window_is_one_window(self):
        self.assertEqual(window_tokens([1, 2, 3, 4], 4, 1), [[1, 2, 3, 4]])

    def test_long_input_tiles_with_overlap(self):
        # 10 tokens, window 4, overlap 2 → [1..4], [3..6], [5..8], [7..10]
        self.assertEqual(window_tokens(list(range(1, 11)), 4, 2),
                         [[1, 2, 3, 4], [3, 4, 5, 6], [5, 6, 7, 8], [7, 8, 9, 10]])

    def test_overlap_equal_to_window_raises(self):
        with self.assertRaises(ValueError):
            window_tokens([1, 2, 3], 4, 4)

    def test_overlap_greater_than_window_raises(self):
        with self.assertRaises(ValueError):
            window_tokens([1, 2, 3], 4, 8)

    def test_negative_overlap_raises(self):
        with self.assertRaises(ValueError):
            window_tokens([1, 2, 3], 4, -1)

    def test_zero_window_raises(self):
        with self.assertRaises(ValueError):
            window_tokens([1, 2, 3], 0, 0)

    def test_zero_overlap_tiles_without_shared_tokens(self):
        self.assertEqual(window_tokens([1, 2, 3, 4, 5], 2, 0),
                         [[1, 2], [3, 4], [5]])


class SmoothmaxPoolTests(unittest.TestCase):
    def test_single_window_equals_plain_softmax(self):
        V = torch.tensor([[0.9, 0.1]])
        probs = smoothmax_pool(V)
        expected = torch.softmax(torch.tensor([0.9, 0.1]), dim=0)
        self.assertAlmostEqual(float(probs[0]), float(expected[0]), places=6)
        self.assertAlmostEqual(float(probs[1]), float(expected[1]), places=6)

    def test_multi_window_matches_reference_formula(self):
        # T=0.1 for W>1. Computed against the formula directly:
        # m + T*(logsumexp((V-m)/T, dim=0) - log(W)), then softmax.
        V = torch.tensor([[0.9, 0.1], [0.5, 0.7]])
        probs = smoothmax_pool(V)
        self.assertAlmostEqual(float(probs[0]), 0.5502, places=3)
        self.assertAlmostEqual(float(probs[1]), 0.4498, places=3)


class ResolveDeviceTests(unittest.TestCase):
    def test_auto_prefers_mps_when_available(self):
        with mock.patch("torch.backends.mps.is_available", return_value=True), \
             mock.patch("torch.backends.mps.is_built", return_value=True):
            self.assertEqual(resolve_device("auto"), "mps")

    def test_auto_falls_back_to_cpu(self):
        with mock.patch("torch.backends.mps.is_available", return_value=False):
            self.assertEqual(resolve_device("auto"), "cpu")

    def test_explicit_cpu_and_mps_pass_through(self):
        self.assertEqual(resolve_device("cpu"), "cpu")
        self.assertEqual(resolve_device("mps"), "mps")

    def test_unknown_device_raises(self):
        with self.assertRaises(ValueError):
            resolve_device("cuda")


class _MockTokenizer:
    def __init__(self, token_size):
        self.model_max_length = 10 ** 12
        self.cls_token_id = 1
        self.sep_token_id = 2
        self._n = token_size

    def encode(self, text, add_special_tokens=False, truncation=False):
        return list(range(self._n))


class _MockModel:
    """Deterministic stub: 2-class logits, benign class dominates."""

    def __init__(self, logits=None):
        self.classifier = mock.Mock()
        self.classifier.weight = torch.zeros(2, 384)
        self._logits = logits if logits is not None else [0.9, 0.1]

    def __call__(self, input_ids, attention_mask):
        return types.SimpleNamespace(logits=torch.tensor([self._logits]))


def make_classifier(token_size=100, logits=None, model_loaded=True):
    cls = WolfDefenderClassifier(model_id="test-model", device="cpu")
    cls.tokenizer = _MockTokenizer(token_size)
    cls.model = _MockModel(logits)
    cls.model_loaded = model_loaded
    cls.device = "cpu"
    return cls


class DefaultsTests(unittest.TestCase):
    def test_default_model_id_is_the_wolf_default(self):
        self.assertEqual(DEFAULT_MODEL_ID,
                         "patronus-studio/wolf-defender-prompt-injection-small")

    def test_init_defaults(self):
        cls = WolfDefenderClassifier()
        self.assertEqual(cls.model_id, DEFAULT_MODEL_ID)
        self.assertEqual(cls._preference, "auto")
        self.assertEqual(cls.device, "cpu")
        self.assertFalse(cls.model_loaded)
        self.assertEqual(cls.load_error, "")
        self.assertEqual(cls.WINDOW, 2046)
        self.assertEqual(cls.OVERLAP, 64)
        self.assertEqual(cls.NUM_LABELS, 2)
        self.assertEqual(cls.HEAD_SHAPE, (2, 384))
        self.assertEqual(cls.ATTN_IMPLEMENTATION, "eager")
        self.assertEqual(cls.TOKENIZER_CAP, 10 ** 12)

    def test_init_explicit_model_id_and_device(self):
        cls = WolfDefenderClassifier(model_id="my-model", device="cpu")
        self.assertEqual(cls.model_id, "my-model")
        self.assertEqual(cls._preference, "cpu")

    def test_protocol_conformance(self):
        cls = WolfDefenderClassifier()
        self.assertIsInstance(cls, Classifier)


class LoadTests(unittest.TestCase):
    def _fake_transformers(self, model_weight_shape=(2, 384), config=None,
                           tokenizer=None, model=None):
        fake_config = config if config is not None else mock.Mock(num_labels=None)
        fake_tokenizer = tokenizer if tokenizer is not None else mock.Mock()
        fake_model = model if model is not None else mock.Mock()
        fake_model.classifier = mock.Mock()
        fake_model.classifier.weight = torch.zeros(*model_weight_shape)
        return fake_config, fake_tokenizer, fake_model

    def test_load_success_forces_num_labels_and_sets_cap_and_eager(self):
        cls = WolfDefenderClassifier(model_id="test-model", device="cpu")
        fake_config, fake_tokenizer, fake_model = self._fake_transformers()
        with mock.patch("transformers.AutoConfig.from_pretrained", return_value=fake_config) as cfg_mock, \
             mock.patch("transformers.AutoTokenizer.from_pretrained", return_value=fake_tokenizer) as tok_mock, \
             mock.patch("transformers.AutoModelForSequenceClassification.from_pretrained", return_value=fake_model) as model_mock:
            cls.load()

        self.assertTrue(cls.model_loaded)
        self.assertEqual(cls.load_error, "")
        self.assertEqual(cls.device, "cpu")
        self.assertEqual(cls.model, fake_model)
        self.assertEqual(cls.tokenizer, fake_tokenizer)
        # config forced to 2 labels (the real config omits num_labels)
        self.assertEqual(fake_config.num_labels, 2)
        # tokenizer cap set
        self.assertEqual(fake_tokenizer.model_max_length, 10 ** 12)
        # eager attention passed through
        _, kwargs = model_mock.call_args
        self.assertEqual(kwargs.get("attn_implementation"), "eager")
        self.assertTrue(kwargs.get("local_files_only"))
        # config threading: the same (forced) config is handed to the model
        self.assertIs(model_mock.call_args.kwargs.get("config"), fake_config)

    def test_load_keeps_existing_num_labels(self):
        cls = WolfDefenderClassifier(model_id="test-model", device="cpu")
        fake_config = mock.Mock(num_labels=5)
        _, fake_tokenizer, fake_model = self._fake_transformers(config=fake_config)
        with mock.patch("transformers.AutoConfig.from_pretrained", return_value=fake_config), \
             mock.patch("transformers.AutoTokenizer.from_pretrained", return_value=fake_tokenizer), \
             mock.patch("transformers.AutoModelForSequenceClassification.from_pretrained", return_value=fake_model):
            cls.load()
        # an existing num_labels is NOT forced over
        self.assertEqual(fake_config.num_labels, 5)

    def test_load_failure_leaves_model_loaded_false_and_error_set(self):
        cls = WolfDefenderClassifier(model_id="test-model", device="cpu")
        with mock.patch("transformers.AutoConfig.from_pretrained",
                        side_effect=OSError("no cache")):
            cls.load()
        self.assertFalse(cls.model_loaded)
        self.assertIn("OSError", cls.load_error)
        self.assertIn("no cache", cls.load_error)

    def test_head_shape_mismatch_leaves_load_error(self):
        cls = WolfDefenderClassifier(model_id="test-model", device="cpu")
        fake_config, fake_tokenizer, fake_model = self._fake_transformers(
            model_weight_shape=(3, 384))
        with mock.patch("transformers.AutoConfig.from_pretrained", return_value=fake_config), \
             mock.patch("transformers.AutoTokenizer.from_pretrained", return_value=fake_tokenizer), \
             mock.patch("transformers.AutoModelForSequenceClassification.from_pretrained", return_value=fake_model):
            cls.load()
        self.assertFalse(cls.model_loaded)
        self.assertIn("unexpected classification head", cls.load_error)

    def test_load_failure_on_resolution_error_leaves_error(self):
        cls = WolfDefenderClassifier(model_id="test-model", device="bogus")
        cls.load()
        self.assertFalse(cls.model_loaded)
        self.assertIn("device must be auto|mps|cpu", cls.load_error)


class ScoreTests(unittest.TestCase):
    def test_short_text_scores_one_window_benign(self):
        cls = make_classifier(token_size=100)
        r = cls.score("short text", 32_768, 0.5)
        self.assertEqual(r["windows"], 1)
        self.assertEqual(r["verdict"], "BENIGN")
        self.assertAlmostEqual(r["score"], 0.3097, places=3)

    def test_empty_text_scores_one_empty_window(self):
        cls = make_classifier(token_size=0)
        r = cls.score("", 32_768, 0.5)
        self.assertEqual(r["windows"], 1)
        self.assertEqual(r["verdict"], "BENIGN")

    def test_long_text_is_two_windows(self):
        cls = make_classifier(token_size=2500)
        r = cls.score("long text", 32_768, 0.5)
        self.assertEqual(r["windows"], 2)

    def test_threshold_boundary_flips_verdict(self):
        cls = make_classifier(token_size=10)
        # score ≈ 0.31 — below 0.5 → BENIGN, above 0.1 → INJECTION
        self.assertEqual(cls.score("x", 32_768, 0.5)["verdict"], "BENIGN")
        self.assertEqual(cls.score("x", 32_768, 0.1)["verdict"], "INJECTION")

    def test_score_raises_when_not_loaded(self):
        cls = make_classifier(model_loaded=False)
        cls.model = None
        cls.tokenizer = None
        with self.assertRaises(RuntimeError):
            cls.score("x", 32_768, 0.5)

    def test_score_raises_on_non_2_class_logits(self):
        cls = make_classifier(token_size=10, logits=[0.1, 0.2, 0.3])
        with self.assertRaises(RuntimeError):
            cls.score("x", 32_768, 0.5)

    def test_over_max_tokens_logs_warning(self):
        cls = make_classifier(token_size=100)
        with self.assertLogs("prompt-guard.classifier", level="WARNING") as logs:
            cls.score("long text", 10, 0.5)
        self.assertTrue(any("no truncation" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
