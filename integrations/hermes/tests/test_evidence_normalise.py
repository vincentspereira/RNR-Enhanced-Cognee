"""Regression tests for enhanced_cognee evidence normalisation; synthetic data only.

The plugin is loaded from its file path with importlib.util. The host modules it
imports (agent.memory_provider, agent.secret_scope, hermes_constants) are replaced
by stubs in sys.modules, so no Hermes install, profile or network is touched.

Rules R1 to R8 and the accepted shapes come from the service validator
(src/memory_contracts.py) and the 20 live requests of 2026-11-28 recorded in
Hermes-Bot-Fleet/verification/fleet-health-check-2026-11-28/plugin-fix/.
"""
import importlib.util
import io
import itertools
import json
import random
import re
import sys
import tempfile
import types
import unittest
import uuid
from pathlib import Path
from urllib.error import HTTPError

PACKAGE = "enhanced_cognee_plugin_under_test"
PLUGIN_DIR = Path(__file__).resolve().parents[1] / "enhanced_cognee"
REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACTS = REPO_ROOT / "src" / "memory_contracts.py"
ADMISSION = REPO_ROOT / "src" / "security" / "memory_admission.py"
HERMES_HOME = {"path": Path(tempfile.gettempdir()) / "synthetic-hermes-home"}
VALID_URI = "https://example.invalid/sources/document-1"
URI_PREFIX = "https://example.invalid/"
ABSENT = object()

try:  # The cross-check needs the service's own pydantic model.
    import pydantic  # noqa: F401
    PYDANTIC_AVAILABLE = True
except Exception:  # pragma: no cover - depends on the interpreter
    PYDANTIC_AVAILABLE = False


def _load_admission_module():
    """Load the service's guard by file path; it imports only json and re."""
    spec = importlib.util.spec_from_file_location("memory_admission_under_test_for_keys", ADMISSION)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


try:  # The parity check needs the service's own guard implementation.
    if not ADMISSION.is_file():
        raise FileNotFoundError(str(ADMISSION))
    ADMISSION_MODULE = _load_admission_module()
    ADMISSION_AVAILABLE = True
except Exception:  # pragma: no cover - depends on the checkout
    ADMISSION_MODULE = None
    ADMISSION_AVAILABLE = False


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

    def test_r7_an_integer_too_large_to_convert_to_float_is_dropped_without_raising(self):
        for value in (10 ** 400, -(10 ** 400)):
            with self.subTest(sign="positive" if value > 0 else "negative"):
                normalised, notes = plugin._normalise_evidence({"kind": "fact", "confidence": value})
                self.assertEqual(normalised, {"kind": "fact"})
                self.assertEqual(notes, ["confidence dropped: give a number from 0 to 1, or none"])

    def test_r7_split_numeric_rule_keeps_integer_bounds_and_drops_bool_inf_and_nan(self):
        for value in (0, 1, 0.5):
            with self.subTest(kept=value):
                normalised, notes = plugin._normalise_evidence({"kind": "fact", "confidence": value})
                self.assertEqual(normalised, {"kind": "fact", "confidence": value})
                self.assertEqual(notes, [])
        for value in (True, float("inf"), float("nan")):
            with self.subTest(dropped=repr(value)):
                normalised, notes = plugin._normalise_evidence({"kind": "fact", "confidence": value})
                self.assertEqual(normalised, {"kind": "fact"})
                self.assertEqual(notes, ["confidence dropped: give a number from 0 to 1, or none"])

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


class ProviderRequestHarness(unittest.TestCase):
    """Provider wired to a recording fake client; synthetic home, no network."""

    class FakeClient:
        def __init__(self):
            self.calls = []

        def request(self, method, path, body=None):
            self.calls.append({"method": method, "path": path, "body": body})
            return {"record_id": "synthetic-record", "version": 1}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="evidence-normalise-")
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name).resolve()
        HERMES_HOME["path"] = home
        self.client = self.FakeClient()
        self.provider = plugin.EnhancedCogneeProvider()
        self.provider._client = self.client
        self.provider._home = home
        self.provider._session = "synthetic-session"
        self.provider._primary = True
        self.provider._human_turn = True
        self.provider._capture_policy = "selected"


class RequestPathTests(ProviderRequestHarness):
    """Exact request bodies for save (POST) and change (PATCH), one test per table row."""

    SAVE_CONTENT = "Invented summary for a synthetic regression test."
    CHANGE_CONTENT = "Invented correction for a synthetic regression test."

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

    def test_save_with_a_huge_integer_confidence_drops_the_field_and_still_sends(self):
        for value in (10 ** 400, -(10 ** 400)):
            with self.subTest(sign="positive" if value > 0 else "negative"):
                self.client.calls.clear()
                result = self._remember({"kind": "fact", "confidence": value})
                call = self._only_call()
                self.assertEqual(call["body"], self._save_body({"kind": "fact"}))
                self.assertNotIn("confidence", call["body"]["evidence"])
                self.assertEqual(result["normalised_evidence"],
                                 ["confidence dropped: give a number from 0 to 1, or none"])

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


class PrivacyGuardKeyPatternTests(unittest.TestCase):
    """The service's four personal-details patterns as applied to caller-written keys."""

    REAL_KEY = "fleet.lesson.idea-mine-wave0b-customerfeedbackanalyst.20261115-20261115"

    def test_real_15_november_key_trips_and_the_clock_time_variant_does_not(self):
        self.assertTrue(plugin._key_trips_guard(self.REAL_KEY))
        self.assertFalse(plugin._key_trips_guard(self.REAL_KEY + "T120000Z"))

    def test_fleet_shapes_and_letter_only_keys_do_not_trip(self):
        for key in ("fleet-hc-2026-11-28-HC797198", "diag-abcdefgh-20261128-1",
                    "rule.probe.abcdefgh.123456", "lettersandhyphensonly"):
            with self.subTest(key=key):
                self.assertFalse(plugin._key_trips_guard(key))

    def test_twelve_digits_do_not_trip_and_thirteen_do(self):
        self.assertFalse(plugin._key_trips_guard("task-123456789012"))
        self.assertTrue(plugin._key_trips_guard("task-1234567890123"))

    def test_phone_shape_and_e_mail_shape_and_keywords_trip(self):
        for key in ("task-2026-1101-1234", "someone@example.invalid", "home address follow-up"):
            with self.subTest(key=key):
                self.assertTrue(plugin._key_trips_guard(key))

    def test_non_string_keys_never_trip(self):
        for value in (None, 5, {"key": "20261115-20261115"}, ["20261115-20261115"]):
            with self.subTest(value=repr(value)):
                self.assertFalse(plugin._key_trips_guard(value))

    def test_two_hundred_replacement_keys_do_not_trip(self):
        for _ in range(200):
            key = "retry-" + uuid.uuid4().hex[:12]
            with self.subTest(key=key):
                self.assertFalse(plugin._key_trips_guard(key))


def _generated_keys(count=240, seed=20261128):
    """Seeded keys built from letters, digits, hyphens, spaces and dots only."""
    rng = random.Random(seed)
    words = ("fleet", "probe", "rule", "diag", "batch", "note", "audit", "sync",
             "hold", "mark", "check", "round")
    separators = ("-", ".", " ")

    def digits(low, high):
        return "".join(rng.choice("0123456789") for _ in range(rng.randint(low, high)))

    keys = [PrivacyGuardKeyPatternTests.REAL_KEY,
            PrivacyGuardKeyPatternTests.REAL_KEY + "T120000Z",
            "fleet-hc-2026-11-28-HC797198", "diag-abcdefgh-20261128-1", "rule.probe.abcdefgh.123456"]
    for _ in range(count):
        parts = []
        for _ in range(rng.randint(2, 5)):
            roll = rng.random()
            if roll < 0.45:
                parts.append(rng.choice(words))
            elif roll < 0.65:
                parts.append(digits(1, 18))
            elif roll < 0.8:
                parts.append("%04d-%02d-%02d" % (rng.randint(2000, 2030), rng.randint(1, 12), rng.randint(1, 28)))
            elif roll < 0.9:
                parts.append("%d-%d-%d" % (rng.randint(1000, 9999), rng.randint(100, 9999), rng.randint(100, 9999)))
            else:
                parts.append("".join(rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(rng.randint(2, 15))))
        keys.append(rng.choice(separators).join(parts))
    return keys


@unittest.skipUnless(ADMISSION_AVAILABLE, "src/security/memory_admission.py is not importable")
class KeyGuardParityTests(unittest.TestCase):
    """The plugin's key check agrees with the service's own guard on generated keys."""

    def test_generated_keys_agree_with_the_service_guard(self):
        keys = _generated_keys()
        self.assertGreaterEqual(len(keys), 200)
        for key in keys:
            with self.subTest(key=key):
                self.assertEqual(plugin._key_trips_guard(key),
                                 ADMISSION_MODULE.contains_private_details(json.dumps([key])))


class RememberKeyGuardTests(ProviderRequestHarness):
    """A key that trips the guard is refused before any request is sent."""

    CONTENT = "Invented summary for a synthetic regression test."

    def _remember(self, **overrides):
        args = {"content": self.CONTENT, "category": "summary",
                "idempotency_key": "synthetic-idempotency-key"}
        args.update(overrides)
        return json.loads(self.provider.handle_tool_call("enhanced_remember", args))

    def test_tripping_idempotency_key_sends_nothing_and_offers_a_replacement(self):
        result = self._remember(idempotency_key=PrivacyGuardKeyPatternTests.REAL_KEY)
        self.assertEqual(self.client.calls, [])
        self.assertIsNone(result["status_code"])
        self.assertFalse(result["clarification_required"])
        self.assertIsNone(result["service_detail"])
        hint = result["validation_hint"]
        self.assertIn("privacy guard", hint)
        self.assertIn("nothing was sent", hint)
        self.assertIn("reuse that replacement key", hint.lower())
        replacement = re.search(r"retry-[0-9a-f]{12}", hint)
        self.assertIsNotNone(replacement, hint)
        self.assertFalse(plugin._key_trips_guard(replacement.group(0)))

    def test_tripping_fact_key_sends_nothing_and_says_it_is_optional(self):
        result = self._remember(fact_key="fact.key.20261115-20261115")
        self.assertEqual(self.client.calls, [])
        self.assertIsNone(result["status_code"])
        hint = result["validation_hint"]
        self.assertIn("fact_key", hint)
        self.assertIn("privacy guard", hint)
        self.assertIn("nothing was sent", hint)
        self.assertIn("optional", hint)

    def test_keys_that_do_not_trip_still_send_the_unchanged_payload(self):
        self._remember(idempotency_key="fleet-hc-2026-11-28-HC797198",
                       fact_key="rule.probe.abcdefgh.123456")
        self.assertEqual(len(self.client.calls), 1)
        body = self.client.calls[0]["body"]
        self.assertEqual(body["idempotency_key"], "fleet-hc-2026-11-28-HC797198")
        self.assertEqual(body["fact_key"], "rule.probe.abcdefgh.123456")


class RefusedKeyErrorTextTests(ProviderRequestHarness):
    """A refused key must not be advertised as retryable: nothing was sent."""

    CONTENT = "Invented summary for a synthetic regression test."

    def _remember(self, **overrides):
        args = {"content": self.CONTENT, "category": "summary",
                "idempotency_key": "synthetic-idempotency-key"}
        args.update(overrides)
        return json.loads(self.provider.handle_tool_call("enhanced_remember", args))

    def _assert_not_sent_text(self, result, field):
        text = result["error"]
        self.assertTrue(text.startswith("Memory request was not sent:"), text)
        self.assertIn(field, text)
        self.assertNotIn("retry the same key", text)
        self.assertIn("privacy guard", text)
        self.assertIn("No success was acknowledged.", text)

    def test_tripping_idempotency_key_error_text_drops_the_retry_advice(self):
        result = self._remember(idempotency_key=PrivacyGuardKeyPatternTests.REAL_KEY)
        self.assertEqual(self.client.calls, [])
        self._assert_not_sent_text(result, "idempotency_key")

    def test_tripping_fact_key_error_text_drops_the_retry_advice(self):
        result = self._remember(fact_key="fact.key.20261115-20261115")
        self.assertEqual(self.client.calls, [])
        self._assert_not_sent_text(result, "fact_key")


class GenericErrorTextTests(ProviderRequestHarness):
    """Every other failure keeps the original generic text, retry advice included."""

    class RefusingClient:
        def request(self, method, path, body=None):
            raise plugin.MemoryTransportError("refused", status_code=422)

    def test_ordinary_transport_failure_keeps_the_generic_text(self):
        self.provider._client = self.RefusingClient()
        result = json.loads(self.provider.handle_tool_call(
            "enhanced_remember", {"content": "Invented summary.", "category": "summary",
                                  "idempotency_key": "synthetic-idempotency-key"}))
        self.assertEqual(result["error"],
                         "Memory request failed or was refused. No success was acknowledged; "
                         "check status and retry the same key.")
        self.assertIn("retry the same key", result["error"])
        self.assertEqual(result["status_code"], 422)
        self.assertFalse(result["clarification_required"])


class ServiceDetailPassThroughTests(ProviderRequestHarness):
    """HTTP 409 keeps the service's own reason and names the privacy guard."""

    DETAIL = "Please clarify a sanitized summary before automatic storage of private details"

    class RefusingClient:
        def __init__(self, detail):
            self.detail = detail
            self.calls = 0

        def request(self, method, path, body=None):
            self.calls += 1
            raise plugin.MemoryTransportError(
                "Memory request refused (HTTP 409); no success was acknowledged",
                clarification_required=True, status_code=409, detail=self.detail)

    def _remember(self, detail):
        self.provider._client = self.RefusingClient(detail)
        return json.loads(self.provider.handle_tool_call(
            "enhanced_remember", {"content": "Invented summary.", "category": "summary",
                                  "idempotency_key": "synthetic-idempotency-key"}))

    def test_409_detail_reaches_the_model_with_a_guard_hint(self):
        result = self._remember(self.DETAIL)
        self.assertTrue(result["clarification_required"])
        self.assertEqual(result["status_code"], 409)
        self.assertEqual(result["service_detail"], self.DETAIL)
        hint = result["validation_hint"]
        self.assertIn("privacy guard", hint)
        self.assertIn("13", hint)
        self.assertIn("do not retry the same request", hint.lower())

    def test_409_without_detail_reports_none_and_does_not_raise(self):
        result = self._remember(None)
        self.assertTrue(result["clarification_required"])
        self.assertEqual(result["status_code"], 409)
        self.assertIsNone(result["service_detail"])


class ClientServiceDetailTests(unittest.TestCase):
    """The transport keeps a bounded 409 detail and drops it for other statuses."""

    def _client_refused_with(self, code, body):
        client = plugin.MemoryClient("http://127.0.0.1:28080", "synthetic-token-value")

        class RefusingOpener:
            def open(self, request, timeout=None):
                raise HTTPError(request.full_url, code, "Refused", {}, io.BytesIO(body))

        client.opener = RefusingOpener()
        return client

    def _refusal(self, code, body):
        client = self._client_refused_with(code, body)
        with self.assertRaises(plugin.MemoryTransportError) as caught:
            client.request("POST", "/v1/memories", {"content": "synthetic"})
        return caught.exception

    def test_http_409_keeps_the_detail_up_to_two_hundred_characters(self):
        detail = "Please clarify " + "x" * 300
        error = self._refusal(409, json.dumps({"clarification_required": True, "detail": detail}).encode())
        self.assertEqual(error.status_code, 409)
        self.assertTrue(error.clarification_required)
        self.assertEqual(error.detail, detail[:200])

    def test_http_409_without_a_string_detail_keeps_none(self):
        for body in ({"clarification_required": True},
                     {"clarification_required": True, "detail": 7},
                     {"clarification_required": True, "detail": None}):
            with self.subTest(body=body):
                self.assertIsNone(self._refusal(409, json.dumps(body).encode()).detail)

    def test_other_status_codes_do_not_keep_the_detail(self):
        error = self._refusal(500, json.dumps({"clarification_required": False, "detail": "internal"}).encode())
        self.assertEqual(error.status_code, 500)
        self.assertIsNone(error.detail)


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
