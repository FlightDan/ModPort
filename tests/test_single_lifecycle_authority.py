"""Unit tests for Single Lifecycle Authority (lifecycle.py)."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

import sqlalchemy as sa
from dispatcher_sdk.core._tables import sdk_invocations

from modport.lifecycle import (
    cancel_run,
    continue_run,
    import_research,
    read_business_progress_key_readonly,
    read_driver_observation_readonly,
    read_run_config_readonly,
    recover_run,
    reopen_run,
)
from modport.sdk_workflows import open_modport_workflow_engine


class SingleLifecycleAuthorityTests(unittest.TestCase):
    def _seed_run(self, root: Path, run_id: str = "run-1") -> None:
        root.mkdir(parents=True, exist_ok=True)
        (root / "run.json").write_text(
            json.dumps({"run_id": run_id, "generation": 1, "request": {"mod_id": "sample"}}, indent=2) + "\n",
            encoding="utf-8",
        )
        eng = open_modport_workflow_engine(root, enable_dbos=False)
        try:
            eng.store.create_or_get_run(run_id, "modport_migration_workflow", {"run_id": run_id})
        finally:
            eng.close()

    def test_cancel_cascades_invocations_without_agent_app_and_blocks_reopen(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            self._seed_run(root, "run-cancel")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                now = time.time()
                with eng.db.begin() as conn:
                    conn.execute(
                        sa.insert(sdk_invocations).values(
                            invocation_id="coder-inv-1",
                            request_id="req-1",
                            run_id="run-cancel",
                            agent="coder",
                            state="running",
                            parent_invocation_id=None,
                            session_id="s1",
                            input_json="{}",
                            output_json=None,
                            artifacts_json="{}",
                            error_json=None,
                            metadata_json="{}",
                            cancel_requested=0,
                            deadline=now + 600.0,
                            created_at=now,
                            updated_at=now,
                        )
                    )
            finally:
                eng.close()

            res = cancel_run(root, "run-cancel", reason="operator_cancel")
            self.assertEqual("cancelled", res["status"])

            eng2 = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                with eng2.db.connect() as conn:
                    flag = conn.execute(
                        sa.select(sdk_invocations.c.cancel_requested).where(sdk_invocations.c.invocation_id == "coder-inv-1")
                    ).scalar_one()
                    self.assertEqual(1, int(flag))
            finally:
                eng2.close()

            with self.assertRaisesRegex(ValueError, "cancelled"):
                reopen_run(root, "run-cancel", reason="try reopen")

    def test_continue_persists_and_rotates_runtime_selection_and_rejects_budget_extension(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            self._seed_run(root, "run-cont")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.update_run_status("run-cont", "failed", error={"type": "Err", "message": "boom"})
            finally:
                eng.close()

            with self.assertRaisesRegex(ValueError, "budget"):
                continue_run(root, "run-cont", reason="extend", max_seconds=99999)

            ids = []
            for isolate in (True, False, True):
                eng = open_modport_workflow_engine(root, enable_dbos=False)
                try:
                    eng.store.update_run_status("run-cont", "failed", error={"type": "Err", "message": "boom"})
                finally:
                    eng.close()
                continue_run(root, "run-cont", reason="resume", isolate_test_runtime=isolate)
                cfg = read_run_config_readonly(root, "run-cont")
                ids.append(cfg["target_runtime_selection"]["environment_id"])

            self.assertEqual(ids[0], ids[1])
            self.assertNotEqual(ids[1], ids[2])
            self.assertEqual(32, len(ids[2]))

    def test_recover_cancels_only_research_when_requested_and_import_research_unblocks(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            self._seed_run(root, "run-rec")
            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                for role in ("architect", "coder"):
                    tid = f"root/{role}"
                    eng.store.register_or_invalidate_ticket(
                        run_id="run-rec", ticket_id=tid, scope_path="root", role=role,
                        instance_key=None, kind="role", reworkable=True, owner_loop_key=None,
                        input_digest=tid, input_lineage=[], payload={"args": [], "kwargs": {}},
                    )
                    eng.store.claim_ticket_for_execution("run-rec", tid, 1)
            finally:
                eng.close()

            out = recover_run(root, "run-rec", cancel_interrupted_research=True)
            self.assertEqual(["root/architect"], out["cancelled_research_tickets"])
            self.assertEqual(["root/coder"], out["requeued_tickets"])

            obs = read_driver_observation_readonly(root, "run-rec")
            self.assertIn("research_cancelled:root/architect", obs["open_waits"])

            with self.assertRaisesRegex(ValueError, "missing required declared artifacts"):
                import_research(
                    root,
                    "run-rec",
                    ticket_id="root/architect",
                    data={"product_state": "empty_valid", "preparation_status": "verified_existing", "changed_paths": []},
                    artifacts={},
                )

            import_research(
                root,
                "run-rec",
                ticket_id="root/architect",
                data={"product_state": "empty_valid", "preparation_status": "verified_existing", "changed_paths": []},
                artifacts={
                    "background_doc": ("# Imported\n", ".modport/background.md"),
                    "env_prepare_doc": ("# Env\n", ".modport/env-prepare.md"),
                    "build_preparation_result": ('{"product_state":"empty_valid"}', ".modport/out/build-preparation-result.json"),
                },
            )
            obs_after = read_driver_observation_readonly(root, "run-rec")
            self.assertEqual([], obs_after["open_waits"])

    def test_business_progress_key_ignores_reopen_epoch_bumps(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            self._seed_run(root, "run-prog")
            self.assertEqual((), read_business_progress_key_readonly(root, "run-prog"))

            eng = open_modport_workflow_engine(root, enable_dbos=False)
            try:
                eng.store.register_or_invalidate_ticket(
                    run_id="run-prog", ticket_id="root/source", scope_path="root", role="source",
                    instance_key=None, kind="step", reworkable=False, owner_loop_key=None,
                    input_digest="d1", input_lineage=[], payload={"args": [], "kwargs": {}},
                )
                eng.store.claim_ticket_for_execution("run-prog", "root/source", 1)
                eng.store.settle_ticket(
                    run_id="run-prog", ticket_id="root/source", rev=1, role="source",
                    instance_key=None, input_digest="d1", input_lineage=[], data={"ok": True},
                    artifacts={}, git_commit=None, session_id=None, invocation_id="step:1",
                )
                eng.store.update_run_status("run-prog", "failed", error={"type": "Crash", "message": "died"})
            finally:
                eng.close()

            key_before = read_business_progress_key_readonly(root, "run-prog")
            self.assertEqual((("root/source", 1),), key_before)

            reopen_run(root, "run-prog", reason="watchdog retry 1")
            key_after = read_business_progress_key_readonly(root, "run-prog")
            self.assertEqual(key_before, key_after)


if __name__ == "__main__":
    unittest.main()
