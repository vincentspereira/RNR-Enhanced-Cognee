"""Regression tests for enhanced_cognee evidence normalisation; synthetic data only.

The plugin is loaded from its file path with importlib.util. The host modules it
imports (agent.memory_provider, agent.secret_scope, hermes_constants) are replaced
by stubs in sys.modules, so no Hermes install, profile or network is touched.
"""
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

PACKAGE = "enhanced_cognee_plugin_under_test"
PLUGIN_DIR = Path(__file__).resolve().parents[1] / "enhanced_cognee"
HERMES_HOME = {"path": Path(tempfile.gettempdir()) / "synthetic-hermes-home"}
VALID_URI = "https://example.invalid/sources/document-1"


def _stub_host_modules():
    """Minimal stand-ins for the host modules the plugin imports at load time."""
    agent = types.ModuleType("agent")
    agent.__path__ = []
    memory_provider = types.ModuleType("agent.memory_provider")

    class MemoryProvider:
        name = "stub-memory-provider"

    class RecallStatus:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    memory_provider.MemoryProvider = MemoryProvider
    memory_provider.RecallStatus = RecallStatus
    memory_provider.is_trivial_prompt = lambda prompt: not str(prompt or "").strip()

    secret_scope = types.ModuleType("agent.secret_scope")
    setattr(secret_scope, "get_secret", lambda name: None)

    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: HERMES_HOME["path"]

    agent.memory_provider = memory_provider
    agent.secret_scope = secret_scope
    return {
        "agent": agent,
        "agent.memory_provider": memory_provider,
        "agent.secret_scope": secret_scope,
        "hermes_constants": constants,
    }


def _load_plugin():
    stubs = _stub_host_modules()
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    spec = importlib.util.spec_from_file_location(
        PACKAGE, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
    module = importlib.util.module_from_spec(spec)
    # Registered before exec_module so the plugin's relative "from .client import ..." resolves.
    sys.modules[PACKAGE] = module
    try:
        spec.loader.exec_module(module)
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return module


plugin = _load_plugin()


class NormaliseEvidenceTests(unittest.TestCase):
    def test_full_http_uri_passes_through_unchanged_without_notes(self):
        evidence = {"kind": "fact", "source_id": "doc-1", "source_uri": VALID_URI,
                    "span_start": 4, "span_end": 12, "confidence": 0.5}
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(normalised, evidence)
        self.assertEqual(notes, [])

    def test_valid_evidence_returns_a_copy_and_leaves_the_input_dict_unmutated(self):
        evidence = {"kind": "fact", "source_uri": VALID_URI, "span_start": 1, "span_end": 3}
        snapshot = json.loads(json.dumps(evidence))
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(evidence, snapshot)
        self.assertEqual(normalised, snapshot)
        self.assertIsNot(normalised, evidence)
        self.assertEqual(notes, [])

    def test_empty_source_uri_is_dropped(self):
        normalised, notes = plugin._normalise_evidence({"source_uri": ""})
        self.assertNotIn("source_uri", normalised)
        self.assertEqual(len(notes), 1)
        self.assertIn("source_uri", notes[0])

    def test_plain_text_source_uri_is_dropped(self):
        normalised, notes = plugin._normalise_evidence({"source_uri": "meeting notes, page 3"})
        self.assertNotIn("source_uri", normalised)
        self.assertEqual(len(notes), 1)

    def test_source_uri_longer_than_two_thousand_characters_is_dropped(self):
        long_uri = VALID_URI + "/" + "a" * 2000
        self.assertGreater(len(long_uri), 2000)
        normalised, notes = plugin._normalise_evidence({"source_uri": long_uri})
        self.assertNotIn("source_uri", normalised)
        self.assertEqual(len(notes), 1)

    def test_ftp_and_mailto_source_uris_are_dropped(self):
        for uri in ("ftp://example.invalid/file.txt", "mailto:someone@example.invalid"):
            with self.subTest(uri=uri):
                normalised, notes = plugin._normalise_evidence({"source_uri": uri})
                self.assertNotIn("source_uri", normalised)
                self.assertEqual(len(notes), 1)

    def test_source_uri_containing_whitespace_is_dropped(self):
        for uri in ("https://example.invalid/a b", "https://example.invalid/a\tb"):
            with self.subTest(uri=uri):
                normalised, notes = plugin._normalise_evidence({"source_uri": uri})
                self.assertNotIn("source_uri", normalised)
                self.assertEqual(len(notes), 1)

    def test_spans_with_start_below_end_are_kept_even_past_the_end_of_the_text(self):
        # The normaliser has no text, so a large but ordered range must survive.
        evidence = {"source_uri": VALID_URI, "span_start": 10, "span_end": 5000}
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(normalised, evidence)
        self.assertEqual(notes, [])

    def test_span_start_without_span_end_drops_both_positions(self):
        normalised, notes = plugin._normalise_evidence({"span_start": 3})
        self.assertEqual(normalised, {})
        self.assertEqual(len(notes), 1)

    def test_span_end_without_span_start_drops_both_positions(self):
        normalised, notes = plugin._normalise_evidence({"span_end": 3})
        self.assertEqual(normalised, {})
        self.assertEqual(len(notes), 1)

    def test_empty_or_reversed_span_range_drops_both_positions(self):
        for start, end in ((5, 5), (9, 4)):
            with self.subTest(span_start=start, span_end=end):
                normalised, notes = plugin._normalise_evidence({"span_start": start, "span_end": end})
                self.assertEqual(normalised, {})
                self.assertEqual(len(notes), 1)

    def test_float_string_and_boolean_span_values_are_dropped(self):
        cases = (("float", 1.0, 5), ("numeric string", "1", 5),
                 ("boolean start", True, 5), ("boolean end", 0, False))
        for label, start, end in cases:
            with self.subTest(label=label):
                normalised, notes = plugin._normalise_evidence({"span_start": start, "span_end": end})
                self.assertEqual(normalised, {})
                self.assertEqual(len(notes), 1)

    def test_dropped_source_uri_keeps_valid_spans_and_other_fields(self):
        normalised, notes = plugin._normalise_evidence(
            {"source_uri": "plain text, not a URL", "span_start": 2, "span_end": 8, "kind": "fact"})
        self.assertEqual(normalised, {"span_start": 2, "span_end": 8, "kind": "fact"})
        self.assertEqual(len(notes), 1)
        self.assertIn("source_uri", notes[0])

    def test_input_dict_is_not_mutated_when_fields_are_dropped(self):
        evidence = {"source_uri": "plain text", "span_start": 3}
        snapshot = dict(evidence)
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(evidence, snapshot)
        self.assertEqual(normalised, {})
        self.assertEqual(len(notes), 2)

    def test_null_evidence_becomes_empty_dict_with_one_note(self):
        normalised, notes = plugin._normalise_evidence(None)
        self.assertEqual(normalised, {})
        self.assertEqual(len(notes), 1)
        self.assertIn("default source evidence", notes[0])

    def test_non_dict_evidence_becomes_empty_dict_with_one_note(self):
        for value in ("text", ["list"], 7, 3.5):
            with self.subTest(value=value):
                normalised, notes = plugin._normalise_evidence(value)
                self.assertEqual(normalised, {})
                self.assertEqual(len(notes), 1)


class HintTests(unittest.TestCase):
    def test_422_hint_names_category_fact_key_source_uri_and_spans(self):
        hint = plugin._hint_for(plugin.MemoryTransportError("refused", status_code=422))
        self.assertIsInstance(hint, str)
        for field in ("category", "fact_key", "evidence.source_uri", "span_start", "span_end"):
            self.assertIn(field, hint)

    def test_invalid_knowledge_links_keeps_its_specific_hint(self):
        self.assertEqual(plugin._hint_for(plugin.InvalidKnowledgeLinks()),
                         plugin.InvalidKnowledgeLinks.hint)

    def test_other_errors_have_no_hint(self):
        for exc in (plugin.MemoryTransportError("server error", status_code=500),
                    plugin.MemoryTransportError("unreachable"), ValueError("unexpected")):
            with self.subTest(exc=type(exc).__name__):
                self.assertIsNone(plugin._hint_for(exc))


class RememberPathTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="evidence-normalise-")
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name).resolve()
        HERMES_HOME["path"] = home

        class FakeClient:
            def __init__(self):
                self.calls = []

            def request(self, method, path, body=None):
                self.calls.append({"method": method, "path": path, "body": body})
                return {"record_id": "synthetic-record", "version": 1}

        self.client = FakeClient()
        self.provider = plugin.EnhancedCogneeProvider()
        self.provider._client = self.client
        self.provider._home = home
        self.provider._session = "synthetic-session"
        self.provider._primary = True
        self.provider._human_turn = True
        self.provider._capture_policy = "selected"

    def _remember(self, evidence):
        return json.loads(self.provider.handle_tool_call("enhanced_remember", {
            "content": "Invented summary for a synthetic regression test.",
            "category": "summary",
            "idempotency_key": "synthetic-idempotency-key",
            "evidence": evidence,
        }))

    def test_remember_with_null_evidence_sends_the_default_evidence_and_reports_the_note(self):
        result = self._remember(None)
        self.assertEqual(len(self.client.calls), 1)
        call = self.client.calls[0]
        self.assertEqual((call["method"], call["path"]), ("POST", "/v1/memories"))
        self.assertEqual(call["body"]["evidence"],
                         {"kind": "summary", "source_id": "synthetic-session"})
        self.assertEqual(call["body"]["metadata"]["session_id"], "synthetic-session")
        self.assertEqual(len(result["normalised_evidence"]), 1)
        self.assertIn("default source evidence", result["normalised_evidence"][0])

    def test_remember_drops_an_invalid_source_uri_before_the_request_is_sent(self):
        result = self._remember({"kind": "fact", "source_uri": "plain text",
                                 "span_start": 0, "span_end": 5})
        evidence = self.client.calls[0]["body"]["evidence"]
        self.assertNotIn("source_uri", evidence)
        self.assertEqual((evidence["span_start"], evidence["span_end"]), (0, 5))
        self.assertEqual(len(result["normalised_evidence"]), 1)


if __name__ == "__main__":
    unittest.main()
