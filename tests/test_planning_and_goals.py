"""Unit goal projection (@step goal_prepare) and working goal session tests."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from modport.development import step_plan_lock
from modport.goal_planning import build_unit_goal_doc, matches_owned_pattern, relative_path
from modport.working_goal import update_working_goal_workspace, validate_working_goal
from tests.support.builders import make_run_root, make_step_context


class GoalPrepareStepTests(unittest.TestCase):
    def test_relative_path_and_matches_owned_pattern_enforce_safe_task_boundaries(self) -> None:
        self.assertEqual("src/main/java/Mod.java", relative_path("src/main/java/Mod.java"))
        for bad in ("", "/abs/path.java", "../escape.java", "a\\b.java", "a/./b.java"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                relative_path(bad)
        self.assertTrue(matches_owned_pattern("src/main/java/Mod.java", "src/main/**"))
        self.assertTrue(matches_owned_pattern("src/main/java/Mod.java", "src/main/java/*.java"))
        self.assertFalse(matches_owned_pattern("src/main/java/sub/Sub.java", "src/main/java/*.java"))
        self.assertTrue(matches_owned_pattern("src/main/java/sub/Sub.java", "src/main/java/**/*.java"))
        self.assertFalse(matches_owned_pattern("src/test/java/ModTest.java", "src/main/**"))

    def test_step_goal_prepare_projects_unit_goal_from_normalized_plan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root, sha = make_run_root(Path(td), run_id="goal-prep-1")
            plan_doc = {
                "schema_version": 1,
                "tasks": [
                    {
                        "id": "unit_reg",
                        "objective": "Migrate DeferredRegister entries",
                        "owned_paths": ["src/main/java/reg/**"],
                        "dependencies": [],
                        "acceptance": ["Compiles cleanly"],
                    }
                ],
            }
            ctx = make_step_context(
                root,
                ticket_id="plan_lock",
                role="plan_lock",
                base_sha=sha,
                input_artifacts={
                    "development_plan_raw": (json.dumps(plan_doc), ".modport/in/development-plan.json"),
                    "migration_plan_doc": ("# plan\n", ".modport/in/migration-plan.md"),
                    "dependency_plan_doc": ("# dep\n", ".modport/in/dependency-plan.md"),
                    "migration_inventory": (json.dumps({"issues": []}), ".modport/in/migration-inventory.json"),
                    "locked_manifest": (json.dumps({"java_version": 21}), ".modport/in/locked-manifest.json"),
                },
            )
            out = step_plan_lock.fn(ctx, plan={"task_count": 1, "task_ids": ["unit_reg"]}, inventory={}, env={})
            self.assertEqual(["unit_reg"], out["unit_ids"])
            locked = json.loads((ctx.workspace / ".modport/out/development-plan.json").read_text(encoding="utf-8"))
            goal = locked["unit_goals"]["unit_reg"]
            self.assertEqual(["src/main/java/reg/**"], goal["owned_paths"])
            direct = build_unit_goal_doc(ctx.workspace, plan_doc=plan_doc, unit="unit_reg")
            self.assertEqual("Migrate DeferredRegister entries", direct["objective"])


class WorkingGoalSessionTests(unittest.TestCase):
    def test_workspace_working_goal_appends_revisions_preserves_original_objective_and_rejects_bad_workspaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ephem-ws"
            missing = update_working_goal_workspace(ws, {"objective": "Step 1", "reason": "Before mkdir"})
            self.assertTrue(missing["isError"])

            ws.mkdir(parents=True, exist_ok=True)
            first = update_working_goal_workspace(
                ws,
                {"objective": "Build runnable jar", "reason": "Initial checkpoint", "next_steps": ["Run gradle build"]},
            )
            self.assertFalse(first["isError"], first)
            self.assertEqual(1, first["value"]["working_goal"]["revision"])

            updated = update_working_goal_workspace(
                ws,
                {
                    "objective": "Verify packaged jar",
                    "reason": "Build succeeded",
                    "completed_steps": ["Ran gradle build"],
                    "next_steps": ["Check neoforge.mods.toml"],
                },
            )
            self.assertFalse(updated["isError"], updated)
            self.assertEqual(2, updated["value"]["working_goal"]["revision"])
            saved = json.loads((ws / ".modport/working-goal.json").read_text(encoding="utf-8"))
            self.assertEqual("Build runnable jar", saved["original_objective"])
            self.assertEqual("Verify packaged jar", saved["current"]["objective"])
            self.assertEqual(2, len(saved["revisions"]))

            link_ws = root / "symlink-ws"
            link_ws.symlink_to(ws)
            self.assertTrue(update_working_goal_workspace(link_ws, {"objective": "Escape", "reason": "Bad"})["isError"])
            with self.assertRaises(ValueError):
                validate_working_goal({"objective": "", "reason": "Empty objective"})


if __name__ == "__main__":
    unittest.main()
