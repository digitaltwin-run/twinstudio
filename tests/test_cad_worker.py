from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from twinstudio import cad_worker
from twinstudio.cad_worker import CadWorkerError, generate_project_preview_isolated
from twinstudio.domain import ProjectSnapshot
from twinstudio.hashing import sha256_file

ROOT = Path(__file__).resolve().parents[1]
JOB = "cad-worker-test"


@pytest.fixture
def snapshot() -> ProjectSnapshot:
    return ProjectSnapshot.model_validate_json(
        (ROOT / "examples" / "rpi5-camera3" / "project.json").read_text(encoding="utf-8")
    )


def _run(snapshot: ProjectSnapshot, data_dir: Path, timeout: float = 120):
    return asyncio.run(
        generate_project_preview_isolated(snapshot, data_dir, JOB, timeout_seconds=timeout)
    )


def _use_script(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    monkeypatch.setattr(cad_worker, "_command", lambda: [sys.executable, "-c", code])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    return not (stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] == "Z")


def test_preview_is_generated_by_the_child_process(snapshot: ProjectSnapshot, tmp_path: Path) -> None:
    # A module in the data directory must not be imported by the child.
    (tmp_path / "cadquery.py").write_text("raise RuntimeError('planted module was imported')")
    result = _run(snapshot, tmp_path)
    assert result.job_id == JOB
    assert len(result.artifacts) == 5 and len(result.objects) == 2
    for artifact in result.artifacts:
        assert sha256_file(tmp_path / artifact.path) == artifact.sha256


def test_child_process_does_not_receive_api_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LITELLM_API_KEY", "JWT_SECRET", "DATABASE_URL", "SMTP_PASSWORD", "MQTT_PASSWORD"):
        monkeypatch.setenv(name, "secret-value")
    monkeypatch.setenv("PYTHONPATH", "src")
    environment = cad_worker._worker_environment()
    assert "secret-value" not in environment.values()
    assert set(environment) <= {*cad_worker.ENVIRONMENT_ALLOWLIST, "PYTHONPATH"}
    assert environment["PYTHONPATH"] == str(Path("src").resolve())


def test_original_error_type_is_reported(snapshot: ProjectSnapshot, tmp_path: Path) -> None:
    for uri in [uri for uri in snapshot.objects if uri.endswith("/part/lid")]:
        del snapshot.objects[uri]
    with pytest.raises(CadWorkerError, match="no parametric housing object") as caught:
        _run(snapshot, tmp_path)
    assert caught.value.exception_type == "ValueError"


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_time_limit_stops_the_whole_process_group(
    snapshot: ProjectSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_script(
        monkeypatch,
        "import os,subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
        "open('pids','w').write(f'{os.getpid()} {child.pid}')\n"
        "time.sleep(60)",
    )
    with pytest.raises(CadWorkerError, match="exceeded its limit") as caught:
        _run(snapshot, tmp_path, timeout=5)
    assert caught.value.exception_type == "TimeoutError"
    pids = [int(item) for item in (tmp_path / "pids").read_text().split()]
    deadline = time.monotonic() + 5
    while any(map(_alive, pids)) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not any(map(_alive, pids))


def test_crash_of_the_child_is_an_error(
    snapshot: ProjectSnapshot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_script(monkeypatch, "import sys; sys.stdin.read(); sys.stderr.write('kernel failed'); sys.exit(7)")
    with pytest.raises(CadWorkerError, match="code 7: kernel failed") as caught:
        _run(snapshot, tmp_path)
    assert caught.value.exception_type == "CadProcessExit"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"job_id": "another-job"}, "another job"),
        ({"path": "secret.txt"}, "unexpected artifact"),
        ({"path": f"cad-jobs/{JOB}/../../secret.txt"}, "unexpected artifact"),
        ({"uri": "poa://demo/demo-rpi5@main/artifact/unknown"}, "unexpected artifact"),
        ({"sha256": "0" * 64}, "does not match its digest"),
    ],
)
def test_result_is_checked_before_use(
    snapshot: ProjectSnapshot, tmp_path: Path, change: dict[str, str], message: str
) -> None:
    (tmp_path / "secret.txt").write_text("not a CAD file")
    generated = tmp_path / "cad-jobs" / JOB / "base.stl"
    generated.parent.mkdir(parents=True)
    generated.write_text("solid")
    artifact = {
        **next(iter(snapshot.artifacts.values())).model_dump(mode="json"),
        "path": f"cad-jobs/{JOB}/base.stl",
        "sha256": sha256_file(generated),
    }
    result = {
        "job_id": change.get("job_id", JOB),
        "manifest_path": f"cad-jobs/{JOB}/manifest.json",
        "artifacts": [artifact],
        "objects": [],
        "mapped_parameters": [],
    }

    def check() -> object:
        raw = json.dumps({"result": result}).encode()
        return cad_worker._checked_result(raw, snapshot, tmp_path, JOB)

    if "job_id" not in change:
        assert check()
        artifact.update(change)
    with pytest.raises(ValueError, match=message):
        check()
