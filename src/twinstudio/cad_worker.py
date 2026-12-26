"""Run CAD regeneration in a separate process.

The API must not execute the CAD kernel itself: a crash or an endless calculation would stop
the whole service, and the kernel would see the secrets of the API. The child process gets one
JSON request on stdin, an environment without application settings, and a time limit. It never
touches the event store; the parent checks the returned result before it stores anything.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import signal
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from twinstudio.cad_regeneration import CadRegenerationResult, generate_project_preview
from twinstudio.domain import ArtifactRecord, ObjectNode, ProjectSnapshot
from twinstudio.hashing import sha256_file

# Only what Python and the native CAD libraries need. Keys, passwords and the database URL of the
# API are not on this list, so the child process cannot read them.
ENVIRONMENT_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "VIRTUAL_ENV",
    "LD_LIBRARY_PATH",
    "FONTCONFIG_PATH",
    "PYTHONDONTWRITEBYTECODE",
)
STDERR_TAIL = 2000


class CadWorkerError(RuntimeError):
    """The CAD process failed; ``exception_type`` names the original cause."""

    def __init__(self, exception_type: str, message: str) -> None:
        self.exception_type = exception_type
        super().__init__(message)


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot: ProjectSnapshot
    data_dir: str
    job_id: str
    prompt: str | None = None
    dimension_overrides: dict[str, float] = Field(default_factory=dict)
    timeout_seconds: float = Field(gt=0)


class _Result(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str
    manifest_path: str
    artifacts: list[ArtifactRecord]
    objects: list[ObjectNode]
    mapped_parameters: list[str]


def _worker_environment() -> dict[str, str]:
    environment = {key: os.environ[key] for key in ENVIRONMENT_ALLOWLIST if key in os.environ}
    # The child starts in another directory, so relative import paths must become absolute.
    python_path = [str(Path(item).resolve()) for item in os.getenv("PYTHONPATH", "").split(os.pathsep) if item]
    if python_path:
        environment["PYTHONPATH"] = os.pathsep.join(python_path)
    return environment


def _command() -> list[str]:
    # -P keeps the working directory, which contains generated files, out of the import path.
    return [sys.executable, "-P", "-m", "twinstudio.cad_worker"]


def _kill(process: asyncio.subprocess.Process) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass


def _checked_result(raw: bytes, snapshot: ProjectSnapshot, data_dir: Path, job_id: str) -> CadRegenerationResult:
    response = json.loads(raw)
    if "error" in response:
        raise CadWorkerError(str(response["error"]["type"]), str(response["error"]["message"]))
    result = _Result.model_validate(response["result"])
    job_root = (data_dir / "cad-jobs" / job_id).resolve()
    if result.job_id != job_id or result.manifest_path != f"cad-jobs/{job_id}/manifest.json":
        raise ValueError("CAD process returned the result of another job")
    for artifact in result.artifacts:
        path = (data_dir / artifact.path).resolve()
        if artifact.uri not in snapshot.artifacts or job_root not in path.parents or not path.is_file():
            raise ValueError(f"CAD process returned an unexpected artifact: {artifact.path}")
        if artifact.sha256 != sha256_file(path):
            raise ValueError(f"CAD artifact does not match its digest: {artifact.path}")
    if any(item.uri not in snapshot.objects for item in result.objects):
        raise ValueError("CAD process returned an unknown object")
    return CadRegenerationResult(
        job_id=result.job_id,
        manifest_path=result.manifest_path,
        artifacts=result.artifacts,
        objects=result.objects,
        mapped_parameters=result.mapped_parameters,
    )


async def generate_project_preview_isolated(
    snapshot: ProjectSnapshot,
    data_dir: Path,
    job_id: str,
    *,
    prompt: str | None = None,
    dimension_overrides: dict[str, float] | None = None,
    timeout_seconds: float,
) -> CadRegenerationResult:
    """Generate the preview in a child process and return its checked result."""

    data_dir = data_dir.resolve()
    request = _Request(
        snapshot=snapshot,
        data_dir=str(data_dir),
        job_id=job_id,
        prompt=prompt,
        dimension_overrides=dimension_overrides or {},
        timeout_seconds=timeout_seconds,
    )
    process = await asyncio.create_subprocess_exec(
        *_command(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=data_dir,
        env=_worker_environment(),
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(request.model_dump_json().encode()), timeout_seconds
        )
    except TimeoutError as exc:
        raise CadWorkerError(
            "TimeoutError", f"CAD process exceeded its limit of {timeout_seconds:g} s and was stopped"
        ) from exc
    finally:
        # Covers the time limit, cancellation at shutdown and processes left behind by the child.
        _kill(process)
        await process.wait()
    if process.returncode != 0:
        tail = stderr.decode(errors="replace").strip()[-STDERR_TAIL:]
        raise CadWorkerError("CadProcessExit", f"CAD process ended with code {process.returncode}: {tail}")
    return await asyncio.to_thread(_checked_result, stdout, snapshot, data_dir, job_id)


def _run(raw: bytes) -> dict[str, Any]:
    request = _Request.model_validate_json(raw)
    if hasattr(signal, "alarm"):
        # The kernel ends this process even if the API has died and cannot stop it any more.
        signal.alarm(math.ceil(request.timeout_seconds) + 5)
    try:
        result = generate_project_preview(
            request.snapshot,
            Path(request.data_dir),
            request.job_id,
            prompt=request.prompt,
            dimension_overrides=request.dimension_overrides,
        )
    except Exception as exc:
        return {"error": {"type": type(exc).__name__, "message": str(exc)}}
    return {
        "result": {
            "job_id": result.job_id,
            "manifest_path": result.manifest_path,
            "artifacts": [item.model_dump(mode="json") for item in result.artifacts],
            "objects": [item.model_dump(mode="json") for item in result.objects],
            "mapped_parameters": result.mapped_parameters,
        }
    }


def main() -> int:
    # Native libraries may print to stdout. Keep the original for the result only.
    result_fd = os.dup(1)
    os.dup2(2, 1)
    response = _run(sys.stdin.buffer.read())
    with os.fdopen(result_fd, "wb") as stream:
        stream.write(json.dumps(response).encode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
