import base64
import io
import os
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, File, Form, UploadFile
from pydantic import BaseModel
from pypdf import PdfReader, PdfWriter
from PIL import Image

from app.parser import extraer_datos_desde_pdf

router = APIRouter(prefix="/incapacidad", tags=["QUALA"])


class RegistroQuala(BaseModel):
    cedula: Optional[str] = None
    nombre: Optional[str] = None
    fecha_inicio: Optional[str] = None
    fecha_fin: Optional[str] = None
    dias_incapacidad: Optional[int] = None
    diagnostico: Optional[str] = None
    origen_enfermedad: str = "1"
    tipo_contingencia: str = "1"
    tipo_atencion: str = "1"
    tramite: str = "1"
    observ: str = ""
    txtmednumide: str = ""
    txtmednom: str = ""
    txtmedrm: str = ""
    txtmedtelcto: str = ""
    txtnuminceps: str = ""
    advertencias: List[str] = []


class ResultadoQuala(BaseModel):
    archivo: str
    exito: bool = False
    es_incapacidad: bool = False
    error: Optional[str] = None
    registros: List[RegistroQuala] = []
    pdf_base64: Optional[str] = None


def _preprocesar(img_gris):
    """Quita el fondo texturizado de fotos/escaneos y binariza."""
    try:
        import cv2
        import numpy as np

        g = np.array(img_gris)
        fondo = cv2.medianBlur(g, 51)
        norm = cv2.divide(g, fondo, scale=255)
        _, binaria = cv2.threshold(norm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return Image.fromarray(binaria)
    except Exception:
        return img_gris


def _ocr_pdf(pdf_bytes: bytes, max_paginas: int = 6) -> str:
    try:
        import pymupdf as fitz
    except ImportError:
        try:
            import fitz
        except ImportError:
            raise ImportError("Falta instalar PyMuPDF. Ejecuta: pip install pymupdf")

    textos = []
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    
    try:
        for i, page in enumerate(doc):
            if i >= max_paginas:
                break
            # Extraer texto normal
            texto_pagina = page.get_text("text")
            
            # Si está vacío, usar OCR (necesita Tesseract instalado)
            if not texto_pagina.strip():
                try:
                    texto_pagina = page.get_textpage_ocr().extractText()
                except Exception:
                    texto_pagina = ""
            
            textos.append(texto_pagina)
    finally:
        doc.close()
        
    return "\n".join(textos)


def procesar_quala_bytes(contenido: bytes, nombre_archivo: str,
                         asunto: str = "", password: str = "") -> ResultadoQuala:
    res = ResultadoQuala(archivo=nombre_archivo)

    try:
        texto_extraido = ""
        
        # 1. ¿Es un PDF real?
        if contenido[:5] == b"%PDF-":
            try:
                reader = PdfReader(io.BytesIO(contenido))
                if reader.is_encrypted and not reader.decrypt(password or ""):
                    raise ValueError("PDF protegido con contraseña")
                
                # Extraer texto con pypdf
                for page in reader.pages:
                    texto_extraido += (page.extract_text() or "") + "\n"
                
                # Si no hay texto, es un PDF escaneado -> OCR con PyMuPDF
                if not texto_extraido.strip():
                    texto_extraido = _ocr_pdf(contenido)
                    
                res.pdf_base64 = base64.b64encode(contenido).decode()
            except Exception as e:
                raise ValueError(f"Error leyendo PDF: {e}")
                
        # 2. ¿Es una imagen?
        else:
            try:
                img = Image.open(io.BytesIO(contenido))
                img.load()
                # Convertir imagen a PDF para guardarlo en base64
                img_rgb = img.convert("RGB")
                pdf_buf = io.BytesIO()
                img_rgb.save(pdf_buf, "PDF", resolution=150.0)
                res.pdf_base64 = base64.b64encode(pdf_buf.getvalue()).decode()
                
                # Como es imagen, forzamos el OCR
                texto_extraido = _ocr_pdf(pdf_buf.getvalue())
            except Exception:
                # 3. Si no es PDF ni imagen, asumimos que es texto plano
                try:
                    texto_extraido = contenido.decode("utf-8")
                    res.pdf_base64 = base64.b64encode(contenido).decode()
                except Exception:
                    raise ValueError("Formato de archivo no soportado (ni PDF, ni imagen, ni texto)")

        if not texto_extraido.strip():
            res.error = "El archivo no contiene texto legible (puede ser una foto borrosa o un PDF vacío)."
            return res

        # Llamamos al parser
        datos = extraer_datos_desde_pdf(texto_extraido, eps="QUALA")

        if not datos.cedula and not datos.fecha_inicio:
            res.es_incapacidad = False
            res.error = "No se detectaron datos de incapacidad (cédula o fechas) en el texto."
            return res

        res.es_incapacidad = True
        advertencias = []

        cedula = "".join(c for c in (datos.cedula or "") if c.isdigit())
        if not cedula:
            advertencias.append("Sin cédula legible")

        if not datos.fecha_inicio or not datos.fecha_fin:
            advertencias.append("Fechas no legibles")

        dias = datos.dias_totales or datos.dias_pagar or None
        if datos.fecha_inicio and datos.fecha_fin:
            try:
                f_ini = datetime.strptime(datos.fecha_inicio, "%Y-%m-%d")
                f_fin = datetime.strptime(datos.fecha_fin, "%Y-%m-%d")
                calc = (f_fin - f_ini).days + 1
                if calc < 1:
                    advertencias.append("Fecha fin menor a fecha inicio")
                if dias is None:
                    dias = calc
                elif dias != calc:
                    advertencias.append(f"Días del documento ({dias}) no coinciden con fechas ({calc})")
            except ValueError:
                pass

        if not datos.diagnostico:
            advertencias.append("Diagnóstico no legible")

        res.registros.append(RegistroQuala(
            cedula=cedula or None,
            fecha_inicio=datos.fecha_inicio,
            fecha_fin=datos.fecha_fin,
            dias_incapacidad=dias,
            diagnostico=datos.diagnostico or "",
            txtnuminceps=datos.numero_solicitud or "",
            advertencias=advertencias,
        ))
        res.exito = True

    except Exception as e:
        res.error = str(e)

    return res


@router.post("/procesar-quala", response_model=ResultadoQuala)
async def procesar_quala(
    file: UploadFile = File(...),
    asunto: str = Form(""),
    password: str = Form(""),
    incluir_pdf: bool = Form(False),
):
    contenido = await file.read()
    res = procesar_quala_bytes(contenido, file.filename or "adjunto", asunto, password)
    if not incluir_pdf:
        res.pdf_base64 = None  # Evita respuestas gigantes en Swagger
    return res