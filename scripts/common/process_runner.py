"""
Ejecutor genérico de procesos externos con timeout, cancelación y
terminación del árbol de procesos.

Lógica pura: solo biblioteca estándar (más las utilidades puras de
``scripts.common.ocr_runtime``). Sin logger, sin config, sin Tkinter.

Diseño:
- ``shell=False``, ``stdin`` y ``stdout`` a DEVNULL.
- ``stderr`` va a un archivo temporal, nunca a un PIPE: si el hijo escribe
  mucho, no se bloquea por un pipe lleno.
- El hijo se lanza en su propia sesión/grupo (POSIX) o grupo de procesos
  (Windows) para poder terminar también a sus descendientes.
- Siempre se hace un ``wait()`` final del Popen (bloque ``finally``), incluso
  si salta una excepción inesperada (p. ej. en ``is_cancelled``).

Garantía: en macOS/Linux, al volver ningún proceso del grupo sigue vivo,
sea cual sea el resultado. Limitación en Windows: si el proceso principal sale
por sí mismo, los descendientes que haya dejado no se pueden localizar con
taskkill /T (sin Job Objects); se verifica con el navegador real en CI
(sprint 10.3).

Nota: el patrón de terminación se copia de ``scripts/pdf/ocr_pdf.py``;
unificarlo queda como deuda técnica para S12/S13.
"""

import os
import platform
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Callable, Optional

from scripts.common.ocr_runtime import popen_creationflags, should_start_new_session


STDERR_TAIL_CHARS = 2048
_STDERR_TAIL_READ_BYTES = STDERR_TAIL_CHARS * 4  # margen para UTF-8 multibyte

_TERM_WAIT_S = 3.0          # espera tras SIGTERM antes de SIGKILL
_FINAL_WAIT_S = 5.0         # wait() final tras terminar
_TASKKILL_TIMEOUT_S = 10.0
_TERM_POLL_S = 0.05

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_TIMEOUT = "timeout"
STATUS_CANCELLED = "cancelled"
STATUS_START_FAILED = "start_failed"


@dataclass(frozen=True)
class ProcessOutcome:
    """
    Resultado de ``run_cancellable``.

    status: "ok" | "error" | "timeout" | "cancelled" | "start_failed"
    returncode: código de salida o None si no llegó a arrancar / no se obtuvo.
    duration_s: segundos transcurridos.
    stderr_tail: últimos 2048 caracteres de stderr (errors="replace").

    ADVERTENCIA: ``stderr_tail`` puede contener rutas y URLs. NUNCA debe
    registrarse en logs ni mostrarse sin redactar.
    """
    status: str
    returncode: Optional[int]
    duration_s: float
    stderr_tail: str = ""


def _is_windows() -> bool:
    return platform.system() == "Windows"


# -------------------------------------------------
# Terminación del árbol
# -------------------------------------------------
def _terminate_windows_tree(proc: subprocess.Popen) -> None:
    """taskkill /F /T directo (Chrome no responde con fiabilidad a CTRL_BREAK)."""
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_TASKKILL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass

    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass

    try:
        proc.wait(timeout=_FINAL_WAIT_S)
    except subprocess.TimeoutExpired:
        pass


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_posix_group(proc: subprocess.Popen) -> None:
    """SIGTERM al grupo, espera hasta 3 s y SIGKILL si queda algo vivo."""
    pgid = proc.pid  # start_new_session=True => pgid == pid

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except (PermissionError, OSError):
        try:
            proc.terminate()
        except ProcessLookupError:
            pass

    # Esperar a que desaparezca TODO el grupo (aunque el líder ya haya salido).
    deadline = time.monotonic() + _TERM_WAIT_S
    while time.monotonic() < deadline:
        if not _group_exists(pgid):
            break
        time.sleep(_TERM_POLL_S)
    else:
        try:
            os.killpg(pgid, signal.SIGKILL)  # type: ignore[attr-defined]
        except ProcessLookupError:
            pass
        except (PermissionError, OSError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    try:
        proc.wait(timeout=_FINAL_WAIT_S)
    except subprocess.TimeoutExpired:
        pass


def _terminate_tree(proc: subprocess.Popen) -> None:
    if _is_windows():
        if proc.poll() is None:
            _terminate_windows_tree(proc)
        return

    if proc.poll() is None or _group_exists(proc.pid):
        _terminate_posix_group(proc)


# -------------------------------------------------
# stderr
# -------------------------------------------------
def _read_stderr_tail(stderr_file) -> str:
    try:
        stderr_file.flush()
        size = stderr_file.seek(0, os.SEEK_END)
        start = max(0, size - _STDERR_TAIL_READ_BYTES)
        stderr_file.seek(start)
        data = stderr_file.read()
    except (OSError, ValueError):
        return ""

    if start > 0:
        # Descarta bytes de continuación UTF-8 de un carácter cortado.
        skip = 0
        while skip < len(data) and (data[skip] & 0xC0) == 0x80:
            skip += 1
        data = data[skip:]

    return data.decode("utf-8", errors="replace")[-STDERR_TAIL_CHARS:]


# -------------------------------------------------
# API pública
# -------------------------------------------------
def run_cancellable(
    cmd: list[str],
    *,
    timeout_s: float,
    is_cancelled: Optional[Callable[[], bool]] = None,
    poll_interval_s: float = 0.1,
    env: Optional[dict] = None,
    cwd: Optional[str] = None,
) -> ProcessOutcome:
    """
    Ejecuta ``cmd`` (shell=False) con timeout y cancelación cooperativa.

    Devuelve siempre un ``ProcessOutcome``; no lanza ``CancelledByUser`` (si se
    cancela devuelve status "cancelled" y quien llama decide) ni propaga
    errores de arranque (status "start_failed").

    Al agotar el timeout o cancelar se termina el ÁRBOL de procesos.

    Garantía: en macOS/Linux, al volver ningún proceso del grupo sigue vivo,
    sea cual sea el resultado. Limitación en Windows: si el proceso principal
    sale por sí mismo, los descendientes que haya dejado no se pueden localizar
    con taskkill /T (sin Job Objects); se verifica con el navegador real en CI
    (sprint 10.3).

    ``stderr_tail`` puede contener rutas y URLs: NUNCA se registra en logs.
    """
    t0 = time.monotonic()

    stderr_file = tempfile.TemporaryFile()
    try:
        kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": stderr_file,
            "shell": False,
            "env": env,
            "cwd": cwd,
        }
        if should_start_new_session():
            kwargs["start_new_session"] = True
        creationflags = popen_creationflags()
        if creationflags:
            kwargs["creationflags"] = creationflags

        try:
            proc = subprocess.Popen(cmd, **kwargs)
        except (OSError, ValueError):
            return ProcessOutcome(
                status=STATUS_START_FAILED,
                returncode=None,
                duration_s=time.monotonic() - t0,
                stderr_tail="",
            )

        status: Optional[str] = None
        try:
            while proc.poll() is None:
                if is_cancelled is not None and is_cancelled():
                    status = STATUS_CANCELLED
                    break

                remaining = timeout_s - (time.monotonic() - t0)
                if remaining <= 0:
                    status = STATUS_TIMEOUT
                    break

                time.sleep(max(0.0, min(poll_interval_s, remaining)))

            if status is not None:
                _terminate_tree(proc)
        finally:
            # Ante cualquier excepción: no dejar procesos vivos ni sin wait().
            try:
                _terminate_tree(proc)
            finally:
                try:
                    proc.wait(timeout=_FINAL_WAIT_S)
                except subprocess.TimeoutExpired:
                    pass

        if status is None:
            status = STATUS_OK if proc.returncode == 0 else STATUS_ERROR

        return ProcessOutcome(
            status=status,
            returncode=proc.returncode,
            duration_s=time.monotonic() - t0,
            stderr_tail=_read_stderr_tail(stderr_file),
        )
    finally:
        stderr_file.close()
