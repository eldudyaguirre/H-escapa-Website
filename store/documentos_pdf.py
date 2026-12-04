import io
import os
import shutil
import subprocess
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from django.conf import settings
from django.contrib import messages
from django.http import FileResponse
from django.shortcuts import redirect, render
from django.utils.text import get_valid_filename
from django.views.decorators.http import require_http_methods

from .views import staff_required


MAX_DOCX_SIZE = 20 * 1024 * 1024
ALLOWED_EXTENSION = ".docx"


def _localizar_libreoffice():
    configurado = os.getenv("LIBREOFFICE_PATH", "").strip()
    candidatos = [
        configurado,
        shutil.which("soffice"),
        shutil.which("libreoffice"),
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ]
    return next((str(p) for p in candidatos if p and Path(p).is_file()), None)


def _reservar_espacio_cabecera(archivo_docx, margen_superior_twips=4200):
    """Reserva espacio para el membrete sin alterar el resto del formato DOCX."""
    entrada = io.BytesIO(archivo_docx)
    salida = io.BytesIO()
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    ET.register_namespace("w", ns["w"])

    with zipfile.ZipFile(entrada, "r") as original, zipfile.ZipFile(salida, "w", zipfile.ZIP_DEFLATED) as nuevo:
        for item in original.infolist():
            contenido = original.read(item.filename)
            if item.filename == "word/document.xml":
                raiz = ET.fromstring(contenido)
                for pgmar in raiz.findall(".//w:sectPr/w:pgMar", ns):
                    actual = int(pgmar.get(f"{{{ns['w']}}}top", "0"))
                    if actual < margen_superior_twips:
                        pgmar.set(f"{{{ns['w']}}}top", str(margen_superior_twips))
                contenido = ET.tostring(raiz, encoding="utf-8", xml_declaration=True)
            nuevo.writestr(item, contenido)

    return salida.getvalue()


def _convertir_docx_a_pdf(archivo_docx, carpeta):
    ejecutable = _localizar_libreoffice()
    if not ejecutable:
        raise RuntimeError(
            "No se encontró LibreOffice en el servidor. Instálalo o configura "
            "LIBREOFFICE_PATH en el entorno del servicio H-Escapa."
        )

    origen = Path(carpeta) / "documento.docx"
    salida = Path(carpeta) / "convertido"
    perfil = Path(carpeta) / "perfil-libreoffice"
    salida.mkdir()
    origen.write_bytes(_reservar_espacio_cabecera(archivo_docx))

    comando = [
        ejecutable,
        "--headless",
        f"-env:UserInstallation={perfil.as_uri()}",
        "--convert-to",
        "pdf:writer_pdf_Export",
        "--outdir",
        str(salida),
        str(origen),
    ]
    try:
        resultado = subprocess.run(
            comando,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("La conversión superó el tiempo máximo de 120 segundos.") from exc

    pdf_generado = salida / "documento.pdf"
    if resultado.returncode != 0 or not pdf_generado.is_file():
        detalle = (resultado.stderr or resultado.stdout or "").strip()
        raise RuntimeError(
            "LibreOffice no pudo convertir el documento Word."
            + (f" Detalle: {detalle[:500]}" if detalle else "")
        )
    return pdf_generado


def _crear_pdf_fondo(imagen, ancho, alto, opacidad=1.0, marca_agua=False):
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(ancho, alto))
    with Image.open(imagen) as original:
        original = original.convert("RGBA")
        if marca_agua:
            alpha = original.getchannel("A").point(lambda valor: round(valor * opacidad))
            original.putalpha(alpha)
            max_ancho = ancho * 0.48
            max_alto = alto * 0.48
            escala = min(max_ancho / original.width, max_alto / original.height)
            dib_ancho = original.width * escala
            dib_alto = original.height * escala
            x = (ancho - dib_ancho) / 2
            y = (alto - dib_alto) / 2
        else:
            # La cabecera es una franja horizontal: conservar proporciones y ubicarla arriba.
            max_alto = alto * 0.28
            escala = min(ancho / original.width, max_alto / original.height)
            dib_ancho = original.width * escala
            dib_alto = original.height * escala
            x = (ancho - dib_ancho) / 2
            y = alto - dib_alto
        pdf.drawImage(ImageReader(original), x, y, width=dib_ancho, height=dib_alto, mask="auto")
    pdf.save()
    buffer.seek(0)
    return PdfReader(buffer).pages[0]


def _aplicar_membrete(pdf_entrada):
    static_img = Path(settings.BASE_DIR) / "static" / "img"
    cabecera = static_img / "cabecera.png"
    marca_agua = static_img / "fondo_pdf.png"
    if not cabecera.is_file() or not marca_agua.is_file():
        raise RuntimeError(
            "No se encontraron static/img/cabecera.png y static/img/fondo_pdf.png."
        )

    lector = PdfReader(str(pdf_entrada))
    if not lector.pages:
        raise RuntimeError("El documento Word no generó páginas.")

    escritor = PdfWriter()
    for indice, pagina in enumerate(lector.pages):
        ancho = float(pagina.mediabox.width)
        alto = float(pagina.mediabox.height)
        # Marca de agua detrás del contenido en todas las páginas, incluida la primera.
        fondo = _crear_pdf_fondo(
            marca_agua, ancho, alto, opacidad=0.20, marca_agua=True
        )
        pagina.merge_page(fondo, over=False)

        # La cabecera institucional se aplica únicamente en la primera página.
        if indice == 0:
            membrete = _crear_pdf_fondo(cabecera, ancho, alto)
            pagina.merge_page(membrete, over=False)

        escritor.add_page(pagina)

    salida = io.BytesIO()
    escritor.write(salida)
    salida.seek(0)
    return salida


@staff_required
@require_http_methods(["GET", "POST"])
def documentos_pdf(request):
    if request.method == "POST":
        archivo = request.FILES.get("documento")
        if not archivo:
            messages.error(request, "Selecciona un documento Word para continuar.")
            return redirect("documentos_pdf")
        if Path(archivo.name).suffix.lower() != ALLOWED_EXTENSION:
            messages.error(request, "Solo se permiten documentos Word con extensión .docx.")
            return redirect("documentos_pdf")
        if archivo.size > MAX_DOCX_SIZE:
            messages.error(request, "El archivo supera el límite de 20 MB.")
            return redirect("documentos_pdf")

        nombre_base = get_valid_filename(Path(archivo.name).stem) or "documento"
        try:
            with tempfile.TemporaryDirectory(prefix="hescapa_pdf_") as temporal:
                temporal = Path(temporal)
                pdf_word = _convertir_docx_a_pdf(archivo.read(), temporal)
                pdf_final = _aplicar_membrete(pdf_word)
                respuesta = FileResponse(
                    pdf_final,
                    as_attachment=True,
                    filename=f"{nombre_base}_H-Escapa.pdf",
                    content_type="application/pdf",
                )
                respuesta["X-Content-Type-Options"] = "nosniff"
                respuesta["Cache-Control"] = "private, no-store"
                return respuesta
        except (RuntimeError, OSError, ValueError) as exc:
            messages.error(request, str(exc))
            return redirect("documentos_pdf")

    return render(request, "frm-documentos-pdf.html", {"active_menu": "documentos_pdf"})
