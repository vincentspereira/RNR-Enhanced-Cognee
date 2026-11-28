"""Regression tests for enhanced_cognee evidence normalisation; synthetic data only.

The plugin is loaded from its file path with importlib.util. The host modules it
imports (agent.memory_provider, agent.secret_scope, hermes_constants) are replaced
by stubs in sys.modules, so no Hermes install, profile or network is touched.

Rules R1 to R8 and the accepted shapes come from the service validator
(src/memory_contracts.py) and the 20 live requests of 2026-11-28 recorded in
Hermes-Bot-Fleet/verification/fleet-health-check-2026-11-28/plugin-fix/.
"""
import importlib.util
import itertools
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

PACKAGE = "enhanced_cognee_plugin_under_test"
PLUGIN_DIR = Path(__file__).resolve().parents[1] / "enhanced_cognee"
REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACTS = REPO_ROOT / "src" / "memory_contracts.py"
HERMES_HOME = {"path": Path(tempfile.gettempdir()) / "synthetic-hermes-home"}
VALID_URI = "https://example.invalid/sources/document-1"
URI_PREFIX = "https://example.invalid/"
ABSENT = object()

try:  # The cross-check needs the service's own pydantic model.
    import pydantic  # noqa: F401
    PYDANTIC_AVAILABLE = True
except Exception:  # pragma: no cover - depends on the interpreter
    PYDANTIC_AVAILABLE = False


def uri_of_length(length):
    """Build a valid http(s) address of exactly `length` characters."""
    assert length >= len(URI_PREFIX)
    return URI_PREFIX + "a" * (length - len(URI_PREFIX))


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


class RuleTests(unittest.TestCase):
    """One test per service rule R1 to R8, with the live-proven values."""

    def assert_dropped(self, evidence, key, notes_expected=1):
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertNotIn(key, normalised)
        self.assertEqual(len(notes), notes_expected, notes)
        self.assertTrue(any(key in note for note in notes), notes)
        return normalised, notes

    def test_r1_kind_outside_the_six_values_is_dropped(self):
        self.assert_dropped({"kind": "note"}, "kind")
        self.assert_dropped({"kind": ""}, "kind")
        self.assert_dropped({"kind": 5}, "kind")
        self.assert_dropped({"kind": None}, "kind")

    def test_r1_every_accepted_kind_passes_through(self):
        for kind in ("unclassified", "fact", "preference", "decision", "inference", "summary"):
            with self.subTest(kind=kind):
                normalised, notes = plugin._normalise_evidence({"kind": kind})
                self.assertEqual(normalised, {"kind": kind})
                self.assertEqual(notes, [])

    def test_r2_source_id_outside_one_to_two_hundred_characters_is_dropped(self):
        self.assert_dropped({"kind": "fact", "source_id": ""}, "source_id")
        self.assert_dropped({"kind": "fact", "source_id": "s" * 201}, "source_id")
        self.assert_dropped({"kind": "fact", "source_id": None}, "source_id")
        self.assert_dropped({"kind": "fact", "source_id": 5}, "source_id")

    def test_r3_source_uri_with_query_fragment_credentials_control_character_or_2024_characters_is_dropped(self):
        for uri in ("https://example.com/page?id=7", "https://example.com/page#section",
                    "https://user@example.com/page", "https://example.com/a\x01b",
                    uri_of_length(2024)):
            with self.subTest(uri=uri[:60]):
                self.assert_dropped({"kind": "fact", "source_uri": uri}, "source_uri")

    def test_r3_present_null_source_uri_is_dropped(self):
        normalised, notes = plugin._normalise_evidence({"kind": "fact", "source_uri": None})
        self.assertEqual(normalised, {"kind": "fact"})
        self.assertEqual(len(notes), 1)
        self.assertIn("source_uri", notes[0])

    def test_r4_source_sha256_must_be_sixty_four_lower_case_hex_characters(self):
        for value in ("abc", "a" * 63, "a" * 65, "A" * 64, "g" * 64, None):
            with self.subTest(value=value):
                self.assert_dropped({"kind": "fact", "source_sha256": value}, "source_sha256")
        kept = "a" * 64
        normalised, notes = plugin._normalise_evidence({"kind": "fact", "source_sha256": kept})
        self.assertEqual(normalised, {"kind": "fact", "source_sha256": kept})
        self.assertEqual(notes, [])

    def test_r5_spans_need_both_ordered_non_negative_int_positions(self):
        cases = (
            ("start only", {"span_start": 3}),
            ("end only", {"span_end": 3}),
            ("negative start", {"source_id": "doc-1", "span_start": -1, "span_end": 5}),
            ("negative end", {"source_id": "doc-1", "span_start": 0, "span_end": -1}),
            ("equal positions", {"source_id": "doc-1", "span_start": 5, "span_end": 5}),
            ("reversed", {"source_id": "doc-1", "span_start": 9, "span_end": 4}),
            ("float start", {"source_id": "doc-1", "span_start": 1.0, "span_end": 5}),
            ("numeric string", {"source_id": "doc-1", "span_start": "1", "span_end": 5}),
            ("boolean start", {"source_id": "doc-1", "span_start": True, "span_end": 5}),
            # start=2 keeps the boolean end distinguishable from an empty range.
            ("boolean end", {"source_id": "doc-1", "span_start": 2, "span_end": False}),
        )
        for label, evidence in cases:
            with self.subTest(label=label):
                normalised, notes = plugin._normalise_evidence(evidence)
                self.assertNotIn("span_start", normalised)
                self.assertNotIn("span_end", normalised)
                self.assertEqual(len(notes), 1, notes)
                self.assertIn("span_start", notes[0])

    def test_r5_ordered_integer_spans_with_a_source_id_are_kept(self):
        evidence = {"kind": "fact", "source_id": "probe-doc", "span_start": 3, "span_end": 9}
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(normalised, evidence)
        self.assertEqual(notes, [])

    def test_r6_spans_without_a_valid_source_id_are_dropped(self):
        for source in ({}, {"source_id": ""}, {"source_id": "s" * 201}, {"source_id": None}):
            with self.subTest(source=source):
                evidence = dict({"kind": "fact", "span_start": 0, "span_end": 5}, **source)
                normalised, notes = plugin._normalise_evidence(evidence)
                self.assertEqual(normalised, {"kind": "fact"})
                self.assertTrue(any("span_start" in note for note in notes), notes)

    def test_r7_confidence_outside_a_number_zero_to_one_is_dropped(self):
        for value in ("high", "0.5", 1.5, -0.1, True, False, float("nan"), float("inf")):
            with self.subTest(value=repr(value)):
                normalised, notes = plugin._normalise_evidence({"kind": "fact", "confidence": value})
                self.assertEqual(normalised, {"kind": "fact"})
                self.assertEqual(len(notes), 1)
                self.assertIn("confidence", notes[0])

    def test_r7_confidence_zero_one_and_fractions_are_kept(self):
        for value in (0, 1, 0.5, 0.0, 1.0):
            with self.subTest(value=value):
                normalised, notes = plugin._normalise_evidence({"kind": "fact", "confidence": value})
                self.assertEqual(normalised, {"kind": "fact", "confidence": value})
                self.assertEqual(notes, [])

    def test_r8_unknown_evidence_keys_are_dropped(self):
        normalised, notes = plugin._normalise_evidence({"kind": "fact", "note": "invented"})
        self.assertEqual(normalised, {"kind": "fact"})
        self.assertEqual(len(notes), 1)
        self.assertIn("note", notes[0])


class PresenceTests(unittest.TestCase):
    def test_null_evidence_stays_null(self):
        self.assertEqual(plugin._normalise_evidence(None), (None, []))

    def test_empty_evidence_object_stays_an_empty_object(self):
        self.assertEqual(plugin._normalise_evidence({}), ({}, []))

    def test_non_dict_evidence_becomes_an_empty_object_with_one_note(self):
        for value in ("text", ["list"], 7, 3.5):
            with self.subTest(value=value):
                normalised, notes = plugin._normalise_evidence(value)
                self.assertEqual(normalised, {})
                self.assertEqual(len(notes), 1)


class AcceptedShapeTests(unittest.TestCase):
    def test_full_valid_object_passes_through_unchanged_without_notes(self):
        evidence = {"kind": "decision", "source_id": "probe-doc", "source_uri": "https://example.com/doc",
                    "source_sha256": "b" * 64, "span_start": 0, "span_end": 4, "confidence": 0.9}
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(normalised, evidence)
        self.assertEqual(notes, [])

    def test_source_uri_length_boundary_keeps_1999_and_2000_and_drops_2001(self):
        for length in (1999, 2000):
            with self.subTest(length=length):
                uri = uri_of_length(length)
                normalised, notes = plugin._normalise_evidence({"source_uri": uri})
                self.assertEqual(normalised, {"source_uri": uri})
                self.assertEqual(notes, [])
        uri = uri_of_length(2001)
        normalised, notes = plugin._normalise_evidence({"source_uri": uri})
        self.assertEqual(normalised, {})
        self.assertEqual(len(notes), 1)

    def test_source_id_of_exactly_two_hundred_characters_is_kept_with_spans(self):
        evidence = {"source_id": "s" * 200, "span_start": 3, "span_end": 9}
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(normalised, evidence)
        self.assertEqual(notes, [])

    def test_spans_are_not_bounded_by_the_source_text(self):
        evidence = {"source_id": "doc-1", "span_start": 10, "span_end": 5000}
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(normalised, evidence)
        self.assertEqual(notes, [])

    def test_source_uri_variants_the_service_accepts_pass_unchanged(self):
        for uri in ("https://example.invalid/caf\u00e9", "https://example.invalid:port/page",
                    "HTTPS://EXAMPLE.INVALID/Path"):
            with self.subTest(uri=uri):
                normalised, notes = plugin._normalise_evidence({"source_uri": uri})
                self.assertEqual(normalised, {"source_uri": uri})
                self.assertEqual(notes, [])

    def test_valid_evidence_returns_a_copy_and_leaves_the_input_dict_unmutated(self):
        evidence = {"kind": "fact", "source_uri": VALID_URI, "source_id": "doc-1",
                    "span_start": 1, "span_end": 3}
        snapshot = json.loads(json.dumps(evidence))
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(evidence, snapshot)
        self.assertEqual(normalised, snapshot)
        self.assertIsNot(normalised, evidence)
        self.assertEqual(notes, [])

    def test_input_dict_is_not_mutated_when_fields_are_dropped(self):
        evidence = {"source_uri": "plain text", "span_start": 3, "note": "invented"}
        snapshot = dict(evidence)
        normalised, notes = plugin._normalise_evidence(evidence)
        self.assertEqual(evidence, snapshot)
        self.assertEqual(normalised, {})
        self.assertEqual(len(notes), 3)


class HintTests(unittest.TestCase):
    def test_422_hint_names_unknown_fields_kind_source_id_query_and_fragment(self):
        hint = plugin._hint_for(plugin.MemoryTransportError("refused", status_code=422))
        self.assertIsInstance(hint, str)
        for token in ("category", "fact_key", "unknown", "kind", "source_id", "evidence.source_uri",
                      "span_start", "span_end", "?", "#"):
            self.assertIn(token, hint)

    def test_invalid_knowledge_links_keeps_its_specific_hint(self):
        self.assertEqual(plugin._hint_for(plugin.InvalidKnowledgeLinks()),
                         plugin.InvalidKnowledgeLinks.hint)

    def test_other_errors_have_no_hint(self):
        for exc in (plugin.MemoryTransportError("server error", status_code=500),
                    plugin.MemoryTransportError("unreachable"), ValueError("unexpected")):
            with self.subTest(exc=type(exc).__name__):
                self.assertIsNone(plugin._hint_for(exc))


class RequestPathTests(unittest.TestCase):
    """Exact request bodies for save (POST) and change (PATCH), one test per table row."""

    SAVE_CONTENT = "Invented summary for a synthetic regression test."
    CHANGE_CONTENT = "Invented correction for a synthetic regression test."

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

    def _remember(self, evidence=ABSENT):
        args = {"content": self.SAVE_CONTENT, "category": "summary",
                "idempotency_key": "synthetic-idempotency-key"}
        if evidence is not ABSENT:
            args["evidence"] = evidence
        return json.loads(self.provider.handle_tool_call("enhanced_remember", args))

    def _correct(self, evidence=ABSENT):
        args = {"record_id": "synthetic-record", "expected_version": 2, "content": self.CHANGE_CONTENT}
        if evidence is not ABSENT:
            args["evidence"] = evidence
        return json.loads(self.provider.handle_tool_call("enhanced_correct", args))

    def _only_call(self):
        self.assertEqual(len(self.client.calls), 1, self.client.calls)
        return self.client.calls[0]

    def _save_body(self, evidence):
        return {"content": self.SAVE_CONTENT, "category": "summary",
                "idempotency_key": "synthetic-idempotency-key", "evidence": evidence,
                "metadata": {"session_id": "synthetic-session",
                             "write_origin": "hermes_selected_tool"}}

    def _change_body(self, evidence=ABSENT):
        body = {"expected_version": 2, "content": self.CHANGE_CONTENT}
        if evidence is not ABSENT:
            body["evidence"] = evidence
        return body

    # Save rows.

    def test_save_without_evidence_sends_the_default_source_evidence(self):
        result = self._remember()
        call = self._only_call()
        self.assertEqual((call["method"], call["path"]), ("POST", "/v1/memories"))
        self.assertEqual(call["body"], self._save_body({"kind": "summary", "source_id": "synthetic-session"}))
        self.assertNotIn("normalised_evidence", result)

    def test_save_with_null_evidence_sends_null_unchanged(self):
        result = self._remember(None)
        call = self._only_call()
        self.assertEqual(call["body"], self._save_body(None))
        self.assertNotIn("normalised_evidence", result)

    def test_save_with_empty_evidence_sends_an_empty_object(self):
        result = self._remember({})
        call = self._only_call()
        self.assertEqual(call["body"], self._save_body({}))
        self.assertNotIn("normalised_evidence", result)

    def test_save_with_an_evidence_object_sends_the_normalised_object(self):
        result = self._remember({"kind": "fact", "source_uri": "https://example.com/page?id=7",
                                 "span_start": 0, "span_end": 5})
        call = self._only_call()
        self.assertEqual(call["body"], self._save_body({"kind": "fact"}))
        self.assertEqual(len(result["normalised_evidence"]), 2)

    # Change rows.

    def test_change_without_evidence_sends_no_evidence_member(self):
        result = self._correct()
        call = self._only_call()
        self.assertEqual((call["method"], call["path"]), ("PATCH", "/v1/memories/synthetic-record"))
        self.assertEqual(call["body"], self._change_body())
        self.assertNotIn("normalised_evidence", result)

    def test_change_with_null_evidence_sends_null_unchanged(self):
        result = self._correct(None)
        call = self._only_call()
        self.assertEqual(call["body"], self._change_body(None))
        self.assertNotIn("normalised_evidence", result)

    def test_change_with_empty_evidence_sends_an_empty_object(self):
        result = self._correct({})
        call = self._only_call()
        self.assertEqual(call["body"], self._change_body({}))
        self.assertNotIn("normalised_evidence", result)

    def test_change_with_an_evidence_object_sends_the_normalised_object(self):
        result = self._correct({"kind": "note", "source_uri": "https://example.com/page#section"})
        call = self._only_call()
        self.assertEqual(call["body"], self._change_body({}))
        self.assertEqual(len(result["normalised_evidence"]), 2)


def _generated_cases():
    """At least 300 evidence objects mixing valid and invalid values and key presence."""
    pools = {
        "kind": [("fact", True), ("unclassified", True), ("note", False), ("", False), (None, False)],
        "source_id": [("doc-1", True), ("s" * 200, True), ("", False), ("s" * 201, False), (None, False)],
        "source_uri": [(VALID_URI, True), (uri_of_length(2000), True),
                       ("https://example.invalid/page?id=7", False),
                       ("https://example.invalid/page#section", False),
                       ("https://user@example.invalid/page", False),
                       ("https://example.invalid/a\x01b", False),
                       (uri_of_length(2024), False), (None, False)],
        "source_sha256": [("a" * 64, True), ("0" * 64, True), ("abc", False),
                          ("A" * 64, False), (None, False)],
        "confidence": [(0.5, True), (0, True), (1, True), (1.5, False), ("high", False),
                       (True, False), (float("nan"), False), (float("inf"), False)],
    }
    keys = list(pools)
    cases = []
    for index, combo in enumerate(itertools.product(*(pools[key] for key in keys))):
        if index % 17:
            continue
        mask = (index % 31) + 1  # 1..31, so at least one key is present and presence varies
        evidence = {key: combo[position][0] for position, key in enumerate(keys) if (mask >> position) & 1}
        fully_valid = all(combo[position][1] for position, key in enumerate(keys) if (mask >> position) & 1)
        cases.append((evidence, fully_valid))
        if len(cases) == 320:
            break
    for source_id, source_ok in ((None, False), ("", False), ("doc-1", True)):
        for start, start_ok in ((0, True), (3, True), (-1, False), (True, False), (1.0, False), (None, False)):
            for end, end_ok in ((5, True), (0, False), (False, False), (5, False), (None, False)):
                evidence = {"kind": "fact"}
                if source_id is not None:
                    evidence["source_id"] = source_id
                evidence["span_start"] = start
                evidence["span_end"] = end
                fully_valid = source_ok and start_ok and end_ok and start < end
                cases.append((evidence, fully_valid))
    return cases


@unittest.skipUnless(PYDANTIC_AVAILABLE, "pydantic is not importable with this interpreter")
class ServiceValidatorCrossCheckTests(unittest.TestCase):
    """Every normalised object must satisfy the service's own MemoryEvidence model."""

    @classmethod
    def setUpClass(cls):
        if not CONTRACTS.is_file():
            raise unittest.SkipTest("src/memory_contracts.py is not present")
        spec = importlib.util.spec_from_file_location("memory_contracts_under_test_for_evidence", CONTRACTS)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(spec.name, None)
        cls.MemoryEvidence = module.MemoryEvidence

    def test_generated_objects_normalise_to_objects_the_service_accepts(self):
        generated = _generated_cases()
        self.assertGreaterEqual(len(generated), 300)
        for number, (evidence, fully_valid) in enumerate(generated):
            with self.subTest(case=number, evidence=repr(evidence)[:120]):
                snapshot = dict(evidence)
                normalised, notes = plugin._normalise_evidence(evidence)
                self.MemoryEvidence.model_validate(normalised)
                self.assertEqual(evidence, snapshot)
                self.assertIsInstance(notes, list)
                self.assertLessEqual(set(normalised), set(evidence))
                if fully_valid:
                    self.assertEqual(normalised, evidence)


if __name__ == "__main__":
    unittest.main()
