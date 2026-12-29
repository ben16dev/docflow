"""
Saneador de HTML de correo (lista blanca) para la vista segura de EML.

IMPORTANTE: este módulo NO es la frontera de seguridad. La frontera es la
CSP + el proxy bloqueado de la capa que lo usa. Aquí solo se hace una
limpieza previa: quitar vectores de red y de navegación, contar lo bloqueado
y convertir las imágenes ``cid:`` en ``data:``.

Lógica pura: solo biblioteca estándar, sin Tkinter, sin config y sin logger.

Garantías de diseño:
- La salida se RECONSTRUYE desde los eventos del parser; nunca se reenvía el
  HTML original.
- Texto con ``html.escape(quote=False)`` y atributos siempre entre comillas
  dobles con ``html.escape(quote=True)``.
- ``blocked`` solo contiene códigos y números (nunca URLs ni contenido).
- Ante la duda se pierde contenido antes que filtrarlo.
"""

import base64
import binascii
import email.message
import html as html_lib
import re
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser


# -------------------------------------------------
# Constantes
# -------------------------------------------------
MAX_IMAGE_BYTES = 20 * 1024 * 1024          # tope por imagen
MAX_TOTAL_IMAGE_BYTES = 50 * 1024 * 1024   # tope total de imágenes por correo
MAX_NESTING_DEPTH = 256                    # tope de etiquetas contenedor abiertas

# Códigos de recuento admitidos en SanitizeResult.blocked
BLOCK_REMOTE = "recurso_remoto"
BLOCK_SCRIPT = "script"
BLOCK_ACTIVE = "elemento_activo"
BLOCK_NAVIGATION = "navegacion"
BLOCK_EVENT_ATTR = "atributo_evento"
BLOCK_UNSAFE_LINK = "enlace_no_seguro"
BLOCK_CID_UNRESOLVED = "cid_no_resuelto"

BLOCK_CODES = frozenset({
    BLOCK_REMOTE,
    BLOCK_SCRIPT,
    BLOCK_ACTIVE,
    BLOCK_NAVIGATION,
    BLOCK_EVENT_ATTR,
    BLOCK_UNSAFE_LINK,
    BLOCK_CID_UNRESOLVED,
})

# Motivos de rechazo de imágenes cid (CidImages.rejected)
REJECT_FORMAT = "formato"
REJECT_SIZE = "tamano"
REJECT_TOTAL = "total"

_REJECT_REASON_LABEL = {
    REJECT_FORMAT: "formato no admitido",
    REJECT_SIZE: "demasiado grande",
    REJECT_TOTAL: "límite total de imágenes",
}

# Etiquetas que se eliminan CON todo su contenido -> código de recuento (o None)
_DROP_WITH_CONTENT = {
    "script": BLOCK_SCRIPT,
    "noscript": BLOCK_SCRIPT,
    "iframe": BLOCK_ACTIVE,
    "frameset": BLOCK_ACTIVE,
    "object": BLOCK_ACTIVE,
    "applet": BLOCK_ACTIVE,
    "svg": BLOCK_ACTIVE,
    "math": BLOCK_ACTIVE,
    "template": BLOCK_ACTIVE,
    "audio": BLOCK_ACTIVE,
    "video": BLOCK_ACTIVE,
    "canvas": BLOCK_ACTIVE,
    "title": None,
    "form": BLOCK_NAVIGATION,
    "select": BLOCK_ACTIVE,
    "textarea": BLOCK_ACTIVE,
    "button": BLOCK_ACTIVE,
}

# Etiquetas vacías (void) que se eliminan -> código de recuento
# "embed" y "frame" son void en HTML (no tienen etiqueta de cierre): si se
# trataran como contenedores, un <embed> suelto se tragaría el resto del correo.
_DROP_EMPTY = {
    "meta": BLOCK_NAVIGATION,
    "link": BLOCK_REMOTE,  # stylesheet, prefetch e icon cargan recursos
    "base": BLOCK_NAVIGATION,
    "input": BLOCK_ACTIVE,
    "source": BLOCK_REMOTE,
    "track": BLOCK_REMOTE,
    "param": BLOCK_ACTIVE,
    "embed": BLOCK_ACTIVE,
    "frame": BLOCK_ACTIVE,
}

_ALLOWED_TAGS = frozenset({
    "p", "br", "div", "span", "b", "strong", "i", "em", "u", "s", "strike",
    "sub", "sup", "small", "big", "font", "center", "blockquote", "pre",
    "code", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "dl",
    "dt", "dd", "table", "thead", "tbody", "tfoot", "tr", "td", "th",
    "caption", "colgroup", "col", "img", "a", "style",
})

_VOID_TAGS = frozenset({"br", "hr", "img", "col"})

_ALLOWED_ATTRS = frozenset({
    "style", "class", "id", "align", "valign", "width", "height", "border",
    "cellpadding", "cellspacing", "colspan", "rowspan", "bgcolor", "color",
    "face", "size", "dir", "lang", "title", "alt", "start", "type", "span",
})

_REMOTE_ATTRS = frozenset({"srcset", "background"})

_SAFE_HREF_SCHEMES = frozenset({"http", "https", "mailto"})

_DATA_IMAGE_RE = re.compile(
    r"^data:image/(?:png|jpeg|gif|webp);base64,(.*)$", re.IGNORECASE | re.DOTALL
)
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.\-]*):")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")


# -------------------------------------------------
# Resultados
# -------------------------------------------------
@dataclass(frozen=True)
class CidImage:
    """Imagen incrustada ya validada por firma de bytes."""
    mime: str
    data: bytes

    def to_data_uri(self) -> str:
        encoded = base64.b64encode(self.data).decode("ascii")
        return f"data:{self.mime};base64,{encoded}"


@dataclass(frozen=True)
class CidImages:
    """
    Imágenes con Content-ID aceptadas, indexadas por Content-ID normalizado,
    y recuento de rechazos por motivo (solo códigos y números).
    """
    images: dict[str, CidImage] = field(default_factory=dict)
    rejected: dict[str, int] = field(default_factory=dict)
    rejected_cids: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SanitizeResult:
    html: str                      # FRAGMENTO de cuerpo (sin html/head/body)
    blocked: dict[str, int] = field(default_factory=dict)
    cid_resolved: int = 0
    cid_omitted: int = 0


# -------------------------------------------------
# Imágenes: firma de bytes y Content-ID
# -------------------------------------------------
def _normalize_cid(value: str) -> str:
    """Quita < >, espacios y distingue-mayúsculas del Content-ID."""
    text = _WHITESPACE_RE.sub("", str(value))
    if text.startswith("<"):
        text = text[1:]
    if text.endswith(">"):
        text = text[:-1]
    return text.strip().lower()


def _detect_image_mime(data: bytes) -> str | None:
    """Devuelve el MIME según la FIRMA de bytes (nunca según lo declarado)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def collect_cid_images(msg: email.message.EmailMessage) -> CidImages:
    """
    Recorre las partes con Content-ID y acepta solo imágenes PNG/JPEG/GIF/WebP
    verificadas por firma, respetando los topes por imagen y total.
    """
    images: dict[str, CidImage] = {}
    rejected: dict[str, int] = {}
    rejected_cids: dict[str, str] = {}
    total_bytes = 0

    def reject(cid_key: str, reason: str) -> None:
        rejected[reason] = rejected.get(reason, 0) + 1
        rejected_cids.setdefault(cid_key, reason)

    for part in msg.walk():
        if part.is_multipart():
            continue

        raw_cid = part.get("Content-ID")
        if raw_cid is None:
            continue

        cid = _normalize_cid(raw_cid)
        if not cid or cid in images:
            continue

        try:
            payload = part.get_payload(decode=True)
        except Exception:
            payload = None

        if not isinstance(payload, (bytes, bytearray)):
            reject(cid, REJECT_FORMAT)
            continue

        payload = bytes(payload)
        mime = _detect_image_mime(payload)
        if mime is None:
            reject(cid, REJECT_FORMAT)
            continue

        if len(payload) > MAX_IMAGE_BYTES:
            reject(cid, REJECT_SIZE)
            continue

        if total_bytes + len(payload) > MAX_TOTAL_IMAGE_BYTES:
            reject(cid, REJECT_TOTAL)
            continue

        total_bytes += len(payload)
        images[cid] = CidImage(mime=mime, data=payload)

    return CidImages(images=images, rejected=rejected, rejected_cids=rejected_cids)


# -------------------------------------------------
# CSS
# -------------------------------------------------
_CSS_COMMENT_RE = re.compile(r"/\*.*?(?:\*/|\Z)", re.DOTALL)
_CSS_ESCAPE_RE = re.compile(
    r"\\(?:([0-9a-fA-F]{1,6})[ \t\r\n\f]?|([^\n\r\f0-9a-fA-F]))"
)
# Solo se resuelven escapes que producen caracteres que sirven para ofuscar
# palabras clave (u\72l(, @\69mport...). El resto se deja intacto.
_CSS_SAFE_ESCAPED_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_()@:"
)

_CSS_FONT_FACE_RE = re.compile(
    r"@font-face\s*\{[^}]*(?:\}|\Z)", re.IGNORECASE
)
_CSS_IMPORT_RE = re.compile(
    r"""@import\b(?:"[^"]*"|'[^']*'|\([^)]*\)|[^;{}"'(])*;?""", re.IGNORECASE
)
# Funciones que pueden cargar recursos (se elimina la llamada completa).
_CSS_CALL_RE = re.compile(
    r"(?<![\w-])(?:url|expression|image-set|-webkit-image-set|cross-fade"
    r"|-webkit-cross-fade|image|src)\s*\(",
    re.IGNORECASE,
)
_CSS_BEHAVIOR_RE = re.compile(r"(?<![\w-])behavior\s*:[^;}]*", re.IGNORECASE)
_CSS_BINDING_RE = re.compile(r"-moz-binding\s*:[^;}]*", re.IGNORECASE)


def _css_unescape_keywords(css: str) -> str:
    def repl(match: re.Match) -> str:
        hex_part, char_part = match.group(1), match.group(2)
        if hex_part is not None:
            try:
                char = chr(int(hex_part, 16))
            except (ValueError, OverflowError):
                return match.group(0)
        else:
            char = char_part
        return char if char in _CSS_SAFE_ESCAPED_CHARS else match.group(0)

    return _CSS_ESCAPE_RE.sub(repl, css)


def _css_remove_calls(css: str) -> tuple[str, int]:
    """Elimina llamadas tipo url(...) con paréntesis equilibrados y comillas."""
    out: list[str] = []
    pos = 0
    removed = 0

    while True:
        match = _CSS_CALL_RE.search(css, pos)
        if not match:
            out.append(css[pos:])
            break

        out.append(css[pos:match.start()])
        out.append(" ")  # evita que los trozos vecinos formen otra palabra clave

        i = match.end()
        depth = 1
        quote = None
        while i < len(css) and depth:
            char = css[i]
            if quote:
                if char == "\\":
                    i += 1
                elif char == quote:
                    quote = None
            elif char in "\"'":
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            i += 1

        removed += 1
        pos = i

    return "".join(out), removed


def _sanitize_css(css: str, drop_font_face: bool = False) -> tuple[str, int]:
    """
    Limpia CSS. Devuelve (css_limpio, recursos_eliminados).
    Se repite hasta que no haya cambios para evitar reconstrucciones.
    """
    css = _CSS_COMMENT_RE.sub("", css)
    css = _css_unescape_keywords(css)

    removed = 0
    while True:
        before = css

        if drop_font_face:
            css, count = _CSS_FONT_FACE_RE.subn(" ", css)
            removed += count

        css, count = _CSS_IMPORT_RE.subn(" ", css)
        removed += count

        css, count = _css_remove_calls(css)
        removed += count

        css, count = _CSS_BEHAVIOR_RE.subn("", css)
        removed += count

        css, count = _CSS_BINDING_RE.subn("", css)
        removed += count

        if css == before:
            break

    return css, removed


# -------------------------------------------------
# URLs
# -------------------------------------------------
def _safe_href(value: str) -> str | None:
    """Devuelve el href limpio si su esquema es http/https/mailto; si no, None."""
    candidate = _CONTROL_RE.sub("", value).strip()
    match = _SCHEME_RE.match(candidate)
    if not match:
        return None
    if match.group(1).lower() not in _SAFE_HREF_SCHEMES:
        return None
    return candidate


def _decode_data_image(value: str) -> CidImage | None:
    """Valida un data:image/...;base64 por firma y tope. None si no cumple."""
    match = _DATA_IMAGE_RE.match(value.strip())
    if not match:
        return None

    payload = _WHITESPACE_RE.sub("", match.group(1))
    # Tope estimado antes de decodificar (evita reservar memoria de más).
    if len(payload) * 3 // 4 > MAX_IMAGE_BYTES + 3:
        return None

    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None

    if len(data) > MAX_IMAGE_BYTES:
        return None

    mime = _detect_image_mime(data)
    if mime is None:
        return None
    return CidImage(mime=mime, data=data)


# -------------------------------------------------
# Parser / reconstructor
# -------------------------------------------------
class _SafeHTMLBuilder(HTMLParser):

    def __init__(self, cid_images: CidImages | None):
        super().__init__(convert_charrefs=True)
        self._cid_images = cid_images.images if cid_images else {}
        self._rejected_cids = cid_images.rejected_cids if cid_images else {}
        self._out: list[str] = []
        self._open: list[str] = []          # pila de etiquetas abiertas emitidas
        self._open_counts: dict[str, int] = {}
        self._skip_name: str | None = None  # etiqueta "con contenido" en curso
        self._skip_depth = 0
        self._style_buf: list[str] | None = None
        self.blocked: dict[str, int] = {}
        self.cid_resolved = 0
        self.cid_omitted = 0

    # ---- utilidades ----
    def _block(self, code: str, count: int = 1) -> None:
        if count > 0:
            self.blocked[code] = self.blocked.get(code, 0) + count

    def _push_open(self, tag: str) -> None:
        self._open.append(tag)
        self._open_counts[tag] = self._open_counts.get(tag, 0) + 1

    def _pop_open(self) -> str:
        tag = self._open.pop()
        count = self._open_counts.get(tag, 0) - 1
        if count <= 0:
            self._open_counts.pop(tag, None)
        else:
            self._open_counts[tag] = count
        return tag

    def result_html(self) -> str:
        # Un <style> sin cerrar se descarta (mejor perder contenido).
        self._style_buf = None
        while self._open:
            self._out.append(f"</{self._pop_open()}>")
        return "".join(self._out)

    # ---- eventos del parser ----
    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        # En HTML "<script/>" NO se autocierra: se trata como apertura para
        # las etiquetas que se eliminan con contenido (descarta el resto).
        self._start(tag, attrs)
        if tag not in _DROP_WITH_CONTENT:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self._skip_name is not None:
            if tag == self._skip_name:
                self._skip_depth -= 1
                if self._skip_depth <= 0:
                    self._skip_name = None
            return

        if tag == "style":
            self._end_style()
            return

        if tag in _VOID_TAGS or tag not in _ALLOWED_TAGS:
            return

        if self._open_counts.get(tag, 0) > 0:
            while self._open:
                top = self._pop_open()
                self._out.append(f"</{top}>")
                if top == tag:
                    break

    def handle_data(self, data):
        if self._skip_name is not None:
            return
        if self._style_buf is not None:
            self._style_buf.append(data)
            return
        self._out.append(html_lib.escape(data, quote=False))

    def handle_comment(self, data):
        pass

    def handle_decl(self, decl):
        pass

    def handle_pi(self, data):
        pass

    def unknown_decl(self, data):
        pass

    # ---- lógica ----
    def _start(self, tag: str, attrs) -> None:
        if self._skip_name is not None:
            if tag == self._skip_name:
                self._skip_depth += 1
            return

        if self._style_buf is not None:
            # Dentro de <style> solo debería llegar texto; se ignora cualquier otra cosa.
            return

        if tag in _DROP_WITH_CONTENT:
            code = _DROP_WITH_CONTENT[tag]
            if code:
                self._block(code)
            self._skip_name = tag
            self._skip_depth = 1
            return

        if tag in _DROP_EMPTY:
            self._block(_DROP_EMPTY[tag])
            return

        if tag == "style":
            self._style_buf = []
            return

        if tag not in _ALLOWED_TAGS:
            # html, body, head y desconocidas: se quita la etiqueta, se conserva el texto.
            return

        if tag == "img":
            self._start_img(attrs)
            return

        if tag not in _VOID_TAGS and len(self._open) >= MAX_NESTING_DEPTH:
            return

        rendered = self._render_attrs(tag, attrs)
        self._out.append(f"<{tag}{rendered}>")
        if tag not in _VOID_TAGS:
            self._push_open(tag)

    def _end_style(self) -> None:
        if self._style_buf is None:
            return
        css = "".join(self._style_buf)
        self._style_buf = None

        css, removed = _sanitize_css(css, drop_font_face=True)
        self._block(BLOCK_REMOTE, removed)

        css = css.replace("</", "<\\/")
        if css.strip():
            self._out.append(f"<style>{css}</style>")

    def _render_attrs(self, tag: str, attrs) -> str:
        parts: list[str] = []
        seen: set[str] = set()

        for name, value in attrs:
            name = (name or "").lower()
            value = "" if value is None else value

            if name.startswith("on"):
                self._block(BLOCK_EVENT_ATTR)
                continue

            if name in _REMOTE_ATTRS:
                self._block(BLOCK_REMOTE)
                continue

            if name in seen:
                continue

            if tag == "a" and name == "href":
                seen.add(name)
                safe = _safe_href(value)
                if safe is None:
                    self._block(BLOCK_UNSAFE_LINK)
                else:
                    parts.append(f' href="{html_lib.escape(safe, quote=True)}"')
                continue

            if name not in _ALLOWED_ATTRS:
                continue

            seen.add(name)

            if name == "style":
                value, removed = _sanitize_css(value)
                self._block(BLOCK_REMOTE, removed)
                value = value.strip()
                if not value:
                    continue

            parts.append(f' {name}="{html_lib.escape(value, quote=True)}"')

        return "".join(parts)

    def _emit_cid_omitted(self, alt: str, readable_reason: str) -> None:
        label = alt.strip() or "sin nombre"
        self._out.append(
            '<span class="docflow-img-omitida">[Imagen incrustada no mostrada: '
            f"{html_lib.escape(label, quote=False)} — "
            f"{html_lib.escape(readable_reason, quote=False)}]</span>"
        )
        self.cid_omitted += 1

    def _start_img(self, attrs) -> None:
        src = None
        alt = "sin nombre"
        for name, value in attrs:
            lowered = (name or "").lower()
            if lowered == "src":
                src = "" if value is None else value
            elif lowered == "alt" and value is not None:
                alt = value

        # srcset/background/on* se cuentan aunque el img acabe eliminándose.
        rendered_attrs = self._render_attrs("img", [
            (name, value) for name, value in attrs if (name or "").lower() != "src"
        ])

        if src is None:
            return

        image = self._resolve_img_src(src, alt)
        if image is None:
            return

        self._out.append(
            f'<img src="{html_lib.escape(image.to_data_uri(), quote=True)}"{rendered_attrs}>'
        )

    def _resolve_img_src(self, src: str, alt: str) -> CidImage | None:
        candidate = _CONTROL_RE.sub("", src).strip()

        if candidate[:4].lower() == "cid:":
            cid = _normalize_cid(urllib.parse.unquote(candidate[4:]))
            image = self._cid_images.get(cid)
            if image is not None:
                self.cid_resolved += 1
                return image

            reject_reason = self._rejected_cids.get(cid)
            if reject_reason is None:
                self._block(BLOCK_CID_UNRESOLVED)
                readable = "no encontrada en el correo"
            else:
                readable = _REJECT_REASON_LABEL.get(reject_reason, reject_reason)
            self._emit_cid_omitted(alt, readable)
            return None

        if candidate[:5].lower() == "data:":
            # data: no sale de la propia página; si no es imagen válida se elimina.
            return _decode_data_image(candidate)

        # http, https, //, file:, relativas, vacías...
        self._block(BLOCK_REMOTE)
        return None


# -------------------------------------------------
# API pública
# -------------------------------------------------
def sanitize_email_html(
    html: str,
    cid_images: CidImages | None = None,
) -> SanitizeResult:
    """
    Sanea HTML de correo con lista blanca y devuelve un FRAGMENTO de cuerpo.

    No es la frontera de seguridad (esa es la CSP + el proxy bloqueado).
    """
    builder = _SafeHTMLBuilder(cid_images)
    builder.feed(html.replace("\x00", ""))
    builder.close()

    return SanitizeResult(
        html=builder.result_html(),
        blocked=dict(sorted(builder.blocked.items())),
        cid_resolved=builder.cid_resolved,
        cid_omitted=builder.cid_omitted,
    )
