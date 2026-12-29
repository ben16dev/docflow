SCRIPT_META = {
    "name": "EML a PDF",
    "category": "CONVERSIÓN"
}
 
import html as html_lib
import os
import platform
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from email import policy
from email.parser import BytesParser
from email.header import decode_header

import fitz  # PyMuPDF

from config import get_ruta
from logger import logger

from scripts.common import process_runner
from scripts.common.filenames import resolve_conflict, sanitize_filename
from scripts.common.results import build_result, build_cancelled_result
from scripts.eml.eml_html_safe import (
    BLOCK_ACTIVE,
    BLOCK_REMOTE,
    BLOCK_SCRIPT,
    SanitizeResult,
    collect_cid_images,
    sanitize_email_html,
)


# Códigos que indican contenido externo real. El resto (meta, base, formularios,
# atributos de evento, enlaces inseguros, cid sin resolver) se bloquea igual,
# pero aparece en casi cualquier correo de Outlook y no justifica el aviso.
REMOTE_BLOCK_CODES = frozenset({BLOCK_REMOTE, BLOCK_SCRIPT, BLOCK_ACTIVE})


# -------------------------------------------------
# Chrome / Edge autodetect (multiplataforma)
# -------------------------------------------------
_HEADLESS_BROWSER_CACHE = None


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _register_candidate(candidates: list[Path], path: Path) -> None:
    resolved = path.expanduser()
    if resolved not in candidates:
        candidates.append(resolved)


def _which_candidates(*names: str) -> list[Path]:
    found = []
    for name in names:
        located = shutil.which(name)
        if located:
            found.append(Path(located))
    return found


def _darwin_browser_candidates() -> list[Path]:
    candidates: list[Path] = []

    for name in ("google-chrome", "chromium", "microsoft-edge"):
        candidates.extend(_which_candidates(name))

    app_paths = [
        "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "~/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    for app_path in app_paths:
        _register_candidate(candidates, Path(app_path))

    return candidates


def _windows_browser_candidates() -> list[Path]:
    candidates: list[Path] = []

    candidates.extend(_which_candidates("chrome", "chrome.exe", "msedge", "msedge.exe"))

    for fixed in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ):
        _register_candidate(candidates, Path(fixed))

    return candidates


def _linux_browser_candidates() -> list[Path]:
    candidates: list[Path] = []

    candidates.extend(_which_candidates(
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
    ))

    for fixed in (
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
    ):
        _register_candidate(candidates, Path(fixed))

    return candidates


def _browser_candidates_for_platform() -> list[Path]:
    system = platform.system()
    if system == "Darwin":
        return _darwin_browser_candidates()
    if system == "Windows":
        return _windows_browser_candidates()
    return _linux_browser_candidates()


def _browser_kind(path) -> str:
    """Tipo de navegador deducido del nombre del ejecutable (sin ruta)."""
    name = Path(str(path)).name.lower()
    if "edge" in name:
        return "edge"
    if "chromium" in name:
        return "chromium"
    if "chrome" in name:
        return "chrome"
    return "desconocido"


def _find_headless_browser() -> str:
    global _HEADLESS_BROWSER_CACHE
    if _HEADLESS_BROWSER_CACHE:
        return _HEADLESS_BROWSER_CACHE

    for candidate in _browser_candidates_for_platform():
        if _is_executable(candidate):
            _HEADLESS_BROWSER_CACHE = str(candidate)
            # Solo el tipo: la ruta puede contener el directorio personal.
            logger.info(f"[EML-A-PDF] Navegador detectado: {_browser_kind(candidate)}")
            return _HEADLESS_BROWSER_CACHE

    logger.error("[EML-A-PDF] Navegador no encontrado")
    raise RuntimeError(
        "No se encontró Google Chrome ni Microsoft Edge. "
        "Es necesario tener uno de ellos instalado para convertir EML a PDF."
    )


# -------------------------------------------------
# Utilidades MIME / HTML
# -------------------------------------------------
 
def _decode_mime_header(value):
    if not value:
        return ""
 
    parts = decode_header(value)
    out = []
 
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            try:
                out.append(chunk.decode(enc or "utf-8", errors="ignore"))
            except Exception:
                out.append(chunk.decode("latin1", errors="ignore"))
        else:
            out.append(chunk)
 
    return "".join(out)
 
 
def _sanitize_filename(name, max_length=150):
    """
    Wrapper local para mantener compatibilidad interna.
    """
    name = _decode_mime_header(name or "")
    return sanitize_filename(
        name,
        max_len=max_length,
        fallback="correo"
    )
 
 
def _format_size(num_bytes):
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"
 
 
def _extract_attachments_info(msg):
    """
    Devuelve una lista de dicts con los adjuntos del correo:
    nombre, tipo MIME, tamaño e indicador de si va insertado
    en el cuerpo (inline, p. ej. imágenes de firma).
    """
    adjuntos = []
 
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
 
        filename = part.get_filename()
        disposition = part.get_content_disposition()
        has_cid = part.get("Content-ID") is not None

        if disposition != "attachment" and not filename and not has_cid:
            continue
 
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:
            payload = b""
 
        adjuntos.append({
            "nombre": _decode_mime_header(filename) or "(sin nombre)",
            "tipo": part.get_content_type(),
            "tamano": _format_size(len(payload)),
            "inline": disposition == "inline" or has_cid,
        })
 
    return adjuntos
 
 
def _build_attachments_html(adjuntos):
    if not adjuntos:
        return "<p><strong>Adjuntos:</strong> Sin adjuntos</p>"
 
    items = []
    for a in adjuntos:
        nota = " <em>(insertado en el cuerpo)</em>" if a["inline"] else ""
        items.append(
            f"<li>{html_lib.escape(a['nombre'])} "
            f"&mdash; {html_lib.escape(a['tipo'])} "
            f"&mdash; {a['tamano']}{nota}</li>"
        )
 
    return (
        f"<p><strong>Adjuntos ({len(adjuntos)}):</strong></p>"
        f"<ul style='margin-top:0;'>{''.join(items)}</ul>"
    )
 
 
_CSP = (
    "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'"
)

# La CSP debe ser el PRIMER elemento de <head>.
_DOCUMENT_PREFIX = (
    "<!DOCTYPE html><html><head>"
    f'<meta http-equiv="Content-Security-Policy" content="{_CSP}">'
    '<meta charset="utf-8">'
    "</head><body>"
)
_DOCUMENT_SUFFIX = "</body></html>"


def _decode_part(part) -> str:
    try:
        payload = part.get_payload(decode=True) or b""
    except Exception:
        payload = b""

    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="ignore")
    except (LookupError, ValueError):
        return payload.decode("utf-8", errors="ignore")


def _extract_bodies(msg) -> tuple[str, str]:
    """Devuelve (cuerpo_html, cuerpo_texto) del primer text/html y text/plain."""
    html_body = ""
    text_body = ""

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()

            # Los adjuntos no forman parte del cuerpo del correo.
            # Sin este filtro, un adjunto .html podía tomarse como cuerpo.
            if part.get_content_disposition() == "attachment":
                continue

            if ctype == "text/html" and not html_body:
                html_body = _decode_part(part)
            elif ctype == "text/plain" and not text_body:
                text_body = _decode_part(part)
    elif msg.get_content_type() == "text/html":
        html_body = _decode_part(msg)
    else:
        text_body = _decode_part(msg)

    return html_body, text_body


def _build_header_html(msg) -> str:
    subject = _decode_mime_header(msg.get("subject", "Sin asunto"))
    sender = _decode_mime_header(msg.get("from", ""))
    recipient = _decode_mime_header(msg.get("to", ""))
    date = _decode_mime_header(msg.get("date", ""))

    adjuntos_html = _build_attachments_html(_extract_attachments_info(msg))

    return f"""
    <div style="font-family:Arial;">
        <p><strong>Asunto:</strong> {html_lib.escape(subject)}</p>
        <p><strong>De:</strong> {html_lib.escape(sender)}</p>
        <p><strong>Para:</strong> {html_lib.escape(recipient)}</p>
        <p><strong>Fecha:</strong> {html_lib.escape(date)}</p>
        {adjuntos_html}
        <hr>
    </div>
    """


def _build_document(msg) -> tuple[str, SanitizeResult | None]:
    """
    Construye el documento HTML completo (CSP primero en <head>).

    El cuerpo HTML pasa por el saneador; el cuerpo de solo texto va en un
    <pre> escapado (sin saneador: SanitizeResult None).
    """
    html_body, text_body = _extract_bodies(msg)

    sanitized: SanitizeResult | None = None
    if html_body:
        sanitized = sanitize_email_html(html_body, collect_cid_images(msg))
        body = sanitized.html
    else:
        body = f"<pre>{html_lib.escape(text_body) or '(Sin contenido)'}</pre>"

    document = _DOCUMENT_PREFIX + _build_header_html(msg) + body + _DOCUMENT_SUFFIX
    return document, sanitized


# -------------------------------------------------
# Conversión de UN correo
# -------------------------------------------------

STATUS_PROCESSED = "procesado"
STATUS_ERROR = "error"
STATUS_CANCELLED = "cancelado"

CODE_PARSE = "parse"
CODE_RENDER_TIMEOUT = "render_timeout"
CODE_RENDER_ERROR = "render_error"
CODE_RENDER_START_FAILED = "render_start_failed"
CODE_INVALID_PDF = "pdf_invalido"
CODE_WRITE = "escritura"

_TEMP_PREFIX = "docflow_eml_"
_FINAL_TMP_PREFIX = ".docflow_tmp_"
_CLEANUP_RETRIES = 5
_CLEANUP_PAUSE_S = 0.2


@dataclass(frozen=True)
class EmlOutcome:
    status: str                  # "procesado" | "error" | "cancelado"
    code: str | None             # ver CODE_*; None si no hay error
    output: Path | None
    blocked_total: int
    remote_blocked: int          # solo códigos de REMOTE_BLOCK_CODES
    cid_resolved: int
    cid_omitted: int
    duration_s: float


def _build_render_cmd(browser: str, profile: Path, out_pdf: Path, html_path: Path) -> list[str]:
    # No usar --no-sandbox ni --disable-javascript (esta última no funciona en
    # headless): la defensa contra scripts es la CSP del documento.
    return [
        browser,
        "--headless",
        "--disable-gpu",
        "--no-pdf-header-footer",
        "--proxy-server=http://127.0.0.1:1",
        "--proxy-bypass-list=<-loopback>",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-component-update",
        f"--print-to-pdf={out_pdf}",
        html_path.as_uri(),
    ]


def _is_valid_pdf(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        with path.open("rb") as f:
            if f.read(5) != b"%PDF-":
                return False
        doc = fitz.open(str(path))
        try:
            return doc.page_count >= 1
        finally:
            doc.close()
    except Exception:
        return False


def _remove_tree_tolerant(tmp: tempfile.TemporaryDirectory) -> None:
    """Borra el temporal tolerando archivos bloqueados (Windows)."""
    for _ in range(_CLEANUP_RETRIES):
        try:
            shutil.rmtree(tmp.name)
            break
        except FileNotFoundError:
            break
        except OSError:
            time.sleep(_CLEANUP_PAUSE_S)
    else:
        shutil.rmtree(tmp.name, ignore_errors=True)

    tmp.cleanup()


def _promote_pdf(out_pdf: Path, output_dir: Path, stem: str) -> Path:
    """Copia a un temporal oculto en el destino y lo mueve atómicamente."""
    final = resolve_conflict(output_dir / f"{_sanitize_filename(stem)}.pdf", pattern="_v{i}")
    staging = output_dir / f"{_FINAL_TMP_PREFIX}{uuid.uuid4().hex}.pdf"
    try:
        shutil.copyfile(out_pdf, staging)
        os.replace(staging, final)
    except BaseException:
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return final


def convert_one(
    eml_path: Path,
    output_dir: Path,
    browser: str,
    *,
    is_cancelled=None,
    timeout_s: float = 60.0,
) -> EmlOutcome:
    """
    Convierte un EML a PDF. No depende de config ni de la UI.

    Garantía: si algo falla no se crea nada en ``output_dir``. Los logs solo
    llevan tipos de excepción (nunca rutas, asuntos, URLs ni stderr).
    """
    t0 = time.monotonic()
    blocked_total = 0
    remote_blocked = 0
    cid_resolved = 0
    cid_omitted = 0

    def outcome(status, code=None, output=None) -> EmlOutcome:
        return EmlOutcome(
            status=status,
            code=code,
            output=output,
            blocked_total=blocked_total,
            remote_blocked=remote_blocked,
            cid_resolved=cid_resolved,
            cid_omitted=cid_omitted,
            duration_s=time.monotonic() - t0,
        )

    def fail(code, exc=None) -> EmlOutcome:
        if exc is not None:
            logger.error(f"[EML-A-PDF] Fallo ({code}): {type(exc).__name__}")
        return outcome(STATUS_ERROR, code)

    tmp = tempfile.TemporaryDirectory(prefix=_TEMP_PREFIX, ignore_cleanup_errors=True)
    try:
        work = Path(tmp.name)
        html_path = work / "mensaje.html"
        profile = work / "profile"
        out_pdf = work / "out.pdf"

        # 1. Parseo y documento seguro
        try:
            with Path(eml_path).open("rb") as f:
                msg = BytesParser(policy=policy.default).parse(f)
            document, sanitized = _build_document(msg)
        except Exception as e:
            return fail(CODE_PARSE, e)

        if sanitized is not None:
            blocked_total = sum(sanitized.blocked.values())
            remote_blocked = sum(
                count for code, count in sanitized.blocked.items()
                if code in REMOTE_BLOCK_CODES
            )
            cid_resolved = sanitized.cid_resolved
            cid_omitted = sanitized.cid_omitted

        try:
            html_path.write_text(document, encoding="utf-8")
        except Exception as e:
            return fail(CODE_WRITE, e)

        if is_cancelled is not None and is_cancelled():
            return outcome(STATUS_CANCELLED)

        # 2. Render
        cmd = _build_render_cmd(browser, profile, out_pdf, html_path)
        try:
            result = process_runner.run_cancellable(
                cmd, timeout_s=timeout_s, is_cancelled=is_cancelled
            )
        except Exception as e:
            return fail(CODE_RENDER_ERROR, e)

        if result.status == process_runner.STATUS_CANCELLED:
            return outcome(STATUS_CANCELLED)
        if result.status == process_runner.STATUS_TIMEOUT:
            return fail(CODE_RENDER_TIMEOUT)
        if result.status == process_runner.STATUS_START_FAILED:
            return fail(CODE_RENDER_START_FAILED)
        if result.status != process_runner.STATUS_OK:
            return fail(CODE_RENDER_ERROR)

        # 3. Validación antes de promover
        if not _is_valid_pdf(out_pdf):
            return fail(CODE_INVALID_PDF)

        # 4. Promoción atómica
        try:
            final = _promote_pdf(out_pdf, Path(output_dir), Path(eml_path).stem)
        except Exception as e:
            return fail(CODE_WRITE, e)

        return outcome(STATUS_PROCESSED, output=final)

    finally:
        _remove_tree_tolerant(tmp)


# -------------------------------------------------
# RUN
# -------------------------------------------------

def _cid_omitted_notice(count: int) -> str:
    if count == 1:
        return (
            "1 imagen incrustada no se ha podido mostrar (tamaño o formato no admitido); "
            "sigue listada como adjunto."
        )
    return (
        f"{count} imágenes incrustadas no se han podido mostrar "
        "(tamaño o formato no admitido); siguen listadas como adjuntos."
    )


def _blocked_notice(count: int) -> str:
    if count == 1:
        head = "En 1 correo se bloqueó contenido externo"
    else:
        head = f"En {count} correos se bloqueó contenido externo"
    return (
        f"{head} (imágenes remotas, estilos o scripts). "
        "Los PDF muestran solo el contenido incluido en el propio correo."
    )


def run(progress=None, is_cancelled=None):

    ruta_raw = get_ruta("eml")
    if not ruta_raw:
        raise RuntimeError("No se ha seleccionado ninguna carpeta EML")

    carpeta = Path(ruta_raw)
    if not carpeta.is_dir():
        raise RuntimeError("La ruta EML seleccionada no es válida")

    emls = sorted(p for p in carpeta.iterdir() if p.suffix.lower() == ".eml")
    if not emls:
        raise RuntimeError("No se encontraron archivos EML en la carpeta")

    output = carpeta / "PDF_email"
    output.mkdir(exist_ok=True)

    chrome = _find_headless_browser()

    total = len(emls)
    procesados = 0
    errores = 0
    con_bloqueo = 0
    imagenes = 0
    cid_omitidas_total = 0

    logger.info(f"[EML-A-PDF] Procesando {total} EML(s)")

    def cancelled_result():
        logger.info("[EML-A-PDF] Cancelado por usuario")
        return build_cancelled_result(
            output_dir=output,
            total=total,
            procesados=procesados,
            errores=errores,
        )

    for i, eml_path in enumerate(emls, start=1):

        if is_cancelled and is_cancelled():
            return cancelled_result()

        outcome = convert_one(
            eml_path, output, chrome, is_cancelled=is_cancelled
        )

        if outcome.status == STATUS_CANCELLED:
            return cancelled_result()

        if outcome.status == STATUS_PROCESSED:
            procesados += 1
            imagenes += outcome.cid_resolved
            cid_omitidas_total += outcome.cid_omitted
            if outcome.remote_blocked > 0:
                con_bloqueo += 1
        else:
            errores += 1

        logger.info(
            f"[EML-A-PDF] Correo {i}/{total}: {outcome.status}"
            f" codigo={outcome.code or '-'}"
            f" bloqueados={outcome.blocked_total}"
            f" remoto={outcome.remote_blocked}"
            f" cid={outcome.cid_resolved}"
            f" cid_omitidas={outcome.cid_omitted}"
            f" duracion={outcome.duration_s:.2f}s"
        )

        if progress:
            progress(i, total)

    logger.info(
        f"[EML-A-PDF] Finalizado. "
        f"Procesados: {procesados}. "
        f"Errores: {errores}"
    )

    message = "Proceso finalizado"
    notices: list[str] = []
    if con_bloqueo > 0:
        notices.append(_blocked_notice(con_bloqueo))
    if cid_omitidas_total > 0:
        notices.append(_cid_omitted_notice(cid_omitidas_total))
    if notices:
        message = f"{message}. {' '.join(notices)}"

    return build_result(
        message=message,
        output_dir=output,
        total=total,
        procesados=procesados,
        errores=errores,
        correos_con_contenido_bloqueado=con_bloqueo,
        imagenes_incrustadas=imagenes,
        imagenes_incrustadas_no_mostradas=cid_omitidas_total,
    )
