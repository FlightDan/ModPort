# ModPort 2.0.0 (`workflow v1`, `dispatcher-sdk==0.9.0.dev2`)

- Dev env: `.venv/bin/python -m pip install --no-deps -e .`
- Focused tests: `.venv/bin/python -m unittest discover -s tests -p 'test_<module>.py' -v`
- Linter & wheel: `.venv/bin/python scripts/lint_repo_invariants.py` && `.venv/bin/python -m pip wheel --no-deps . -w dist`
- Never add SHA-1/SHA-256/checksum/fingerprint verification unless explicitly requested.
- Never edit SDK SQLite DBs directly, import `legacy/deployments/`, generate/run source test harnesses, or count skipped/unexecuted target cases as passed.
- Keep `docs/` free of `devdoc/`/`legacy/` links; preserve `devdoc/SDK_DEFECTS.md`; superseded Runs and intermediate build workspaces may be cleaned up once target repo and build outputs are saved.
- User `check` authorizes diagnose -> fix -> verify -> resume via supported continuation -> stop monitoring; routine Run checks wait >=30 min.
- Report verified vs unverified scope honestly; fix shared framework code rather than hardcoding mod-specific cases.
- Record any discovered SDK defect in `devdoc/SDK_DEFECTS.md` (observed failure, triggering conditions, evidence, SDK version; separate confirmed from hypothesis).
