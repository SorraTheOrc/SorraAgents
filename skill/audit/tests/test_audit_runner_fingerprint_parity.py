
# <!-- REFACTOR-SA-0MXPNUOEC002Q32V
# smell: bug_risk
# severity: medium
# description: `subprocess.run` without explicit `check` argument
# -->

# <!-- REFACTOR-SA-0MX2E03FM009GJPR
# smell: unknown
# severity: medium
# description: `subprocess.run` without explicit `check` argument
# -->
"""Cross-repo byte parity: the SorraAgents schema-3 digest vs ContextHub's
TypeScript ``computeContentFingerprint`` (SA-0MX1UR45P0052NAN, parent
SA-0MX1TWA02003XA6F).

ContextHub re-implements the content-fingerprint digest in
``src/audit-fingerprint.ts`` and its own parity test fails on schema skew. On
the SorraAgents side the tests so far only pin our own bytes — nothing proved
the two implementations agree for one shared payload. This module closes that
gap executably:

* the shared non-ASCII fixture (``fixtures/audit-fingerprint-schema3.json``,
  delivered by SA-0MX1UQJQ1007PEST) is hashed by **both** implementations for
  the same payload;
* the two digests are asserted **equal**, and a **deliberately perturbed**
  fixture is asserted to diverge — so the comparison can never pass vacuously;
* the ContextHub *probe contract* is asserted: the declared-schema set is
  serialisable from ``python3 -c`` and ``_compute_content_fingerprint`` still
  accepts ``work_item=`` plus the new ``acceptance_criteria=``;
* a **known-answer** case pins the fixture's recorded bytes: ContextHub's
  ``canonicalJson`` serialises the fixture-exact payload to the recorded
  ``expected_canonical_json`` (catching a JS-side ``ensure_ascii`` / separator
  drift); a companion pins ContextHub's shipped **legacy** (v2)
  ``computeContentFingerprint`` with an explicit ``schema: 2`` — its shipped
  default schema advanced to 3 when ``WL-0MWXJH6GF004A7KF`` landed, so an
  unpinned call would silently start comparing schema 3;
* a second **known-answer** pins ContextHub's **shipped default** entry point:
  ``computeContentFingerprint`` called with the fixture payload (ordered AC
  rows) and **no** ``schema`` argument must equal the Python schema-3 digest
  and the fixture's ``expected_sha256``, and the advertised default-schema
  constant must be 3 — with a perturbed-row companion so it cannot pass
  vacuously. A future default bump turns this test red instead of silently
  comparing a different formula.

Skip-vs-fail discipline (the distinction the work item demands)
---------------------------------------------------------------
Node 22 cannot ``import`` a ``.ts`` file (``ERR_NO_TYPESCRIPT``) and the live
comparison needs one of ContextHub's own execution surfaces: the compiled
``dist/audit-fingerprint.js`` (run with ``node``) or the TypeScript source
(run with the repo's ``tsx``). The test **skips only** when the ContextHub
repository, a compiled build/``tsx``, or ``node`` is genuinely unavailable —
and the skip reason names the missing surface. Whenever the implementation
*is* reachable it is exercised: a digest **mismatch fails loudly** (a plain
assertion, never a skip), and a ContextHub payload change surfaces as a red
assertion naming the expected bytes. Verifying the failure path never needs
ContextHub at all: the perturbed-fixture comparison runs purely in-process
over the Python implementation, so the guard is not vacuously skipped on a CI
image without the sibling repo.

Reconciling a ContextHub payload change
---------------------------------------
ContextHub's schema-3 landing (``WL-0MWXJH6GF004A7KF``) is **in** — its shipped
default schema is 3 and the accepted set is ``[2, 3]``. The two pins are
separate: the legacy known-answer pins ``schema: 2`` explicitly, and the
shipped-default known-answer pins the default entry point. When a future
default bump arrives (or the two repos disagree on the digest, or the key set
or key order changes), follow the procedure in
``docs/dev/audit-skill-reference.md`` § *Cross-repo byte parity* (linked from
this docstring's module): confirm which file owns the payload contract
(``skill/audit/tests/fixtures/audit-fingerprint-schema3.json`` for the shared
shape, ``skill/audit/scripts/audit_runner.py::_compute_content_fingerprint``
for the Python bytes, ContextHub
``src/audit-fingerprint.ts::computeContentFingerprint`` for the TypeScript
bytes), reconcile the key set/order on both sides, then re-record
``expected_canonical_json`` and ``expected_sha256`` in the fixture and re-run
this test. The fixture bytes are the durable contract; a future default bump
must also update the shipped-default known-answer (the default-schema constant
assertion and the recorded bytes) — until then that test is red by design, the
intended signal that ContextHub's default moved.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.wl_helpers import (
    AUDIT_CONTENT_FINGERPRINT_LATEST_SCHEMA,
    canonical_json,
    discover_context_hub,
    load_schema3_fixture,
    schema3_payload,
)

FIXTURE = load_schema3_fixture()
SCHEMA3 = AUDIT_CONTENT_FINGERPRINT_LATEST_SCHEMA


# ---------------------------------------------------------------------------
# Shared helpers — build the exact payload both sides must hash
# ---------------------------------------------------------------------------


def _python_payload3(fixture: dict) -> dict:
    """The fixture-exact schema-3 payload the Python implementation hashes.

    Uses the independent reference builder (``schema3_payload``) rather than
    the production code, so this is a *third* witness of the payload shape on
    top of the two implementations under comparison.
    """
    return schema3_payload(fixture)


def _digest(payload: dict) -> str:
    return hashlib.sha256(
        canonical_json(payload).encode("utf-8")
    ).hexdigest()


def _perturbed_fixture() -> dict:
    """Deep copy of the fixture with the non-ASCII criterion text changed.

    Perturbing the *text* (not order or metadata) guarantees the schema-3
    digest moves under both implementations, so a forced comparison must fail.
    """
    clone = json.loads(json.dumps(FIXTURE, ensure_ascii=False))
    clone["acceptance_criteria"][0]["text"] += " (perturbed ✔)"
    return clone


def _python_schema3_digest(fixture: dict) -> str | None:
    """The PRODUCTION Python schema-3 digest over the fixture (via the real
    ``_compute_content_fingerprint``), so the comparison is against shipped
    code, not the reference builder."""
    return audit_runner._compute_content_fingerprint(
        None,
        "SA-parity-fixture",
        work_item={
            "title": fixture.get("title") or "",
            "description": fixture.get("description") or "",
        },
        acceptance_criteria=fixture.get("acceptance_criteria") or [],
    )


# ---------------------------------------------------------------------------
# ContextHub execution — dist build (node) or TypeScript source (tsx)
# ---------------------------------------------------------------------------

# Driver that imports ContextHub's own primitives. ``%s`` is the import
# specifier (a ``file://`` URL). It hashes the fixture-exact schema-3 payload
# and, as a bonus known-answer, runs ContextHub's `computeContentFingerprint`
# with an explicit `schema: 2` pin (the legacy v2 formula).
_MODULE_DRIVER = """
import { sha256Hex, canonicalJson, computeContentFingerprint } from '%s';
const fixture = JSON.parse(process.argv[2]);
const row = r => ({ id: r.id, position: r.position, text: r.text, status: r.status });
const payload3 = {
  schema: 3,
  title_hash: sha256Hex(fixture.title || ''),
  description_hash: sha256Hex(fixture.description || ''),
  acceptance_criteria: (fixture.acceptance_criteria || []).map(row),
};
const canonical3 = canonicalJson(payload3);
// Pin schema 2 explicitly: ContextHub's shipped default schema advanced to 3
// when WL-0MWXJH6GF004A7KF landed, but this known-answer compares the legacy
// (v2) payload — an unpinned call would silently start comparing schema 3.
const schema2 = computeContentFingerprint({
  title: fixture.title || '',
  description: fixture.description || '',
  schema: 2,
});
console.log(JSON.stringify({ canonical3, schema3: sha256Hex(canonical3), schema2 }));
"""

# Driver that canonicalises a caller-supplied payload — the pure known-answer
# probe of ContextHub's canonicalJson/sha256Hex for the recorded bytes.
_KNOWN_ANSWER_DRIVER = """
import { sha256Hex, canonicalJson } from '%s';
const entry = JSON.parse(process.argv[2]);
const canonical = canonicalJson(entry.payload);
console.log(JSON.stringify({ canonical, digest: sha256Hex(canonical) }));
"""

# Driver that exercises ContextHub's **shipped default** entry point —
# ``computeContentFingerprint`` with **no** ``schema`` argument — over the
# fixture payload including its ordered AC rows (SA-0MX3WIRCL006KIN1), plus a
# perturbed-row companion so the default pin cannot pass vacuously. Also
# reports the advertised default-schema constant and accepted set.
_SHIPPED_DEFAULT_DRIVER = """
import {
  computeContentFingerprint,
  AUDIT_CONTENT_FINGERPRINT_SCHEMA,
  AUDIT_CONTENT_FINGERPRINT_SCHEMAS,
} from '%s';
const fixture = JSON.parse(process.argv[2]);
const rows = (fixture.acceptance_criteria || []).map(r => ({ id: r.id, position: r.position, text: r.text, status: r.status }));
const base = { title: fixture.title || '', description: fixture.description || '' };
const shippedDefault = computeContentFingerprint({ ...base, acceptanceCriteria: rows });
const perturbedRows = rows.map((r, i) => (i === 0 ? { ...r, status: r.status + '-perturbed' } : r));
const perturbedDefault = computeContentFingerprint({ ...base, acceptanceCriteria: perturbedRows });
console.log(JSON.stringify({
  defaultSchema: AUDIT_CONTENT_FINGERPRINT_SCHEMA,
  schemas: Array.from(AUDIT_CONTENT_FINGERPRINT_SCHEMAS),
  shippedDefault,
  perturbedDefault,
}));
"""


def _file_url(path: Path) -> str:
    return path.resolve().as_uri()


def _node_available() -> str | None:
    return shutil.which("node")


class _Impl:
    """A reachable ContextHub execution surface: a runner binary + a module
    specifier + a human-readable kind label."""

    def __init__(self, kind: str, binary: str, module: Path):
        self.kind = kind
        self.binary = binary
        self.module = module

    def label(self) -> str:
        return f"{self.kind} ({self.module})"


def _reachable_impls(availability) -> list[_Impl]:
    """Every ContextHub surface this host can actually run, in preference
    order: the compiled dist build via ``node``, then the TypeScript source
    via the repo's ``tsx``."""
    node = _node_available()
    impls: list[_Impl] = []
    if node and availability.compiled_fingerprint:
        impls.append(
            _Impl("compiled dist", node, availability.compiled_fingerprint)
        )
    if availability.tsx:
        impls.append(_Impl("typescript source", str(availability.tsx),
                           availability.repo_root / "src"
                           / "audit-fingerprint.ts"))
    return [impl for impl in impls if impl.module.is_file()]


def _run_driver(impl: _Impl, driver_src: str, argv_payload: str) -> dict:
    """Execute a driver through *impl*, returning its parsed JSON stdout.

    Writes the driver beside a temp file so ``node``/``tsx`` can resolve the
    import specifier; a non-zero exit or unparsable output is surfaced as a
    hard ``AssertionError`` (a reachable implementation that fails to run is a
    real failure, not a skip)."""
    with tempfile.TemporaryDirectory() as tmp:
        driver = Path(tmp) / "driver.mjs"
        driver.write_text(
            driver_src % _file_url(impl.module), encoding="utf-8"
        )
        proc = subprocess.run(
            [impl.binary, str(driver), argv_payload],
            capture_output=True,
            text=True,
            timeout=120,
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"ContextHub {impl.label()} failed to run the fingerprint driver "
            f"(exit {proc.returncode}):\n{proc.stderr.strip()}"
        )
    try:
        return json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:  # pragma: no cover - defensive
        raise AssertionError(
            f"ContextHub {impl.label()} produced unparsable output: "
            f"{proc.stdout!r} ({exc})"
        )


def _ts_schema3_digest(impl: _Impl, fixture: dict) -> str:
    result = _run_driver(
        impl, _MODULE_DRIVER, json.dumps(fixture, ensure_ascii=False)
    )
    return result["schema3"]


def _require_impl(availability) -> _Impl:
    """Return a runnable ContextHub surface, or skip naming exactly what is
    missing (the *only* legitimate skip in this module)."""
    impls = _reachable_impls(availability)
    if impls:
        return impls[0]
    if availability.repo_root is None:
        pytest.skip(
            "ContextHub implementation unavailable — repository not found "
            f"({availability.reason}); cannot run the cross-repo comparison"
        )
    vitest_note = (
        "vitest separately present"
        if availability.vitest
        else "vitest absent"
    )
    pytest.skip(
        "ContextHub implementation unavailable — no runnable surface: "
        f"compiled_fingerprint={availability.compiled_fingerprint}, "
        f"tsx={availability.tsx}, node={_node_available()!r} ({vitest_note}). "
        "The parity driver executes one script and derives its stdout; it "
        "cannot drive a vitest test-runner-only install without writing into "
        "the ContextHub repository. Build ContextHub (dist) or provide tsx/"
        "node to run the comparison."
    )


# ===========================================================================
# AC1 — parity for the shared non-ASCII fixture, failing loudly on mismatch
# ===========================================================================


class TestCrossRepoParity:
    def test_python_digest_reproduces_the_recorded_fixture_bytes(self):
        """The shipping Python code hashes the fixture to its recorded digest
        (a baseline that never needs ContextHub, so it runs everywhere)."""
        assert _python_schema3_digest(FIXTURE) == FIXTURE["expected_sha256"]

    def test_sorraagents_digest_equals_contexthub_digest(
        self, context_hub_availability
    ):
        """The core AC: both implementations hash the same shared fixture to
        the SAME schema-3 digest. A mismatch fails loudly, naming both
        digests and the expected bytes."""
        impl = _require_impl(context_hub_availability)
        python_digest = _python_schema3_digest(FIXTURE)
        contexthub_digest = _ts_schema3_digest(impl, FIXTURE)

        assert contexthub_digest == python_digest, (
            "SorraAgents and ContextHub disagree on the schema-3 digest for "
            "the shared fixture.\n"
            f"  SorraAgents (python): {python_digest}\n"
            f"  ContextHub ({impl.label()}): {contexthub_digest}\n"
            f"  recorded expected bytes: {FIXTURE['expected_sha256']}\n"
            "Reconcile the payload contract per docs/dev/audit-skill-reference.md "
            "§ 'Cross-repo byte parity'."
        )
        # And both equal the recorded contract bytes.
        assert contexthub_digest == FIXTURE["expected_sha256"]

    def test_non_ascii_criterion_text_is_load_bearing(
        self, context_hub_availability
    ):
        """The fixture carries ``café``/``über``/``✅``; the parity digest
        therefore exercises ``ensure_ascii`` escaping on both sides. A
        non-ASCII-blind comparison would not (proves the fixture is the right
        one)."""
        impl = _require_impl(context_hub_availability)
        text = " ".join(
            row["text"] for row in FIXTURE["acceptance_criteria"]
        )
        assert "é" in text and "ü" in text and "✅" in text
        # Unescaped serialisation differs from the recorded bytes, so the
        # parity would break if either side dropped ensure_ascii.
        unescaped = json.dumps(
            _python_payload3(FIXTURE), sort_keys=True, ensure_ascii=False
        )
        assert unescaped != FIXTURE["expected_canonical_json"]
        # Both implementations still agree on the escaped form.
        assert (
            _ts_schema3_digest(impl, FIXTURE)
            == _python_schema3_digest(FIXTURE)
        )


# ===========================================================================
# AC2 — a perturbed fixture MUST diverge (the comparison cannot pass vacuously)
# ===========================================================================


class TestPerturbedFixtureDiverges:
    def test_perturbed_payload_changes_the_python_digest(self):
        """In-process, no ContextHub: changing a criterion's text moves the
        digest away from the recorded bytes — so a forced mismatch is real."""
        perturbed = _perturbed_fixture()
        assert _python_schema3_digest(perturbed) != FIXTURE["expected_sha256"]

    def test_perturbed_reference_digest_differs_from_recorded(self):
        """The reference builder agrees: the perturbation is digest-visible."""
        perturbed = _perturbed_fixture()
        assert _digest(_python_payload3(perturbed)) != FIXTURE["expected_sha256"]
        assert _digest(_python_payload3(perturbed)) != _digest(
            _python_payload3(FIXTURE)
        )

    def test_perturbed_fixture_is_asserted_to_mismatch_both_ways(
        self, context_hub_availability
    ):
        """The loud failure path, exercised live: comparing the perturbed
        payload against the *recorded* bytes must FAIL for both the Python and
        the ContextHub implementation — proving neither comparison can pass
        vacuously."""
        impl = _require_impl(context_hub_availability)
        perturbed = _perturbed_fixture()

        python_perturbed = _python_schema3_digest(perturbed)
        contexthub_perturbed = _ts_schema3_digest(impl, perturbed)

        # Sanity: both still agree with each other on the perturbed payload…
        assert contexthub_perturbed == python_perturbed
        # …but the forced comparison against the unperturbed recorded bytes
        # must fail, loudly, on both sides.
        with pytest.raises(AssertionError):
            assert python_perturbed == FIXTURE["expected_sha256"], (
                "perturbed python digest silently matched the recorded bytes"
            )
        with pytest.raises(AssertionError):
            assert contexthub_perturbed == FIXTURE["expected_sha256"], (
                "perturbed ContextHub digest silently matched the recorded bytes"
            )


# ===========================================================================
# AC3 — the probe contract ContextHub consumes
# ===========================================================================


def _installed_probe() -> dict:
    """Run the same inline probe ContextHub's ``audit-fingerprint-installed.ts``
    uses, against the real scripts dir, and return its JSON."""
    scripts_dir = Path(audit_runner.__file__).resolve().parent
    probe = (
        "import inspect, json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import audit_runner as ar\n"
        "fn = getattr(ar, '_compute_content_fingerprint', None)\n"
        "print(json.dumps({\n"
        "    'schema': getattr(ar, '_AUDIT_CONTENT_FINGERPRINT_SCHEMA', None),\n"
        "    'schemas': sorted(getattr("
        "ar, '_AUDIT_CONTENT_FINGERPRINT_SCHEMAS', [])),\n"
        "    'params': list(inspect.signature(fn).parameters) if fn else [],\n"
        "    'available': fn is not None,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(scripts_dir)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"python3 -c probe failed (exit {proc.returncode}): {proc.stderr}"
    )
    return json.loads(proc.stdout.strip())


class TestProbeContract:
    def test_declared_schema_set_is_serialisable_from_python3_c(self):
        """``python3 -c`` (ContextHub's probe mechanism) reads the accepted
        set as a JSON list — the shape its probe consumes."""
        result = _installed_probe()
        assert result["available"] is True
        assert result["schemas"] == [2, 3]
        assert result["schema"] == SCHEMA3

    def test_declared_set_is_json_serialisable_in_process(self):
        serialised = json.loads(
            json.dumps(sorted(audit_runner._AUDIT_CONTENT_FINGERPRINT_SCHEMAS))
        )
        assert serialised == [2, 3]

    def test_fingerprint_accepts_work_item_and_acceptance_criteria(self):
        """The probe contract: the signature still accepts ``work_item=``
        (ContextHub checks this) plus the new ``acceptance_criteria=``."""
        params = list(
            inspect.signature(
                audit_runner._compute_content_fingerprint
            ).parameters
        )
        assert "work_item" in params
        assert "acceptance_criteria" in params

    def test_probe_reports_the_same_params_as_inspect(self):
        probe_params = _installed_probe()["params"]
        assert probe_params == list(
            inspect.signature(
                audit_runner._compute_content_fingerprint
            ).parameters
        )
        assert "work_item" in probe_params
        assert "acceptance_criteria" in probe_params


# ===========================================================================
# Known-answer: ContextHub's canonicalJson reproduces the recorded bytes
# ===========================================================================


class TestKnownAnswer:
    def test_contexthub_canonicalises_the_recorded_payload_bytes(
        self, context_hub_availability
    ):
        """Feed the fixture-exact payload to ContextHub's ``canonicalJson``:
        its escaping/separators must reproduce the recorded bytes, so a
        JS-side ``ensure_ascii``/separator drift fails here rather than being
        masked by agreement on a malformed payload."""
        impl = _require_impl(context_hub_availability)
        payload = _python_payload3(FIXTURE)
        result = _run_driver(
            impl,
            _KNOWN_ANSWER_DRIVER,
            json.dumps(
                {"payload": payload}, sort_keys=True, ensure_ascii=False
            ),
        )
        assert result["canonical"] == FIXTURE["expected_canonical_json"]
        assert result["digest"] == FIXTURE["expected_sha256"]

    def test_shipped_schema2_function_matches_python_schema2(
        self, context_hub_availability
    ):
        """ContextHub's shipped ``computeContentFingerprint`` (schema 2) and
        the Python schema-2 formula agree for the fixture's title/description
        — a live check of the function ContextHub actually ships today."""
        impl = _require_impl(context_hub_availability)
        result = _run_driver(
            impl, _MODULE_DRIVER, json.dumps(FIXTURE, ensure_ascii=False)
        )
        python_schema2 = audit_runner._compute_content_fingerprint(
            None,
            "SA-parity-fixture",
            work_item={
                "title": FIXTURE["title"],
                "description": FIXTURE["description"],
            },
            schema=2,
        )
        assert result["schema2"] == python_schema2


# ===========================================================================
# Known-answer: ContextHub's SHIPPED DEFAULT entry point (SA-0MX3WIRCL006KIN1)
# ===========================================================================


class TestShippedDefaultKnownAnswer:
    """Pin ContextHub's *shipped default* fingerprint formula.

    ContextHub's shipped default schema advanced from 2 to 3 when
    ``WL-0MWXJH6GF004A7KF`` landed. The legacy known-answer above pins
    ``schema: 2`` explicitly; these tests pin the **default** entry point —
    ``computeContentFingerprint`` called with no ``schema`` argument — so a
    future default bump (e.g. to 4) turns this test red, naming both digests,
    instead of silently comparing a different formula."""

    def test_shipped_default_entry_point_matches_python_schema3(
        self, context_hub_availability
    ):
        """The shipped default entry point over the fixture payload (ordered
        AC rows, no ``schema`` argument) must equal the Python schema-3
        digest and the fixture's recorded ``expected_sha256``, and the
        advertised default-schema constant must be 3."""
        impl = _require_impl(context_hub_availability)
        result = _run_driver(
            impl, _SHIPPED_DEFAULT_DRIVER,
            json.dumps(FIXTURE, ensure_ascii=False),
        )
        assert result["defaultSchema"] == 3, (
            "ContextHub's advertised default fingerprint schema is no longer "
            f"3 (got {result['defaultSchema']!r}, accepted set "
            f"{result['schemas']!r}). A default bump is an intended signal: "
            "re-record the fixture and update the default pin per "
            "docs/dev/audit-skill-reference.md § 'Cross-repo byte parity'."
        )
        assert result["schemas"] == [2, 3]
        python_digest = _python_schema3_digest(FIXTURE)
        assert result["shippedDefault"] == python_digest, (
            "ContextHub's shipped default computeContentFingerprint disagrees "
            "with the Python schema-3 digest for the shared fixture.\n"
            f"  ContextHub ({impl.label()}): {result['shippedDefault']}\n"
            f"  SorraAgents (python): {python_digest}\n"
            f"  recorded expected bytes: {FIXTURE['expected_sha256']}\n"
            "Reconcile per docs/dev/audit-skill-reference.md § 'Cross-repo "
            "byte parity'."
        )
        # And both equal the recorded contract bytes.
        assert result["shippedDefault"] == FIXTURE["expected_sha256"]

    def test_shipped_default_known_answer_is_non_vacuous(
        self, context_hub_availability
    ):
        """The default pin is proven non-vacuous: perturbing a criterion's
        ``status`` — a field schema 3 hashes — moves the default entry
        point's digest away from the recorded bytes, so the equality above
        cannot pass vacuously."""
        impl = _require_impl(context_hub_availability)
        result = _run_driver(
            impl, _SHIPPED_DEFAULT_DRIVER,
            json.dumps(FIXTURE, ensure_ascii=False),
        )
        # The perturbed row (status suffixed) diverges from the fixture-exact
        # default digest under ContextHub's own default entry point.
        assert result["perturbedDefault"] != result["shippedDefault"], (
            "perturbing an AC row's status did not move the shipped default "
            "digest — the default known-answer would pass vacuously"
        )
        # The in-process Python side agrees the same perturbation is
        # digest-visible, so the divergence is not a JS-side quirk.
        perturbed = _perturbed_fixture()
        assert _python_schema3_digest(perturbed) != FIXTURE["expected_sha256"]


# ===========================================================================
# Reachability & skip discipline (the "skip only when unavailable" rule)
# ===========================================================================


class TestReachabilityAndSkipDiscipline:
    def test_absent_implementation_is_a_skip_naming_the_missing_surface(
        self, tmp_path
    ):
        """An empty repository reports unavailable; ``_require_impl`` then
        raises ``Skipped`` with a reason naming what is missing (never a bare
        pass)."""
        availability = discover_context_hub(tmp_path / "missing")
        assert availability.available is False
        with pytest.raises(pytest.skip.Exception) as excinfo:
            _require_impl(availability)
        assert "unavailable" in str(excinfo.value)

    def test_repository_without_tooling_skips_with_actionable_reason(
        self, tmp_path
    ):
        repo = tmp_path / "ContextHub"
        repo.mkdir()
        availability = discover_context_hub(
            repo, environ={"PATH": str(tmp_path / "empty-bin")}
        )
        assert availability.repo_root == repo
        with pytest.raises(pytest.skip.Exception) as excinfo:
            _require_impl(availability)
        reason = str(excinfo.value)
        assert "no runnable surface" in reason
        assert "compiled_fingerprint" in reason

    def test_mismatch_on_a_reachable_impl_fails_not_skips(self, tmp_path):
        """A surface that runs but produces the wrong digest FAILS — it never
        degrades to a skip. Simulated with a fake `node` that echoes a
        canonical JSON whose digest is deliberately wrong."""
        fake = tmp_path / "dist"
        fake.mkdir(parents=True)
        module = fake / "audit-fingerprint.js"
        module.write_text("export const x = 1;\n", encoding="utf-8")

        bogus_bin = tmp_path / "fakebin"
        bogus_bin.mkdir()
        node = bogus_bin / "node"
        # Prints a well-formed result with a deliberately wrong digest.
        node.write_text(
            "#!/bin/sh\n"
            "printf '%s' '{\"canonical3\":\"x\",\"schema3\":\"deadbeef\","
            "\"schema2\":\"nope\"}'\n",
            encoding="utf-8",
        )
        node.chmod(0o755)

        impl = _Impl("fake", str(node), module)
        wrong = _ts_schema3_digest(impl, FIXTURE)
        assert wrong == "deadbeef"
        # The comparison itself would fail loudly (not skip).
        with pytest.raises(AssertionError):
            assert wrong == _python_schema3_digest(FIXTURE)

    def test_reachable_impls_prefers_the_compiled_build(self, tmp_path):
        """Preference order: the compiled dist build runs before tsx."""
        node = _node_available()
        if not node:
            pytest.skip("node not available on this host")

        repo = tmp_path / "ContextHub"
        dist = repo / "dist"
        dist.mkdir(parents=True)
        (dist / "audit-fingerprint.js").write_text("export const x = 1;\n")
        tsx = repo / "node_modules" / ".bin" / "tsx"
        tsx.parent.mkdir(parents=True)
        tsx.write_text("#!/bin/sh\n")
        tsx.chmod(0o755)

        availability = discover_context_hub(
            repo, environ={"PATH": str(tmp_path / "empty-bin")}
        )
        # Both surfaces are present, but the fake src file must exist for tsx
        # to be listed; create it so the ordering assertion is meaningful.
        (repo / "src").mkdir()
        (repo / "src" / "audit-fingerprint.ts").write_text("export {};\n")

        impls = _reachable_impls(availability)
        assert impls, "both surfaces should be reachable"
        assert impls[0].kind == "compiled dist"
