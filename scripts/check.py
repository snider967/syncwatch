"""Run every check CI runs, locally, in one command:

    uv run python -m scripts.check            # SQLite
    uv run python -m scripts.check --postgres postgresql://user:pass@localhost:5432/db

Stops at the first failure and says which step failed.
"""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def step(name: str, cmd: list[str], env: dict[str, str] | None = None) -> None:
    start = time.perf_counter()
    print(f"==> {name}", flush=True)
    result = subprocess.run(cmd, cwd=ROOT, env={**os.environ, **(env or {})})  # noqa: S603  (fixed commands only)
    if result.returncode != 0:
        print(f"FAILED: {name}")
        sys.exit(result.returncode)
    print(f"    ok ({time.perf_counter() - start:.1f}s)")


def main(argv: list[str]) -> None:
    uv = ["uv", "run"]
    step("Lint", [*uv, "ruff", "check", "."])
    step("Format", [*uv, "ruff", "format", "--check", "."])
    step("Types", [*uv, "mypy"])
    step("Tests + coverage", [*uv, "pytest", "--cov=app", "--cov-fail-under=90", "-q"])
    with tempfile.TemporaryDirectory() as tmp:
        db = {"DATABASE_URL": f"sqlite:///{Path(tmp, 'check.db').as_posix()}"}
        step("Migrations match models", [*uv, "alembic", "upgrade", "head"], db)
        step("Alembic check", [*uv, "alembic", "check"], db)
    if len(argv) == 3 and argv[1] == "--postgres":
        step("Tests on Postgres", [*uv, "pytest", "-q"], {"TEST_DATABASE_URL": argv[2]})
    print("\nAll checks passed.")


if __name__ == "__main__":
    main(sys.argv)
