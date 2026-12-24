#!/usr/bin/env python3
"""Local per-model performance log behavior."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ringer import (  # noqa: E402
    AppConfig,
    ArtifactConfig,
    EngineConfig,
    EvalConfig,
    EvalLogger,
    Manifest,
    RingerRunner,
    TaskSpec,
    VerifyResult,
    WorkerResult,
    aggregate_model_log_rows,
    aggregate_model_scoreboard_rows,
    build_models_api_payload,
    default_model_registry_path,
    load_model_identity_registry,
    model_group_identity_key,
    model_log_row_counts_toward_score,
    model_log_row_is_retry,
    read_model_log_rows,
    render_model_table_pair,
    row_identity_fields,
    enrich_model_groups_with_identity,
)

LONG_SPEC = (
    "Create the requested artifact in the current working directory, keep the change scoped, "
    "and make the check command able to explain any failure clearly."
)
GOOD_CHECK = (
    "test -s output.txt && grep -q 'ready' output.txt || "
    "{ echo 'FAIL: output.txt missing or does not contain ready'; exit 1; }"
)


def harness_engine(model_default: str = "openrouter/z-ai/glm-5.2") -> EngineConfig:
    return EngineConfig(
        name="opencode",
        bin="/usr/local/bin/opencode",
        args_template=("run", "-m", "{model}", "--dir", "{taskdir}", "{spec}"),
        full_access_args=(),
        sandbox_args=(),
        token_regex=None,
        model_default=model_default,
    )


class ModelLogTests(unittest.TestCase):
    def config(self, root: Path) -> AppConfig:
        return AppConfig(
            path=None,
            identity_default=None,
            state_dir=root / "state",
            dashboard_port_base=8787,
            hud_port=8700,
            hud_app_path=None,
            allow_full_access=False,
            eval=EvalConfig(backend="jsonl", jsonl_path=root / "eval.jsonl"),
            engines={"opencode": harness_engine()},
            artifact=ArtifactConfig(
                enabled=False,
                out_template=str(root / "live.html"),
                report_template=str(root / "report.html"),
                index_out=root / "index.html",
            ),
        )

    def task_obj(self, **extra: object) -> dict[str, object]:
        task: dict[str, object] = {
            "key": "a",
            "spec": LONG_SPEC,
            "check": GOOD_CHECK,
            "engine": "opencode",
            "expect_files": ["output.txt"],
            "verified": "output exists with expected content",
        }
        task.update(extra)
        return task

    def test_task_spec_parses_and_validates_task_type(self) -> None:
        task = TaskSpec.from_obj(self.task_obj(task_type="  code-feature  "))
        self.assertEqual("code-feature", task.task_type)
        self.assertEqual("", TaskSpec.from_obj(self.task_obj()).task_type)
        with self.assertRaisesRegex(ValueError, "task_type must be a string"):
            TaskSpec.from_obj(self.task_obj(task_type=5))

    def test_eval_row_carries_model_task_type_and_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest = Manifest.from_obj(
                {
                    "run_name": "model-log-test",
                    "workdir": str(root / "work"),
                    "tasks": [self.task_obj(task_type="code-feature")],
                }
            )
            runner = RingerRunner(
                manifest,
                config=self.config(root),
                identity="tester",
                dashboard_enabled=False,
            )
            runtime = runner.runtimes[0]
            runner._log_attempt(
                runtime,
                runtime.task.spec,
                True,
                WorkerResult(returncode=0, timed_out=False, tokens=123),
                VerifyResult(ok=True, check_returncode=0, check_timed_out=False, raw_output_excerpt="ok"),
                "PASS",
                456,
            )
            payload = json.loads((root / "eval.jsonl").read_text(encoding="utf-8"))
            self.assertEqual("openrouter/z-ai/glm-5.2", payload["model"])
            self.assertEqual("code-feature", payload["task_type"])
            self.assertIs(payload["retry"], True)
            self.assertIn("model=openrouter/z-ai/glm-5.2", payload["notes"])
            self.assertIn("task_type=code-feature", payload["notes"])
            self.assertIn("retry=true", payload["notes"])
            self.assertIn("raw_check_output_first_2000_chars:\nok", payload["notes"])

    def test_eval_note_labels_a_timed_out_check_excerpt_as_its_tail(self) -> None:
        # A timed-out check's excerpt holds its last output, so "first" would misstate it.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest = Manifest.from_obj(
                {"run_name": "model-log-timeout", "workdir": str(root / "work"), "tasks": [self.task_obj()]}
            )
            runner = RingerRunner(manifest, config=self.config(root), identity="tester", dashboard_enabled=False)
            runtime = runner.runtimes[0]
            runner._log_attempt(
                runtime,
                runtime.task.spec,
                False,
                WorkerResult(returncode=0, timed_out=False, tokens=None),
                VerifyResult(
                    ok=False,
                    check_returncode=1,
                    check_timed_out=True,
                    raw_output_excerpt="HUNG-HERE\n[ringer.py] check timed out after 60s\n",
                ),
                "TIMEOUT",
                456,
            )
            payload = json.loads((root / "eval.jsonl").read_text(encoding="utf-8"))
            self.assertIn("raw_check_output_last_2000_chars:\nHUNG-HERE", payload["notes"])
            self.assertNotIn("first_2000_chars", payload["notes"])

    def test_postgres_params_exclude_local_model_log_keys(self) -> None:
        class FakeConn:
            def __init__(self) -> None:
                self.params: dict[str, object] | None = None

            def execute(self, _sql: str, params: dict[str, object]) -> None:
                self.params = params

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as temp:
            logger = EvalLogger(
                EvalConfig(backend="jsonl", jsonl_path=Path(temp) / "eval.jsonl")
            )
            fake = FakeConn()
            logger._conn = fake
            row = {
                "run_id": "run",
                "pattern": "ringer-py",
                "task_key": "a",
                "spec": "spec",
                "worker_engine": "opencode",
                "shepherd_model": "gpt",
                "verify_method": "executed-check",
                "verdict": "PASS",
                "duration_ms": 1,
                "worker_tokens": 2,
                "notes": "retry=false",
                "orchestrator": "tester",
                "model": "openrouter/x",
                "task_type": "code-feature",
                "retry": False,
            }
            logger.log_attempt(row)
            self.assertIsNotNone(fake.params)
            assert fake.params is not None
            self.assertNotIn("model", fake.params)
            self.assertNotIn("task_type", fake.params)
            self.assertNotIn("retry", fake.params)
            self.assertEqual(
                {
                    "run_id",
                    "pattern",
                    "task_key",
                    "spec",
                    "worker_engine",
                    "shepherd_model",
                    "verify_method",
                    "verdict",
                    "duration_ms",
                    "worker_tokens",
                    "notes",
                    "orchestrator",
                },
                set(fake.params),
            )

    def test_models_aggregation_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "eval.jsonl"
            rows = [
                {
                    "run_id": "run1",
                    "task_key": "a",
                    "worker_engine": "opencode",
                    "model": "openrouter/x",
                    "task_type": "code-feature",
                    "verdict": "FAIL",
                    "duration_ms": 100,
                    "worker_tokens": 10,
                    "retry": False,
                    "logged_at": "2026-07-01T10:00:00+00:00",
                },
                {
                    "run_id": "run1",
                    "task_key": "a",
                    "worker_engine": "opencode",
                    "model": "openrouter/x",
                    "task_type": "code-feature",
                    "verdict": "PASS",
                    "duration_ms": 200,
                    "worker_tokens": 20,
                    "retry": True,
                    "logged_at": "2026-07-01T10:01:00+00:00",
                },
                {
                    "run_id": "run2",
                    "task_key": "b",
                    "worker_engine": "opencode",
                    "model": "openrouter/x",
                    "task_type": "code-feature",
                    "verdict": "PASS",
                    "duration_ms": 100,
                    "worker_tokens": 30,
                    "logged_at": "2026-07-03T10:00:00+00:00",
                },
                {
                    "run_id": "run3",
                    "task_key": "c",
                    "worker_engine": "codex",
                    "verdict": "FAIL",
                    "duration_ms": 50,
                    "worker_tokens": None,
                    "logged_at": "2026-06-30T10:00:00+00:00",
                },
                {
                    "run_id": "run4",
                    "task_key": "d",
                    "worker_engine": "opencode",
                    "model": "",
                    "task_type": "",
                    "verdict": "PASS",
                    "duration_ms": 80,
                    "worker_tokens": 5,
                    "notes": "retry=true",
                    "logged_at": "2026-07-04T10:00:00+00:00",
                },
            ]
            path.write_text(
                "\n".join(json.dumps(row) for row in rows) + "\nnot json\n",
                encoding="utf-8",
            )

            read_rows, skipped = read_model_log_rows(path, since="2026-07-01")
            self.assertEqual(4, len(read_rows))
            self.assertEqual(1, skipped)
            self.assertTrue(model_log_row_is_retry(read_rows[-1]))

            groups = aggregate_model_log_rows(read_rows)
            by_key = {(group["model"], group["task_type"]): group for group in groups}
            code = by_key[("openrouter/x", "code-feature")]
            self.assertEqual(2, code["tasks"])
            self.assertEqual(3, code["attempts"])
            self.assertEqual(2, code["passed"])
            self.assertEqual(0, code["failed"])
            self.assertEqual(1.0, code["pass_rate"])
            self.assertEqual(0.5, code["first_try_pass_rate"])
            self.assertEqual(150, code["median_duration_ms"])
            self.assertEqual(20, code["median_tokens"])
            self.assertEqual("2026-07-03T10:00:00+00:00", code["last_seen"])

            untyped = aggregate_model_log_rows(
                read_rows,
                model="opencode",
                task_type="(untyped)",
            )
            self.assertEqual(1, len(untyped))
            self.assertEqual("opencode", untyped[0]["model"])
            self.assertEqual("(untyped)", untyped[0]["task_type"])
            self.assertEqual(1, untyped[0]["tasks"])

    def test_since_selects_tasks_by_final_attempt_and_keeps_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "eval.jsonl"
            rows = [
                {
                    "run_id": "rescue-run",
                    "task_key": "task-a",
                    "worker_engine": "opencode",
                    "model": "openrouter/rescue",
                    "task_type": "code-feature",
                    "verdict": "FAIL",
                    "duration_ms": 100,
                    "worker_tokens": 10,
                    "retry": False,
                    "logged_at": "2026-07-01T23:59:00+00:00",
                },
                {
                    "run_id": "rescue-run",
                    "task_key": "task-a",
                    "worker_engine": "opencode",
                    "model": "openrouter/rescue",
                    "task_type": "code-feature",
                    "verdict": "PASS",
                    "duration_ms": 200,
                    "worker_tokens": 20,
                    "retry": True,
                    "logged_at": "2026-07-02T00:01:00+00:00",
                },
                {
                    "run_id": "old-run",
                    "task_key": "task-b",
                    "worker_engine": "opencode",
                    "model": "openrouter/rescue",
                    "task_type": "code-feature",
                    "verdict": "PASS",
                    "duration_ms": 300,
                    "worker_tokens": 30,
                    "retry": False,
                    "logged_at": "2026-07-01T20:00:00+00:00",
                },
            ]
            path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

            read_rows, skipped = read_model_log_rows(path, since="2026-07-02")

            self.assertEqual(0, skipped)
            self.assertEqual(["rescue-run", "rescue-run"], [row["run_id"] for row in read_rows])
            groups = aggregate_model_log_rows(read_rows)
            self.assertEqual(1, len(groups))
            group = groups[0]
            self.assertEqual(1, group["tasks"])
            self.assertEqual(2, group["attempts"])
            self.assertEqual(0.0, group["first_try_pass_rate"])
            self.assertEqual(1.0, group["pass_rate"])


class ScoreboardIdentityGroupingTests(unittest.TestCase):
    """Two engine keys that resolve to ONE identity must render as ONE row.

    The live case: the `cline` engine ran the free daily-quota deepseek model
    before the `cline-free` lane was split out. Both resolve to the same
    Model / Lab / Harness / API-Plan, so grouping on the raw engine produced
    two rows identical in every visible column with different numbers - which
    reads as the scoreboard being broken, because nothing on screen explains
    the split.
    """

    REGISTRY = """
[engines.alpha]
harness = "Shared CLI"
access = "Free tier"

[engines.alpha.models."m/one"]
display = "Model One"
lab = "LabCo"

[engines.beta]
harness = "Shared CLI"
access = "Free tier"

[engines.beta.models."m/one"]
display = "Model One"
lab = "LabCo"

[engines.gamma]
harness = "Shared CLI"
access = "Paid plan"

[engines.gamma.models."m/one"]
display = "Model One"
lab = "LabCo"
"""

    def _registry(self):
        tmp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_dir, ignore_errors=True)
        tmp = tmp_dir / "model-identity.toml"
        tmp.write_text(self.REGISTRY, encoding="utf-8")
        return load_model_identity_registry(tmp)

    def _rows(self):
        def row(engine, key, verdict, tokens, when):
            return {
                "worker_engine": engine,
                "model": "m/one",
                "task_type": "ops",
                "run_id": key,
                "task_key": key,
                "verdict": verdict,
                "duration_ms": 60_000,
                "worker_tokens": tokens,
                "logged_at": when,
            }

        return [
            row("alpha", "a1", "PASS", 100, "2026-08-17T10:00:00+00:00"),
            row("beta", "b1", "FAIL", 200, "2026-08-17T11:00:00+00:00"),
            # Same model and harness, DIFFERENT access - must stay its own row.
            row("gamma", "g1", "PASS", 400, "2026-08-17T12:00:00+00:00"),
        ]

    def test_two_engines_one_identity_collapse_to_a_single_row(self) -> None:
        groups = aggregate_model_log_rows(
            self._rows(), task_type="ops", registry=self._registry()
        )
        free = [g for g in groups if g["model"] == "m/one"]
        by_access = {}
        for g in free:
            ident = self._registry().resolve(g["engine"], g["model"])
            by_access.setdefault(ident.access, []).append(g)
        self.assertEqual(
            len(by_access["Free tier"]),
            1,
            "alpha and beta resolve to one identity and must be one row",
        )
        merged = by_access["Free tier"][0]
        self.assertEqual(merged["tasks"], 2, "both runs must be counted, not one")
        self.assertEqual(merged["passed"], 1)
        self.assertEqual(merged["failed"], 1)

    def test_a_differing_access_still_keys_apart(self) -> None:
        # THE CONTROL. Without it this suite would pass just as well if the key
        # collapsed everything to one row, which is the opposite failure and a
        # far worse one - it would hide real spend on a paid route inside a
        # free-tier row.
        groups = aggregate_model_log_rows(
            self._rows(), task_type="ops", registry=self._registry()
        )
        self.assertEqual(len(groups), 2, f"expected free + paid, got {len(groups)}")

    def test_without_a_registry_the_old_split_is_preserved(self) -> None:
        # Backward compatibility is load-bearing: every other caller and test
        # passes no registry and must keep the historical (engine, model) key.
        groups = aggregate_model_log_rows(self._rows(), task_type="ops")
        self.assertEqual(len(groups), 3, "three engines must stay three rows")

    def test_the_scoreboard_rollup_merges_the_same_way(self) -> None:
        # The two aggregators feed different surfaces; fixing one and not the
        # other is how a table and its rollup start disagreeing.
        rollup = aggregate_model_scoreboard_rows(
            self._rows(), registry=self._registry()
        )
        self.assertEqual(len(rollup), 2)
        self.assertEqual(sum(g["tasks"] for g in rollup), 3)


class RealRegistryDefaultsTests(unittest.TestCase):
    """The tests above all use a synthetic registry, which cannot catch a gap
    in the REAL committed one - a slug present in `default_model_key` but
    missing its own `[engines.*.models."..."]` table entry parses fine and
    resolves through the "unregistered" fallback silently, which is exactly
    the shape that shipped once (PR ringer#9, commit ae6642d before the fix):
    the `deepseek/deepseek-v4.1-flash` override under the `cline` engine key
    was missing, so a free-route run logged that way would have been
    attributed to "Cline Pass" instead of "Cline free tier".
    """

    def _real_registry(self):
        return load_model_identity_registry(default_model_registry_path())

    def test_the_real_registry_loads_through_the_real_loader(self) -> None:
        # Not the EMPTY_MODEL_IDENTITY_REGISTRY fallback a missing/unparsable
        # file would silently substitute - every assertion below is only
        # meaningful if this one holds.
        registry = self._real_registry()
        self.assertGreater(len(registry.identities), 0)
        self.assertGreater(len(registry.defaults), 0)

    def test_every_engines_default_model_key_resolves_registered(self) -> None:
        # A default that resolves through resolve()'s unregistered fallback
        # (ringer.py's ModelIdentity(unregistered=True) branch) is not a bug
        # in the loader - it is a missing models-table entry for a key the
        # engine block itself claims is current. Assert none exist, for
        # every engine, not just the three this PR touches.
        registry = self._real_registry()
        for engine, default_key in registry.defaults.items():
            with self.subTest(engine=engine, default_key=default_key):
                identity = registry.resolve(engine, default_key)
                self.assertFalse(
                    identity.unregistered,
                    f"{engine}'s default_model_key {default_key!r} has no "
                    "registered [engines.{engine}.models.\"{default_key}\"] "
                    "entry - it would render as an unregistered slug",
                )

    def test_a_forced_free_route_run_still_attributes_to_free_tier(self) -> None:
        # THE REGRESSION THIS CLASS EXISTS TO CATCH. A run can be logged with
        # worker_engine="cline" (not "cline-free") when the free slug was
        # forced through the pass provider - see
        # [engines.cline.models."deepseek/deepseek-v4.1-flash"]'s own comment
        # in registry/model-identity.toml. Without that override entry,
        # resolve() falls through to the `cline` ENGINE block's default
        # access ("Cline Pass"), silently crediting free-tier spend to the
        # prepaid balance.
        registry = self._real_registry()
        identity = registry.resolve("cline", "deepseek/deepseek-v4.1-flash")
        self.assertFalse(
            identity.unregistered,
            "deepseek/deepseek-v4.1-flash has no override under the cline "
            "engine key - a forced-free-route run would be misattributed",
        )
        self.assertEqual(identity.access, "Cline free tier")

        rows = [
            {
                "worker_engine": "cline-free",
                "model": "deepseek/deepseek-v4.1-flash",
                "task_type": "ops",
                "run_id": "r1",
                "task_key": "r1",
                "verdict": "PASS",
                "duration_ms": 1000,
                "worker_tokens": 100,
                "logged_at": "2026-09-19T10:00:00+00:00",
            },
            {
                # Forced through the pass provider's CLI, same as era 1's
                # documented incident - still free-tier spend.
                "worker_engine": "cline",
                "model": "deepseek/deepseek-v4.1-flash",
                "task_type": "ops",
                "run_id": "r2",
                "task_key": "r2",
                "verdict": "PASS",
                "duration_ms": 1000,
                "worker_tokens": 200,
                "logged_at": "2026-09-19T11:00:00+00:00",
            },
        ]
        groups = aggregate_model_log_rows(rows, task_type="ops", registry=registry)
        free_tier_groups = [
            g
            for g in groups
            if registry.resolve(g["engine"], g["model"]).access == "Cline free tier"
        ]
        self.assertEqual(
            len(free_tier_groups),
            1,
            "both rows resolve to the same DeepSeek V4.1 Flash / Cline free "
            "tier identity and must merge into one row, not split with one "
            "side falling back to an unregistered/Cline-Pass identity",
        )
        self.assertEqual(free_tier_groups[0]["tasks"], 2)

    def test_a_forced_free_route_run_attributes_to_free_tier_under_every_pass_key(
        self,
    ) -> None:
        # The three pass keys share the `cline` key's `-P cline-pass
        # {model_args}` template, and the forced-free-route is a property of
        # that provider flag (probe 2026-09-19), not of the engine key. Each
        # needs the same override or a bare-slug run is credited to the pass.
        #
        # Keys are DERIVED from the registry (every engine on the prepaid
        # pass), so a fourth pass lane registered without the override fails
        # here instead of silently crediting a free-route run to the pass.
        # The merge assertion also catches an override whose display/lab was
        # copied from the lane row above it.
        registry = self._real_registry()
        slug = "deepseek/deepseek-v4.1-flash"
        pass_engines = [
            e for e, m in registry.engine_meta.items() if m.access == "Cline Pass"
        ]
        for expected in (
            "cline",
            "cline-pass-deepseek41flash",
            "cline-pass-glm53",
            "cline-pass-ds4pro",
        ):
            self.assertIn(expected, pass_engines)
        free_key = model_group_identity_key("cline-free", slug, registry)
        for engine in pass_engines:
            with self.subTest(engine=engine):
                identity = registry.resolve(engine, slug)
                self.assertFalse(identity.unregistered)
                self.assertEqual(identity.access, "Cline free tier")
                self.assertEqual(
                    model_group_identity_key(engine, slug, registry), free_key
                )

    def test_the_three_cline_pass_lane_keys_resolve_registered(self) -> None:
        # open-engine#97 split the single `cline` key into three lanes on the
        # same prepaid ClinePass. A key with no [engines.<key>] table resolves
        # through the "unregistered model slug" fallback: lab "(unverified)",
        # harness = the raw engine key, access "unknown".
        registry = self._real_registry()
        for engine, slug in (
            ("cline-pass-deepseek41flash", "cline-pass/deepseek-v4.1-flash"),
            ("cline-pass-glm53", "cline-pass/glm-5.3"),
            ("cline-pass-ds4pro", "cline-pass/deepseek-v4-pro"),
        ):
            with self.subTest(engine=engine):
                self.assertEqual(registry.defaults.get(engine), slug)
                identity = registry.resolve(engine, slug)
                self.assertFalse(identity.unregistered)
                self.assertEqual(identity.harness, "Cline CLI")
                self.assertEqual(identity.access, "Cline Pass")

    def test_the_three_cline_pass_lane_keys_carry_their_own_model_row(self) -> None:
        # The header calls the model row the ONLY discriminator between these
        # keys (harness and access match), so a copy-pasted display or lab
        # would silently merge two lanes into one scoreboard row.
        registry = self._real_registry()
        expected = {
            "cline-pass-deepseek41flash": (
                "cline-pass/deepseek-v4.1-flash", "DeepSeek V4.1 Flash", "DeepSeek",
            ),
            "cline-pass-glm53": ("cline-pass/glm-5.3", "GLM 5.3", "Z.ai (Zhipu AI)"),
            "cline-pass-ds4pro": (
                "cline-pass/deepseek-v4-pro", "DeepSeek V4 Pro", "DeepSeek",
            ),
        }
        for engine, (slug, display, lab) in expected.items():
            with self.subTest(engine=engine):
                identity = registry.resolve(engine, slug)
                self.assertEqual(identity.model_display, display)
                self.assertEqual(identity.lab, lab)
        keys = {
            model_group_identity_key(engine, slug, registry)
            for engine, (slug, _d, _l) in expected.items()
        }
        self.assertEqual(len(keys), 3)

    def test_cline_free_default_is_mimo_and_step_5_preview_is_kept(self) -> None:
        # The free lane moved off step-5-preview (retired 2026-10-15) onto
        # MiMo-V2.6-Flash. Cline's picker shows only the model name, no lab;
        # the lab is provisional, from OpenRouter's catalog org segment
        # (xiaomi/mimo-v2.6-flash) per docs/TAXONOMY.md, and was not checked
        # against a model card, so confidence must stay below "verified"; the
        # retired entry stays registered (append-only).
        registry = self._real_registry()
        slug = "cline-free/mimo-v2.6-flash"
        self.assertEqual(registry.defaults.get("cline-free"), slug)
        identity = registry.resolve("cline-free", slug)
        self.assertFalse(identity.unregistered)
        self.assertEqual(identity.model_display, "MiMo-V2.6-Flash")
        self.assertEqual(identity.lab, "Xiaomi")
        self.assertEqual(identity.access, "Cline free tier")
        self.assertEqual(identity.harness, "Cline CLI")
        self.assertEqual(identity.confidence, "unverified")
        self.assertEqual(identity.last_verified, "2026-10-17")
        old = registry.resolve("cline-free", "cline-free/step-5-preview")
        self.assertFalse(old.unregistered)
        self.assertEqual(old.model_display, "Step 5 Preview")

    def test_cline_free_every_era_keeps_its_identity(self) -> None:
        # Append-only: all four eras of the free lane stay registered with
        # their own display/lab/access/confidence, so a historical row never
        # re-attributes (e.g. step-5-preview must stay StepFun, not Xiaomi).
        registry = self._real_registry()
        self.assertEqual(
            registry.defaults.get("cline-free"), "cline-free/mimo-v2.6-flash"
        )
        for slug, display, lab, confidence in (
            ("deepseek/deepseek-v4-flash", "DeepSeek V4 Flash", "DeepSeek",
             "unverified"),
            ("deepseek/deepseek-v4.1-flash", "DeepSeek V4.1 Flash", "DeepSeek",
             "unverified"),
            ("cline-free/step-5-preview", "Step 5 Preview", "StepFun",
             "unverified"),
            ("cline-free/mimo-v2.6-flash", "MiMo-V2.6-Flash", "Xiaomi",
             "unverified"),
        ):
            with self.subTest(slug=slug):
                identity = registry.resolve("cline-free", slug)
                self.assertFalse(identity.unregistered)
                self.assertEqual(identity.model_display, display)
                self.assertEqual(identity.lab, lab)
                self.assertEqual(identity.access, "Cline free tier")
                self.assertEqual(identity.confidence, confidence)

    def test_cline_muse_local_every_era_keeps_its_identity(self) -> None:
        # Append-only: era 5 is different weights (Muse Glimmer 1.5), so rows
        # logged under the older ids must keep saying Muse Glimmer 30B.
        registry = self._real_registry()
        self.assertEqual(
            registry.defaults.get("cline-muse-local"), "muse-glimmer-agent"
        )
        for slug, display in (
            ("muse-glimmer-agent-64k:latest", "Muse Glimmer 30B (agent 64k)"),
            ("muse-glimmer-agent-64k", "Muse Glimmer 30B (agent 64k)"),
            ("muse-glimmer-agent-96k", "Muse Glimmer 30B (agent 96k)"),
            ("muse-glimmer-agent-256k", "Muse Glimmer 30B (agent 256k)"),
            ("muse-glimmer-agent", "Muse Glimmer 1.5 30B (agent)"),
        ):
            with self.subTest(slug=slug):
                identity = registry.resolve("cline-muse-local", slug)
                self.assertFalse(identity.unregistered)
                self.assertEqual(identity.model_display, display)
                self.assertEqual(identity.lab, "Meta")
                self.assertEqual(identity.confidence, "verified")

    def test_pass_lane_rows_land_in_their_own_named_scoreboard_rows(self) -> None:
        registry = self._real_registry()
        lanes = (
            ("cline-pass-deepseek41flash", "cline-pass/deepseek-v4.1-flash"),
            ("cline-pass-glm53", "cline-pass/glm-5.3"),
            ("cline-pass-ds4pro", "cline-pass/deepseek-v4-pro"),
            # the retired key folds into its successor's row
            ("cline", "cline-pass/deepseek-v4.1-flash"),
        )
        rows = [
            {
                "worker_engine": engine,
                "model": slug,
                "task_type": "ops",
                "run_id": f"r{i}",
                "task_key": f"r{i}",
                "verdict": "PASS",
                "duration_ms": 1000,
                "worker_tokens": 100,
                "logged_at": "2026-10-09T10:00:00+00:00",
            }
            for i, (engine, slug) in enumerate(lanes)
        ]
        rolled = aggregate_model_scoreboard_rows(rows, registry=registry)
        by_display = {
            registry.resolve(g["engine"], g["model"]).model_display: g["tasks"]
            for g in rolled
        }
        self.assertEqual(
            by_display,
            {"DeepSeek V4.1 Flash": 2, "GLM 5.3": 1, "DeepSeek V4 Pro": 1},
        )

    def test_current_claude_and_last_cline_free_models_resolve_registered(self) -> None:
        # The claude lane now runs claude-sonnet-5-6, claude-opus (the
        # supervise lane) runs claude-opus-5-6, and cline-free (engine
        # retired 2026-12-24) last ran cline-free/mimo-v2.6-flash (was
        # step-5-preview, open-engine#102, retired 2026-10-15). Unregistered, each
        # resolved as lab "(unverified)" / confidence "fallback". The defaults
        # must point at the current keys; the older entries stay (append-only).
        registry = self._real_registry()
        for engine, slug, lab, display, access, harness, old_slugs in (
            ("claude", "claude-sonnet-5-6", "Anthropic", "Claude Sonnet 5.6",
             "Max 20x plan", "Claude Code",
             ("claude-sonnet-5", "claude-sonnet-5-5")),
            ("claude-opus", "claude-opus-5-6", "Anthropic", "Claude Opus 5.6",
             "Max 20x plan", "Claude Code", ("claude-opus-5-5",)),
            ("cline-free", "cline-free/mimo-v2.6-flash", "Xiaomi",
             "MiMo-V2.6-Flash", "Cline free tier", "Cline CLI",
             ("cline-free/step-5-preview",)),
        ):
            with self.subTest(engine=engine):
                self.assertEqual(registry.defaults.get(engine), slug)
                identity = registry.resolve(engine, slug)
                self.assertFalse(identity.unregistered)
                self.assertEqual(identity.lab, lab)
                self.assertEqual(identity.model_display, display)
                self.assertEqual(identity.access, access)
                self.assertEqual(identity.harness, harness)
                self.assertNotEqual(identity.confidence, "fallback")
                for old_slug in old_slugs:
                    self.assertFalse(
                        registry.resolve(engine, old_slug).unregistered, old_slug
                    )

    def test_retired_cline_key_and_its_successor_share_one_scoreboard_row(
        self,
    ) -> None:
        # The retired `cline` key's historical rows and the successor lane run
        # the same model on the same route, so model_group_identity_key (which
        # keys on the RESOLVED identity) must give them one group.
        registry = self._real_registry()
        slug = "cline-pass/deepseek-v4.1-flash"
        self.assertEqual(
            model_group_identity_key("cline", slug, registry),
            model_group_identity_key("cline-pass-deepseek41flash", slug, registry),
        )
        self.assertFalse(
            registry.resolve("cline-pass-deepseek41flash", slug).unregistered
        )


class MergedIdentityBucketTests(unittest.TestCase):
    """A merged identity row and its breakdown must share ONE bucket_id.

    Ringside's `groupsFor()` joins the per-task-type `groups` to the `rollup`
    row on `display_bucket_id`. When two engines resolve to one identity the
    merged row used to keep whichever raw engine each grouping met first, so
    the rollup and a task-type group could carry different bucket_ids and the
    group silently never rendered (rollup Tasks 5, breakdown `ops 0`).
    """

    REGISTRY = ScoreboardIdentityGroupingTests.REGISTRY

    def _payload(self, rows):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        log = tmp / "eval.jsonl"
        log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        reg = tmp / "model-identity.toml"
        reg.write_text(self.REGISTRY, encoding="utf-8")
        return build_models_api_payload(
            log_path=log,
            db_path=tmp / "none.db",
            catalog_path=tmp / "catalog.json",
            registry_path=reg,
            notes_path=tmp / "notes.md",
        )

    @staticmethod
    def _row(engine, key, task_type, when, **extra):
        return {
            "worker_engine": engine,
            "model": "m/one",
            "task_type": task_type,
            "run_id": key,
            "task_key": key,
            "verdict": "PASS",
            "duration_ms": 1000,
            "worker_tokens": 10,
            "logged_at": when,
            **extra,
        }

    def _merged_rows(self):
        # alpha is met first overall (rollup keeps alpha); the first `ticket`
        # task is beta's (the ticket group keeps beta) - the order that split
        # the bucket_ids.
        return [
            self._row("alpha", "a1", "ops", "2026-08-17T10:00:00+00:00"),
            self._row("beta", "b1", "ticket", "2026-08-17T11:00:00+00:00"),
            self._row("alpha", "a2", "ticket", "2026-08-17T12:00:00+00:00"),
        ]

    def test_breakdown_groups_share_the_rollups_bucket_id(self) -> None:
        payload = self._payload(self._merged_rows())
        free = [r for r in payload["rollup"] if r["access"] == "Free tier"]
        self.assertEqual(1, len(free))
        rollup = free[0]
        self.assertEqual(3, rollup["tasks"])
        matched = [
            g for g in payload["groups"]
            if g["display_bucket_id"] == rollup["display_bucket_id"]
        ]
        self.assertEqual(
            {"ops", "ticket"}, {g["task_type"] for g in matched},
            "every task-type group of the merged identity must match the rollup",
        )

    def test_breakdown_task_counts_sum_to_the_rollup(self) -> None:
        payload = self._payload(self._merged_rows())
        rollup = next(r for r in payload["rollup"] if r["access"] == "Free tier")
        matched = [
            g for g in payload["groups"]
            if g["display_bucket_id"] == rollup["display_bucket_id"]
        ]
        self.assertEqual(rollup["tasks"], sum(g["tasks"] for g in matched))

    def test_distinct_identities_keep_distinct_bucket_ids(self) -> None:
        # THE CONTROL: gamma differs only in access and must not be folded in.
        rows = self._merged_rows() + [
            self._row("gamma", "g1", "ops", "2026-08-17T13:00:00+00:00")
        ]
        payload = self._payload(rows)
        ids = [r["display_bucket_id"] for r in payload["rollup"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(2, len(ids))

    def test_show_reasoning_effort_does_not_depend_on_row_order(self) -> None:
        # Only beta ever recorded an effort. Whichever engine is met first, the
        # merged row must agree (any engine of the identity recorded one).
        a = self._row("alpha", "a1", "ops", "2026-08-17T10:00:00+00:00")
        b = self._row(
            "beta", "b1", "ops", "2026-08-17T11:00:00+00:00", reasoning_effort="high"
        )
        flags = []
        for rows in ([a, b], [b, a]):
            payload = self._payload(rows)
            flags.append(
                {r["show_reasoning_effort"] for r in payload["rollup"]}
                | {g["show_reasoning_effort"] for g in payload["groups"]}
            )
        self.assertEqual(flags[0], flags[1])
        self.assertEqual({True}, flags[0])

    def _payload_for(self, registry_text, order):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        log = tmp / "eval.jsonl"
        rows = [
            self._row(e, f"k{i}", "ops", f"2026-08-17T1{i}:00:00+00:00")
            for i, e in enumerate(order)
        ]
        log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        (tmp / "model-identity.toml").write_text(registry_text, encoding="utf-8")
        return build_models_api_payload(
            log_path=log, db_path=tmp / "none.db",
            catalog_path=tmp / "catalog.json",
            registry_path=tmp / "model-identity.toml",
            notes_path=tmp / "notes.md",
        )

    def _with_entries(self, alpha: str, beta: str) -> str:
        """REGISTRY with extra TOML lines injected into alpha's / beta's m/one."""
        reg = self.REGISTRY.replace(
            '[engines.alpha.models."m/one"]\n',
            '[engines.alpha.models."m/one"]\n' + alpha,
        )
        return reg.replace(
            '[engines.beta.models."m/one"]\n',
            '[engines.beta.models."m/one"]\n' + beta,
        )

    def test_last_verified_does_not_depend_on_row_order(self) -> None:
        # BOTH members dated, distinct, so "newest" is distinguishable from
        # "oldest" and from "first seen".
        reg = self._with_entries(
            'last_verified = "2026-07-10"\n', 'last_verified = "2026-09-20"\n'
        )
        results = []
        for order in (("alpha", "beta"), ("beta", "alpha")):
            payload = self._payload_for(reg, order)
            results.append(
                [r["last_verified"] for r in payload["rollup"] if r["access"] == "Free tier"]
            )
        self.assertEqual(results[0], results[1])
        self.assertEqual(["2026-09-20"], results[0])

    def test_badge_confidence_and_date_come_from_one_registry_entry(self) -> None:
        # The reviewer's repro: `alpha` verified on 2026-07-01, `beta`
        # unverified on 2026-10-08. The only TRUE claims are "verified
        # 2026-07-01" or "unverified * checked 2026-10-08"; "verified
        # 2026-10-08" is true of no entry. Rule: newest entry wins, so the
        # badge must read the unverified one - in BOTH log orders.
        reg = self._with_entries(
            'confidence = "verified"\nlast_verified = "2026-07-01"\n',
            'confidence = "unverified"\nlast_verified = "2026-10-08"\n',
        )
        for order in (("alpha", "beta"), ("beta", "alpha")):
            with self.subTest(order=order):
                payload = self._payload_for(reg, order)
                row = next(r for r in payload["rollup"] if r["access"] == "Free tier")
                html = render_model_table_pair(
                    row, notes_sections={}, notes_path=Path("notes.md")
                )
                self.assertIn("unverified · checked 2026-10-08", html)
                self.assertNotIn('class="verified-date">verified', html)
                self.assertNotIn("verified 2026-07-01", html)

    def test_equal_dates_prefer_the_stronger_confidence(self) -> None:
        reg = self._with_entries(
            # "zzz-unchecked" sorts AFTER "verified" as text, so only the
            # explicit strength rank - not string order - can make this pass.
            'confidence = "zzz-unchecked"\nlast_verified = "2026-10-08"\n',
            'confidence = "verified"\nlast_verified = "2026-10-08"\n',
        )
        for order in (("alpha", "beta"), ("beta", "alpha")):
            with self.subTest(order=order):
                payload = self._payload_for(reg, order)
                row = next(r for r in payload["rollup"] if r["access"] == "Free tier")
                self.assertEqual("verified", row["confidence"])
                self.assertEqual("2026-10-08", row["last_verified"])

    def test_enrich_uses_the_aggregators_grouping_key_not_its_own_registry(self) -> None:
        # The mixed shape (aggregate WITHOUT a registry, enrich WITH one), as
        # tests/test_taxonomy.py does: the aggregator kept alpha and beta as
        # two rows, so they must not be handed one shared display_bucket_id.
        tmp_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_dir, ignore_errors=True)
        tmp = tmp_dir / "model-identity.toml"
        tmp.write_text(self.REGISTRY, encoding="utf-8")
        registry = load_model_identity_registry(tmp)
        rows = [
            self._row("alpha", "a1", "ops", "2026-08-17T10:00:00+00:00"),
            self._row("beta", "b1", "ops", "2026-08-17T11:00:00+00:00"),
        ]
        rollup = enrich_model_groups_with_identity(
            aggregate_model_scoreboard_rows(rows),
            rows,
            registry,
            include_task_type=False,
        )
        self.assertEqual(2, len(rollup))
        ids = [r["display_bucket_id"] for r in rollup]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all("_bucket_identity" not in r for r in rollup))


class RealRegistryMergeAgreementTests(unittest.TestCase):
    """Entries that merge into one scoreboard identity must agree on every
    per-entry field `enrich_model_groups_with_identity` still takes from the
    first-seen member (alias, misrouted, unregistered, identity_key,
    canonical_route), plus `confidence`. A merged row can only make one claim,
    and "unverified" means "not yet researched", not "failed"
    (registry/model-identity.toml:6-7) - so a verification belongs on every
    member of the group, and this test fails until each one carries it.
    `confidence` is reconciled with `last_verified` at runtime (see
    MergedIdentityBucketTests), but it must still agree here so the registry
    itself makes the same claim for every member. The other fields are not
    reconciled, so a divergence would make a merged row depend on log order.
    Fail loudly instead.
    """

    FIELDS = (
        "alias",
        "misrouted",
        "unregistered",
        "identity_key",
        "canonical_route",
        "confidence",
    )

    def test_merged_members_agree_on_first_seen_fields(self) -> None:
        registry = load_model_identity_registry(default_model_registry_path())
        members = set(registry.identities) | set(registry.noncanonical_routes)
        by_identity: dict[tuple, list[tuple[str, str]]] = {}
        for engine, model in sorted(members):
            by_identity.setdefault(
                model_group_identity_key(engine, model, registry), []
            ).append((engine, model))
        merged = {k: v for k, v in by_identity.items() if len(v) > 1}
        self.assertTrue(merged, "the real registry has no merged identities to check")
        for identity, group in merged.items():
            fields = [
                {
                    f: row_identity_fields(
                        {"worker_engine": e, "model": m}, registry
                    )[f]
                    for f in self.FIELDS
                }
                for e, m in group
            ]
            for other, (e, m) in zip(fields[1:], group[1:]):
                with self.subTest(identity=identity, member=(e, m)):
                    detail = "\n".join(
                        f"  {f}: "
                        + "; ".join(
                            f"{ge}/{gm}={gf[f]!r}"
                            for (ge, gm), gf in zip(group, fields)
                        )
                        for f in self.FIELDS
                        if fields[0][f] != other[f]
                    )
                    self.assertEqual(
                        fields[0], other,
                        f"{len(group)} registry entries merge into one row but "
                        f"disagree; a verification belongs on EVERY member, so "
                        f"promote all of them. Full group, per disagreeing "
                        f"field:\n{detail}",
                    )


class CountsTowardScoreTests(unittest.TestCase):
    """A run the worker never got to start is not evidence about the model.

    The case this exists for: a lane whose CLI exits in four seconds because
    the account is out of credit, relaunched every five minutes for eleven
    hours. Scored as failed tasks those 197 runs reported a 3% pass rate for a
    model that had passed almost everything it was able to begin.
    """

    def test_absent_field_counts(self) -> None:
        # Every producer today omits it. Omission must never exclude a row, or
        # this field would silently rewrite history the day it was added.
        self.assertTrue(model_log_row_counts_toward_score({}))

    def test_explicit_false_excludes(self) -> None:
        self.assertFalse(model_log_row_counts_toward_score({"counts_toward_score": False}))

    def test_explicit_true_counts(self) -> None:
        self.assertTrue(model_log_row_counts_toward_score({"counts_toward_score": True}))

    def test_json_string_and_number_forms(self) -> None:
        for value in ("false", "False", " FALSE ", "0", "no"):
            self.assertFalse(
                model_log_row_counts_toward_score({"counts_toward_score": value}), value
            )
        for value in ("true", "1", "yes", 1, 2.5):
            self.assertTrue(
                model_log_row_counts_toward_score({"counts_toward_score": value}), value
            )

    def test_unparseable_value_counts_rather_than_vanishing(self) -> None:
        # A typo must leave the row in the score, not quietly remove it. The
        # failure mode of the opposite default is invisible: rows disappear and
        # the rate silently improves.
        self.assertTrue(model_log_row_counts_toward_score({"counts_toward_score": {"x": 1}}))
        self.assertTrue(model_log_row_counts_toward_score({"counts_toward_score": None}))

    def _rows(self) -> list[dict[str, object]]:
        base = {
            "worker_engine": "claude",
            "model": "claude-sonnet-5",
            "task_type": "ops",
        }
        rows: list[dict[str, object]] = [
            {
                **base,
                "run_id": "real1",
                "task_key": "real1",
                "verdict": "PASS",
                "duration_ms": 900_000,
                "worker_tokens": 3_000_000,
                "logged_at": "2026-08-17T16:25:00+00:00",
            },
            {
                **base,
                "run_id": "real2",
                "task_key": "real2",
                "verdict": "FAIL",
                "duration_ms": 700_000,
                "worker_tokens": 1_000_000,
                "logged_at": "2026-08-17T17:25:00+00:00",
            },
        ]
        # Six dead launches: four seconds each, zero tokens, never started.
        for i in range(6):
            rows.append(
                {
                    **base,
                    "run_id": f"dead{i}",
                    "task_key": f"dead{i}",
                    "verdict": "FAIL",
                    "duration_ms": 4_400,
                    "worker_tokens": 0,
                    "counts_toward_score": False,
                    "logged_at": f"2026-08-17T1{i}:00:00+00:00",
                }
            )
        return rows

    def test_no_op_rows_are_counted_but_not_scored(self) -> None:
        groups = aggregate_model_log_rows(self._rows(), task_type="ops")
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["tasks"], 2, "scored tasks must exclude the dead launches")
        self.assertEqual(group["not_scored"], 6, "dead launches must still be visible")
        self.assertEqual(group["passed"], 1)
        self.assertEqual(group["failed"], 1)
        self.assertAlmostEqual(group["pass_rate"], 0.5)

    def test_medians_exclude_no_op_rows(self) -> None:
        # This is half the point. Six 4-second, zero-token samples drag both
        # medians to a number no real run ever produced - the observed symptom
        # was a blank/zero Tokens column and a 4s median speed for a lane whose
        # real runs take twenty minutes.
        group = aggregate_model_log_rows(self._rows(), task_type="ops")[0]
        self.assertEqual(group["median_tokens"], 2_000_000)
        self.assertEqual(group["median_duration_ms"], 800_000)

    def test_without_the_field_the_same_rows_score_the_old_way(self) -> None:
        # The control. Strip the marks and the aggregate must go back to what
        # it was, or this is measuring the fixture rather than the feature.
        rows = [
            {k: v for k, v in row.items() if k != "counts_toward_score"}
            for row in self._rows()
        ]
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertEqual(group["tasks"], 8)
        self.assertEqual(group["not_scored"], 0)
        self.assertAlmostEqual(group["pass_rate"], 1 / 8)
        self.assertEqual(group["median_tokens"], 0)

    def test_last_seen_still_reflects_no_op_runs(self) -> None:
        # A lane that spent all week unable to start has still been running.
        # Showing it as untouched since last month would be its own lie.
        rows = self._rows()
        rows.append(
            {
                "worker_engine": "claude",
                "model": "claude-sonnet-5",
                "task_type": "ops",
                "run_id": "dead-late",
                "task_key": "dead-late",
                "verdict": "FAIL",
                "duration_ms": 4_400,
                "worker_tokens": 0,
                "counts_toward_score": False,
                "logged_at": "2026-08-18T09:00:00+00:00",
            }
        )
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertEqual(group["last_seen"], "2026-08-18T09:00:00+00:00")

    def test_total_tokens_sums_every_attempt_including_retries(self) -> None:
        # The plain case: the total is a sum over ATTEMPTS, not over tasks, so
        # a task that needed three tries costs what all three tries cost. An
        # implementation that summed only the final attempt of each task would
        # under-report every retried task and would still look right on a log
        # where nothing was ever retried.
        rows = [row for row in self._rows() if row.get("counts_toward_score") is not False]
        rows.append(
            {
                "worker_engine": "claude",
                "model": "claude-sonnet-5",
                "task_type": "ops",
                "run_id": "real2",
                "task_key": "real2",
                "verdict": "PASS",
                "duration_ms": 500_000,
                "worker_tokens": 250_000,
                "notes": "retry=true",
                "logged_at": "2026-08-17T18:25:00+00:00",
            }
        )
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertEqual(group["attempts"], 3)
        self.assertEqual(group["total_tokens"], 4_250_000)

    def test_total_tokens_includes_no_op_runs_that_the_median_excludes(self) -> None:
        # THE DESIGN DECISION, PINNED. The two token columns count different
        # sets on purpose: the median is a quality statistic and drops runs
        # that never started, while the total is a SPEND figure and must not,
        # because a run that burned tokens before dying still drew on the
        # budget. Observed on the live log: 3.4M tokens sat on rows marked
        # not-scored, essentially all of it on two runs.
        #
        # The fixture's six no-ops are zero-token, so one of them is given real
        # spend here - a fixture of all zeros cannot tell "includes no-ops"
        # apart from "excludes them".
        rows = self._rows()
        for row in rows:
            if row["run_id"] == "dead3":
                row["worker_tokens"] = 500_000
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertEqual(group["not_scored"], 6)
        # Unchanged: the median still sees only the two real runs.
        self.assertEqual(group["median_tokens"], 2_000_000)
        # The total sees the dead launch's spend as well.
        self.assertEqual(group["total_tokens"], 4_500_000)

    def test_total_tokens_and_median_are_not_reconcilable(self) -> None:
        # The corollary, stated as a test so nobody "fixes" the divergence
        # later: median x tasks does NOT reproduce the total, and the gap is
        # the no-op spend. If this ever passes trivially because both sides
        # were made to count the same set, the spend column has quietly stopped
        # being a spend column.
        rows = self._rows()
        for row in rows:
            if row["run_id"] == "dead3":
                row["worker_tokens"] = 500_000
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertNotEqual(group["total_tokens"], group["median_tokens"] * group["tasks"])

    def test_the_rollup_aggregator_reports_the_same_total(self) -> None:
        # There are TWO aggregators and they feed different surfaces: the CLI
        # table reads this one's sibling, while the HTML scoreboard and the
        # Ringside models tab read this one. The file already carries a comment
        # warning that patching one leaves the other reporting the numbers the
        # first had just stopped reporting - so assert them against each other
        # rather than trusting that warning was heeded.
        rows = self._rows()
        for row in rows:
            if row["run_id"] == "dead3":
                row["worker_tokens"] = 500_000
        grouped = aggregate_model_log_rows(rows, task_type="ops")[0]
        rolled = aggregate_model_scoreboard_rows(rows, task_type="ops")[0]
        self.assertEqual(rolled["total_tokens"], 4_500_000)
        self.assertEqual(rolled["total_tokens"], grouped["total_tokens"])

    def test_total_tokens_is_blank_not_zero_when_nothing_was_recorded(self) -> None:
        # A printed 0 claims a measurement. Rows whose runs never reported a
        # token count at all - the unattributed legacy rows, copilot, anything
        # whose CLI prints no usage - have no spend evidence, and rendering
        # them as "0 tokens" states something the log does not say. None here,
        # blank in every renderer, exactly as the median cell beside it
        # already behaves.
        rows = [
            {
                "worker_engine": "copilot",
                "model": "auto",
                "task_type": "ops",
                "run_id": "r1",
                "task_key": "r1",
                "verdict": "PASS",
                "duration_ms": 1_000,
                "logged_at": "2026-08-17T16:25:00+00:00",
            }
        ]
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertIsNone(group["total_tokens"])
        self.assertIsNone(group["median_tokens"])
        self.assertIsNone(aggregate_model_scoreboard_rows(rows, task_type="ops")[0]["total_tokens"])

    def test_a_recorded_zero_is_a_measurement_and_still_prints(self) -> None:
        # The other half of the line above, and the reason "blank when falsy"
        # would be wrong: a run that genuinely reported zero tokens HAS been
        # measured. Only an absent value blanks.
        rows = [
            {
                "worker_engine": "copilot",
                "model": "auto",
                "task_type": "ops",
                "run_id": "r1",
                "task_key": "r1",
                "verdict": "PASS",
                "duration_ms": 1_000,
                "worker_tokens": 0,
                "logged_at": "2026-08-17T16:25:00+00:00",
            }
        ]
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertEqual(group["total_tokens"], 0)

    def test_the_token_breakdown_sums_and_reconciles_with_the_total(self) -> None:
        # WHY THE BREAKDOWN EXISTS. `worker_tokens` is input + output + cache
        # read + cache write, and cache reads dominate an agent run - 9.5M of
        # one lane's 22.3M on 2026-08-18. Read against a stated 15M/day cap the
        # total said 140% while that lane was still succeeding at 5/5, because
        # the cap does not count the cached half. The non-cached figure said
        # 85%, which matched reality. A single roll-up cannot answer "how much
        # of my cap is left"; these columns can.
        rows = [
            {
                "worker_engine": "cline",
                "model": "deepseek/deepseek-v4-flash",
                "task_type": "ops",
                "run_id": "r1",
                "task_key": "r1",
                "verdict": "PASS",
                "duration_ms": 1000,
                "worker_tokens": 1_000,
                "worker_tokens_input": 600,
                "worker_tokens_output": 100,
                "worker_tokens_cache_read": 250,
                "worker_tokens_cache_write": 50,
                "logged_at": "2026-08-18T10:00:00+00:00",
            },
            {
                "worker_engine": "cline",
                "model": "deepseek/deepseek-v4-flash",
                "task_type": "ops",
                "run_id": "r2",
                "task_key": "r2",
                "verdict": "PASS",
                "duration_ms": 1000,
                "worker_tokens": 500,
                "worker_tokens_input": 300,
                "worker_tokens_output": 50,
                "worker_tokens_cache_read": 150,
                "worker_tokens_cache_write": 0,
                "logged_at": "2026-08-18T11:00:00+00:00",
            },
        ]
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertEqual(group["total_input"], 900)
        self.assertEqual(group["total_output"], 150)
        self.assertEqual(group["total_cache_read"], 400)
        self.assertEqual(group["total_cache_write"], 50)
        # The parts must add up to the roll-up, or one of the two is lying.
        self.assertEqual(
            group["total_tokens"],
            group["total_input"] + group["total_output"]
            + group["total_cache_read"] + group["total_cache_write"],
        )
        # The rollup aggregator feeds the HTML and Ringside surfaces; the other
        # feeds the CLI. Patching one and not the other is the failure this
        # file already carries a warning about.
        rolled = aggregate_model_scoreboard_rows(rows, task_type="ops")[0]
        for field in ("total_input", "total_output", "total_cache_read", "total_cache_write"):
            self.assertEqual(rolled[field], group[field], field)

    def test_the_breakdown_is_blank_not_zero_when_unreported(self) -> None:
        # Most engines report no usage breakdown at all. Zero would claim they
        # ran for free; blank says nothing was measured - the same line the
        # median and total columns already draw.
        rows = [
            {
                "worker_engine": "copilot",
                "model": "auto",
                "task_type": "ops",
                "run_id": "r1",
                "task_key": "r1",
                "verdict": "PASS",
                "duration_ms": 1000,
                "worker_tokens": 42,
                "logged_at": "2026-08-18T10:00:00+00:00",
            }
        ]
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertEqual(group["total_tokens"], 42)
        for field in ("total_input", "total_output", "total_cache_read", "total_cache_write"):
            self.assertIsNone(group[field], field)

    def test_a_cache_write_counts_as_fresh_input_not_as_cache(self) -> None:
        # THE GROUPING THAT WAS WRONG FIRST TIME. Anthropic reports
        # `input_tokens` as only the part no cache breakpoint covered, so a
        # claude tool loop reads about two tokens per request: one real run
        # recorded in=276 against cacheWrite=196,277 over 138 calls. Showing
        # 276 as "In" said the lane sent nothing, when it had sent 196k of
        # fresh prompt. A cache WRITE is fresh input by definition - the
        # provider read those tokens for the first time and kept them.
        from ringer import scoreboard_cached_tokens, scoreboard_input_tokens
        claude_shaped = {"total_input": 276, "total_cache_write": 196_277, "total_cache_read": 11_424_250}
        self.assertEqual(scoreboard_input_tokens(claude_shaped), 196_553)
        self.assertEqual(scoreboard_cached_tokens(claude_shaped), 11_424_250)
        # THE CONTROL: the raw field alone is the number that misled, so assert
        # the column is NOT it.
        self.assertNotEqual(scoreboard_input_tokens(claude_shaped), 276)

        # And the column means the same thing on an engine that reports its
        # uncached prompt in `input` and writes nothing - which is the point of
        # regrouping rather than relabelling.
        cline_shaped = {"total_input": 884_495, "total_cache_write": 0, "total_cache_read": 814_336}
        self.assertEqual(scoreboard_input_tokens(cline_shaped), 884_495)
        self.assertEqual(scoreboard_cached_tokens(cline_shaped), 814_336)

        # Nothing recorded stays blank rather than becoming 0.
        self.assertIsNone(scoreboard_input_tokens({"total_input": None, "total_cache_write": None}))
        self.assertIsNone(scoreboard_cached_tokens({"total_cache_read": None}))

    def test_the_three_columns_still_sum_to_the_total(self) -> None:
        # The regrouping moved a component between columns; it must not have
        # lost or duplicated one. In + Out + Cached has to reproduce the
        # roll-up on both engine shapes.
        from ringer import scoreboard_cached_tokens, scoreboard_input_tokens
        for shape in (
            {"total_input": 276, "total_output": 65_445, "total_cache_write": 196_277, "total_cache_read": 11_424_250},
            {"total_input": 884_495, "total_output": 32_154, "total_cache_write": 0, "total_cache_read": 814_336},
        ):
            total = sum(int(shape[k] or 0) for k in
                        ("total_input", "total_output", "total_cache_read", "total_cache_write"))
            self.assertEqual(
                total,
                scoreboard_input_tokens(shape) + int(shape["total_output"]) + scoreboard_cached_tokens(shape),
            )

    def test_a_group_that_never_scored_reports_no_rate(self) -> None:
        rows = [row for row in self._rows() if row.get("counts_toward_score") is False]
        group = aggregate_model_log_rows(rows, task_type="ops")[0]
        self.assertEqual(group["tasks"], 0)
        self.assertEqual(group["not_scored"], 6)
        # The renderer blanks the rates when tasks == 0; the aggregate simply
        # must not claim a pass rate it has no evidence for.
        self.assertEqual(group["passed"], 0)
        self.assertEqual(group["failed"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
