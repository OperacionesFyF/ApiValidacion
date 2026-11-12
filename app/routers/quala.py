import base64
import io
import os
import re
import unicodedata
from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import List, Optional, Tuple
import logging
import pymssql
from dotenv import load_dotenv
from pathlib import Path
from fastapi.concurrency import run_in_threadpool

from fastapi import APIRouter, File, Form, UploadFile
from pydantic import BaseModel
from pypdf import PdfReader
from PIL import Image
import threading
import calendar

os.environ.setdefault("OMP_THREAD_LIMIT", "1")

_db_lock = threading.Lock()
EXIGIR_CEDULA_ANCLADA = True
import pytesseract

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

_WIN_TESS = r'C:\Users\dell\AppData\Local\Tesseract-OCR\tesseract.exe'
if os.name == "nt" and os.path.exists(_WIN_TESS):
    pytesseract.pytesseract.tesseract_cmd = _WIN_TESS
    os.environ.setdefault('TESSDATA_PREFIX', r'C:\Users\dell\AppData\Local\Tesseract-OCR\tessdata')

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

logger = logging.getLogger("quala")
router = APIRouter(prefix="/incapacidad", tags=["QUALA"])

_NITS_EMPLEADOR = {"860074450"}
REORDENAR_APELLIDOS_PRIMERO = True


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


# ===========================================================================
# PREPROCESADO DE IMAGEN
# ===========================================================================
_CV2_AVISADO = False


def _preprocesar_pil(img_gris):
    from PIL import ImageFilter, ImageChops
    w, h = img_gris.size
    chico = img_gris.resize((max(1, w // 4), max(1, h // 4)))
    fondo = chico.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.GaussianBlur(6)).resize((w, h))
    diff = ImageChops.subtract(fondo, img_gris)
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
            logger.warning("OpenCV/numpy no disponible (%s); se usa preprocesado con PIL.", e)
            _CV2_AVISADO = True
        try:
            return _preprocesar_pil(img_gris)
        except Exception:
            return img_gris


def _extraer_texto_pymupdf(pdf_bytes: bytes) -> str:
    if not fitz:
        return ""
    textos = []
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        for page in doc:
            texto_pagina = page.get_text("text")
            for widget in page.widgets():
                if widget.field_value:
                    texto_pagina += f"\n{widget.field_value}\n"
            if texto_pagina and len(texto_pagina.strip()) > 10:
                basura = sum(1 for c in texto_pagina
                             if unicodedata.category(c) in ('Cc', 'Cf', 'Co', 'Cs', 'Cn') and c not in '\n\r\t')
                if len(texto_pagina) > 0 and (basura / len(texto_pagina)) > 0.3:
                    continue
                textos.append(texto_pagina)
        doc.close()
    except Exception as e:
        logger.warning("Error leyendo con PyMuPDF: %s", e)

    resultado = "\n".join(textos)
    if not resultado.strip():
        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            for page in doc:
                resultado += page.get_text("text") + "\n"
            doc.close()
        except Exception as e:
            logger.warning("Error en rescate PyMuPDF: %s", e)
    return resultado


# ===========================================================================
# OCR
# ===========================================================================
class OcrNoDisponible(RuntimeError):
    pass


def verificar_ocr():
    try:
        idiomas = pytesseract.get_languages(config="")
    except Exception as e:
        raise OcrNoDisponible(f"No se pudo consultar Tesseract: {e}")
    faltantes = {"spa", "eng"} - set(idiomas)
    if faltantes:
        raise OcrNoDisponible(
            f"Tesseract no tiene los idiomas: {', '.join(sorted(faltantes))}. "
            f"Disponibles: {', '.join(sorted(idiomas))}")
    if "osd" not in idiomas:
        logger.warning("Falta 'osd' (tesseract-ocr-osd): la detección de páginas giradas usará un método más lento.")
    logger.info("OCR verificado: Tesseract con idiomas eng y spa disponibles.")


_PALABRAS_NO_NOMBRE = {"LICENCIA", "CERTIFICADO", "NIT", "POR", "MATERNIDAD", "EMISION", "INCAPACIDAD",
                       "EPS", "NUEVA", "DIAGNOSTICO", "COTIZANTE", "EMPLEADOR"}


# FIX: detecta basura de calendario tipo "1 1 1 1 1 ..."
def _es_ruido_de_calendario(texto: str) -> bool:
    if not texto or not texto.strip():
        return False
    if len(texto) < 5000:
        unos = len(re.findall(r'\b1\b', texto))
        if unos > 30 and unos / max(len(texto.split()), 1) > 0.4:
            return True
    if texto.count('1 ') / max(len(texto), 1) > 0.3:
        return True
    return False


def _puntaje_campos(texto: str) -> int:
    if not texto or not texto.strip():
        return 0
    if _es_ruido_de_calendario(texto):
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


def _sin_dias_leidos(t: str) -> bool:
    try:
        return getattr(_extraer_datos(t), "dias_leidos", None) is None
    except Exception:
        return True


def _rotacion_necesaria(img) -> int:
    chico = img.copy()
    chico.thumbnail((1600, 1600))
    try:
        osd = pytesseract.image_to_osd(chico, config="--psm 0",
                                       output_type=pytesseract.Output.DICT, timeout=20)
        if float(osd.get("orientation_conf", 0)) >= 2.0:
            return int(osd.get("rotate", 0)) % 360
    except Exception as e:
        logger.info("OSD no concluyente (%s); se prueba por fuerza bruta.", e)
    mejor, mejor_s = 0, -1
    for rot in (0, 90, 180, 270):
        im = chico.rotate(-rot, expand=True, fillcolor=255) if rot else chico
        try:
            txt = pytesseract.image_to_string(im, lang="spa+eng", config="--psm 6", timeout=15) or ""
        except Exception:
            continue
        s = len(re.findall(r"[A-Za-zÁÉÍÓÚáéíóúñÑ]{4,}", txt))
        if s > mejor_s:
            mejor, mejor_s = rot, s
    return mejor


def _ocr_pagina_variantes(page, max_variantes: int = 8) -> List[str]:
    resultados = []
    renders = {}
    rot = None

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
                        g0 = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L")
                        if rot is None:
                            rot = _rotacion_necesaria(g0)
                            if rot:
                                logger.info("Página %s girada %s°", page.number, rot)
                        renders[dpi] = g0.rotate(-rot, expand=True, fillcolor=255) if rot else g0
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
                texto = pytesseract.image_to_string(renders[(dpi, modo)], lang="spa+eng",
                                                    config=cfg, timeout=35) or ""
            except Exception as e:
                logger.warning("Tesseract falló (pág. %s, dpi=%s, %s, '%s'): %s", page.number, dpi, modo, cfg, e)
                continue
            if _es_ruido_de_calendario(texto):
                continue
            score = _puntaje_campos(texto)
            resultados.append((score, texto))
            if score >= 6 or (score >= 5 and _sin_dias_leidos(texto)):
                break
    except Exception as e:
        logger.error("OCR falló (pág. %s): %s", page.number, e)

    if not any(t.strip() for _, t in resultados):
        try:
            nativo = page.get_textpage_ocr(language="spa+eng", dpi=_OCR_DPI, full=True).extractText() or ""
            if not _es_ruido_de_calendario(nativo):
                resultados.append((0, nativo))
        except Exception as e:
            logger.warning("OCR nativo de PyMuPDF falló (pág. %s): %s", page.number, e)

    resultados.sort(key=lambda r: (r[0], len(r[1].strip())), reverse=True)
    return [t for _, t in resultados] or [""]


def _ocr_pdf_candidatos(pdf_bytes: bytes, max_paginas: int = 2) -> List[str]:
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
            if nativo.strip() and not _es_ruido_de_calendario(nativo):
                paginas.append([nativo])
            else:
                logger.info("Aplicando OCR a la página %s...", i + 1)
                paginas.append(_ocr_pagina_variantes(page, 8 if i == 0 else 3))
            n = max(len(v) for v in paginas)
            candidatos = ["\n".join(v[j] if j < len(v) else v[0] for v in paginas) for j in range(n)]
        doc.close()
    except OcrNoDisponible:
        raise
    except Exception as e:
        logger.error("Error general en OCR: %s", e)
        raise OcrNoDisponible(f"Fallo al procesar OCR: {e}")
    return candidatos


def _ocr_pdf(pdf_bytes: bytes, max_paginas: int = 6) -> str:
    return _ocr_pdf_candidatos(pdf_bytes, max_paginas)[0]


def _consenso_cedula(cands: List[str]) -> Tuple[Optional[str], bool]:
    cands = [c for c in cands if c]
    if not cands:
        return None, False
    largo = Counter(len(c) for c in cands).most_common(1)[0][0]
    mismas = [c for c in cands if len(c) == largo]
    res, confiable = [], len(mismas) >= 2
    for i in range(largo):
        cnt = Counter(c[i] for c in mismas)
        d, v = cnt.most_common(1)[0]
        if v <= len(mismas) / 2:
            confiable = False
        res.append(d)
    return "".join(res), confiable


# ===========================================================================
# VOTACIÓN ENTRE LECTURAS
# ===========================================================================
def _extraer_datos_votando(candidatos: List[str]):
    lista = []
    for c in candidatos:
        if c and c.strip() and not _es_ruido_de_calendario(c):
            try:
                lista.append(_extraer_datos(c))
            except Exception:
                pass
    if not lista:
        return _extraer_datos("")
    if len(lista) == 1:
        return lista[0]

    anc = [d.cedula for d in lista if d.cedula and getattr(d, "cedula_anclada", False)]
    pool = anc or [d.cedula for d in lista if d.cedula]
    cedula, ced_confiable = _consenso_cedula(pool)

    nombres = [" ".join(d.nombre.split()) for d in lista if d.nombre
               and len(d.nombre.split()) >= 2
               and not (set(d.nombre.upper().split()) & _PALABRAS_NO_NOMBRE)]
    if not nombres:
        nombres = [" ".join(d.nombre.split()) for d in lista if d.nombre]
    cn = Counter(nombres)
    nombre = max(cn, key=lambda n: (sum(v for c, v in cn.items() if set(c.split()) <= set(n.split())), len(n))) if cn else None

    cd = Counter(getattr(d, 'dias_leidos', None) for d in lista if getattr(d, 'dias_leidos', None))
    dias_top, dias_votos = (cd.most_common(1)[0] if cd else (None, 0))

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
            sc += 3 * cd.get(c, 0)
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

    dias_final = None
    if fi and ff and cd:
        c_par = _calc((fi, ff))
        if c_par in cd:
            dias_final = c_par
        elif dias_votos >= 3 and 1 <= dias_top <= 31:
            ff = (datetime.strptime(fi, "%Y-%m-%d") + timedelta(days=dias_top - 1)).strftime("%Y-%m-%d")
            dias_final = dias_top
    elif cd:
        dias_final = dias_top

    cx = Counter(d.diagnostico.upper() for d in lista if d.diagnostico)
    diag = max(cx, key=lambda c: (sum(v for o, v in cx.items() if c.startswith(o)), len(c))) if cx else None

    cs = Counter(d.numero_solicitud for d in lista if getattr(d, "numero_solicitud", None))
    return SimpleNamespace(
        cedula=cedula, nombre=nombre, fecha_inicio=fi, fecha_fin=ff,
        dias_totales=dias_final, dias_leidos=dias_final, dias_pagar=None, diagnostico=diag,
        numero_solicitud=cs.most_common(1)[0][0] if cs else None,
        cedula_anclada=bool(anc) and ced_confiable,
    )


# ===========================================================================
# UTILIDADES DE EXTRACCIÓN
# ===========================================================================
def _normalizar_fecha(fecha_str: str) -> Optional[str]:
    if not fecha_str:
        return None
    fecha_str = fecha_str.strip()
    try:
        if "/" in fecha_str:
            return datetime.strptime(fecha_str, "%d/%m/%Y").strftime("%Y-%m-%d")
        elif "-" in fecha_str:
            return datetime.strptime(fecha_str, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        pass
    return fecha_str


def _limpiar_texto(t: str) -> str:
    t = unicodedata.normalize("NFC", t).replace("\xa0", " ")
    t = re.sub(r'[ \t]+', ' ', t)
    return t


_MESES = {'ene': 1, 'enero': 1, 'feb': 2, 'febrero': 2, 'mar': 3, 'marzo': 3, 'abr': 4, 'abril': 4,
          'may': 5, 'mayo': 5, 'jun': 6, 'junio': 6, 'jul': 7, 'julio': 7, 'ago': 8, 'agosto': 8,
          'sep': 9, 'sept': 9, 'septiembre': 9, 'oct': 10, 'octubre': 10, 'nov': 11, 'noviembre': 11,
          'dic': 12, 'diciembre': 12}
_MES_RX = "|".join(sorted(_MESES, key=len, reverse=True))
_DIA_SEM = r'(?:(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)\s+)?'
_FECHA_ANY = (r'(?<!\d)' + _DIA_SEM +
              r'(?:\d{4}[/\-]\d{1,2}[/\-]\d{1,2}'
              r'|\d{1,2}[/\-]\d{1,2}[/\-]\d{4}'
              r'|\d{1,2}\s*(?:de\s+)?(?:' + _MES_RX + r')\.?\s*(?:de\s+)?\d{4})(?!\d)')


def _parse_fecha(s: str) -> Optional[str]:
    s = re.sub(r'^[^\d]+', '', s.strip())
    try:
        if re.match(r'\d{4}[/\-]', s):
            y, mo, d = re.match(r'(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})', s).groups()
        elif re.match(r'\d{1,2}[/\-]', s):
            d, mo, y = re.match(r'(\d{1,2})[/\-](\d{1,2})[/\-](\d{4})', s).groups()
        else:
            m = re.match(r'(\d{1,2})\s*(?:de\s+)?([A-Za-zñ]+)\.?\s*(?:de\s+)?(\d{4})', s, re.I)
            d, mes, y = m.groups()
            mo = _MESES[mes.lower()]
        return datetime(int(y), int(mo), int(d)).strftime("%Y-%m-%d")
    except Exception:
        return None


# FIX: aceptar "Fecha Inicia" (sin o) y "Fecha Inicial" y "Inicio"
_LBL_INI = (r'(?:Fecha\s+(?:de\s+)?Inicia(?:l|do|ci[oó]n)?(?:\s+(?:de\s+)?(?:la\s+)?Incapacidad)?'
            r'|Inicio\s+(?:de\s+)?Incapacidad|Fecha\s+Incapacidad|Desde)')
_LBL_FIN = (r'(?:Fecha\s+(?:de\s+)?(?:Fin|Final|Terminaci[oó]n|Finalizaci[oó]n)'
            r'(?:\s+(?:de\s+)?(?:la\s+)?Incapacidad)?|Fin\s+(?:de\s+)?Incapacidad|Hasta)')


def _fecha_etiquetada(lbl: str, t: str) -> Optional[str]:
    for m in re.finditer(lbl + r'[\s:\-\.]{0,12}(' + _FECHA_ANY + r')', t, re.I):
        f = _parse_fecha(m.group(1))
        if f:
            return f
    return None


def _todas_las_fechas(t: str) -> List[Tuple[int, str]]:
    out = []
    for m in re.finditer(_FECHA_ANY, t, re.I):
        f = _parse_fecha(m.group(0))
        # FIX: Ignorar fechas con año menor al año actual - 1
        if f and datetime.strptime(f, "%Y-%m-%d").year >= datetime.now().year - 1:
            out.append((m.start(), f))
    return out


def _extraer_fechas_generico(t: str):
    fi = _fecha_etiquetada(_LBL_INI, t)
    ff = _fecha_etiquetada(_LBL_FIN, t)
    if fi and ff:
        return fi, ff

    par = None
    m = re.search(r'Fecha\s*Inicia\w*\s*Fecha\s*Fin\w*[\s\S]{0,120}?(' + _FECHA_ANY + r')[\s\S]{0,15}?(' + _FECHA_ANY + r')', t, re.I)
    if m:
        par = (_parse_fecha(m.group(1)), _parse_fecha(m.group(2)))

    if not par or not all(par):
        m = re.search(r'Vigencia\s*:?\s*(' + _FECHA_ANY + r')\s*(?:-|–|a|al|hasta)\s*(' + _FECHA_ANY + r')', t, re.I)
        if m:
            par = (_parse_fecha(m.group(1)), _parse_fecha(m.group(2)))
    if not par or not all(par):
        m = re.search(_LBL_INI + r'\s*' + _LBL_FIN + r'[\s\S]{0,150}?(' + _FECHA_ANY + r')[\s\S]{0,15}?(' + _FECHA_ANY + r')', t, re.I)
        if m:
            par = (_parse_fecha(m.group(1)), _parse_fecha(m.group(2)))
    if not par or not all(par):
        fechas = _todas_las_fechas(t)
        mejor = None
        for i in range(len(fechas) - 1):
            p1, f1 = fechas[i]
            p2, f2 = fechas[i + 1]
            d1 = datetime.strptime(f1, "%Y-%m-%d")
            d2 = datetime.strptime(f2, "%Y-%m-%d")
            delta = (d2 - d1).days
            if delta < 0 or delta > 366:
                continue
            score = (delta == 0, delta, p2 - p1)
            if mejor is None or score < mejor[0]:
                mejor = (score, f1, f2)
        if mejor:
            par = (mejor[1], mejor[2])

    if par and all(par):
        if fi and not ff and par[0] == fi:
            return fi, par[1]
        if ff and not fi and par[1] == ff:
            return par[0], ff
        if not fi and not ff:
            return par
    return fi, ff


_PATRONES_DIAS = [
    r'D[ií]as?\s+(?:de\s+)?incapacidad(?:\s+o\s+licencia)?\s*:?\s*(\d{1,3})\b',
    r'D[ií]as?\s+solicitados?\s*:?\s*(\d{1,3})\b',
    r'N[°º]?\.?\s*Total\s+d[ií]as\s*:?\s*(\d{1,3})\b',
    r'\bNo\.?\s*d[ií]as\s*:?\s*(\d{1,3})\b',
    r'N[uú]mero\s+d[ií]as\s*:?\s*(\d{1,3})\b',
    r'Duraci[oó]n\s*:?\s*(\d{1,3})\s*-',
    r'incapacitad[oa]\s+por\s+(\d{1,3})\s+d[ií]as?',
    r'Se\s+incapacita\s+por\s+(\d{1,3})\s+d[ií]as?',
    r'D[ií]as\s+de\s+Incapacidad:?\s*(\d{1,3})',
]


def _extraer_dias_generico(t: str) -> Optional[int]:
    for pat in _PATRONES_DIAS:
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            n = int(m.group(1))
            if 1 <= n <= 365:
                return n
    return None


# FIX: Tolerar O/I/l en las posiciones numéricas
_CIE10_RE = r'\b([A-TV-Z][0-9OIl]{2,3}(?:\.[0-9OIl])?[A-Z0-9]?)\b'


# FIX: Normaliza O->0, I->1, L->1 en la parte numérica
def _norm_dx(code: str) -> str:
    code = code.replace(".", "").upper()
    if len(code) >= 3 and code[0].isalpha():
        code = code[0] + code[1:].replace("O", "0").replace("I", "1").replace("L", "1")
    return code


def _extraer_diagnostico_generico(t: str) -> Optional[str]:
    m = re.search(r'[DI]gn[oó]stico\s+[Pp]rincipal\s*:?\s*(\d{2,3}[A-Z0-9]?)', t, re.I)
    if m:
        cod = m.group(1).upper()
        cod = {"1": "D", "2": "Z", "0": "O", "5": "S", "8": "B"}.get(cod[0], cod[0]) + cod[1:]
        if re.match(r'^[A-TV-Z]\d{2,3}[A-Z0-9]?$', cod):
            return _norm_dx(cod)

    m = re.search(r'Diagn[oó]stico\s+Ppal\b[^\n]{0,40}?\b([A-Z0-9]\d{2,3}[A-Z0-9]?)\b', t, re.IGNORECASE)
    if m:
        cod = m.group(1).upper()
        if cod[0].isdigit():
            cod = {"2": "Z", "0": "O", "1": "I", "5": "S", "8": "B"}.get(cod[0], cod[0]) + cod[1:]
        if re.match(r'^[A-TV-Z]\d{2,3}[A-Z0-9]?$', cod):
            return _norm_dx(cod)

    for pat in (
        r'Diagn[oó]stico\s+Ppal\b[\s\S]{0,60}?' + _CIE10_RE,
        r'Diagn[oó]stico\s+que\s+genera\s+la\s+incapacidad\s*:?\s*' + _CIE10_RE,
        r'Diagn[oó]stico\s+[Pp]rincipal\s*:?\s*[^()\n]*?\(' + _CIE10_RE + r'\)',
        r'Diagn[oó]stico\s+[Pp]rincipal\s*:?\s*' + _CIE10_RE,
        r'Diagn[oó]stico\s+[Pp]rincipal\b[\s\S]{0,80}?' + _CIE10_RE,
        r'Principal\s+Ingreso\s*:?\s*' + _CIE10_RE,
        r'\bCIE\s*-?\s*10\s*:?\s*' + _CIE10_RE,
        r'C[oó]digo\s+Diagn[oó]stico\s*:?\s*' + _CIE10_RE,
        r'C[oó]digo\s+CIE\s*-?\s*10\s*:?\s*' + _CIE10_RE,
        r'Diag\.?\s*:?\s*' + _CIE10_RE,
        r'Diagn[oó]stico\s*:?\s*' + _CIE10_RE,
    ):
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            return _norm_dx(m.group(1))

    for m in re.finditer(_CIE10_RE, t):
        code = m.group(1).upper()
        ctx = t[max(0, m.start() - 40):m.start()].lower()
        if any(k in ctx for k in ("nit", "tel", "teléfono", "telefono", "no.", "factura", "historia")):
            continue
        return _norm_dx(code)
    return None


_TIPO_DOC = r'(?:CC|C\.C\.|TI|CE|PA|RC|MS)'

_ANCLAS_CEDULA_PACIENTE = [
    r'Tipo\s+(?:de\s+)?documento\s*:?\s*' + _TIPO_DOC + r'?\s*N[uú]mero\s*:?\s*(\d{6,11})',
    r'N[uú]mero\s+de\s+documento\s*:?\s*(\d{6,11})',
    r'Documento\s+de\s+identidad\s*:?\s*' + _TIPO_DOC + r'?\s*[:\-]?\s*(\d{6,11})',
    r'Documento\s+N[°º.]*\s*:?\s*' + _TIPO_DOC + r'\s*[:\-]?\s*(\d{6,11})',
    r'(?:Cot\w{3,8}|Afiliado|Paciente|Usuario|Paciente:)\s*[-:]?\s*' + _TIPO_DOC + r'\s*[-:]?\s*(\d{6,11})',
    r'HISTORIA\s+CL[IÍ]NICA\s+No\.?\s*CC\s*[-:\.]?\s*(\d{6,11})',
    r'No\.?\s*CC\s*[-:\.]?\s*(\d{6,11})',
    r'Identificaci[oó]n\s*:?\s*(\d{6,11})',
    r'\bCC\s*[-:\.]?\s*(\d{6,11})\b',
    r'\*\s*(\d{6,11})\s*\*',
    r'Historia\s+Cl[ií]nica\s*:?\s*(\d{6,11})\b',
    r'^(\d{7,11})\s+[A-ZÁÉÍÓÚÑ]{3,}', 
]

_ANCLAS_CEDULA_FALLBACK = [
    r'C[eé]dula(?:\s+de)?\s+ciudadan[ií]a\s*:?\s*(\d{6,11})',
    r'C[eé]dula\s*:?\s*' + _TIPO_DOC + r'?\s*[:\-]?\s*(\d{6,11})',
    r'Identificaci[oó]n\s*:?\s*' + _TIPO_DOC + r'?\s*[:\-]?\s*(\d{6,11})',
    r'N[uú]mero\s+de\s+Identificaci[oó]n\s*:?\s*' + _TIPO_DOC + r'?\s*[:\-]?\s*(\d{6,11})',
    r'\b(\d{6,11})\s*\n?\s*(?:N[uú]mero\s+de\s+documento|Identificaci[oó]n|C[eé]dula)',
]

_MEDICO_CEDULA_PATTERNS = [
    r'Reg(?:istro|\.)?\s*(?:profesional|m[eé]dico)?\s*[:#]?\s*(\d{5,11})',
    r'\bRM\.?\s*[:#]?\s*(\d{5,11})',
    r'R\.M\.?\s*[:#]?\s*(\d{5,11})',
    r'Tar(?:jeta|\.)?\s*Prof\w*\.?\s*#?\s*:?\s*(\d{5,11})',
    r'Profesional[\s\S]{0,200}?Identificaci[oó]n\s*:?\s*(?:CC\s*[-:\.]?\s*)?(\d{6,11})',
    r'Profesional[^\n]{0,80}?CC\s*[-:]?\s*(\d{6,11})',
    r'Responsable\s*:[^\n]{0,60}\n?[^\n]{0,60}N[uú]mero\s+de\s+identificaci[oó]n\s*:?\s*(\d{6,11})',
    r'Registro\s+M[eé]dico\s*:?\s*(\d{5,11})',
]

_CEDULAS_MEDICOS_EXPLICITAS = {
    "1098682577", # Kevin Aaron Tapias Caceres (Psiquiatra)
}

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


def _numeros_excluidos(t: str, extra=()) -> set:
    ex = set(_NITS_EMPLEADOR) | set(str(x) for x in extra) | _CEDULAS_MEDICOS_EXPLICITAS
    
    for n in re.findall(r'\b(1098\d{6})\b', t):
        ex.add(n)

    for pat in _MEDICO_CEDULA_PATTERNS:
        for m in re.finditer(pat, t, re.IGNORECASE):
            ex.add(m.group(1))
            
    for m in re.finditer(r'NIT[\s.:]*([\d.]{7,})', t, re.IGNORECASE):
        d = re.sub(r'\D', '', m.group(1))
        ex.add(d)
        ex.add(d[:9])

    # FIX: Excluir números pegados a "Registro Médico" en cualquier orden
    for m in re.finditer(r'(\d{5,11})\s*(?:Registro\s+M[eé]dico|Reg\.?\s*M[eé]d)', t, re.I):
        ex.add(m.group(1))
    for m in re.finditer(r'(?:Firma|Especialidad)[\s\S]{0,200}?CC\s*[-:]?\s*(\d{6,11})', t, re.I):
        ex.add(m.group(1))

    return ex


def _extraer_cedula_generico(t: str, extra_excluir=()):
    excl = _numeros_excluidos(t, extra_excluir)

    # FIX: Usar la primera ancla en orden de prioridad, sin votar por frecuencia
    for pat in _ANCLAS_CEDULA_PACIENTE:
        for m in re.finditer(pat, t, re.IGNORECASE | re.MULTILINE):
            n = m.group(1)
            if n not in excl:
                return n, True

    for pat in _ANCLAS_CEDULA_FALLBACK:
        for m in re.finditer(pat, t, re.IGNORECASE):
            n = m.group(1)
            if n not in excl:
                return n, True

    t2 = t
    for pat in _PATRONES_EXCLUIR_CEDULA:
        t2 = re.sub(pat, ' ', t2, flags=re.IGNORECASE)
    nums = [n for n in re.findall(r'\b\d{6,11}\b', t2) if n not in excl]
    if nums:
        return Counter(nums).most_common(1)[0][0], False
    return None, False


_STOP_NOMBRE = {
    "FECHA", "DOCUMENTO", "TIPO", "EDAD", "SEXO", "CC", "TI", "CE", "PA", "RC", "NIT", "IPS", "EPS",
    "CEDULA", "CÉDULA", "IDENTIFICACION", "IDENTIFICACIÓN", "DIRECCION", "TELEFONO", "EMPRESA",
    "OCUPACION", "PABELLON", "HISTORIA", "ORDEN", "CATEGORIA", "CONTRATO", "ESTADO", "NUMERO",
    "NÚMERO", "CIUDAD", "PARENTESCO", "RESPONSABLE", "GENERO", "AFILIADO", "COTIZANTE", "EMPLEADOR",
    "DIAS", "DÍAS", "PRORROGA", "DIAGNOSTICO", "CONTRIBUTIVO", "SUBSIDIADO", "BENEFICIARIO", "OTRO",
    "PLAN", "USUARIO", "INCAPACIDAD", "ENFERMEDAD", "GENERAL", "MEDICINA", "LICENCIA", "CERTIFICADO",
    "MATERNIDAD", "EMISION", "NUEVA", "ORIGINAL", "COPIA", "FIRMA", "SELLO", "MEDICO", "MÉDICO",
}

_TOKEN_NOMBRE = re.compile(r"[A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ'\-]+")


def _leer_nombre_desde(t: str, pos: int, minimo: int = 2, maxtok: int = 6) -> Optional[str]:
    out = []
    for tk in re.split(r'\s+', t[pos:pos + 140].strip()):
        limpio = tk.rstrip('.,;:)')
        if _TOKEN_NOMBRE.fullmatch(limpio) and limpio not in _STOP_NOMBRE:
            out.append(limpio)
            if limpio != tk or len(out) >= maxtok:
                break
        else:
            break
    return " ".join(out) if len(out) >= minimo else None


def _nombres_tras(patron: str, t: str, minimo: int = 2, excluir_nums=()) -> List[str]:
    res = []
    for m in re.finditer(patron, t, re.IGNORECASE):
        if excluir_nums:
            nums = re.findall(r'\d{6,11}', m.group(0))
            if any(n in excluir_nums for n in nums):
                continue
        n = _leer_nombre_desde(t, m.end(), minimo)
        if n:
            res.append(n)
    return res


def _apellidos_primero(nombre: str) -> str:
    p = nombre.split()
    if len(p) < 2:
        return nombre
    k = 2 if len(p) >= 3 else 1
    return " ".join(p[k:] + p[:k])

_ETIQ_NOMBRE = [
    (r'Apellidos\s+y\s+nombres?(?:\(s\))?\s*:?\s*', True),
    (r'Nombres\s+y\s+apellidos\s*:\s*', False),
    (r'Nombre\s+del\s+paciente\s*:?\s*', False),
    (r'Nombre\s+(?:del\s+)?usuario\s*:?\s*', False),
    (r'Paciente\s*[:,]\s*(?:' + _TIPO_DOC + r'\s*[-:]?\s*\d{6,11}\s*-?\s*)?', False),
    (r'(?:Cot\w{3,8}|Afiliado)\s*[-:]?\s*' + _TIPO_DOC + r'\s*[-:]?\s*\d{6,11}\s*-?\s*', False),
    (r'NOMBRES\s+Y\s+APELLIDOS\s*:?\s*', False),
    (r'\bNombre\s*:?\s*', False),
    (r'\bCC\s*[-:\.]?\s*\d{6,11}\s*-?\s*', False), 
    (r'IDENTIFICACI[OÓ]N\s*:?\s*\d{6,11}\s*[-:]?\s*', False),
    (r'HISTORIA\s+CL[IÍ]NICA\s+No\.?\s*CC\s*[-:\.]?\s*\d{6,11}\s*[-:]?\s*', False),
]


def _extraer_nombre_generico(t: str, excl=()) -> Optional[str]:
    def campo(rotulo):
        m = re.search(rotulo + r'\s*:\s*([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\'\-]+)', t)
        return m.group(1) if m else None
    no1, no2 = campo(r'Primer\s+nombre'), campo(r'Segundo\s+nombre')
    ap1, ap2 = campo(r'Primer\s+apellido'), campo(r'Segundo\s+apellido')
    if no1 and ap1:
        return " ".join(x for x in (no1, no2, ap1, ap2) if x)

    aps = _nombres_tras(r'\bApellidos\s*:\s*', t, minimo=1)
    nos = _nombres_tras(r'\bNombres\s*:\s*', t, minimo=1)
    if aps and nos:
        return Counter(nos).most_common(1)[0][0] + " " + Counter(aps).most_common(1)[0][0]

    for patron, ap_primero in _ETIQ_NOMBRE:
        cands = _nombres_tras(patron, t, excluir_nums=excl)
        if cands:
            n = Counter(cands).most_common(1)[0][0]
            return _apellidos_primero(n) if (ap_primero and REORDENAR_APELLIDOS_PRIMERO) else n

    cands = []
    for m in re.finditer(r'\b([A-ZÁÉÍÓÚÑ]{3,}(?:[ \t]+[A-ZÁÉÍÓÚÑ]{3,}){1,4})\b', t):
        toks = m.group(1).split()
        if not (set(toks) & (_STOP_NOMBRE | {"CENTRO", "CLINICA", "HOSPITAL", "DIAGNOSTICO", "PACIENTE", "RESUMEN",
                                              "DATOS", "FIRMADO", "EMBARAZO", "SUPERVISION", "ALTO", "RIESGO",
                                              "SIN", "OTRA", "ESPECIFICACION", "SALUD", "COLOMBIA"})):
            cands.append(" ".join(toks))
    return Counter(cands).most_common(1)[0][0] if cands else None


def _extraer_numero_solicitud_generico(t: str) -> Optional[str]:
    m = re.search(r'INCAPACIDAD\s*-\s*ENFERMEDAD\s*GENERAL\s*No\.?\s*(\d{8,})', t, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r'\b(20\d{10,})\b', t)
    return m.group(1) if m else None


# FIX: usa _par_por_dias para elegir las fechas
def _par_por_dias(t: str, dias: int):
    fechas = _todas_las_fechas(t)
    mejor = None
    for i, (p1, f1) in enumerate(fechas):
        for p2, f2 in fechas[i:]:
            d = (datetime.strptime(f2, "%Y-%m-%d") - datetime.strptime(f1, "%Y-%m-%d")).days + 1
            if d == dias and (mejor is None or p2 - p1 < mejor[0]):
                mejor = (p2 - p1, f1, f2)
    return (mejor[1], mejor[2]) if mejor else None


def _extraer_datos_generico(t: str, extra_excluir=()):
    t = _limpiar_texto(t)
    excl = _numeros_excluidos(t, extra_excluir)

    cedula, anclada = _extraer_cedula_generico(t, extra_excluir)
    nombre = _extraer_nombre_generico(t, excl)
    fi, ff = _extraer_fechas_generico(t)
    dias = _extraer_dias_generico(t)
    diag = _extraer_diagnostico_generico(t)
    num_sol = _extraer_numero_solicitud_generico(t)
    dias_leidos = dias

    if dias is None and fi and ff:
        calc = (datetime.strptime(ff, "%Y-%m-%d") - datetime.strptime(fi, "%Y-%m-%d")).days + 1
        if calc >= 1:
            dias = calc

    # FIX: usar días leídos para elegir las fechas
    if dias and fi and ff:
        calc = (datetime.strptime(ff, "%Y-%m-%d") - datetime.strptime(fi, "%Y-%m-%d")).days + 1
        if calc != dias:
            par = _par_por_dias(t, dias)
            if par:
                fi, ff = par

    return SimpleNamespace(
        cedula=cedula, nombre=nombre, fecha_inicio=fi, fecha_fin=ff,
        dias_totales=dias, dias_pagar=None, diagnostico=diag,
        numero_solicitud=num_sol, cedula_anclada=anclada, dias_leidos=dias_leidos,
    )


def _extraer_datos_colsubsidio(t: str):
    t = _limpiar_texto(t)
    medico = {m.group(1) for m in re.finditer(
        r'N[uú]mero\s+de\s+identificaci[oó]n\s*:?\s*(\d{6,11})', t, re.IGNORECASE)}
    g = _extraer_datos_generico(t, extra_excluir=medico)

    cedula, anclada = g.cedula, g.cedula_anclada
    cands = re.findall(r'N[uú]mero\s+de\s+documento\s*:?\s*(\d{6,11})\b', t, re.IGNORECASE)
    if cands:
        cedula, anclada = Counter(cands).most_common(1)[0][0], True

    nombres = _nombres_tras(r'Nombre\s+del\s+paciente\s*:?\s*', t)
    nombre = Counter(nombres).most_common(1)[0][0] if nombres else g.nombre

    return SimpleNamespace(
        cedula=cedula, nombre=nombre, fecha_inicio=g.fecha_inicio, fecha_fin=g.fecha_fin,
        dias_totales=g.dias_totales, dias_leidos=g.dias_leidos, dias_pagar=None,
        diagnostico=g.diagnostico, numero_solicitud=None, cedula_anclada=anclada,
    )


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

    fi, ff = None, None
    m = re.search(r'Fecha\s+(?:de\s+)?Inicio\s+(?:de\s+)?Incapacidad[\s:]*(\d{2}/\d{2}/\d{4}).*?Fecha\s+(?:de\s+)?fin\s+(?:de\s+)?Incapacidad[\s:]*(\d{2}/\d{2}/\d{4})', t, re.DOTALL | re.IGNORECASE)
    if m:
        fi, ff = _normalizar_fecha(m.group(1)), _normalizar_fecha(m.group(2))
    else:
        m = re.search(r'Desde:?\s*(\d{2}/\d{2}/\d{4}).*?Hasta:?\s*(\d{2}/\d{2}/\d{4})', t, re.DOTALL | re.IGNORECASE)
        if m:
            fi, ff = _normalizar_fecha(m.group(1)), _normalizar_fecha(m.group(2))
        else:
            fechas = re.findall(r'\b\d{2}/\d{2}/\d{4}\b', t)
            if len(fechas) >= 2:
                fi, ff = _normalizar_fecha(fechas[-2]), _normalizar_fecha(fechas[-1])

    dias = None
    m = re.search(r'D[ií]as\s+de\s+Incapacidad:?\s*(\d+)', t, re.IGNORECASE)
    if m:
        dias = int(m.group(1))

    diagnostico = None
    m = re.search(r'(?:Código Diagnóstico|Diagnóstico Principal|Diagnóstico):?\s*([A-Z]\d{3}[A-Z0-9]?)', t, re.IGNORECASE)
    if m:
        diagnostico = m.group(1)
    else:
        m = re.search(r'\b([A-TV-Z]\d{3})\b\s+[A-ZÁÉÍÓÚ]{4,}', t)
        if m:
            diagnostico = m.group(1)

    return SimpleNamespace(
        cedula=cedula, nombre=nombre, fecha_inicio=fi, fecha_fin=ff,
        dias_totales=dias, dias_pagar=None, diagnostico=diagnostico, numero_solicitud=None,
        cedula_anclada=bool(cand), dias_leidos=dias,
    )


def _extraer_datos(t: str):
    if (re.search(r'COLSUBSIDIO', t, re.I) and re.search(r'Incapacidad\s+M[eé]dica', t, re.I)
            and re.search(r'Nombre\s+del\s+Paciente', t, re.I)):
        return _extraer_datos_colsubsidio(t)

    d = _extraer_datos_generico(t)
    if (not d.cedula and not d.fecha_inicio
            and re.search(r'Nombre\s+del\s+[Pp]aciente', t)
            and re.search(r'Fecha\s+(?:de\s+)?Inicio\s+(?:de\s+)?Incapacidad', t, re.I)):
        return _extraer_datos_quirurgico(t)
    return d


# ===========================================================================
# PROCESO PRINCIPAL
# ===========================================================================
def _reparar_fechas(fi: str, ff: str, dl: Optional[int]):
    if not (fi and ff and dl and 1 <= dl <= 366):
        return fi, ff, False
    try:
        d_i = datetime.strptime(fi, "%Y-%m-%d")
        d_f = datetime.strptime(ff, "%Y-%m-%d")
    except ValueError:
        return fi, ff, False
    calc = (d_f - d_i).days + 1
    if calc == dl:
        return fi, ff, False
    hoy = datetime.now()
    cerca = lambda d: abs((d - hoy).days) <= 200
    lejos = lambda d: abs((d - hoy).days) >= 365
    if lejos(d_i) and cerca(d_f):
        return (d_f - timedelta(days=dl - 1)).strftime("%Y-%m-%d"), ff, True
    if cerca(d_i) and lejos(d_f):
        return fi, (d_i + timedelta(days=dl - 1)).strftime("%Y-%m-%d"), True
    return fi, ff, False

# FIX: Verificar si la primera página tiene texto
def _primera_pagina_tiene_texto(pdf_bytes: bytes) -> bool:
    if not fitz:
        return True
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        t = doc[0].get_text("text") if len(doc) else ""
        doc.close()
        return len(t.strip()) > 40 and not _es_ruido_de_calendario(t)
    except Exception:
        return True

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

                texto_extraido = _extraer_texto_pymupdf(contenido)
                if not texto_extraido.strip():
                    for page in reader.pages:
                        texto_extraido += (page.extract_text() or "") + "\n"

                # FIX: Forzar OCR si la primera página no tiene texto
                sin_texto_p1 = not _primera_pagina_tiene_texto(contenido)
                if sin_texto_p1 or _puntaje_campos(texto_extraido) < 3:
                    try:
                        cand_ocr = _ocr_pdf_candidatos(contenido)
                        if cand_ocr and (sin_texto_p1 or _puntaje_campos(cand_ocr[0]) >= _puntaje_campos(texto_extraido)):
                            candidatos = cand_ocr
                            texto_extraido = cand_ocr[0]
                    except OcrNoDisponible:
                        if not texto_extraido.strip():
                            raise
                        logger.warning("OCR no disponible; se usa el texto nativo del PDF.")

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

        if not datos.cedula and not datos.nombre and not datos.fecha_inicio:
            res.es_incapacidad = False
            res.error = "No se detectaron datos de incapacidad en el texto."
            return res

        res.es_incapacidad = True
        advertencias = []
        pendiente = []

        fi_rep, ff_rep, reparado = _reparar_fechas(
            datos.fecha_inicio, datos.fecha_fin, getattr(datos, "dias_leidos", None))
        if reparado:
            advertencias.append(f"Fechas corregidas por días leídos ({datos.fecha_inicio}→{fi_rep}, {datos.fecha_fin}→{ff_rep})")
            datos.fecha_inicio, datos.fecha_fin = fi_rep, ff_rep

        cedula_limpia = "".join(c for c in (datos.cedula or "") if c.isdigit())
        if len(cedula_limpia) < 6:
            pendiente.append("Cédula no legible")
        elif EXIGIR_CEDULA_ANCLADA and not getattr(datos, "cedula_anclada", False):
            pendiente.append("Cédula sin etiqueta confiable")
        if not datos.nombre:
            advertencias.append("Nombre no legible")

        dias = None
        if not datos.fecha_inicio or not datos.fecha_fin:
            pendiente.append("Fechas no legibles")
        else:
            try:
                f_ini = datetime.strptime(datos.fecha_inicio, "%Y-%m-%d")
                f_fin = datetime.strptime(datos.fecha_fin, "%Y-%m-%d")
                calc = (f_fin - f_ini).days + 1
                dl = getattr(datos, "dias_leidos", None)
                
                hoy = datetime.now()
                if f_ini < hoy - timedelta(days=365) or f_ini > hoy + timedelta(days=60):
                    pendiente.append(f"Fecha inicio fuera de rango ({datos.fecha_inicio})")
                elif calc < 1:
                    pendiente.append("Fecha fin menor a fecha inicio")
                elif calc > 366:
                    pendiente.append(f"Rango de fechas sospechoso ({calc} días)")
                elif dl is not None and dl != calc:
                    pendiente.append(f"Días leídos ({dl}) no coinciden con las fechas ({calc})")
                else:
                    dias = calc
            except ValueError:
                pendiente.append("Fechas con formato inválido")

        if pendiente:
            res.es_incapacidad = False
            res.error = "No se reconoció bien: " + "; ".join(pendiente)
            return res

        diagnostico = datos.diagnostico or "9999"
        if not datos.diagnostico:
            advertencias.append("Diagnóstico no legible → se asigna 9999")

        res.registros.append(RegistroQuala(
            cedula=cedula_limpia,
            nombre=datos.nombre,
            fecha_inicio=datos.fecha_inicio,
            fecha_fin=datos.fecha_fin,
            dias_incapacidad=dias,
            diagnostico=diagnostico,
            advertencias=advertencias,
        ))
        res.exito = True

    except Exception as e:
        res.error = str(e)

    return res


# ===========================================================================
# ENDPOINT FASTAPI CON INSERCIÓN EN SQL SERVER
# ===========================================================================
def _fecha_causacion(fecha_inicio: str) -> str:
    d = datetime.strptime(fecha_inicio, "%Y-%m-%d")
    dia = calendar.monthrange(d.year, d.month)[1]
    return d.replace(day=dia).strftime("%Y-%m-%d")


def _insertar_en_bd(res: ResultadoQuala, fecha_recepcion: str) -> None:
    conn = pymssql.connect(
        server=os.getenv("DB_SERVER"), user=os.getenv("DB_USERNAME"),
        password=os.getenv("DB_PASSWORD"), database=os.getenv("DB_DATABASE"),
        login_timeout=30, autocommit=True,
    )
    try:
        cursor = conn.cursor()
        for reg in res.registros:
            cedula = reg.cedula
            ultimos4 = cedula[-4:].lstrip("0") or "0"
            fi = datetime.strptime(reg.fecha_inicio, "%Y-%m-%d")
            no_radicacion = f"{ultimos4}{fi:%d%m%y}"

            with _db_lock:
                cursor.execute(
                    """SELECT COUNT(*) FROM RADICACIONES_RESULTADO_CARGA
                       WHERE NO_RADICACION=%s AND NIT=%s AND NUMERO_IDENTIFICACION=%s
                         AND CONVERT(DATE, FECHA_RECEPCION)=%s
                         AND FECHA_INICIO_INCAPACIDAD=%s AND FECHA_FIN_INCAPACIDAD=%s""",
                    (no_radicacion, "860074450", cedula, fecha_recepcion,
                     reg.fecha_inicio, reg.fecha_fin))
                if cursor.fetchone()[0] > 0:
                    reg.advertencias.append("Ya estaba cargada para esta fecha; no se insertó de nuevo")
                    continue

                cursor.execute("""
                    DECLARE @estado VARCHAR(100);
                    EXEC [dbo].[SP_InsertarResultadoQuala]
                        @NO_RADICACION = %s, @NIT = %s, @NUMERO_IDENTIFICACION = %s,
                        @FECHA_RECEPCION = %s, @FECHA_INICIO_INCAPACIDAD = %s, @FECHA_FIN_INCAPACIDAD = %s,
                        @DIAS_INCAPACIDAD = %s, @DIAGNOSTICO = %s, @ORIGEN_ENFERMEDAD = %s,
                        @TIPO_CONTINGENCIA = %s, @TIPO_ATENCION = %s, @TRAMITE = %s,
                        @OBSERV = %s, @TXTMEDNUMIDE = %s, @TXTMEDNOM = %s, @TXTMEDRM = %s,
                        @TXTMEDTELCTO = %s, @TXTNUMINCEPS = %s, @FECCAU = %s, @USUARIO_CARGA = %s,
                        @ESTADO_CARGA = @estado OUTPUT;
                    SELECT @estado AS estado_final;
                """, (
                    no_radicacion, "860074450", cedula,
                    fecha_recepcion, reg.fecha_inicio, reg.fecha_fin,
                    reg.dias_incapacidad, reg.diagnostico or "9999", reg.origen_enfermedad or "1",
                    reg.tipo_contingencia or "1", reg.tipo_atencion or "1", reg.tramite or "1",
                    reg.observ or "", reg.txtmednumide or "", reg.txtmednom or "", reg.txtmedrm or "",
                    reg.txtmedtelcto or "", reg.txtnuminceps or "",
                    _fecha_causacion(reg.fecha_inicio), "API_QUALA",
                ))
                row = cursor.fetchone()
                if row:
                    logger.info("Insertado %s en SQL. Estado: %s", cedula, row[0])
    finally:
        conn.close()


@router.post("/procesar-quala", response_model=ResultadoQuala)
async def procesar_quala(
    file: UploadFile = File(...),
    asunto: str = Form(""),
    password: str = Form(""),
    incluir_pdf: bool = Form(False),
    fecha_recepcion: str = Form(""),
):
    contenido = await file.read()
    nombre = file.filename or "adjunto"

    try:
        datetime.strptime(fecha_recepcion, "%Y-%m-%d")
    except ValueError:
        fecha_recepcion = datetime.now().strftime("%Y-%m-%d")

    res = await run_in_threadpool(procesar_quala_bytes, contenido, nombre, asunto, password)

    if res.exito and res.registros:
        try:
            await run_in_threadpool(_insertar_en_bd, res, fecha_recepcion)
        except Exception as e:
            logger.error("Error insertando en SQL Server: %s", e)
            res.exito = False
            res.registros = []
            res.error = f"Datos extraídos, pero falló la BD: {e}"

    if not incluir_pdf and contenido[:5] == b"%PDF-":
        res.pdf_base64 = None
    return res