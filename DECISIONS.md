# Registro de decisiones (ADR)

Formato por entrada:

## ADR-NNN — Título (AAAA-MM-DD)

- Contexto:
- Decisión:
- Alternativas descartadas:
- Consecuencias:

## ADR-001 — Censura de PDF fail-closed (2026-10-08)

- Contexto: la censura por palabras fallaba en silencio (PDFs sin capa de texto, cero coincidencias contadas como procesado, metadatos y formularios intactos, sin verificación).
- Decisión: política fail-closed. Un PDF solo se escribe si el resultado, reabierto desde un temporal, supera la verificación; cualquier duda produce error sin archivo. Estados procesado/omitido/error. Lógica en `censura_core` sin UI. Formularios con término: aplanado y redacción. Revalidación de archivos al final del lote. Importes automáticos como opción visible y estricta. Los nombres de archivo solo aparecen en el mensaje visible, nunca en logs.
- Alternativas descartadas: censura sin verificación (fuga silenciosa); OCR automático antes de censurar (diferido: requiere diseño de cadena); umbral de tamaño para imágenes (un DNI pegado es pequeño); vaciar valores de campos (no fiable en PyMuPDF 1.25.1) o resetear todos los campos (pierde datos no sensibles); modificar `ocr_io` para reutilizar helpers (riesgo sobre código validado).
- Consecuencias: más PDFs terminan en error o aviso en lugar de salir «censurados»; el usuario debe aplicar OCR a los escaneados; quedan límites documentados (texto en imágenes, vectores, texto oculto, enlaces eliminados, formularios aplanados); la verificación añade coste de CPU; dependencia de PyMuPDF 1.25.1 con tres bugs sorteados (`scrub` `reset_responses`, `scrub` `attached_files`, `delete_annot`) que deben revisarse al actualizar la librería.

## ADR-002 — EML→PDF con HTML no confiable: defensa en capas (2026-12-29)

- Contexto: EML→PDF pasaba el HTML del correo sin sanear a Chrome headless, sin timeout ni cancelación. Medido: 17-18 peticiones de red con un correo hostil, ejecución de JS, contenido de archivos locales incrustado mediante iframe file://, ruta temporal impresa en el pie de página, fallos de render no registrados y PDFs parciales en el destino.
- Decisión: varias capas independientes, sin dar ninguna por suficiente sola. (1) Saneador allowlist propio que reconstruye el HTML desde los eventos del parser (un desacuerdo entre parsers afecta a la fidelidad, no a la seguridad); (2) CSP en meta como primer elemento de <head>; (3) proxy bloqueado con <-loopback>, sin cabecera ni pie y con perfil temporal; (4) ejecutor de procesos con timeout, cancelación y terminación del árbol; (5) salida fail-closed con validación antes de mover el PDF al destino; (6) logs sin datos personales. Imágenes: solo las incrustadas (cid:), hasta 20 MB por imagen y 50 MB por correo, con calidad original; nunca se omite ninguna sin marca visible y aviso. El contenido remoto se bloquea y se avisa al usuario.
- Alternativas descartadas: --disable-javascript (no funciona en headless); CSP sola (en headless nuevo no bloquea meta refresh ni favicon); nh3/ammonia (no limpia <style>, no informa de lo eliminado y es una dependencia nativa más; se reconsiderará si el saneador llega a ser la única frontera); bleach (abandonado); cargar las imágenes remotas (fuga de privacidad y píxeles de seguimiento); reducir las imágenes grandes con Pillow (pierde calidad, que importa si el correo se usa como prueba); modificar ocr_pdf para reutilizar su terminación de procesos (código validado; se unificará en S12).
- Consecuencias: los PDF no muestran imágenes remotas; el formato de las newsletters queda algo más pobre; los PDF con fotos incrustadas pesan lo mismo que la foto original; una política corporativa que anule el proxy queda cubierta por el saneador y la CSP (comprobado en test); en Windows, limitación con descendientes de procesos ya terminados (sin Job Objects; validado en CI); el test con navegador real es obligatorio en CI; deuda: cuelgue por GC de Tk en la suite.
