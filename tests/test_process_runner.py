import ast
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.common import process_runner
from scripts.common.process_runner import ProcessOutcome, run_cancellable


IS_WINDOWS = sys.platform == "win32"


# -------------------------------------------------
# Utilidades
# -------------------------------------------------
def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def pid_alive(pid: int) -> bool:
    if IS_WINDOWS:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return f'"{pid}"' in result.stdout

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    # Un zombi (ya terminado, pendiente de recolectar) cuenta como muerto.
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            state = handle.read().rsplit(")", 1)[1].split()[0]
        if state == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def wait_until_dead(pid: int, attempts: int = 30, delay_s: float = 0.1) -> bool:
    for _ in range(attempts):
        if not pid_alive(pid):
            return True
        time.sleep(delay_s)
    return not pid_alive(pid)


def force_kill(pid: int) -> None:
    try:
        if IS_WINDOWS:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                check=False,
            )
        else:
            import signal

            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def read_pid(path: Path) -> int | None:
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


@pytest.fixture
def tracked_pids():
    """Mata al final cualquier PID registrado, aunque el test falle."""
    pids: list[int] = []
    yield pids
    for pid in pids:
        if pid_alive(pid):
            force_kill(pid)


SELF_PID_SLEEPER = (
    "import os, sys, time\n"
    "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
    "time.sleep(60)\n"
)

GRANDCHILD_SPAWNER = (
    "import subprocess, sys, time\n"
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(sys.argv[1], 'w').write(str(p.pid))\n"
    "time.sleep(60)\n"
)

# El hijo lanza un nieto y sale con 0 sin esperarlo (POSIX: reparenting / grupo).
ORPHAN_GRANDCHILD_ON_OK_EXIT = (
    "import subprocess, sys\n"
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(sys.argv[1], 'w').write(str(p.pid))\n"
)

GRANDCHILD_IGNORES_SIGTERM = (
    "import signal, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "time.sleep(60)\n"
)

ORPHAN_GRANDCHILD_SIGTERM_IGNORER = (
    "import subprocess, sys\n"
    "p = subprocess.Popen([sys.executable, '-c', "
    + repr(GRANDCHILD_IGNORES_SIGTERM)
    + "])\n"
    "open(sys.argv[1], 'w').write(str(p.pid))\n"
)


# -------------------------------------------------
# A. Códigos de salida
# -------------------------------------------------
def test_exit_zero_is_ok():
    outcome = run_cancellable(py("pass"), timeout_s=20)

    assert isinstance(outcome, ProcessOutcome)
    assert outcome.status == "ok"
    assert outcome.returncode == 0
    assert outcome.duration_s >= 0


def test_exit_three_is_error_with_returncode():
    outcome = run_cancellable(py("import sys; sys.exit(3)"), timeout_s=20)

    assert outcome.status == "error"
    assert outcome.returncode == 3


def test_stderr_tail_contains_child_message():
    outcome = run_cancellable(
        py("import sys; sys.stderr.write('fallo-unico'); sys.exit(1)"),
        timeout_s=20,
    )
    assert outcome.status == "error"
    assert "fallo-unico" in outcome.stderr_tail


def test_outcome_is_frozen():
    outcome = run_cancellable(py("pass"), timeout_s=20)
    with pytest.raises(Exception):
        outcome.status = "otro"


# -------------------------------------------------
# B. Timeout
# -------------------------------------------------
def test_timeout_terminates_the_process():
    started = time.monotonic()
    outcome = run_cancellable(py("import time; time.sleep(60)"), timeout_s=1)
    elapsed = time.monotonic() - started

    assert outcome.status == "timeout"
    assert elapsed < 6
    assert outcome.returncode is not None  # el proceso terminó y se recolectó
    assert outcome.returncode != 0


# -------------------------------------------------
# C. Cancelación
# -------------------------------------------------
def test_cancellation_returns_cancelled_without_raising():
    t0 = time.monotonic()

    def is_cancelled():
        return time.monotonic() - t0 >= 0.5

    started = time.monotonic()
    outcome = run_cancellable(
        py("import time; time.sleep(60)"),
        timeout_s=30,
        is_cancelled=is_cancelled,
    )
    elapsed = time.monotonic() - started

    assert outcome.status == "cancelled"
    assert elapsed < 5
    assert outcome.returncode is not None


def test_cancelled_before_start_still_cleans_up():
    outcome = run_cancellable(
        py("import time; time.sleep(60)"),
        timeout_s=30,
        is_cancelled=lambda: True,
    )
    assert outcome.status == "cancelled"
    assert outcome.returncode is not None


# -------------------------------------------------
# D. Nietos
# -------------------------------------------------
def test_grandchild_is_killed_on_timeout(tmp_path, tracked_pids):
    pid_file = tmp_path / "nieto.pid"

    outcome = run_cancellable(
        [sys.executable, "-c", GRANDCHILD_SPAWNER, str(pid_file)],
        timeout_s=4,
    )

    grandchild = read_pid(pid_file)
    assert grandchild is not None, "el hijo no llegó a lanzar al nieto a tiempo"
    tracked_pids.append(grandchild)

    assert outcome.status == "timeout"
    assert wait_until_dead(grandchild), "el nieto sigue vivo tras el timeout"


def test_grandchild_is_killed_on_cancel(tmp_path, tracked_pids):
    pid_file = tmp_path / "nieto.pid"

    outcome = run_cancellable(
        [sys.executable, "-c", GRANDCHILD_SPAWNER, str(pid_file)],
        timeout_s=30,
        is_cancelled=lambda: read_pid(pid_file) is not None,
    )

    grandchild = read_pid(pid_file)
    assert grandchild is not None
    tracked_pids.append(grandchild)

    assert outcome.status == "cancelled"
    assert wait_until_dead(grandchild), "el nieto sigue vivo tras cancelar"


def test_unexpected_exception_in_callback_still_terminates_child(tmp_path, tracked_pids):
    pid_file = tmp_path / "hijo.pid"

    def is_cancelled():
        if read_pid(pid_file) is not None:
            raise RuntimeError("fallo inesperado")
        return False

    with pytest.raises(RuntimeError):
        run_cancellable(
            [sys.executable, "-c", SELF_PID_SLEEPER, str(pid_file)],
            timeout_s=30,
            is_cancelled=is_cancelled,
        )

    child = read_pid(pid_file)
    assert child is not None
    tracked_pids.append(child)
    assert wait_until_dead(child), "el hijo sigue vivo tras la excepción"


# -------------------------------------------------
# D2. POSIX: descendientes tras salida normal del líder
# -------------------------------------------------
@pytest.mark.skipif(IS_WINDOWS, reason="garantía POSIX del grupo de procesos")
def test_posix_orphan_grandchild_killed_after_parent_exits_ok(tmp_path, tracked_pids):
    pid_file = tmp_path / "nieto.pid"

    outcome = run_cancellable(
        [sys.executable, "-c", ORPHAN_GRANDCHILD_ON_OK_EXIT, str(pid_file)],
        timeout_s=30,
    )

    grandchild = read_pid(pid_file)
    assert grandchild is not None, "el hijo no llegó a escribir el PID del nieto"
    tracked_pids.append(grandchild)

    assert outcome.status == "ok"
    assert outcome.returncode == 0
    assert wait_until_dead(grandchild), "el nieto sigue vivo tras salida ok del hijo"


@pytest.mark.skipif(IS_WINDOWS, reason="garantía POSIX del grupo de procesos")
def test_posix_sigterm_ignoring_grandchild_still_dies(tmp_path, tracked_pids):
    pid_file = tmp_path / "nieto.pid"

    started = time.monotonic()
    outcome = run_cancellable(
        [sys.executable, "-c", ORPHAN_GRANDCHILD_SIGTERM_IGNORER, str(pid_file)],
        timeout_s=30,
    )
    elapsed = time.monotonic() - started

    grandchild = read_pid(pid_file)
    assert grandchild is not None
    tracked_pids.append(grandchild)

    assert outcome.status == "ok"
    assert outcome.returncode == 0
    assert elapsed < 6
    assert wait_until_dead(grandchild), "el nieto resistente a SIGTERM sigue vivo"


# -------------------------------------------------
# Windows: respaldo si taskkill no termina el proceso
# -------------------------------------------------
@pytest.mark.skipif(not IS_WINDOWS, reason="comportamiento Windows")
def test_windows_taskkill_failure_falls_back_to_proc_kill(monkeypatch):
    killed = []

    class FakeProc:
        pid = 4242

        def poll(self):
            return None

        def kill(self):
            killed.append(True)

        def wait(self, timeout=None):
            return 0

    proc = FakeProc()

    def fake_run(*_args, **_kwargs):
        class Result:
            returncode = 1

        return Result()

    monkeypatch.setattr(process_runner.subprocess, "run", fake_run)
    process_runner._terminate_windows_tree(proc)

    assert killed == [True]


# -------------------------------------------------
# E. stderr grande
# -------------------------------------------------
def test_large_stderr_does_not_block():
    started = time.monotonic()
    outcome = run_cancellable(
        py("import sys; sys.stderr.write('x' * 5_000_000)"),
        timeout_s=20,
    )
    elapsed = time.monotonic() - started

    assert outcome.status == "ok"
    assert outcome.returncode == 0
    assert elapsed < 20
    assert 0 < len(outcome.stderr_tail) <= 2048


def test_stderr_tail_keeps_the_end_and_replaces_invalid_bytes():
    code = (
        "import sys\n"
        "sys.stderr.buffer.write(b'inicio' + b'a' * 10000 + b'\\xff\\xfe' + b'FIN')\n"
    )
    outcome = run_cancellable(py(code), timeout_s=20)

    assert outcome.status == "ok"
    assert len(outcome.stderr_tail) <= 2048
    assert outcome.stderr_tail.endswith("FIN")
    assert "inicio" not in outcome.stderr_tail
    assert "\ufffd" in outcome.stderr_tail


# -------------------------------------------------
# F. Arranque fallido
# -------------------------------------------------
def test_missing_executable_is_start_failed(tmp_path):
    missing = str(tmp_path / "no_existe_ejecutable_xyz")
    outcome = run_cancellable([missing], timeout_s=5)

    assert outcome.status == "start_failed"
    assert outcome.returncode is None


def test_invalid_cwd_is_start_failed(tmp_path):
    outcome = run_cancellable(
        py("pass"), timeout_s=5, cwd=str(tmp_path / "no_existe_dir")
    )
    assert outcome.status == "start_failed"


# -------------------------------------------------
# Parámetros
# -------------------------------------------------
def test_env_and_cwd_are_passed_to_child(tmp_path):
    out_file = tmp_path / "salida.txt"
    code = (
        "import os, sys\n"
        "open(sys.argv[1], 'w').write(os.environ.get('RUNNER_TEST_VAR', '') + '|' + os.getcwd())\n"
    )
    env = dict(os.environ, RUNNER_TEST_VAR="valor")
    outcome = run_cancellable(
        [sys.executable, "-c", code, str(out_file)],
        timeout_s=20,
        env=env,
        cwd=str(tmp_path),
    )

    assert outcome.status == "ok"
    value, cwd = out_file.read_text().split("|", 1)
    assert value == "valor"
    assert os.path.samefile(cwd, tmp_path)


# -------------------------------------------------
# G. Imports
# -------------------------------------------------
def test_module_only_imports_stdlib_and_ocr_runtime():
    with open(process_runner.__file__, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())

    allowed_project = {"scripts.common.ocr_runtime"}
    stdlib = set(sys.stdlib_module_names)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in stdlib, alias.name
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module in allowed_project:
                continue
            assert module.split(".")[0] in stdlib, module
