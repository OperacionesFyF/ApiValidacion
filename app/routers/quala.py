import base64
import io
import os
import re
import unicodedata
from collections import Counter
from datetime import datetime
from types import SimpleNamespace
from typing import List, Optional
import logging
import shutil
from fastapi.concurrency import run_in_threadpool

from fastapi import APIRouter, File, Form, UploadFile
from pydantic import BaseModel
from pypdf import PdfReader, PdfWriter
from PIL import Image

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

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

def _extraer_texto_pymupdf(pdf_bytes: bytes) -> str:
    if not fitz: return ""
    textos = []
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        for page in doc:
            # 1. Texto normal
            texto_pagina = page.get_text("text")
            
            # 2. Extraer también los campos de formulario (widgets)
            # Esto captura los encabezados generados por sistemas médicos
            for widget in page.widgets():
                if widget.field_value:
                    texto_pagina += f"\n{widget.field_value}\n"
                    
            if texto_pagina and len(texto_pagina.strip()) > 10:
                # Solo descartar si es basura binaria real
                basura = sum(1 for c in texto_pagina if unicodedata.category(c) in ('Cc', 'Cf', 'Co', 'Cs', 'Cn') and c not in '\n\r\t')
                if len(texto_pagina) > 0 and (basura / len(texto_pagina)) > 0.3:
                    continue
                textos.append(texto_pagina)
        doc.close()
    except Exception as e:
        print(f"Error leyendo con PyMuPDF: {e}")
    
    resultado = "\n".join(textos)
    
    # RESCATE: Si no hay texto, forzar lectura plana sin filtros
    if not resultado.strip():
        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            for page in doc:
                resultado += page.get_text("text") + "\n"
            doc.close()
        except Exception as e:
            print(f"Error en rescate PyMuPDF: {e}")
            
    return resultado

# ===========================================================================
# NUEVAS FUNCIONES DE OCR (PASO 3)
# ===========================================================================
class OcrNoDisponible(RuntimeError):
    pass

def verificar_ocr():
    if shutil.which("tesseract") is None:
        raise OcrNoDisponible("Tesseract no está instalado o no está en el PATH.")
    try:
        import pytesseract
        idiomas = pytesseract.get_languages(config="")
    except Exception as e:
        raise OcrNoDisponible(f"No se pudo consultar Tesseract: {e}")
    faltantes = {"spa", "eng"} - set(idiomas)
    if faltantes:
        raise OcrNoDisponible(
            f"Tesseract no tiene los idiomas: {', '.join(sorted(faltantes))}. "
            f"Disponibles: {', '.join(sorted(idiomas))}"
        )
    logging.info("OCR verificado: Tesseract con idiomas eng y spa disponibles.")

def _ocr_pagina(page) -> str:
    try:
        import pytesseract
        texto = page.get_textpage_ocr(language="spa+eng").extractText()
        if texto and texto.strip():
            return texto
    except Exception as e:
        logging.warning(f"OCR nativo de PyMuPDF falló (pág. {page.number}): {e}")

    try:
        import pytesseract
        pix = page.get_pixmap(dpi=300)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        img = _preprocesar(img.convert("L"))
        return pytesseract.image_to_string(img, lang="spa+eng")
    except Exception as e:
        logging.error(f"OCR alternativo falló (pág. {page.number}): {e}")
        return ""

def _ocr_pdf(pdf_bytes: bytes, max_paginas: int = 6) -> str:
    if not fitz:
        raise OcrNoDisponible("PyMuPDF no está instalado.")
    verificar_ocr()
    textos = []
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        for i, page in enumerate(doc):
            if i >= max_paginas:
                break
            texto_pagina = page.get_text("text")
            if not texto_pagina.strip():
                logging.info(f"Aplicando OCR a la página {i + 1}...")
                texto_pagina = _ocr_pagina(page)
            textos.append(texto_pagina)
        doc.close()
    except OcrNoDisponible:
        raise
    except Exception as e:
        logging.error(f"Error general en OCR: {e}")
        raise OcrNoDisponible(f"Fallo al procesar OCR: {e}")
    return "\n".join(textos)
# ===========================================================================

def _normalizar_fecha(fecha_str: str) -> Optional[str]:
    if not fecha_str: return None
    fecha_str = fecha_str.strip()
    try:
        if "/" in fecha_str:
            return datetime.strptime(fecha_str, "%d/%m/%Y").strftime("%Y-%m-%d")
        elif "-" in fecha_str:
            return datetime.strptime(fecha_str, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        pass
    return fecha_str

# ===========================================================================
# EXTRACTOR 1: FORMATO QUIRÚRGICO (se conserva TAL CUAL el original)
# ===========================================================================
def _extraer_datos_quirurgico(t: str):
    t = unicodedata.normalize("NFC", t).replace("\xa0", " ")

    # --- 1. CÉDULA ---
    cedula = None
    cand = re.findall(r'\b(\d{6,11})\s*\n?\s*N[uú]mero\s+de\s+documento', t, re.IGNORECASE)
    if cand:
        cedula = Counter(cand).most_common(1)[0][0]
    else:
        t2 = re.sub(r'Documento\s+de\s+Identidad:?\s*\d+', '', t, flags=re.IGNORECASE)
        t2 = re.sub(r'N[uú]mero\s+de\s+Identificaci[oó]n:?\s*\d+', '', t2, flags=re.IGNORECASE)
        nums = re.findall(r'\b\d{7,11}\b', t2)
        if nums:
            cedula = Counter(nums).most_common(1)[0][0]

    # --- 2. NOMBRE ---
    nombre = None
    NOM = r'[A-ZÁÉÍÓÚÑ]{2,}(?:[ \t\r\n]+[A-ZÁÉÍÓÚÑ]{2,}){1,5}'
    cn = re.findall(r'IDENTIFICACI[OÓ]N\s+(' + NOM + r')\s+Nombre\s+del\s+[Pp]aciente', t)
    cn += re.findall(r'Nombre\s+del\s+[Pp]aciente\s*:?\s+(' + NOM + r')\s+(?:Tipo\s+de\s+documento|C[ée]dula|C\.C\.)', t)
    cn = [" ".join(n.split()) for n in cn]
    if cn:
        nombre = Counter(cn).most_common(1)[0][0]

    # --- 3. FECHAS ---
    fecha_inicio, fecha_fin = None, None
    match_rango = re.search(r'Fecha\s+(?:de\s+)?Inicio\s+(?:de\s+)?Incapacidad[\s:]*(\d{2}/\d{2}/\d{4}).*?Fecha\s+(?:de\s+)?fin\s+(?:de\s+)?Incapacidad[\s:]*(\d{2}/\d{2}/\d{4})', t, re.DOTALL | re.IGNORECASE)
    
    if match_rango:
        fecha_inicio = _normalizar_fecha(match_rango.group(1))
        fecha_fin = _normalizar_fecha(match_rango.group(2))
    else:
        match_alt = re.search(r'Desde:?\s*(\d{2}/\d{2}/\d{4}).*?Hasta:?\s*(\d{2}/\d{2}/\d{4})', t, re.DOTALL | re.IGNORECASE)
        if match_alt:
            fecha_inicio = _normalizar_fecha(match_alt.group(1))
            fecha_fin = _normalizar_fecha(match_alt.group(2))
        else:
            fechas = re.findall(r'\b\d{2}/\d{2}/\d{4}\b', t)
            if len(fechas) >= 2:
                fecha_inicio = _normalizar_fecha(fechas[-2])
                fecha_fin = _normalizar_fecha(fechas[-1])

    # --- 4. DÍAS ---
    dias = None
    match_dias = re.search(r'D[ií]as\s+de\s+Incapacidad:?\s*(\d+)', t, re.IGNORECASE)
    if match_dias:
        dias = int(match_dias.group(1))
    
    # --- 5. DIAGNÓSTICO ---
    diagnostico = None
    match_diag = re.search(r'(?:Código Diagnóstico|Diagnóstico Principal|Diagnóstico):?\s*([A-Z]\d{3}[A-Z0-9]?)', t, re.IGNORECASE)
    if match_diag:
        diagnostico = match_diag.group(1)
    else:
        match_diag2 = re.search(r'\b([A-TV-Z]\d{3})\b\s+[A-ZÁÉÍÓÚ]{4,}', t)
        if match_diag2:
            diagnostico = match_diag2.group(1)

    return SimpleNamespace(
        cedula=cedula, nombre=nombre,
        fecha_inicio=fecha_inicio, fecha_fin=fecha_fin,
        dias_totales=dias, dias_pagar=None,
        diagnostico=diagnostico, numero_solicitud=None,
    )

# ===========================================================================
# EXTRACTOR 2: FORMATO GENÉRICO
# ===========================================================================
_PATRONES_EXCLUIR_CEDULA = [
    r'NIT[.:\s]*\d+',
    r'Tel[eé]fono[:\s]*\d+',
    r'No\.?\s*\d{10,}',
    r'\b20\d{12,}\b',
    r'\b9\d{9}\b',
]

def _limpiar_texto(t: str) -> str:
    t = unicodedata.normalize("NFC", t).replace("\xa0", " ")
    t = re.sub(r'[ \t]+', ' ', t)
    return t

def _texto_sin_ruido_para_cedula(t: str) -> str:
    t2 = t
    for pat in _PATRONES_EXCLUIR_CEDULA:
        t2 = re.sub(pat, ' ', t2, flags=re.IGNORECASE)
    return t2

def _extraer_cedula_generico(t: str) -> Optional[str]:
    m = re.search(
        r'(?:Identificaci[oó]n|C[eé]dula(?:\s+de\s+ciudadan[ií]a)?|'
        r'Documento\s+de\s+Identidad|N[uú]mero\s+de\s+documento|'
        r'N[uú]mero\s+de\s+Identificaci[oó]n)'
        r'\s*:?\s*(?:CC|C\.C\.|TI|CE|PA|RC|MS)?\s*[:\-]?\s*(\d{6,11})\b',
        t, re.IGNORECASE,
    )
    if m:
        return m.group(1)

    m = re.search(
        r'\b(\d{6,11})\s*\n?\s*(?:N[uú]mero\s+de\s+documento|'
        r'Identificaci[oó]n|C[eé]dula)',
        t, re.IGNORECASE,
    )
    if m:
        return m.group(1)

    t2 = _texto_sin_ruido_para_cedula(t)
    nums = re.findall(r'\b\d{6,11}\b', t2)
    if nums:
        return Counter(nums).most_common(1)[0][0]

    return None

_NOMBRE_MAYUS = r'[A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\'\-]{1,}(?:\s+[A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\'\-]{1,}){1,5}'

def _extraer_nombre_generico(t: str) -> Optional[str]:
    candidatos: List[str] = []

    ap1 = re.search(r'Primer\s+apellido\s*:\s*([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\'\-]+)', t)
    ap2 = re.search(r'Segundo\s+apellido\s*:\s*([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\'\-]+)', t)
    no1 = re.search(r'Primer\s+nombre\s*:\s*([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\'\-]+)', t)
    no2 = re.search(r'Segundo\s+nombre\s*:\s*([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\'\-]+)', t)
    partes = [x.group(1) for x in (no1, no2, ap1, ap2) if x]
    if partes:
        candidatos.append(" ".join(partes))

    for pat in (
        r'Nombre\s+del\s+[Pp]aciente\s*:?\s*(' + _NOMBRE_MAYUS + r')',
        r'Paciente\s*:\s*(' + _NOMBRE_MAYUS + r')',
        r'Informaci[oó]n\s+suministrada\s+por\s*:\s*Paciente\s*,\s*(' + _NOMBRE_MAYUS + r')',
    ):
        for m in re.finditer(pat, t):
            candidatos.append(" ".join(m.group(1).split()))

    for m in re.finditer(
        r'IDENTIFICACI[OÓ]N\s+(' + _NOMBRE_MAYUS + r')\s+Nombre\s+del\s+[Pp]aciente', t
    ):
        candidatos.append(" ".join(m.group(1).split()))

    if not candidatos:
        for m in re.finditer(r'\b(' + _NOMBRE_MAYUS + r')\b', t):
            s = " ".join(m.group(1).split())
            if not re.search(
                r'\b(CENTRO|MEDICO|CLINICA|HOSPITAL|INCAPACIDAD|ENFERMEDAD|'
                r'GENERAL|DIAGNOSTICO|PACIENTE|IDENTIFICACION|RESUMEN|'
                r'HISTORIA|DATOS|MEDICO|ORIGINAL|FIRMADO)\b', s
            ):
                candidatos.append(s)

    if not candidatos:
        return None

    return Counter(candidatos).most_common(1)[0][0]

_FECHA_RE = r'\b(\d{2})[/\-](\d{2})[/\-](\d{4})\b'

def _todas_las_fechas(t: str) -> List[tuple]:
    out = []
    for m in re.finditer(_FECHA_RE, t):
        d, mo, y = m.groups()
        try:
            dt = datetime(int(y), int(mo), int(d))
            out.append((m.start(), dt.strftime("%Y-%m-%d")))
        except ValueError:
            pass
    return out

def _norm_g3(g3) -> Optional[str]:
    d, m, y = g3
    try:
        return datetime(int(y), int(m), int(d)).strftime("%Y-%m-%d")
    except ValueError:
        return None

def _extraer_fechas_generico(t: str):
    m = re.search(
        r'Desde\s*:?\s*' + _FECHA_RE + r'.*?Hasta\s*:?\s*' + _FECHA_RE,
        t, re.DOTALL | re.IGNORECASE,
    )
    if m:
        return (_norm_g3(m.group(1, 2, 3)), _norm_g3(m.group(4, 5, 6)))

    m = re.search(
        r'Fecha\s+(?:de\s+)?Inicio\s+(?:de\s+)?Incapacidad[\s:]*' + _FECHA_RE +
        r'.*?Fecha\s+(?:de\s+)?fin\s+(?:de\s+)?Incapacidad[\s:]*' + _FECHA_RE,
        t, re.DOTALL | re.IGNORECASE,
    )
    if m:
        return (_norm_g3(m.group(1, 2, 3)), _norm_g3(m.group(4, 5, 6)))

    m = re.search(
        r'(?:desde|inicio|del)\s*:?\s*' + _FECHA_RE +
        r'.*?(?:hasta|fin|al)\s*:?\s*' + _FECHA_RE,
        t, re.DOTALL | re.IGNORECASE,
    )
    if m:
        return (_norm_g3(m.group(1, 2, 3)), _norm_g3(m.group(4, 5, 6)))

    fechas = _todas_las_fechas(t)
    if len(fechas) >= 2:
        mejor = None
        for i in range(len(fechas) - 1):
            p1, f1 = fechas[i]
            p2, f2 = fechas[i + 1]
            try:
                d1 = datetime.strptime(f1, "%Y-%m-%d")
                d2 = datetime.strptime(f2, "%Y-%m-%d")
            except ValueError:
                continue
            if d2 < d1:
                continue
            delta = (d2 - d1).days
            if delta > 60:
                continue
            distancia_texto = p2 - p1
            score = (delta, distancia_texto)
            if mejor is None or score < mejor[0]:
                mejor = (score, f1, f2)
        if mejor:
            return (mejor[1], mejor[2])

    return (None, None)

def _extraer_dias_generico(t: str) -> Optional[int]:
    m = re.search(r'D[ií]as?\s+de\s+incapacidad\s*:?\s*(\d+)', t, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r'incapacitad[oa]\s+por\s+(\d+)\s+d[ií]as?', t, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None

_CIE10_RE = r'\b([A-TV-Z]\d{2,3}(?:\.\d)?[A-Z0-9]?)\b'

def _extraer_diagnostico_generico(t: str) -> Optional[str]:
    for pat in (
        r'Diagn[oó]stico\s+que\s+genera\s+la\s+incapacidad\s*:?\s*' + _CIE10_RE,
        r'Diagn[oó]stico\s+[Pp]rincipal\s*:?\s*[^()]*?\(' + _CIE10_RE + r'\)',
        r'Diagn[oó]stico\s+[Pp]rincipal\s*:?\s*' + _CIE10_RE,
        r'C[oó]digo\s+Diagn[oó]stico\s*:?\s*' + _CIE10_RE,
        r'Diagn[oó]stico\s*:?\s*' + _CIE10_RE,
    ):
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            return m.group(1).upper()

    for m in re.finditer(_CIE10_RE, t):
        code = m.group(1).upper()
        if code in {"CC", "TI", "CE"}:
            continue
        ctx = t[max(0, m.start() - 40):m.start()].lower()
        if any(k in ctx for k in ("nit", "tel", "teléfono", "telefono", "no.", "factura")):
            continue
        return code

    return None

def _extraer_numero_solicitud_generico(t: str) -> Optional[str]:
    m = re.search(
        r'INCAPACIDAD\s*-\s*ENFERMEDAD\s*GENERAL\s*No\.?\s*(\d{8,})',
        t, re.IGNORECASE,
    )
    if m:
        return m.group(1)
    m = re.search(r'\b(20\d{10,})\b', t)
    if m:
        return m.group(1)
    return None

def _extraer_datos_generico(t: str):
    t = _limpiar_texto(t)

    cedula = _extraer_cedula_generico(t)
    nombre = _extraer_nombre_generico(t)
    fi, ff = _extraer_fechas_generico(t)
    dias = _extraer_dias_generico(t)
    diag = _extraer_diagnostico_generico(t)
    num_sol = _extraer_numero_solicitud_generico(t)

    if dias is None and fi and ff:
        try:
            d1 = datetime.strptime(fi, "%Y-%m-%d")
            d2 = datetime.strptime(ff, "%Y-%m-%d")
            calc = (d2 - d1).days + 1
            if calc >= 1:
                dias = calc
        except ValueError:
            pass

    return SimpleNamespace(
        cedula=cedula,
        nombre=nombre,
        fecha_inicio=fi,
        fecha_fin=ff,
        dias_totales=dias,
        dias_pagar=None,
        diagnostico=diag,
        numero_solicitud=num_sol,
    )

# ===========================================================================
# DISPATCHER
# ===========================================================================
def _extraer_datos(t: str):
    if re.search(r'INCAPACIDAD\s*-\s*ENFERMEDAD\s*GENERAL', t, re.IGNORECASE):
        return _extraer_datos_generico(t)

    if re.search(r'Nombre\s+del\s+[Pp]aciente', t) and re.search(
        r'Fecha\s+(?:de\s+)?Inicio\s+(?:de\s+)?Incapacidad', t, re.IGNORECASE
    ):
        return _extraer_datos_quirurgico(t)

    return _extraer_datos_generico(t)

def procesar_quala_bytes(contenido: bytes, nombre_archivo: str,
                         asunto: str = "", password: str = "") -> ResultadoQuala:
    res = ResultadoQuala(archivo=nombre_archivo)

    try:
        texto_extraido = ""
        if contenido[:5] == b"%PDF-":
            try:
                reader = PdfReader(io.BytesIO(contenido))
                if reader.is_encrypted and not reader.decrypt(password or ""):
                    raise ValueError("PDF protegido con contraseña")
                
                # 1. Intentar con PyMuPDF mejorado
                texto_extraido = _extraer_texto_pymupdf(contenido)
                
                # 2. Si falla, intentar con pypdf
                if not texto_extraido.strip():
                    for page in reader.pages:
                        texto_extraido += (page.extract_text() or "") + "\n"
                        
                # 3. Si sigue fallando, intentar OCR
                if not texto_extraido.strip():
                    texto_extraido = _ocr_pdf(contenido)
                    
                res.pdf_base64 = base64.b64encode(contenido).decode()
            except Exception as e:
                raise ValueError(f"Error leyendo PDF: {e}")
        else:
            try:
                img = Image.open(io.BytesIO(contenido))
                img.load()
                img_rgb = img.convert("RGB")
                pdf_buf = io.BytesIO()
                img_rgb.save(pdf_buf, "PDF", resolution=150.0)
                res.pdf_base64 = base64.b64encode(pdf_buf.getvalue()).decode()
                texto_extraido = _ocr_pdf(pdf_buf.getvalue())
            except Exception:
                try:
                    texto_extraido = contenido.decode("utf-8")
                    res.pdf_base64 = base64.b64encode(contenido).decode()
                except Exception:
                    raise ValueError("Formato de archivo no soportado")

        if not texto_extraido.strip():
            res.error = "El archivo no contiene texto legible."
            return res

        datos = _extraer_datos(texto_extraido)

        if not datos.cedula and not datos.fecha_inicio:
            res.es_incapacidad = False
            res.error = "No se detectaron datos de incapacidad en el texto."
            return res

        res.es_incapacidad = True
        advertencias = []

        cedula_limpia = "".join(c for c in (datos.cedula or "") if c.isdigit())
        if not cedula_limpia:
            advertencias.append("Sin cédula legible")

        if not datos.fecha_inicio or not datos.fecha_fin:
            advertencias.append("Fechas no legibles")

        dias = datos.dias_totales
        if datos.fecha_inicio and datos.fecha_fin:
            try:
                f_ini = datetime.strptime(datos.fecha_inicio, "%Y-%m-%d")
                f_fin = datetime.strptime(datos.fecha_fin, "%Y-%m-%d")
                calc = (f_fin - f_ini).days + 1
                if calc < 1:
                    advertencias.append("Fecha fin menor a fecha inicio")
                if dias is None:
                    dias = calc
            except ValueError:
                pass

        if not datos.diagnostico:
            advertencias.append("Diagnóstico no legible")

        # NOTA: Se ha eliminado la línea txtnuminceps=... para que quede vacío como se solicitó.
        res.registros.append(RegistroQuala(
            cedula=cedula_limpia or None,
            nombre=datos.nombre,
            fecha_inicio=datos.fecha_inicio,
            fecha_fin=datos.fecha_fin,
            dias_incapacidad=dias,
            diagnostico=datos.diagnostico or "",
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
    nombre = file.filename or "adjunto"
    
    # Ejecutamos el procesamiento (que incluye OCR) en un hilo separado para no bloquear el event loop de FastAPI
    res = await run_in_threadpool(procesar_quala_bytes, contenido, nombre, asunto, password)
    
    if not incluir_pdf:
        res.pdf_base64 = None
    return res