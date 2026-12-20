"""
Integración EML -> PDF con navegador REAL (Chrome / Edge / Chromium).

- Sin navegador: skip, salvo con DOCFLOW_REQUIRE_BROWSER=1 (CI), que lo
  convierte en fallo.
- Un servidor local cuenta TODAS las conexiones recibidas: un correo hostil
  apunta a él y no debe recibir ninguna.
"""

import gc
import os
import platform
import subprocess
import tempfile
import threading
import time
from email.message import EmailMessage
from email.parser import BytesParser
from email import policy
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import fitz
import pytest

from scripts.eml import eml_a_pdf
from scripts.eml.eml_html_safe import _ALLOWED_TAGS


REQUIRE_BROWSER = os.environ.get("DOCFLOW_REQUIRE_BROWSER") == "1"
BODY_MARKER = "MARCADOR_CUERPO_BENIGNO"
SUBJECT_MARKER = "MARCADOR_ASUNTO_BENIGNO"


# -------------------------------------------------
# Navegadores disponibles (uno por tipo)
# -------------------------------------------------
def _available_browsers() -> dict[str, str]:
    found: dict[str, str] = {}
    for candidate in eml_a_pdf._browser_candidates_for_platform():
        if eml_a_pdf._is_executable(candidate):
            found.setdefault(eml_a_pdf._browser_kind(candidate), str(candidate))
    return found


BROWSERS = _available_browsers()
NO_BROWSER = "ninguno"


@pytest.fixture(autouse=True, scope="module")
def _gc_en_hilo_principal():
    """Ver test_eml_a_pdf_pipeline.py: GC de objetos Tk en el hilo principal."""
    gc.collect()
    yield
    gc.collect()


@pytest.fixture(params=list(BROWSERS) or [NO_BROWSER])
def browser(request) -> str:
    if request.param == NO_BROWSER:
        message = "No hay Chrome, Edge ni Chromium instalado"
        if REQUIRE_BROWSER:
            pytest.fail(f"{message} y DOCFLOW_REQUIRE_BROWSER=1")
        pytest.skip(message)
    return BROWSERS[request.param]


@pytest.mark.skipif(
    not (REQUIRE_BROWSER and platform.system() == "Windows"),
    reason="Solo se exige en CI de Windows",
)
def test_windows_ci_tiene_chrome_y_edge():
    assert {"chrome", "edge"} <= set(BROWSERS)


# -------------------------------------------------
# Servidor que cuenta conexiones
# -------------------------------------------------
class _CountingHandler(BaseHTTPRequestHandler):
    def setup(self):
        # Se cuenta la conexión aunque la petición no llegue a parsearse.
        with self.server.lock:
            self.server.connections += 1
        super().setup()

    def _respond(self):
        with self.server.lock:
            self.server.requests.append((self.command, self.path))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = do_OPTIONS = do_PATCH = _respond

    def log_message(self, *args):
        pass


class CountingServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _CountingHandler)
        self.lock = threading.Lock()
        self.connections = 0
        self.requests: list[tuple[str, str]] = []

    @property
    def hits(self) -> int:
        with self.lock:
            return max(self.connections, len(self.requests))

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


@pytest.fixture
def server():
    srv = CountingServer()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


def test_servidor_cuenta_cualquier_peticion(server):
    import urllib.request

    assert server.hits == 0
    urllib.request.urlopen(f"{server.url}/cualquier/ruta", timeout=5).read()
    req = urllib.request.Request(f"{server.url}/otra", data=b"x", method="POST")
    urllib.request.urlopen(req, timeout=5).read()

    assert server.hits >= 2
    assert ("GET", "/cualquier/ruta") in server.requests
    assert ("POST", "/otra") in server.requests


# -------------------------------------------------
# Correo hostil
# -------------------------------------------------
def hostile_html(u: str) -> str:
    return f"""<html><head>
<link rel="stylesheet" href="{u}/link.css">
<link rel="prefetch" href="{u}/prefetch">
<link rel="preconnect" href="{u}">
<link rel="icon" href="{u}/icon.png">
<style>
@import url("{u}/import.css");
@font-face {{ font-family: x; src: url({u}/font.woff); }}
body {{ background: url({u}/body-bg.png); }}
</style>
<meta http-equiv="refresh" content="0;url={u}/refresh">
<script>
fetch("{u}/fetch");
navigator.sendBeacon("{u}/beacon");
</script>
</head>
<body background="{u}/body-attr.png" onload="fetch('{u}/onload')">
<p>{BODY_MARKER}</p>
<img src="{u}/img.png" srcset="{u}/a.png 1x, {u}/b.png 2x">
<div style="background:url({u}/inline.png)">bloque</div>
<iframe src="{u}/iframe"></iframe>
<form id="f" action="{u}/form" method="post"><input name="a" value="1"></form>
<script>document.getElementById("f").submit();</script>
<script>while (true) {{}}</script>
<a href="{u}/enlace">enlace</a>
<a href="javascript:fetch('{u}/js')">js</a>
</body></html>
"""


def hostile_message(u: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = SUBJECT_MARKER
    msg["From"] = "remitente@example.test"
    msg["To"] = "destino@example.test"
    msg["Date"] = "Sat, 01 Jan 2028 10:00:00 +0000"
    msg.set_content("version texto")
    msg.add_alternative(hostile_html(u), subtype="html")
    return msg


def make_hostile_eml(directory: Path, url: str) -> Path:
    path = directory / "hostil.eml"
    path.write_bytes(bytes(hostile_message(url)))
    return path


# -------------------------------------------------
# H. Conversión real del correo hostil
# -------------------------------------------------
def test_h_correo_hostil_no_toca_la_red_y_genera_pdf(browser, server, tmp_path):
    eml = make_hostile_eml(tmp_path, server.url)
    out = tmp_path / "out"
    out.mkdir()

    result = eml_a_pdf.convert_one(eml, out, browser, timeout_s=60)

    assert (result.status, result.code) == ("procesado", None)
    assert result.blocked_total > 0
    assert server.hits == 0, server.requests

    with fitz.open(result.output) as doc:
        assert doc.page_count >= 1
        text = "\n".join(page.get_text() for page in doc)
    assert BODY_MARKER in text
    assert SUBJECT_MARKER in text
    # Sin cabecera ni pie del navegador (ruta del archivo / URL temporal)
    assert "file:" not in text
    assert "docflow_eml_" not in text

    assert sorted(p.name for p in out.iterdir()) == ["hostil.pdf"]


# -------------------------------------------------
# I. Árbol de elementos real de Chrome/Edge
# -------------------------------------------------
class _DomAudit(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags: set[str] = set()
        self.attrs: list[tuple[str, str, str]] = []  # (tag, nombre, valor)

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        for name, value in attrs:
            self.attrs.append((tag, name.lower(), value or ""))


def _dump_dom(browser: str, document: str, work: Path) -> str:
    html_path = work / "mensaje.html"
    html_path.write_text(document, encoding="utf-8")
    cmd = eml_a_pdf._build_render_cmd(
        browser, work / "profile", work / "out.pdf", html_path
    )
    cmd = ["--dump-dom" if a.startswith("--print-to-pdf=") else a for a in cmd]
    assert "--dump-dom" in cmd and not any(a.startswith("--print-to-pdf") for a in cmd)

    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=60,
    )
    return proc.stdout.decode("utf-8", errors="replace")


def test_i_dom_resultante_solo_contiene_lo_permitido(browser, server, tmp_path):
    eml = make_hostile_eml(tmp_path, server.url)
    with eml.open("rb") as f:
        msg = BytesParser(policy=policy.default).parse(f)
    document, sanitized = eml_a_pdf._build_document(msg)
    assert sanitized is not None and sanitized.blocked

    with tempfile.TemporaryDirectory(prefix="docflow_eml_") as work:
        dom = _dump_dom(browser, document, Path(work))

    assert BODY_MARKER in dom, "el navegador no cargó el documento"

    audit = _DomAudit()
    audit.feed(dom)
    audit.close()

    allowed = set(_ALLOWED_TAGS) | {"html", "head", "body", "meta", "style"}
    assert audit.tags <= allowed, audit.tags - allowed

    for tag, name, value in audit.attrs:
        assert not name.startswith("on"), (tag, name)
        assert name not in {"srcset", "background", "action", "formaction"}, (tag, name)
        if name == "src":
            assert value.lower().startswith("data:image/"), (tag, name)
        if name == "href":
            scheme = value.split(":", 1)[0].lower() if ":" in value else ""
            assert scheme in {"http", "https", "mailto"}, (tag, name)

    assert server.hits == 0, server.requests


def test_i_control_el_servidor_detecta_cargas_sin_proteccion(browser, server, tmp_path):
    """Control: sin CSP ni proxy bloqueado, el navegador SÍ llega al servidor.

    Demuestra que los contadores de H e I pueden detectar una fuga real.
    """
    html_path = tmp_path / "control.html"
    html_path.write_text(
        f'<html><body><img src="{server.url}/control.png"></body></html>',
        encoding="utf-8",
    )
    cmd = [
        browser, "--headless", "--disable-gpu",
        f"--user-data-dir={tmp_path / 'profile'}",
        "--no-first-run", "--no-default-browser-check",
        "--dump-dom", html_path.as_uri(),
    ]
    subprocess.run(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=60,
    )

    assert server.hits >= 1


# -------------------------------------------------
# J. Procesos colgando
# -------------------------------------------------
def _process_command_lines() -> str:
    if platform.system() == "Windows":
        cmd = [
            "powershell", "-NoProfile", "-Command",
            "Get-CimInstance Win32_Process | "
            "Select-Object -ExpandProperty CommandLine",
        ]
    else:
        cmd = ["ps", "-eo", "args"]
    proc = subprocess.run(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=60,
    )
    return proc.stdout.decode("utf-8", errors="replace")


def _leftover_lines() -> list[str]:
    return [
        line for line in _process_command_lines().splitlines()
        if "docflow_eml_" in line
    ]


def _assert_no_leftover_processes(deadline_s: float = 5.0) -> None:
    deadline = time.monotonic() + deadline_s
    leftover = _leftover_lines()
    while leftover and time.monotonic() < deadline:
        time.sleep(0.5)
        leftover = _leftover_lines()
    # Solo se informa de cuántos: las líneas pueden contener rutas.
    assert not leftover, f"{len(leftover)} proceso(s) siguen vivos"


def test_j_no_quedan_procesos_tras_el_correo_hostil(browser, server, tmp_path):
    eml = make_hostile_eml(tmp_path, server.url)
    out = tmp_path / "out"
    out.mkdir()

    result = eml_a_pdf.convert_one(eml, out, browser, timeout_s=60)

    assert result.status == "procesado"
    _assert_no_leftover_processes()


def test_j_no_quedan_procesos_tras_un_timeout(browser, tmp_path):
    msg = EmailMessage()
    msg["Subject"] = "timeout"
    msg.set_content("texto")
    eml = tmp_path / "t.eml"
    eml.write_bytes(bytes(msg))
    out = tmp_path / "out"
    out.mkdir()

    # Timeout muy corto: casi seguro corta el navegador a mitad de arranque.
    result = eml_a_pdf.convert_one(eml, out, browser, timeout_s=0.3)

    assert result.status in {"procesado", "error"}
    if result.status == "error":
        assert result.code == "render_timeout"
        assert list(out.iterdir()) == []
    _assert_no_leftover_processes()


# -------------------------------------------------
# K. Defensa en profundidad sin el proxy
# -------------------------------------------------
def test_k_saneador_y_csp_bastan_sin_proxy(browser, server, tmp_path):
    """Defensa en profundidad: el saneador y la CSP bastan aunque una política corporativa anule el proxy."""
    eml = make_hostile_eml(tmp_path, server.url)
    with eml.open("rb") as f:
        msg = BytesParser(policy=policy.default).parse(f)
    document, sanitized = eml_a_pdf._build_document(msg)
    assert sanitized is not None and sanitized.blocked

    with tempfile.TemporaryDirectory(prefix="docflow_eml_") as work:
        work_path = Path(work)
        html_path = work_path / "mensaje.html"
        html_path.write_text(document, encoding="utf-8")
        out_pdf = work_path / "out.pdf"
        cmd = [
            flag for flag in eml_a_pdf._build_render_cmd(
                browser, work_path / "profile", out_pdf, html_path
            )
            if not flag.startswith("--proxy-server=")
            and not flag.startswith("--proxy-bypass-list=")
        ]
        assert not any("proxy" in flag for flag in cmd)

        subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        assert out_pdf.is_file() and out_pdf.stat().st_size > 0
        with out_pdf.open("rb") as pdf:
            assert pdf.read(5) == b"%PDF-"
        with fitz.open(out_pdf) as doc:
            assert doc.page_count >= 1

    assert server.hits == 0, server.requests
