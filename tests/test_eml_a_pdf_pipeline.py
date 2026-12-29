"""
Tests del pipeline EML -> PDF SIN navegador.

``process_runner.run_cancellable`` se sustituye por un falso que escribe (o no)
``out.pdf`` según el escenario. El navegador real se prueba en
``test_eml_a_pdf_browser.py``.
"""

import base64
import gc
import logging
import os
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path

import fitz
import pytest

from scripts.common import process_runner
from scripts.eml import eml_a_pdf


# 1x1 PNG válido
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
JPEG_HEADER = b"\xff\xd8\xff\xe0"


# -------------------------------------------------
# Utilidades
# -------------------------------------------------
def make_msg(subject="Asunto", html=None, text="Texto del correo", cid_png=False):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = "remitente@example.test"
    msg["To"] = "destino@example.test"
    msg["Date"] = "Sat, 01 Jan 2028 10:00:00 +0000"
    msg.set_content(text)
    if html is not None:
        msg.add_alternative(html, subtype="html")
        if cid_png:
            msg.get_payload()[1].add_related(PNG_BYTES, "image", "png", cid="<logo>")
    return msg


def write_eml(path: Path, msg) -> Path:
    path.write_bytes(bytes(msg))
    return path


def valid_pdf_bytes() -> bytes:
    doc = fitz.open()
    doc.new_page()
    data = doc.tobytes()
    doc.close()
    return data


class FakeRunner:
    """Sustituto de run_cancellable. Registra cmd y directorio de trabajo."""

    def __init__(self, mode="ok_valid"):
        self.mode = mode
        self.calls: list[list[str]] = []
        self.work_dirs: list[Path] = []

    def __call__(self, cmd, *, timeout_s, is_cancelled=None, **kwargs):
        self.calls.append(list(cmd))
        out_pdf = Path(next(a for a in cmd if a.startswith("--print-to-pdf="))
                       .split("=", 1)[1])
        self.work_dirs.append(out_pdf.parent)

        mode = self.mode
        if callable(mode):
            mode = mode(len(self.calls))

        if mode == "ok_valid":
            out_pdf.write_bytes(valid_pdf_bytes())
            status = process_runner.STATUS_OK
        elif mode == "ok_garbage":
            out_pdf.write_bytes(b"esto no es un pdf" * 10)
            status = process_runner.STATUS_OK
        elif mode == "ok_empty":
            out_pdf.write_bytes(b"")
            status = process_runner.STATUS_OK
        elif mode == "ok_nofile":
            status = process_runner.STATUS_OK
        elif mode == "ok_header_only":
            out_pdf.write_bytes(b"%PDF-1.7\n")
            status = process_runner.STATUS_OK
        elif mode == "timeout":
            status = process_runner.STATUS_TIMEOUT
        elif mode == "cancelled":
            status = process_runner.STATUS_CANCELLED
        elif mode == "error":
            status = process_runner.STATUS_ERROR
        elif mode == "start_failed":
            status = process_runner.STATUS_START_FAILED
        elif mode == "raise":
            raise RuntimeError("explota con datos privados")
        else:  # pragma: no cover
            raise AssertionError(mode)

        return process_runner.ProcessOutcome(
            status=status,
            returncode=0 if status == process_runner.STATUS_OK else None,
            duration_s=0.0,
            stderr_tail="stderr con /ruta/privada y http://secreto.invalid",
        )


@pytest.fixture(autouse=True, scope="module")
def _gc_en_hilo_principal():
    """
    Otros tests dejan objetos Tk sin recoger; si el GC los recoge desde un
    hilo de trabajo (p. ej. el ScriptRunner de test_ocr_pdf) Tcl se bloquea.
    Recogerlos aquí, en el hilo principal, evita que este módulo cambie el
    momento en que ocurre.
    """
    gc.collect()
    yield
    gc.collect()


@pytest.fixture
def fake(monkeypatch):
    runner = FakeRunner()
    monkeypatch.setattr(process_runner, "run_cancellable", runner)
    return runner


@pytest.fixture
def dirs(tmp_path):
    src = tmp_path / "src"
    out = tmp_path / "out"
    src.mkdir()
    out.mkdir()
    return src, out


@pytest.fixture
def docflow_logs(caplog):
    """El logger de DocFlow no propaga: se engancha el handler de caplog."""
    base = logging.getLogger("DocFlow")
    base.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG, logger="DocFlow")
    yield caplog
    base.removeHandler(caplog.handler)


def log_text(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


# -------------------------------------------------
# A. _build_document
# -------------------------------------------------
class _Collector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.starts: list[tuple[str, dict]] = []
        self.texts: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.starts.append((tag, {k: (v or "") for k, v in attrs}))

    def handle_data(self, data):
        self.texts.append(data)


def collect(document: str) -> _Collector:
    parser = _Collector()
    parser.feed(document)
    parser.close()
    return parser


HOSTILE_HTML = """
<html><head><title>t</title>
<link rel="stylesheet" href="http://evil.invalid/s.css">
<style>@import url("http://evil.invalid/i.css"); body{background:url(https://evil.invalid/b.png)}</style>
<meta http-equiv="refresh" content="0;url=http://evil.invalid/r">
<script src="http://evil.invalid/x.js"></script></head>
<body onload="x()" background="http://evil.invalid/bg.png">
<p>Hola</p>
<img src="http://evil.invalid/i.png" srcset="http://evil.invalid/a.png 1x">
<div style="background:url(http://evil.invalid/d.png)">d</div>
<iframe src="http://evil.invalid/f"></iframe>
<form action="http://evil.invalid/post"><input name="a"></form>
<a href="http://ok.example/enlace">enlace</a>
<a href="javascript:alert(1)">malo</a>
</body></html>
"""


def test_a_csp_es_el_primer_elemento_del_head():
    document, _ = eml_a_pdf._build_document(make_msg(html="<p>hola</p>"))

    assert document.startswith(
        '<!DOCTYPE html><html><head>'
        '<meta http-equiv="Content-Security-Policy" '
        'content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\'; '
        'base-uri \'none\'; form-action \'none\'">'
        '<meta charset="utf-8"></head><body>'
    )
    starts = collect(document).starts
    tags = [t for t, _ in starts]
    head_first = tags[tags.index("head") + 1]
    assert head_first == "meta"
    assert starts[tags.index("head") + 1][1]["http-equiv"] == "Content-Security-Policy"


def test_a_asunto_con_script_sale_escapado():
    document, _ = eml_a_pdf._build_document(
        make_msg(subject="<script>alert(1)</script>", text="x")
    )

    assert "<script" not in document.lower()
    assert "&lt;script&gt;" in document
    assert "script" not in [t for t, _ in collect(document).starts]


def test_a_cuerpo_hostil_no_deja_http_fuera_de_href_de_a():
    document, sanitized = eml_a_pdf._build_document(make_msg(html=HOSTILE_HTML))

    assert sanitized is not None
    assert sanitized.blocked  # hubo recuentos
    for tag, attrs in collect(document).starts:
        for name, value in attrs.items():
            if "http" in value.lower():
                assert (tag, name) == ("a", "href"), (tag, name)
    assert "evil.invalid" not in "".join(collect(document).texts)


def test_a_imagen_cid_sale_como_data_png():
    document, sanitized = eml_a_pdf._build_document(
        make_msg(html='<p>x</p><img src="cid:logo">', cid_png=True)
    )

    assert sanitized.cid_resolved == 1
    imgs = [a for t, a in collect(document).starts if t == "img"]
    assert len(imgs) == 1
    assert imgs[0]["src"].startswith("data:image/png;base64,")


def test_a_correo_solo_texto_sale_en_pre_sin_saneador():
    document, sanitized = eml_a_pdf._build_document(
        make_msg(text="linea <b>negrita</b> & mas")
    )

    assert sanitized is None
    assert "<pre>" in document
    assert "&lt;b&gt;negrita&lt;/b&gt; &amp; mas" in document


def test_a_html_con_su_propio_html_head_genera_un_solo_html():
    document, _ = eml_a_pdf._build_document(make_msg(
        html="<html><head><title>x</title></head><body><p>CUERPO</p></body></html>"
    ))

    lower = document.lower()
    assert lower.count("<html") == 1
    assert lower.count("<head") == 1
    assert lower.count("<body") == 1
    assert lower.index("<body") < lower.index("asunto:") < lower.index("cuerpo")


# -------------------------------------------------
# B. cmd
# -------------------------------------------------
def test_b_cmd_contiene_flags_de_seguridad(fake, dirs):
    src, out = dirs
    eml = write_eml(src / "a.eml", make_msg())

    eml_a_pdf.convert_one(eml, out, "/fake/browser")

    cmd = fake.calls[0]
    assert cmd[0] == "/fake/browser"
    for flag in (
        "--headless", "--disable-gpu", "--no-pdf-header-footer",
        "--proxy-server=http://127.0.0.1:1",
        "--proxy-bypass-list=<-loopback>",
        "--no-first-run", "--no-default-browser-check",
        "--disable-extensions", "--disable-background-networking",
        "--disable-sync", "--disable-component-update",
    ):
        assert flag in cmd, flag

    assert "--no-sandbox" not in cmd
    assert not any("sandbox" in a for a in cmd)
    assert not any("disable-javascript" in a for a in cmd)

    work = fake.work_dirs[0]
    assert f"--user-data-dir={work / 'profile'}" in cmd
    assert f"--print-to-pdf={work / 'out.pdf'}" in cmd
    assert cmd[-1] == (work / "mensaje.html").as_uri()


# -------------------------------------------------
# C. Salida que no deja PDF si falla
# -------------------------------------------------
@pytest.mark.parametrize("mode, status, code", [
    ("ok_nofile", "error", "pdf_invalido"),
    ("ok_garbage", "error", "pdf_invalido"),
    ("ok_empty", "error", "pdf_invalido"),
    ("ok_header_only", "error", "pdf_invalido"),
    ("timeout", "error", "render_timeout"),
    ("error", "error", "render_error"),
    ("start_failed", "error", "render_start_failed"),
    ("raise", "error", "render_error"),
    ("cancelled", "cancelado", None),
])
def test_c_fallo_no_deja_nada_en_destino(fake, dirs, mode, status, code):
    src, out = dirs
    fake.mode = mode
    eml = write_eml(src / "a.eml", make_msg())

    result = eml_a_pdf.convert_one(eml, out, "/fake/browser")

    assert (result.status, result.code) == (status, code)
    assert result.output is None
    assert list(out.iterdir()) == []


def test_c_eml_ilegible_da_parse(fake, dirs):
    src, out = dirs

    result = eml_a_pdf.convert_one(src / "no_existe.eml", out, "/fake/browser")

    assert (result.status, result.code) == ("error", "parse")
    assert fake.calls == []
    assert list(out.iterdir()) == []


def test_c_fallo_al_promover_da_escritura_y_borra_temporal(fake, dirs, monkeypatch):
    src, out = dirs
    eml = write_eml(src / "a.eml", make_msg())

    def boom(*args, **kwargs):
        raise OSError("disco lleno")

    monkeypatch.setattr(eml_a_pdf.os, "replace", boom)

    result = eml_a_pdf.convert_one(eml, out, "/fake/browser")

    assert (result.status, result.code) == ("error", "escritura")
    assert list(out.iterdir()) == []


def test_c_cancelado_antes_de_renderizar_no_lanza_proceso(fake, dirs):
    src, out = dirs
    eml = write_eml(src / "a.eml", make_msg())

    result = eml_a_pdf.convert_one(eml, out, "/fake/browser", is_cancelled=lambda: True)

    assert result.status == "cancelado"
    assert fake.calls == []
    assert list(out.iterdir()) == []


# -------------------------------------------------
# D. Éxito
# -------------------------------------------------
def test_d_exito_deja_un_pdf_y_ningun_temporal(fake, dirs):
    src, out = dirs
    eml = write_eml(src / "Informe.eml", make_msg())

    result = eml_a_pdf.convert_one(eml, out, "/fake/browser")

    assert (result.status, result.code) == ("procesado", None)
    assert result.output == out / "Informe.pdf"
    files = [p.name for p in out.iterdir()]
    assert files == ["Informe.pdf"]
    assert not any(n.startswith(".docflow_tmp_") for n in files)
    with fitz.open(result.output) as doc:
        assert doc.page_count == 1


def test_d_colision_de_nombre_usa_sufijo_v2(fake, dirs):
    src, out = dirs
    eml = write_eml(src / "Informe.eml", make_msg())

    first = eml_a_pdf.convert_one(eml, out, "/fake/browser")
    second = eml_a_pdf.convert_one(eml, out, "/fake/browser")

    assert first.output == out / "Informe.pdf"
    assert second.output == out / "Informe_v2.pdf"
    assert sorted(p.name for p in out.iterdir()) == ["Informe.pdf", "Informe_v2.pdf"]


def test_d_recuentos_del_saneador_en_el_resultado(fake, dirs):
    src, out = dirs
    eml = write_eml(src / "a.eml", make_msg(
        html='<img src="http://x.invalid/a.png"><img src="cid:logo">', cid_png=True,
    ))

    result = eml_a_pdf.convert_one(eml, out, "/fake/browser")

    assert result.blocked_total == 1
    assert result.remote_blocked == 1
    assert result.cid_resolved == 1
    assert result.duration_s >= 0


# -------------------------------------------------
# A / B. El aviso solo cuenta contenido externo real
# -------------------------------------------------
OUTLOOK_HTML = """<html xmlns:o="urn:schemas-microsoft-com:office:office"><head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8">
<meta name="Generator" content="Microsoft Word 15 (filtered medium)">
<title>Reunión</title>
<style><!--
p.MsoNormal {margin:0cm; font-size:11.0pt; font-family:"Calibri",sans-serif;}
--></style>
</head><body lang="ES">
<div class="WordSection1">
<p class="MsoNormal">Hola,</p>
<p class="MsoNormal">Adjunto el acta: <a href="https://intranet.example/acta">enlace</a></p>
</div>
</body></html>
"""


def test_a_correo_tipico_de_outlook_no_dispara_el_aviso(fake, run_env):
    write_eml(run_env / "outlook.eml", make_msg(html=OUTLOOK_HTML))

    outcome = eml_a_pdf.convert_one(run_env / "outlook.eml", run_env, "/fake/browser")
    result = eml_a_pdf.run()

    assert outcome.status == "procesado"
    assert outcome.blocked_total > 0          # las <meta> sí se cuentan en el log
    assert outcome.remote_blocked == 0
    assert result["stats"]["correos_con_contenido_bloqueado"] == 0
    assert result["message"] == "Proceso finalizado"


def test_b_outlook_con_imagen_remota_dispara_el_aviso_en_singular(fake, run_env):
    html = OUTLOOK_HTML.replace(
        "<p class=\"MsoNormal\">Hola,</p>",
        '<p class="MsoNormal">Hola,<img src="https://tracker.example/pixel.gif"></p>',
    )
    write_eml(run_env / "outlook.eml", make_msg(html=html))

    outcome = eml_a_pdf.convert_one(run_env / "outlook.eml", run_env, "/fake/browser")
    result = eml_a_pdf.run()

    assert outcome.status == "procesado"
    assert outcome.remote_blocked >= 1
    assert result["stats"]["correos_con_contenido_bloqueado"] == 1
    assert "En 1 correo se bloqueó contenido externo" in result["message"]


# -------------------------------------------------
# E. Directorio temporal
# -------------------------------------------------
@pytest.mark.parametrize("mode", ["ok_valid", "ok_garbage", "timeout", "raise", "cancelled"])
def test_e_temporal_no_existe_al_terminar(fake, dirs, mode):
    src, out = dirs
    fake.mode = mode
    eml = write_eml(src / "a.eml", make_msg())

    eml_a_pdf.convert_one(eml, out, "/fake/browser")

    work = fake.work_dirs[0]
    assert work.name.startswith("docflow_eml_")
    assert not work.exists()


def test_e_limpieza_reintenta_si_un_archivo_esta_bloqueado(monkeypatch):
    import shutil
    import tempfile

    tmp = tempfile.TemporaryDirectory(prefix="docflow_eml_", ignore_cleanup_errors=True)
    real_rmtree = shutil.rmtree
    attempts = {"n": 0}

    def flaky(path, *args, **kwargs):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError("bloqueado")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(eml_a_pdf.shutil, "rmtree", flaky)
    monkeypatch.setattr(eml_a_pdf.time, "sleep", lambda s: None)

    eml_a_pdf._remove_tree_tolerant(tmp)

    # 2 fallos + 1 éxito (+ la llamada final de tmp.cleanup(), que comparte shutil)
    assert attempts["n"] >= 3
    assert not Path(tmp.name).exists()


# -------------------------------------------------
# F. Privacidad de los logs
# -------------------------------------------------
SECRETS = [
    "MARCA_ASUNTO_7f3a",
    "MARCA_ARCHIVO_91cc",
    "marca-host-52de.invalid",
    "MARCA_RUTA_URL_a8b1",
    "MARCA_REMITENTE_44d0",
]


def secret_eml(directory: Path) -> Path:
    msg = make_msg(
        subject=SECRETS[0],
        html=(
            f'<p>cuerpo</p><img src="http://{SECRETS[2]}/{SECRETS[3]}.png">'
            f'<a href="http://{SECRETS[2]}/{SECRETS[3]}">enlace</a>'
        ),
    )
    msg.replace_header("From", f"{SECRETS[4]}@example.test")
    return write_eml(directory / f"{SECRETS[1]}.eml", msg)


@pytest.mark.parametrize("mode", [
    "ok_valid", "ok_garbage", "ok_nofile", "timeout", "error",
    "start_failed", "raise", "cancelled",
])
def test_f_logs_sin_datos_personales_en_convert_one(fake, dirs, docflow_logs, mode):
    src, out = dirs
    fake.mode = mode
    eml = secret_eml(src)

    eml_a_pdf.convert_one(eml, out, "/fake/browser")

    text = log_text(docflow_logs)
    for marker in SECRETS:
        assert marker not in text
    assert str(src) not in text and str(out) not in text
    assert "explota" not in text and "privada" not in text


def test_f_excepcion_inesperada_solo_registra_el_tipo(fake, dirs, docflow_logs):
    src, out = dirs
    fake.mode = "raise"
    eml = secret_eml(src)

    result = eml_a_pdf.convert_one(eml, out, "/fake/browser")

    assert result.code == "render_error"
    assert "RuntimeError" in log_text(docflow_logs)


def test_f_eml_ilegible_solo_registra_el_tipo(fake, dirs, docflow_logs):
    src, out = dirs

    eml_a_pdf.convert_one(src / f"{SECRETS[1]}.eml", out, "/fake/browser")

    text = log_text(docflow_logs)
    assert SECRETS[1] not in text
    assert "FileNotFoundError" in text


def test_f_logs_de_run_sin_datos_personales(fake, tmp_path, monkeypatch, docflow_logs):
    src = tmp_path / "carpeta_MARCA_CARPETA_3c9e"
    src.mkdir()
    secret_eml(src)
    write_eml(src / "z.eml", make_msg(subject=SECRETS[0]))
    monkeypatch.setattr(eml_a_pdf, "get_ruta", lambda key: str(src))
    monkeypatch.setattr(eml_a_pdf, "_find_headless_browser", lambda: "/fake/browser")
    fake.mode = lambda n: "ok_valid" if n == 1 else "timeout"

    eml_a_pdf.run()

    text = log_text(docflow_logs)
    for marker in SECRETS + ["MARCA_CARPETA_3c9e"]:
        assert marker not in text
    assert "1/2" in text and "2/2" in text


@pytest.fixture
def clear_browser_cache():
    eml_a_pdf._HEADLESS_BROWSER_CACHE = None
    yield
    eml_a_pdf._HEADLESS_BROWSER_CACHE = None


def test_f_log_del_navegador_detectado_sin_rutas(monkeypatch, docflow_logs, clear_browser_cache):
    secret_path = Path(
        "/Users/MARCA_HOME_e1f2/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    )
    monkeypatch.setattr(eml_a_pdf, "_browser_candidates_for_platform", lambda: [secret_path])
    monkeypatch.setattr(eml_a_pdf, "_is_executable", lambda p: True)

    assert eml_a_pdf._find_headless_browser() == str(secret_path)

    lines = [r.getMessage() for r in docflow_logs.records if "Navegador" in r.getMessage()]
    assert lines
    for line in lines:
        assert "/" not in line and "\\" not in line
        assert "MARCA_HOME" not in line
    assert any(line.endswith("chrome") for line in lines)


def test_f_log_de_navegador_no_encontrado_sin_candidatos(monkeypatch, docflow_logs, clear_browser_cache):
    candidate = Path("/Users/MARCA_HOME_e1f2/Applications/Google Chrome.app/x")
    monkeypatch.setattr(eml_a_pdf, "_browser_candidates_for_platform", lambda: [candidate])
    monkeypatch.setattr(eml_a_pdf, "_is_executable", lambda p: False)

    with pytest.raises(RuntimeError, match="No se encontró Google Chrome ni Microsoft Edge"):
        eml_a_pdf._find_headless_browser()

    text = log_text(docflow_logs)
    assert "MARCA_HOME" not in text and "/" not in text


@pytest.mark.parametrize("name, kind", [
    ("Google Chrome", "chrome"),
    ("chrome.exe", "chrome"),
    ("google-chrome-stable", "chrome"),
    ("Microsoft Edge", "edge"),
    ("msedge.exe", "edge"),
    ("chromium-browser", "chromium"),
    ("chromium", "chromium"),
])
def test_f_browser_kind(name, kind):
    assert eml_a_pdf._browser_kind(Path("/x/y") / name) == kind


# -------------------------------------------------
# G. run()
# -------------------------------------------------
@pytest.fixture
def run_env(fake, tmp_path, monkeypatch):
    src = tmp_path / "emls"
    src.mkdir()
    monkeypatch.setattr(eml_a_pdf, "get_ruta", lambda key: str(src))
    monkeypatch.setattr(eml_a_pdf, "_find_headless_browser", lambda: "/fake/browser")
    return src


def test_g_lote_de_tres_con_un_error(fake, run_env):
    write_eml(run_env / "a.eml", make_msg(
        html='<p>a</p><img src="http://x.invalid/a.png">'))
    write_eml(run_env / "b.eml", make_msg())
    write_eml(run_env / "c.eml", make_msg(html='<img src="cid:logo">', cid_png=True))
    fake.mode = lambda n: "timeout" if n == 2 else "ok_valid"
    progreso = []

    result = eml_a_pdf.run(progress=lambda i, t: progreso.append((i, t)))

    stats = result["stats"]
    assert (stats["total"], stats["procesados"], stats["errores"]) == (3, 2, 1)
    assert stats["correos_con_contenido_bloqueado"] == 1
    assert stats["imagenes_incrustadas"] == 1
    assert result["message"].startswith("Proceso finalizado")
    assert "En 1 correo se bloqueó contenido externo" in result["message"]
    assert "Los PDF muestran solo el contenido incluido en el propio correo." in result["message"]
    assert progreso == [(1, 3), (2, 3), (3, 3)]
    out = Path(result["output_dir"])
    assert sorted(p.name for p in out.iterdir()) == ["a.pdf", "c.pdf"]


def test_g_aviso_en_plural(fake, run_env):
    for name in ("a", "b"):
        write_eml(run_env / f"{name}.eml", make_msg(html='<img src="http://x.invalid/i.png">'))

    result = eml_a_pdf.run()

    assert result["stats"]["correos_con_contenido_bloqueado"] == 2
    assert "En 2 correos se bloqueó contenido externo" in result["message"]


def test_g_sin_contenido_bloqueado_el_mensaje_no_cambia(fake, run_env):
    write_eml(run_env / "a.eml", make_msg())

    result = eml_a_pdf.run()

    assert result["message"] == "Proceso finalizado"
    assert result["stats"]["correos_con_contenido_bloqueado"] == 0
    assert result["stats"]["imagenes_incrustadas"] == 0


def test_g_cancelar_a_mitad_devuelve_cuentas_parciales(fake, run_env):
    for name in ("a", "b", "c"):
        write_eml(run_env / f"{name}.eml", make_msg())
    fake.mode = lambda n: "ok_valid" if n == 1 else "cancelled"

    result = eml_a_pdf.run()

    assert result["message"] == "Cancelado"
    assert result["stats"]["procesados"] == 1
    assert result["stats"]["errores"] == 0
    out = Path(result["output_dir"])
    assert [p.name for p in out.iterdir()] == ["a.pdf"]


def test_g_cancelar_antes_de_empezar_no_lanza_nada(fake, run_env):
    write_eml(run_env / "a.eml", make_msg())

    result = eml_a_pdf.run(is_cancelled=lambda: True)

    assert result["message"] == "Cancelado"
    assert fake.calls == []
    assert list(Path(result["output_dir"]).iterdir()) == []


def test_g_imagen_cid_grande_avisa_y_marca_adjunto_incrustado(fake, run_env):
    big = JPEG_HEADER + b"\x00" * (21 * 1024 * 1024 - len(JPEG_HEADER))
    msg = make_msg(html='<p>x</p><img src="cid:foto" alt="foto.jpg">')
    msg.get_payload()[1].add_related(
        big, "image", "jpeg", cid="<foto>", filename="foto.jpg",
    )
    eml_path = write_eml(run_env / "grande.eml", msg)
    out = run_env / "PDF_email"
    out.mkdir(exist_ok=True)

    document, sanitized = eml_a_pdf._build_document(
        BytesParser(policy=policy.default).parsebytes(eml_path.read_bytes())
    )
    assert sanitized is not None
    assert sanitized.cid_omitted == 1
    assert "(insertado en el cuerpo)" in document

    outcome = eml_a_pdf.convert_one(eml_path, out, "/fake/browser")
    assert outcome.cid_omitted == 1

    result = eml_a_pdf.run()
    assert result["stats"]["imagenes_incrustadas_no_mostradas"] == 1
    assert (
        "1 imagen incrustada no se ha podido mostrar (tamaño o formato no admitido)"
        in result["message"]
    )


def test_g_errores_de_configuracion_conservan_su_contrato(monkeypatch, tmp_path):
    monkeypatch.setattr(eml_a_pdf, "get_ruta", lambda key: "")
    with pytest.raises(RuntimeError, match="ninguna carpeta EML"):
        eml_a_pdf.run()

    monkeypatch.setattr(eml_a_pdf, "get_ruta", lambda key: str(tmp_path))
    with pytest.raises(RuntimeError, match="No se encontraron archivos EML"):
        eml_a_pdf.run()
