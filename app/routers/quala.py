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

# =================TESSERECT=================================================
import pytesseract
import os

# Ruta de tu ejecutable
tesseract_path = r'C:\Users\dell\AppData\Local\Tesseract-OCR\tesseract.exe'
pytesseract.pytesseract.tesseract_cmd = tesseract_path

# NUEVO: Le decimos a Windows (y a PyMuPDF) dónde están los idiomas
# (Asumiendo que la carpeta tessdata está junto al ejecutable)
os.environ['TESSDATA_PREFIX'] = r'C:\Users\dell\AppData\Local\Tesseract-OCR\tessdata'
# ===========================================================================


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

_CV2_AVISADO = False

def _preprocesar_pil(img_gris):
    """Respaldo sin OpenCV/numpy: quita sombras de fondo y binariza solo con PIL."""
    from PIL import ImageFilter, ImageChops
    w, h = img_gris.size
    chico = img_gris.resize((max(1, w // 4), max(1, h // 4)))
    fondo = chico.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.GaussianBlur(6)).resize((w, h))
    diff = ImageChops.subtract(fondo, img_gris)          # texto oscuro -> valores altos
    return diff.point(lambda p: 0 if p > 28 else 255).convert("L")

def _preprocesar(img_gris):
    global _CV2_AVISADO
    try:
        import cv2
        import numpy as np
        g = np.array(img_gris)
        fondo = cv2.medianBlur(g, 51)
        norm = cv2.divide(g, fondo, scale=255)
        _, binaria = cv2.threshold(norm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return Image.fromarray(binaria)
    except Exception as e:
        if not _CV2_AVISADO:
            logging.warning(f"OpenCV/numpy no disponible ({e}); se usa preprocesado con PIL. "
                            f"Instala con: pip install opencv-python-headless numpy")
            _CV2_AVISADO = True
        try:
            return _preprocesar_pil(img_gris)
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
            for widget in page.widgets():
                if widget.field_value:
                    texto_pagina += f"\n{widget.field_value}\n"
                    
            if texto_pagina and len(texto_pagina.strip()) > 10:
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

_PALABRAS_NO_NOMBRE = {"LICENCIA", "CERTIFICADO", "NIT", "POR", "MATERNIDAD", "EMISION", "INCAPACIDAD",
                       "EPS", "NUEVA", "DIAGNOSTICO", "COTIZANTE", "EMPLEADOR"}

def _puntaje_campos(texto: str) -> int:
    """Calidad de una lectura OCR: campos clave extraídos (máx. 5) + 1 si los días cuadran con las fechas."""
    if not texto or not texto.strip():
        return 0
    try:
        d = _extraer_datos(texto)
    except Exception:
        return 0
    nombre_ok = bool(d.nombre) and len(d.nombre.split()) >= 2 and not (
        set(d.nombre.upper().split()) & _PALABRAS_NO_NOMBRE)
    score = (
        (1 if d.cedula and getattr(d, 'cedula_anclada', False) else 0)
        + (1 if nombre_ok else 0)
        + (1 if d.fecha_inicio else 0)
        + (1 if d.fecha_fin else 0)
        + (1 if d.diagnostico else 0)
    )
    try:
        dl = getattr(d, 'dias_leidos', None)
        if d.fecha_inicio and d.fecha_fin and dl is not None:
            calc = (datetime.strptime(d.fecha_fin, "%Y-%m-%d") - datetime.strptime(d.fecha_inicio, "%Y-%m-%d")).days + 1
            if calc == dl:
                score += 1
    except Exception:
        pass
    return score

_OCR_DPI = 300

def _clave_lectura(texto: str):
    """Huella de los campos clave de una lectura (para saber si dos lecturas coinciden)."""
    try:
        d = _extraer_datos(texto)
    except Exception:
        return None
    return (d.cedula, " ".join((d.nombre or "").split()), d.fecha_inicio, d.fecha_fin,
            (d.diagnostico or "").upper())

def _ocr_pagina_variantes(page, max_variantes: int = 8) -> List[str]:
    """Lee la página varias veces (distinta resolución / preprocesado / modo de segmentación).

    Devuelve los textos ordenados de mejor a peor. Solo se detiene antes de tiempo si dos
    lecturas completas y consistentes coinciden en todos los campos. En fotos difíciles el
    OCR falla distinto en cada lectura, por eso luego se vota campo por campo.
    (page.get_textpage_ocr usa 72 dpi por defecto y da basura, por eso no se usa primero.)
    """
    import pytesseract
    resultados = []        # (score, texto)
    claves_buenas = Counter()
    renders = {}

    base = _OCR_DPI
    combos = [
        (base, "prep", ""), (base, "prep", "--psm 4"),
        (int(base * 0.83), "prep", ""), (int(base * 1.17), "prep", ""),
        (base, "pil", "--psm 6"), (base, "prep", "--psm 6"),
        (int(base * 0.83), "prep", "--psm 4"), (base, "gris", ""),
    ]
    try:
        for dpi, modo, cfg in combos[:max_variantes]:
            try:
                if (dpi, modo) not in renders:
                    if dpi not in renders:
                        pix = page.get_pixmap(dpi=dpi)
                        renders[dpi] = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L")
                    g = renders[dpi]
                    if modo == "prep":
                        im = _preprocesar(g)
                    elif modo == "pil":
                        try:
                            im = _preprocesar_pil(g)
                        except Exception:
                            im = g
                    else:
                        im = g
                    renders[(dpi, modo)] = im
                texto = pytesseract.image_to_string(renders[(dpi, modo)], lang="spa+eng", config=cfg, timeout=25) or ""
            except Exception as e:
                logging.warning(f"Tesseract falló (pág. {page.number}, dpi={dpi}, {modo}, '{cfg}'): {e}")
                continue
            score = _puntaje_campos(texto)
            resultados.append((score, texto))
            if score >= 6:
                clave = _clave_lectura(texto)
                if clave:
                    claves_buenas[clave] += 1
                    if claves_buenas[clave] >= 2:
                        break
    except Exception as e:
        logging.error(f"OCR falló (pág. {page.number}): {e}")

    if not any(t.strip() for _, t in resultados):
        try:
            nativo = page.get_textpage_ocr(language="spa+eng", dpi=_OCR_DPI, full=True).extractText() or ""
            resultados.append((0, nativo))
        except Exception as e:
            logging.warning(f"OCR nativo de PyMuPDF falló (pág. {page.number}): {e}")

    resultados.sort(key=lambda r: (r[0], len(r[1].strip())), reverse=True)
    return [t for _, t in resultados] or [""]

def _ocr_pdf_candidatos(pdf_bytes: bytes, max_paginas: int = 6) -> List[str]:
    """Devuelve varias lecturas completas del documento (una por variante de OCR)."""
    if not fitz:
        raise OcrNoDisponible("PyMuPDF no está instalado.")
    verificar_ocr()
    paginas: List[List[str]] = []
    candidatos: List[str] = [""]
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        for i, page in enumerate(doc):
            if i >= max_paginas:
                break
            nativo = page.get_text("text")
            if nativo.strip():
                paginas.append([nativo])
            else:
                logging.info(f"Aplicando OCR a la página {i + 1}...")
                # La 1.ª página (donde está el certificado) se lee a fondo; las demás, rápido
                paginas.append(_ocr_pagina_variantes(page, 8 if i == 0 else 2))
            n = max(len(v) for v in paginas)
            candidatos = ["\n".join(v[j] if j < len(v) else v[0] for v in paginas) for j in range(n)]
            # Si la mejor lectura ya trae todo y es consistente, no se siguen leyendo páginas
            if _puntaje_campos(candidatos[0]) >= 5:
                break
        doc.close()
    except OcrNoDisponible:
        raise
    except Exception as e:
        logging.error(f"Error general en OCR: {e}")
        raise OcrNoDisponible(f"Fallo al procesar OCR: {e}")
    return candidatos

def _ocr_pdf(pdf_bytes: bytes, max_paginas: int = 6) -> str:
    return _ocr_pdf_candidatos(pdf_bytes, max_paginas)[0]

# ---------------------------------------------------------------------------
# VOTACIÓN ENTRE LECTURAS: el OCR se equivoca distinto en cada variante, pero el
# dato correcto se repite. Se elige campo por campo.
# ---------------------------------------------------------------------------
def _extraer_datos_votando(candidatos: List[str]):
    lista = []
    for c in candidatos:
        if c and c.strip():
            try:
                lista.append(_extraer_datos(c))
            except Exception:
                pass
    if not lista:
        return _extraer_datos("")
    if len(lista) == 1:
        return lista[0]

    # Cédula: preferir las que salen de una etiqueta
    anc = [d.cedula for d in lista if d.cedula and getattr(d, "cedula_anclada", False)]
    pool = anc or [d.cedula for d in lista if d.cedula]
    cedula = Counter(pool).most_common(1)[0][0] if pool else None

    # Nombre: el que más lecturas "contiene" (un nombre cortado cuenta a favor del completo)
    nombres = [" ".join(d.nombre.split()) for d in lista if d.nombre
               and len(d.nombre.split()) >= 2
               and not (set(d.nombre.upper().split()) & _PALABRAS_NO_NOMBRE)]
    if not nombres:
        nombres = [" ".join(d.nombre.split()) for d in lista if d.nombre]
    cn = Counter(nombres)
    nombre = max(cn, key=lambda n: (sum(v for c, v in cn.items() if set(c.split()) <= set(n.split())), len(n))) if cn else None

    # Días (campo rotulado "Días de incapacidad")
    cd = Counter(getattr(d, 'dias_leidos', None) for d in lista if getattr(d, 'dias_leidos', None))
    dias_top, dias_votos = (cd.most_common(1)[0] if cd else (None, 0))

    # Fechas: par más votado, favoreciendo el que cuadra con los días y fin > inicio
    pares = Counter((d.fecha_inicio, d.fecha_fin) for d in lista if d.fecha_inicio and d.fecha_fin)
    def _calc(p):
        try:
            return (datetime.strptime(p[1], "%Y-%m-%d") - datetime.strptime(p[0], "%Y-%m-%d")).days + 1
        except Exception:
            return None
    def _score_par(p):
        c = _calc(p)
        sc = pares[p]
        if c is not None and c >= 1:
            sc += 2 if c > 1 else 0
            sc += 3 * cd.get(c, 0)      # lecturas del campo "Días de incapacidad" que respaldan este par
        else:
            sc -= 5
        return sc
    if pares:
        fi, ff = max(pares, key=_score_par)
    else:
        ci = Counter(d.fecha_inicio for d in lista if d.fecha_inicio)
        cf = Counter(d.fecha_fin for d in lista if d.fecha_fin)
        fi = ci.most_common(1)[0][0] if ci else None
        ff = cf.most_common(1)[0][0] if cf else None
    # Corrección por días: solo si NINGUNA fecha cuadra con NINGUNA lectura de "días" y esos
    # días tienen respaldo fuerte (>=3 lecturas). Si no, se dejan las fechas tal cual.
    dias_final = None
    if fi and ff and cd:
        c_par = _calc((fi, ff))
        if c_par in cd:
            dias_final = c_par
        elif dias_votos >= 3 and 1 <= dias_top <= 31:
            from datetime import timedelta
            ff = (datetime.strptime(fi, "%Y-%m-%d") + timedelta(days=dias_top - 1)).strftime("%Y-%m-%d")
            dias_final = dias_top
    elif cd:
        dias_final = dias_top

    # Diagnóstico: un código cortado ("Z35") suma a favor del completo ("Z359")
    cx = Counter(d.diagnostico.upper() for d in lista if d.diagnostico)
    diag = max(cx, key=lambda c: (sum(v for o, v in cx.items() if c.startswith(o)), len(c))) if cx else None

    cs = Counter(d.numero_solicitud for d in lista if getattr(d, "numero_solicitud", None))
    return SimpleNamespace(
        cedula=cedula, nombre=nombre, fecha_inicio=fi, fecha_fin=ff,
        dias_totales=dias_final, dias_leidos=dias_final, dias_pagar=None, diagnostico=diag,
        numero_solicitud=cs.most_common(1)[0][0] if cs else None,
        cedula_anclada=bool(anc),
    )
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
# EXTRACTOR 1: FORMATO QUIRÚRGICO
# ===========================================================================
def _extraer_datos_quirurgico(t: str):
    t = unicodedata.normalize("NFC", t).replace("\xa0", " ")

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

    nombre = None
    NOM = r'[A-ZÁÉÍÓÚÑ]{2,}(?:[ \t\r\n]+[A-ZÁÉÍÓÚÑ]{2,}){1,5}'
    cn = re.findall(r'IDENTIFICACI[OÓ]N\s+(' + NOM + r')\s+Nombre\s+del\s+[Pp]aciente', t)
    cn += re.findall(r'Nombre\s+del\s+[Pp]aciente\s*:?\s+(' + NOM + r')\s+(?:Tipo\s+de\s+documento|C[ée]dula|C\.C\.)', t)
    cn = [" ".join(n.split()) for n in cn]
    if cn:
        nombre = Counter(cn).most_common(1)[0][0]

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

    dias = None
    match_dias = re.search(r'D[ií]as\s+de\s+Incapacidad:?\s*(\d+)', t, re.IGNORECASE)
    if match_dias:
        dias = int(match_dias.group(1))
    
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
        cedula_anclada=bool(cand),
        dias_leidos=dias,
    )

# ===========================================================================
# EXTRACTOR 2: FORMATO GENÉRICO (Incluye Nueva EPS)
# ===========================================================================
_PATRONES_EXCLUIR_CEDULA = [
    r'NIT[.:\s]*\d+',
    r'Tel[eé]fono[:\s]*\d+',
    r'No\.?\s*\d{10,}',
    r'\b20\d{12,}\b',
    r'\b9\d{9}\b',
    r'Consecutivo\D{0,15}\d+',
    r'Incapacidad\s+EPS\D{0,15}\d+',
    r'REPS\D{0,15}\d+',
    r'Aut\.?\s*Servicio\D{0,15}\d+',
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

def _cedula_por_ancla(t: str) -> Optional[str]:
    """Cédula que viene explícitamente rotulada (tolera errores de OCR en 'Cotizante')."""
    # Nueva EPS: "Cotizante CC 1004500769" (el OCR a veces lee "Cotizente", "Cotizanta"...)
    m = re.search(r'Cot\w{3,8}\s*C\.?C\.?\s*(\d{6,11})\b', t, re.IGNORECASE)
    if m:
        return m.group(1)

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
    return None

def _extraer_cedula_generico(t: str) -> Optional[str]:
    c = _cedula_por_ancla(t)
    if c:
        return c
    # Sin ancla: número más repetido, ignorando teléfonos, NITs, consecutivos, etc.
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

    # REGLA NUEVA EPS: El nombre suele estar justo después de la cédula
    # "Cotizante CC 1004500769 DANELIS VILARDY RICO"
    m = re.search(
        r'Cot\w{3,8}\s*C\.?C\.?\s*\d{6,11}\s+((?:[A-ZÁÉÍÓÚÑ]{2,}[ \t]+){1,4}[A-ZÁÉÍÓÚÑ]{2,})\b', t)
    if m:
        palabras = [w for w in m.group(1).split()
                    if w not in {"COTIZANTE", "EMPLEADOR", "IPS", "NIT", "CC", "FECHA", "DIAS",
                                 "PRORROGA", "DIAGNOSTICO", "EDAD"}]
        if len(palabras) >= 2:
            return " ".join(palabras)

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
            # Filtro ampliado para evitar que capture diagnósticos
            if not re.search(
                r'\b(CENTRO|MEDICO|CLINICA|HOSPITAL|INCAPACIDAD|ENFERMEDAD|'
                r'GENERAL|DIAGNOSTICO|PACIENTE|IDENTIFICACION|RESUMEN|'
                r'HISTORIA|DATOS|MEDICO|ORIGINAL|FIRMADO|EMBARAZO|MATERNIDAD|'
                r'SUPERVISION|ALTO|RIESGO|SIN|OTRA|ESPECIFICACION)\b', s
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
    # Nueva EPS: "Fecha Inicio 11/08/2026 Fecha terminación 13/08/2026"
    m = re.search(
        r'Fecha\s+Inicio\s*:?\s*' + _FECHA_RE + r'\s*.{0,25}?Fecha\s+terminaci[oó]n\s*:?\s*' + _FECHA_RE,
        t, re.DOTALL | re.IGNORECASE,
    )
    if m:
        return (_norm_g3(m.group(1, 2, 3)), _norm_g3(m.group(4, 5, 6)))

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
    m = re.search(r'D[ií]as?\s+(?:de\s+)?incapacidad\s*:?\s*(\d+)', t, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r'incapacitad[oa]\s+por\s+(\d+)\s+d[ií]as?', t, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None

_CIE10_RE = r'\b([A-TV-Z]\d{2,3}(?:\.\d)?[A-Z0-9]?)\b'

def _extraer_diagnostico_generico(t: str) -> Optional[str]:
    # Nueva EPS: el OCR suele leer la letra inicial como dígito (Z359 -> 2359)
    m = re.search(r'Diagn[oó]stico\s+Ppal\b[^\n]{0,40}?\b([A-Z0-9]\d{2,3}[A-Z0-9]?)\b', t, re.IGNORECASE)
    if m:
        cod = m.group(1).upper()
        if cod[0].isdigit():
            cod = {"2": "Z", "0": "O", "1": "I", "5": "S", "8": "B"}.get(cod[0], cod[0]) + cod[1:]
        if re.match(r'^[A-TV-Z]\d{2,3}[A-Z0-9]?$', cod):
            return cod

    for pat in (
        r'Diagn[oó]stico\s+Ppal\b[\s\S]{0,60}?' + _CIE10_RE,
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
    dias_leidos = dias          # solo lo que el documento dice explícitamente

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
        cedula_anclada=bool(_cedula_por_ancla(t)),
        dias_leidos=dias_leidos,
    )


# ===========================================================================
# EXTRACTOR 3: COLSUBSIDIO
# ===========================================================================
_NOM_COLS = r'[A-ZÁÉÍÓÚÑ]{2,}(?:[ \t]+[A-ZÁÉÍÓÚÑ]{2,}){1,5}'

def _extraer_datos_colsubsidio(t: str):
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)   # base: fechas, días, etc.

    # --- Cédula del PACIENTE (no consecutivo, no episodio, no el médico) ---
    cedula, anclada = None, False
    m = re.search(r'N[uú]mero\s+de\s+documento\s*:?\s*(\d{6,11})\b', t, re.IGNORECASE)
    if m:
        cedula, anclada = m.group(1), True
    else:
        t2 = t
        for pat in (r'Consecutivo\D{0,5}\d+',
                    r'Episodio\D{0,5}\d+',
                    r'N[uú]mero\s+de\s+identificaci[oó]n\s*:?\s*\d+', 
                    r'NIT[.:\s]*[\d.\-]+',
                    r'\b0\d{5,}\b'):                                 
            t2 = re.sub(pat, ' ', t2, flags=re.IGNORECASE)
        nums = re.findall(r'\b\d{7,11}\b', t2)
        cedula = Counter(nums).most_common(1)[0][0] if nums else None

    # --- Nombre ---
    nombre = None
    m = re.search(
        r'(?i:Nombre\s+del\s+Paciente)[\s\S]{0,250}?\b(' + _NOM_COLS + r')'
        r'(?=\s+(?:Tipo\s+de\s+documento|C[eé]dula|\d{2}/\d{2}/\d{4}))',
        t)
    if m:
        nombre = " ".join(m.group(1).split())

    # --- Fechas (rotuladas por separado) ---
    fi, ff = g.fecha_inicio, g.fecha_fin
    mi = re.search(r'Fecha\s+Inicio\s+Incapacidad\W{0,5}(\d{2})/(\d{2})/(\d{4})', t, re.IGNORECASE)
    mf = re.search(r'Fecha\s+Fin\s+Incapacidad\W{0,5}(\d{2})/(\d{2})/(\d{4})', t, re.IGNORECASE)
    if mi: fi = _norm_g3(mi.groups())
    if mf: ff = _norm_g3(mf.groups())

    # --- Diagnóstico: letra + 2 dígitos + hasta 2 alfanuméricos (A09X, Z359, J00) ---
    diag = None
    m = re.search(r'Diagn[oó]stico\s+Principal\s*:?\s*([A-TV-Z]\d{2}[A-Z0-9]{0,2})\b', t, re.IGNORECASE)
    if m:
        diag = m.group(1).upper()
    else:
        diag = g.diagnostico

    # --- Días ---
    dias = g.dias_leidos
    m = re.search(r'D[ií]as\s+de\s+Incapacidad\s*:?\s*(\d+)', t, re.IGNORECASE)
    if m:
        dias = int(m.group(1))

    return SimpleNamespace(
        cedula=cedula, nombre=nombre, fecha_inicio=fi, fecha_fin=ff,
        dias_totales=dias, dias_leidos=dias, dias_pagar=None,
        diagnostico=diag, numero_solicitud=None, cedula_anclada=anclada,
    )
# ===========================================================================
# DISPATCHER (ÚNICO)
# ===========================================================================
def _extraer_datos(t: str):
    if re.search(r'NUEVA\s+EPS', t, re.IGNORECASE):
        return _extraer_datos_generico(t)

    if re.search(r'INCAPACIDAD\s*-\s*ENFERMEDAD\s*GENERAL', t, re.IGNORECASE):
        return _extraer_datos_generico(t)

    # NUEVO: Colsubsidio
    if re.search(r'COLSUBSIDIO', t, re.IGNORECASE) and re.search(r'Incapacidad\s+M[eé]dica', t, re.IGNORECASE):
        return _extraer_datos_colsubsidio(t)

    if re.search(r'Nombre\s+del\s+[Pp]aciente', t) and re.search(
        r'Fecha\s+(?:de\s+)?Inicio\s+(?:de\s+)?Incapacidad', t, re.IGNORECASE):
        return _extraer_datos_quirurgico(t)

    return _extraer_datos_generico(t)



def procesar_quala_bytes(contenido: bytes, nombre_archivo: str,
                         asunto: str = "", password: str = "") -> ResultadoQuala:
    res = ResultadoQuala(archivo=nombre_archivo)

    try:
        texto_extraido = ""
        candidatos: List[str] = []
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
                    candidatos = _ocr_pdf_candidatos(contenido)
                    texto_extraido = candidatos[0] if candidatos else ""
                    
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
                candidatos = _ocr_pdf_candidatos(pdf_buf.getvalue())
                texto_extraido = candidatos[0] if candidatos else ""
            except Exception:
                try:
                    texto_extraido = contenido.decode("utf-8")
                    res.pdf_base64 = base64.b64encode(contenido).decode()
                except Exception:
                    raise ValueError("Formato de archivo no soportado")

        if not texto_extraido.strip():
            res.error = "El archivo no contiene texto legible."
            return res

        datos = _extraer_datos_votando(candidatos) if len(candidatos) > 1 else _extraer_datos(texto_extraido)

        # Flexibilizamos la validación: Si al menos detectó UNA cosa (cedula, nombre o fecha), lo aceptamos.
        if not datos.cedula and not datos.nombre and not datos.fecha_inicio:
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
    
    res = await run_in_threadpool(procesar_quala_bytes, contenido, nombre, asunto, password)
    
    if not incluir_pdf:
        res.pdf_base64 = None
    return res