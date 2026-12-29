"""Offline regression tests for YAML task recipes."""

from __future__ import annotations

import json
import sys
import unittest
from unittest import mock

from openi_bridge import recipes

DEBUG_TASK = """\
task:
  job_type: DEBUG
  compute_source: CPU
  spec_id: 1
  image_id: base-image
"""

TRAIN_TASK = """\
task:
  job_type: TRAIN
  compute_source: GPU
  spec_id: 1
  image_id: base-image
  repo_full_name: team/project
  repo_boot_file: train.py
  work_server_number: 1
"""

MATRIX_YAML = """\
task:
  job_type: TRAIN
  compute_source: GPU
  spec_id: 1
  image_id: base-image
  repo_full_name: team/project
  repo_boot_file: train.py
  work_server_number: 1
matrix:
  spec_id: [1, 2]
  work_server_number: [1, 2, 3]
"""


class TaskRecipeTests(unittest.TestCase):
    def _preview(self, yaml_text: str, **kwargs) -> dict:
        with mock.patch.object(recipes.v4, "invoke") as invoke:
            raw = recipes.openi_task_recipe(yaml_text, **kwargs)
            invoke.assert_not_called()
        self.assertIsInstance(raw, str)
        return json.loads(raw)

    def _confirm(self, yaml_text: str, run_id: str, fake) -> tuple[dict, mock.MagicMock]:
        with mock.patch.object(recipes.v4, "invoke", side_effect=fake) as invoke:
            raw = recipes.openi_task_recipe(yaml_text, confirm=True, run_id=run_id)
            self.assertIsInstance(raw, str)
            report = json.loads(raw)
        return report, invoke

    def test_matrix_preview_expands_cartesian_product_in_order(self):
        report = self._preview(MATRIX_YAML)

        self.assertIs(report["ok"], True)
        self.assertIs(report["dry_run"], True)
        self.assertEqual(report["count"], 6)
        self.assertNotIn("run_id", report)
        rows = report["rows"]
        self.assertEqual([row["index"] for row in rows], list(range(6)))
        self.assertEqual(
            [(row["params"]["spec_id"], row["params"]["work_server_number"]) for row in rows],
            [(1, 1), (1, 2), (1, 3), (2, 1), (2, 2), (2, 3)],
        )
        for row in rows:
            self.assertNotIn("idempotency_key", row)
            params = row["params"]
            self.assertEqual(params["job_type"], "TRAIN")
            self.assertEqual(params["compute_source"], "GPU")
            self.assertEqual(params["image_id"], "base-image")
            self.assertEqual(params["repo_full_name"], "team/project")
            self.assertEqual(params["repo_boot_file"], "train.py")
            self.assertNotIn("external_image_url", params)

    def test_preview_does_not_call_platform(self):
        with mock.patch.object(recipes.v4, "invoke") as invoke:
            report = self._preview(MATRIX_YAML)
            invoke.assert_not_called()

        self.assertIs(report["dry_run"], True)
        self.assertEqual(report["count"], 6)

        with mock.patch.object(recipes.v4, "invoke") as invoke:
            single = self._preview(DEBUG_TASK, confirm=False)
            invoke.assert_not_called()

        self.assertEqual(single["count"], 1)
        self.assertEqual(single["rows"][0]["params"]["job_type"], "DEBUG")
        self.assertEqual(single["rows"][0]["params"]["spec_id"], 1)
        self.assertNotIn("repo_boot_file", single["rows"][0]["params"])

    def test_preview_with_run_id_exposes_stable_keys_without_calls(self):
        with mock.patch.object(recipes.v4, "invoke") as invoke:
            first = self._preview(MATRIX_YAML, run_id="run-001")
            second = self._preview(MATRIX_YAML, confirm=False, run_id="run-001")
            invoke.assert_not_called()

        self.assertEqual(first["run_id"], "run-001")
        keys = [row["idempotency_key"] for row in first["rows"]]
        self.assertEqual(keys, [row["idempotency_key"] for row in second["rows"]])
        self.assertEqual(len(set(keys)), 6)
        self.assertTrue(all(key.startswith("recipe-") for key in keys))
        self.assertEqual(
            [row["params"] for row in first["rows"]],
            [row["params"] for row in second["rows"]],
        )

    def test_matrix_of_exactly_twenty_rows_is_allowed(self):
        yaml_text = TRAIN_TASK + (
            "matrix:\n"
            "  spec_id: [1, 2, 3, 4]\n"
            "  work_server_number: [1, 2, 3, 4, 5]\n"
        )
        report = self._preview(yaml_text)

        self.assertEqual(report["count"], 20)
        self.assertEqual(len(report["rows"]), 20)
        self.assertEqual(report["rows"][-1]["index"], 19)
        self.assertEqual(report["rows"][-1]["params"]["spec_id"], 4)
        self.assertEqual(report["rows"][-1]["params"]["work_server_number"], 5)

    def test_matrix_over_twenty_rows_is_rejected(self):
        yaml_text = TRAIN_TASK + (
            "matrix:\n"
            "  spec_id: [1, 2, 3, 4, 5, 6, 7]\n"
            "  work_server_number: [1, 2, 3]\n"
        )
        with mock.patch.object(recipes.v4, "invoke") as invoke:
            with self.assertRaises(ValueError) as caught:
                recipes.openi_task_recipe(yaml_text)
            invoke.assert_not_called()

        self.assertIn("最多允许 20 条", str(caught.exception))

        with self.assertRaises(ValueError):
            recipes.openi_task_recipe(DEBUG_TASK + "matrix:\n  spec_id: [" +
                                      ", ".join(str(i) for i in range(1, 22)) + "]\n")

    def test_confirm_requires_run_id_and_real_boolean(self):
        with mock.patch.object(recipes.v4, "invoke") as invoke:
            with self.assertRaises(ValueError) as caught:
                recipes.openi_task_recipe(DEBUG_TASK, confirm=True)
            invoke.assert_not_called()
        self.assertIn("run_id", str(caught.exception))

        for bad_confirm in (1, 0, "true", None, [True]):
            with self.subTest(confirm=bad_confirm):
                with mock.patch.object(recipes.v4, "invoke") as invoke:
                    with self.assertRaises(ValueError) as caught:
                        recipes.openi_task_recipe(DEBUG_TASK, confirm=bad_confirm, run_id="run-001")
                    invoke.assert_not_called()
                self.assertIn("confirm", str(caught.exception))

    def test_confirm_creates_each_row_with_preview_key(self):
        preview = self._preview(MATRIX_YAML, run_id="run-001")
        preview_keys = [row["idempotency_key"] for row in preview["rows"]]

        def fake(operation, **kwargs):
            self.assertEqual(operation, "task_create")
            return json.dumps(
                {
                    "ok": True,
                    "code": 0,
                    "msg": "ok",
                    "data": {"task_id": "task-" + kwargs["idempotency_key"][-8:]},
                }
            )

        report, invoke = self._confirm(MATRIX_YAML, "run-001", fake)

        self.assertEqual(invoke.call_count, 6)
        self.assertIs(report["ok"], True)
        self.assertIs(report["dry_run"], False)
        self.assertEqual(report["run_id"], "run-001")
        self.assertEqual(report["count"], 6)
        self.assertEqual(report["succeeded"], 6)
        self.assertEqual(report["failed"], 0)
        self.assertNotIn("error", report)
        self.assertEqual(
            [row["idempotency_key"] for row in report["results"]], preview_keys
        )
        self.assertEqual(len(set(preview_keys)), 6)

        calls = invoke.call_args_list
        for index, (row, call, key) in enumerate(zip(report["results"], calls, preview_keys)):
            self.assertEqual(call.args, ("task_create",))
            self.assertEqual(call.kwargs["idempotency_key"], key)
            for name, value in row["params"].items():
                self.assertEqual(call.kwargs[name], value)
            self.assertEqual(row["index"], index)
            self.assertIs(row["ok"], True)
            self.assertNotIn("error", row)
            self.assertEqual(row["code"], 0)
            self.assertIn("data", row)
            self.assertNotIn("idempotency_key", row["params"])

    def test_confirm_retry_reuses_keys_and_run_id_changes_them(self):
        def fake(operation, **kwargs):
            return json.dumps({"ok": True, "code": 0, "data": {"task_id": "t"}})

        first, first_invoke = self._confirm(MATRIX_YAML, "run-001", fake)
        second, second_invoke = self._confirm(MATRIX_YAML, "run-001", fake)
        other, other_invoke = self._confirm(MATRIX_YAML, "run-002", fake)

        first_keys = [call.kwargs["idempotency_key"] for call in first_invoke.call_args_list]
        second_keys = [call.kwargs["idempotency_key"] for call in second_invoke.call_args_list]
        other_keys = [call.kwargs["idempotency_key"] for call in other_invoke.call_args_list]
        self.assertEqual(first_keys, second_keys)
        self.assertEqual(
            [row["idempotency_key"] for row in first["results"]],
            [row["idempotency_key"] for row in second["results"]],
        )
        self.assertEqual(len(set(first_keys)), 6)
        self.assertTrue(set(first_keys).isdisjoint(other_keys))
        self.assertEqual(other["run_id"], "run-002")

        reordered = """\
# Same plan, different key order and formatting.
task:
  work_server_number: 1
  repo_boot_file: train.py
  repo_full_name: team/project
  image_id: base-image
  spec_id: 1
  compute_source: GPU
  job_type: TRAIN
matrix:
  spec_id: [1, 2]
  work_server_number: [1, 2, 3]
"""
        reordered_report, reordered_invoke = self._confirm(reordered, "run-001", fake)
        self.assertEqual(
            [call.kwargs["idempotency_key"] for call in reordered_invoke.call_args_list],
            first_keys,
        )
        self.assertEqual(
            [row["idempotency_key"] for row in reordered_report["results"]], first_keys
        )

    def test_confirm_partial_failure_continues_and_retry_is_stable(self):
        yaml_text = TRAIN_TASK + "matrix:\n  spec_id: [1, 2, 3]\n"
        outcomes = [
            {"ok": True, "code": 0, "data": {"task_id": "a"}},
            {"ok": False, "error": "额度不足"},
            {"ok": True, "code": 0, "data": {"task_id": "c"}},
        ]

        def fake(operation, **kwargs):
            return json.dumps(outcomes.pop(0))

        report, invoke = self._confirm(yaml_text, "run-009", fake)

        self.assertEqual(invoke.call_count, 3)
        self.assertIs(report["ok"], False)
        self.assertEqual(report["count"], 3)
        self.assertEqual(report["succeeded"], 2)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["error"], "1 条任务创建失败")
        results = report["results"]
        self.assertEqual([row["index"] for row in results], [0, 1, 2])
        self.assertEqual([row["ok"] for row in results], [True, False, True])
        self.assertEqual(results[1]["error"], "额度不足")
        self.assertNotIn("error", results[0])
        self.assertNotIn("error", results[2])
        first_keys = [call.kwargs["idempotency_key"] for call in invoke.call_args_list]
        self.assertEqual([row["idempotency_key"] for row in results], first_keys)

        def retry_fake(operation, **kwargs):
            return json.dumps({"ok": True, "code": 0, "data": {"task_id": "retry"}})

        retried, retry_invoke = self._confirm(yaml_text, "run-009", retry_fake)
        self.assertIs(retried["ok"], True)
        self.assertEqual(retried["succeeded"], 3)
        self.assertEqual(
            [call.kwargs["idempotency_key"] for call in retry_invoke.call_args_list],
            first_keys,
        )
        self.assertEqual(
            [row["idempotency_key"] for row in retried["results"]], first_keys
        )

    def test_confirm_survives_bad_receipts_and_exceptions(self):
        yaml_text = TRAIN_TASK + "matrix:\n  spec_id: [1, 2, 3, 4]\n"
        side_effect = [
            {"ok": True, "code": 0, "data": {"task_id": "ok"}},
            None,
            RuntimeError("boom"),
            json.dumps([1, 2, 3]),
        ]

        with mock.patch.object(recipes.v4, "invoke", side_effect=side_effect) as invoke:
            report = json.loads(
                recipes.openi_task_recipe(yaml_text, confirm=True, run_id="run-bad")
            )

        self.assertEqual(invoke.call_count, 4)
        self.assertIs(report["ok"], False)
        self.assertEqual(report["count"], 4)
        self.assertEqual(report["succeeded"], 1)
        self.assertEqual(report["failed"], 3)
        self.assertEqual(report["error"], "3 条任务创建失败")
        results = report["results"]
        self.assertEqual([row["ok"] for row in results], [True, False, False, False])
        self.assertEqual(results[1]["error"], "任务创建回执无效")
        self.assertIn("RuntimeError", results[2]["error"])
        self.assertEqual(results[3]["error"], "任务创建回执无效")
        self.assertEqual([row["index"] for row in results], [0, 1, 2, 3])

    def test_invalid_yaml_text_and_size_boundaries(self):
        for bad in (None, b"task: {}", 123, {}, []):
            with self.subTest(yaml_text=bad):
                with self.assertRaises(ValueError) as caught:
                    recipes.openi_task_recipe(bad)
                self.assertIn("YAML 文本", str(caught.exception))

        with self.assertRaises(ValueError) as caught:
            recipes.openi_task_recipe("\ud800")
        self.assertIn("编码无效", str(caught.exception))

        limit = 256 * 1024 // 4
        base = DEBUG_TASK
        exact = base + "#" + "x" * (limit - len(base.encode("utf-8")) - 2) + "\n"
        self.assertEqual(len(exact.encode("utf-8")), limit)
        report = self._preview(exact)
        self.assertEqual(report["count"], 1)

        with self.assertRaises(ValueError) as caught:
            recipes.openi_task_recipe(exact + "x")
        self.assertIn("64 KiB", str(caught.exception))

    def test_invalid_run_id_and_oversized_text_never_call_platform(self):
        for bad_run_id in ("", "   ", 123, b"run", "\ud800"):
            with self.subTest(run_id=bad_run_id):
                with mock.patch.object(recipes.v4, "invoke") as invoke:
                    with self.assertRaises(ValueError):
                        recipes.openi_task_recipe(DEBUG_TASK, run_id=bad_run_id)
                    invoke.assert_not_called()

        huge = DEBUG_TASK + "#" + "x" * (64 * 1024)
        with mock.patch.object(recipes.v4, "invoke") as invoke:
            with self.assertRaises(ValueError) as caught:
                recipes.openi_task_recipe(huge, confirm=True, run_id="run-001")
            invoke.assert_not_called()
        self.assertIn("64 KiB", str(caught.exception))

    def test_invalid_documents_and_plans_are_rejected(self):
        cases = [
            ("empty", "", "包含 task"),
            ("comment_only", "# nothing here\n", "包含 task"),
            ("list_document", "- one\n- two\n", "包含 task"),
            ("task_list", "task: []\n", "task 映射"),
            ("task_null", "task: null\n", "task 映射"),
            ("unknown_top_level", DEBUG_TASK + "extra: true\n", "未知字段 extra"),
            ("bad_job_type", DEBUG_TASK.replace("DEBUG", "BOGUS"), "仅支持"),
            ("bad_spec_id", DEBUG_TASK.replace("spec_id: 1", "spec_id: 0"), "第 1 条"),
            ("missing_image", DEBUG_TASK.replace("  image_id: base-image\n", ""), "第 1 条"),
            ("bad_repo_name", TRAIN_TASK.replace("team/project", "team/project/extra"), "owner/name"),
            ("debug_boot_file", DEBUG_TASK + "  repo_boot_file: run.py\n", "第 1 条"),
            ("unknown_task_field", TRAIN_TASK + "  mystery: 1\n", "mystery"),
            ("strict_int", TRAIN_TASK.replace("spec_id: 1", 'spec_id: "1"'), "spec_id"),
            ("matrix_not_mapping", DEBUG_TASK + "matrix: [1, 2]\n", "matrix"),
            ("matrix_unknown_field", DEBUG_TASK + "matrix:\n  owner: [team]\n", "owner"),
            ("matrix_scalar_value", DEBUG_TASK + "matrix:\n  spec_id: 1\n", "取值列表"),
            ("matrix_empty_value", DEBUG_TASK + "matrix:\n  spec_id: []\n", "取值列表"),
            ("matrix_null_value", DEBUG_TASK + "matrix:\n  spec_id: null\n", "取值列表"),
            ("matrix_bad_row", TRAIN_TASK + "matrix:\n  work_server_number: [1, 0]\n", "第 2 条"),
            ("bad_yaml", "task: [unclosed\n", "YAML 无效"),
            ("unsafe_tag", "task: !secret {job_type: DEBUG}\n", "YAML 无效"),
            (
                "duplicate_task_key",
                "task:\n"
                "  job_type: DEBUG\n"
                "  job_type: TRAIN\n"
                "  compute_source: CPU\n"
                "  spec_id: 1\n"
                "  image_id: img\n",
                "重复键",
            ),
            (
                "duplicate_top_level_key",
                "task:\n"
                "  job_type: DEBUG\n"
                "  compute_source: CPU\n"
                "  spec_id: 1\n"
                "  image_id: img\n"
                "task:\n"
                "  job_type: DEBUG\n"
                "  compute_source: CPU\n"
                "  spec_id: 1\n"
                "  image_id: img\n",
                "重复键",
            ),
            (
                "alias",
                "task: &base\n"
                "  job_type: DEBUG\n"
                "  compute_source: CPU\n"
                "  spec_id: 1\n"
                "  image_id: img\n"
                "copy: *base\n",
                "别名",
            ),
            (
                "merge_key",
                "task:\n"
                "  <<: {job_type: DEBUG}\n"
                "  compute_source: CPU\n"
                "  spec_id: 1\n"
                "  image_id: img\n",
                "合并键",
            ),
            (
                "non_string_key",
                "1: value\n"
                "task:\n"
                "  job_type: DEBUG\n"
                "  compute_source: CPU\n"
                "  spec_id: 1\n"
                "  image_id: img\n",
                "字符串",
            ),
        ]
        for name, yaml_text, expected in cases:
            with self.subTest(case=name):
                with mock.patch.object(recipes.v4, "invoke") as invoke:
                    with self.assertRaises(ValueError) as caught:
                        recipes.openi_task_recipe(yaml_text)
                    invoke.assert_not_called()
                self.assertIn(expected, str(caught.exception))

    def test_missing_pyyaml_is_reported_as_value_error(self):
        with mock.patch.dict(sys.modules, {"yaml": None}):
            with self.assertRaises(ValueError) as caught:
                recipes.openi_task_recipe(DEBUG_TASK)
        self.assertIn("PyYAML", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
