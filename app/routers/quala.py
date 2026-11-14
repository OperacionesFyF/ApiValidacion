import base64
import calendar
import email
import html as _html
import io
import logging
import os
import re
import textwrap
import threading
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from email import policy
from pathlib import Path
from types import SimpleNamespace
from typing import List, Optional, Tuple

import pymssql
from dotenv import load_dotenv
from fastapi import APIRouter, File, Form, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from PIL import Image, ImageOps

os.environ.setdefault("OMP_THREAD_LIMIT", "1")
import pytesseract  # noqa: E402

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

try:  # fotos HEIC/HEIF de iPhone (pip install pillow-heif)
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass

logger = logging.getLogger("quala")
router = APIRouter(prefix="/incapacidad", tags=["QUALA"])

_db_lock = threading.Lock()

# ===========================================================================
# CONFIGURACIÓN
# ===========================================================================
_NITS_EMPLEADOR = {"860074450"}
NIT_QUALA = "860074450"
EXIGIR_CEDULA_ANCLADA = True
REORDENAR_APELLIDOS_PRIMERO = True
MAX_PAGINAS = 40
MAX_PROFUNDIDAD = 2          # zip dentro de zip, eml dentro de eml...
_OCR_DPI = 300

# Códigos de catálogo (VERIFICAR contra tu catálogo; ver DeterminarTipoTramite en el .vb)
#   origen 1 = común: contingencia 1/4 (trámite 1), 5 = maternidad (trámite 2), 6 = paternidad (trámite 3)
#   origen 2 = laboral: contingencia 2/3 (trámite 1)
ORIGEN_COMUN, CONT_COMUN, TRAMITE_COMUN = "1", "1", "1"
ORIGEN_LABORAL, CONT_LABORAL, TRAMITE_LABORAL = "2", "2", "1"
CONT_MATERNIDAD, TRAMITE_MATERNIDAD = "5", "2"
CONT_PATERNIDAD, TRAMITE_PATERNIDAD = "6", "3"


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
    paginas: List[int] = []
    pdf_base64: Optional[str] = None   # solo si el correo trae varias personas


class ResultadoQuala(BaseModel):
    archivo: str
    exito: bool = False
    es_incapacidad: bool = False
    error: Optional[str] = None
    registros: List[RegistroQuala] = []
    pdf_base64: Optional[str] = None
    avisos: List[str] = []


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


# ===========================================================================
# OCR
# ===========================================================================
class OcrNoDisponible(RuntimeError):
    pass


_OCR_OK = False


def verificar_ocr():
    global _OCR_OK
    if _OCR_OK:
        return
    try:
        idiomas = pytesseract.get_languages(config="")
    except Exception as e:
        raise OcrNoDisponible(f"No se pudo consultar Tesseract: {e}")
    faltantes = {"spa", "eng"} - set(idiomas)
    if faltantes:
        raise OcrNoDisponible(f"Tesseract no tiene los idiomas: {', '.join(sorted(faltantes))}. "
                              f"Disponibles: {', '.join(sorted(idiomas))}")
    if "osd" not in idiomas:
        logger.warning("Falta 'osd' (tesseract-ocr-osd): la detección de páginas giradas será más lenta.")
    _OCR_OK = True


_PALABRAS_NO_NOMBRE = {"LICENCIA", "CERTIFICADO", "NIT", "POR", "MATERNIDAD", "EMISION", "INCAPACIDAD",
                       "EPS", "NUEVA", "DIAGNOSTICO", "COTIZANTE", "EMPLEADOR"}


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
    if not texto or not texto.strip() or _es_ruido_de_calendario(texto):
        return 0
    try:
        d = _extraer_datos(texto)
    except Exception:
        return 0
    return _puntaje_obj(d)


def _puntaje_obj(d) -> int:
    nombre_ok = bool(d.nombre) and len(d.nombre.split()) >= 2 and not (
        set(d.nombre.upper().split()) & _PALABRAS_NO_NOMBRE)
    score = ((1 if d.cedula and getattr(d, 'cedula_anclada', False) else 0) + (1 if nombre_ok else 0)
             + (1 if d.fecha_inicio else 0) + (1 if d.fecha_fin else 0) + (1 if d.diagnostico else 0))
    try:
        dl = getattr(d, 'dias_leidos', None)
        if d.fecha_inicio and d.fecha_fin and dl is not None:
            if _dias_entre(d.fecha_inicio, d.fecha_fin) == dl:
                score += 1
    except Exception:
        pass
    return score


def _dias_entre(fi: str, ff: str) -> int:
    return (datetime.strptime(ff, "%Y-%m-%d") - datetime.strptime(fi, "%Y-%m-%d")).days + 1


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


def _ocr_pagina_variantes(page, max_variantes: int = 8, info: Optional[dict] = None) -> List[str]:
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
                            if info is not None:
                                info["rot"] = rot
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
# VOTACIÓN ENTRE LECTURAS OCR DE UNA MISMA PÁGINA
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

    mejor = max(lista, key=_puntaje_obj)
    anc = [d.cedula for d in lista if d.cedula and getattr(d, "cedula_anclada", False)]
    pool = anc or [d.cedula for d in lista if d.cedula]
    cedula, ced_confiable = _consenso_cedula(pool)

    nombres = [" ".join(d.nombre.split()) for d in lista if d.nombre and len(d.nombre.split()) >= 2
               and not (set(d.nombre.upper().split()) & _PALABRAS_NO_NOMBRE)]
    if not nombres:
        nombres = [" ".join(d.nombre.split()) for d in lista if d.nombre]
    cn = Counter(nombres)
    nombre = max(cn, key=lambda n: (sum(v for c, v in cn.items() if set(c.split()) <= set(n.split())), len(n))) if cn else None

    cd = Counter(d.dias_leidos for d in lista if getattr(d, 'dias_leidos', None))
    dias_top, dias_votos = (cd.most_common(1)[0] if cd else (None, 0))
    pares = Counter((d.fecha_inicio, d.fecha_fin) for d in lista if d.fecha_inicio and d.fecha_fin)

    def _score_par(p):
        try:
            c = _dias_entre(*p)
        except Exception:
            c = None
        sc = pares[p]
        sc = sc + 3 * cd.get(c, 0) if (c is not None and c >= 1) else sc - 5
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
        c_par = _dias_entre(fi, ff)
        if c_par in cd:
            dias_final = c_par
        elif dias_votos >= 3 and 1 <= dias_top <= 31:
            ff = (datetime.strptime(fi, "%Y-%m-%d") + timedelta(days=dias_top - 1)).strftime("%Y-%m-%d")
            dias_final = dias_top
    elif cd:
        dias_final = dias_top

    cx = Counter(d.diagnostico.upper() for d in lista if d.diagnostico)
    diag = max(cx, key=lambda c: (sum(v for o, v in cx.items() if c.startswith(o)), len(c))) if cx else None

    out = SimpleNamespace(**vars(mejor))
    out.cedula, out.nombre, out.fecha_inicio, out.fecha_fin = cedula, nombre, fi, ff
    out.dias_totales = out.dias_leidos = dias_final
    out.diagnostico = diag
    out.cedula_anclada = bool(anc) and ced_confiable
    distintos = list(dict.fromkeys(mejor.pares or []))
    out.pares = distintos if len(distintos) > 1 else ([(fi, ff)] if fi and ff else [])
    return out


# ===========================================================================
# UTILIDADES DE EXTRACCIÓN
# ===========================================================================
def _dig(s) -> str:
    return re.sub(r'\D', '', s or '')


def _hamming(a: str, b: str) -> int:
    return sum(x != y for x, y in zip(a, b)) if len(a) == len(b) else 99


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
    t = unicodedata.normalize("NFC", t or "").replace("\xa0", " ")
    return re.sub(r'[ \t]+', ' ', t)


_MESES = {'ene': 1, 'enero': 1, 'feb': 2, 'febrero': 2, 'mar': 3, 'marzo': 3, 'abr': 4, 'abril': 4,
          'may': 5, 'mayo': 5, 'jun': 6, 'junio': 6, 'jul': 7, 'julio': 7, 'ago': 8, 'agosto': 8,
          'sep': 9, 'sept': 9, 'septiembre': 9, 'set': 9, 'oct': 10, 'octubre': 10, 'nov': 11,
          'noviembre': 11, 'dic': 12, 'diciembre': 12}
_MES_RX = "|".join(sorted(_MESES, key=len, reverse=True))
_DIA_SEM = r'(?:(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)[,\s]+)?'
_FECHA_ANY = (r'(?<!\d)' + _DIA_SEM +
              r'(?:\d{4}[/\-]\d{1,2}[/\-]\d{1,2}'
              r'|\d{1,2}[/\-.]\d{1,2}[/\-.]\d{4}'
              r'|\d{1,2}[\s/\-]*(?:de\s+)?(?:' + _MES_RX + r')\.?[\s/\-]*(?:de\s+)?\d{4})(?!\d)')


def _parse_fecha(s: str) -> Optional[str]:
    s = re.sub(r'^[^\d]+', '', (s or '').strip())
    try:
        m = re.match(r'(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})', s)
        if m:
            y, mo, d = m.groups()
        else:
            m = re.match(r'(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})', s)
            if m:
                d, mo, y = m.groups()
            else:
                m = re.match(r'(\d{1,2})[\s/\-]*(?:de\s+)?([A-Za-zñ]+)\.?[\s/\-]*(?:de\s+)?(\d{4})', s, re.I)
                d, mes, y = m.groups()
                mo = _MESES[mes.lower()]
        return datetime(int(y), int(mo), int(d)).strftime("%Y-%m-%d")
    except Exception:
        return None


# BUG original: "Inicio" no coincidía (solo aceptaba Inicia/Inicial/Iniciado)
_LBL_INI = (r'(?:Fecha\s+(?:de\s+)?Inici(?:o|a(?:l|do|ci[oó]n)?)(?:\s+(?:de\s+)?(?:la\s+)?(?:Incapacidad|Licencia))?'
            r'|Inicio\s+(?:de\s+)?(?:la\s+)?(?:Incapacidad|Licencia)|Fecha\s+Incapacidad|Desde)')
_LBL_FIN = (r'(?:Fecha\s+(?:de\s+)?(?:Fin|Final|Terminaci[oó]n|Finalizaci[oó]n)'
            r'(?:\s+(?:de\s+)?(?:la\s+)?(?:Incapacidad|Licencia))?|Fin\s+(?:de\s+)?(?:la\s+)?(?:Incapacidad|Licencia)|Hasta)')
_SEP = r'[\s:\-\.]{0,12}'


def _fecha_etiquetada(lbl: str, t: str) -> Optional[str]:
    for m in re.finditer(lbl + _SEP + r'(' + _FECHA_ANY + r')', t, re.I):
        f = _parse_fecha(m.group(1))
        if f:
            return f
    return None


def _todas_las_fechas(t: str, ctx: Optional[str] = None) -> List[Tuple[int, str]]:
    out = []
    minimo = datetime.now().year - 1
    for m in re.finditer(_FECHA_ANY, t, re.I):
        f = _parse_fecha(m.group(0))
        if not f or int(f[:4]) < minimo:
            continue
        if ctx and not re.search(ctx, t[max(0, m.start() - 50):m.start()], re.I):
            continue
        out.append((m.start(), f))
    return out


def _pares_etiquetados(t: str) -> List[Tuple[str, str]]:
    """Todos los pares (inicio, fin) con etiqueta; soporta varios bloques en la misma página."""
    pares = []
    for m in re.finditer(_LBL_INI + _SEP + r'(' + _FECHA_ANY + r')', t, re.I):
        fi = _parse_fecha(m.group(1))
        if not fi:
            continue
        resto = t[m.end(): m.end() + 400]
        nxt = re.search(_LBL_INI + _SEP + _FECHA_ANY, resto, re.I)
        if nxt:
            resto = resto[:nxt.start()]
        mf = re.search(_LBL_FIN + _SEP + r'(' + _FECHA_ANY + r')', resto, re.I)
        if not mf:
            continue
        ff = _parse_fecha(mf.group(1))
        if ff and (fi, ff) not in pares:
            pares.append((fi, ff))
    return pares


def _extraer_fechas_generico(t: str) -> List[Tuple[str, str]]:
    pares = _pares_etiquetados(t)
    if pares:
        return pares
    # etiquetas en fila y valores debajo ("Fecha inicial  Fecha final / 10/11/2026  11/11/2026")
    for pat in (r'Fecha\s*Inici\w*\s*Fecha\s*Fin\w*[\s\S]{0,150}?(' + _FECHA_ANY + r')[\s\S]{0,40}?(' + _FECHA_ANY + r')',
                _LBL_INI + r'\s*' + _LBL_FIN + r'[\s\S]{0,150}?(' + _FECHA_ANY + r')[\s\S]{0,40}?(' + _FECHA_ANY + r')',
                r'Vigencia\s*:?\s*(' + _FECHA_ANY + r')\s*(?:-|–|al|hasta|a)\s*(' + _FECHA_ANY + r')'):
        m = re.search(pat, t, re.I)
        if m:
            a, b = _parse_fecha(m.group(1)), _parse_fecha(m.group(2))
            if a and b:
                return [(a, b)]
    return []


_PATRONES_DIAS = [
    r'D[ií]as?\s+(?:de\s+)?incapacidad(?:\s+o\s+licencia)?\s*:?\s*(\d{1,3})\b',
    r'D[ií]as?\s+solicitados?\s*:?\s*(\d{1,3})\b',
    r'(?:N[°º]?\.?\s*)?Total\s+d[ií]as(?:\s+de\s+incapacidad)?\s*:?\s*(\d{1,3})\b',
    r'\bNo\.?\s*d[ií]as\s*:?\s*(\d{1,3})\b',
    r'N[uú]mero\s+(?:de\s+)?d[ií]as\s*:?\s*(\d{1,3})\b',
    r'Cantidad\s+(?:de\s+)?d[ií]as\s*:?\s*(\d{1,3})\b',
    r'Duraci[oó]n\s*:?\s*(\d{1,3})\s*-',
    r'Duraci[oó]n\s*:?\s*(\d{1,3})\b',
    r'incapacitad[oa]\s+por\s+(\d{1,3})\s+d[ií]as?',
    r'Se\s+incapacita\s+por\s+(\d{1,3})\s+d[ií]as?',
    r'\((\d{1,3})\)\s*d[ií]as',
]


def _extraer_dias_generico(t: str) -> Optional[int]:
    for pat in _PATRONES_DIAS:
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            n = int(m.group(1))
            if 1 <= n <= 365:
                return n
    return None


# ---- Diagnóstico (el código se busca en MAYÚSCULAS; solo la etiqueta es case-insensitive)
_CIE_CODE = r'([A-TV-Z][0-9OIl]{2,3}(?:\.[0-9OIl])?[A-Z0-9]?)\b'
_CIE10_RE = _CIE_CODE


def _norm_dx(code: str) -> str:
    code = code.replace(".", "").upper()
    if len(code) >= 3 and code[0].isalpha():
        code = code[0] + code[1:].replace("O", "0").replace("I", "1").replace("L", "1")
    return code


_DX_LABELS = [
    r'Diagn[oó]sticos?\s*(?:\(s\))?\s+(?:que\s+genera\s+la\s+incapacidad|Ppal\.?|Principal(?:\s+Egreso)?)[^\n]{0,40}?',
    r'Diagn[oó]stico\s+[Pp]rincipal[\s\S]{0,80}?',
    r'Principal\s+Ingreso',
    r'\[?CIE\s*-?\s*10\]?(?:\s+Principal)?',
    r'C[oó]digo\s+(?:Diagn[oó]stico|CIE\s*-?\s*10)',
    r'\bPPAL\s*:?',
    r'Diagn[oó]sticos?\s*(?:\(s\))?',
    r'\bDiag\.?',
]


def _extraer_diagnostico_generico(t: str) -> Optional[str]:
    # OCR que confunde la letra inicial con un dígito: "Diagnóstico Principal: 2349"
    m = re.search(r'(?i:Diagn[oó]stico\s+[Pp]rincipal)\s*:?\s*(\d{2,3}[A-Z0-9]?)\b', t)
    if m:
        cod = m.group(1).upper()
        cod = {"1": "D", "2": "Z", "0": "O", "5": "S", "8": "B"}.get(cod[0], cod[0]) + cod[1:]
        if re.match(r'^[A-TV-Z]\d{2,3}[A-Z0-9]?$', cod):
            return _norm_dx(cod)
    for lbl in _DX_LABELS:
        for m in re.finditer(r'(?i:' + lbl + r')\s*[:\-]?\s*[\[\(]?\s*' + _CIE_CODE, t):
            if re.search(r'\d', m.group(1)):
                return _norm_dx(m.group(1))
    for m in re.finditer(r'(?<![A-Za-z0-9])' + _CIE_CODE, t):
        code = m.group(1)
        if not re.search(r'\d', code) or len(code) < 4:
            continue
        ctx = t[max(0, m.start() - 40):m.start()].lower()
        if any(k in ctx for k in ("nit", "tel", "teléfono", "telefono", "no.", "factura", "historia", "reps", "pr -")):
            continue
        return _norm_dx(code)
    return None


# ---- Cédula del paciente
_TIPO_DOC = r'(?:CC|C\.C\.|TI|CE|PEP|PPT|PT|PA|RC|MS|CD|SC)'
_NUM = r'(\d{1,3}(?:[.,]\d{3}){2,3}|\d{6,11})'

_ANCLAS_CEDULA_PACIENTE = [
    r'Tipo\s+y\s+No\.?\s+de\s+documento\s*:?\s*' + _TIPO_DOC + r'?\s*[-:.]?\s*' + _NUM,       # Hospital Sopó
    r'Tipo\s+(?:de\s+)?documento\s*:?\s*\S+\s+N[uú]mero\s*:?\s*' + _NUM,                      # Neurológico
    r'#\s*Doc\s*:?\s*' + _NUM,                                                                 # FAREIK
    r'N[uú]mero\s+de\s+Identificaci[oó]n\s*:?\s*' + _TIPO_DOC + r'?\s*[-:.]?\s*' + _NUM,       # Ficha clínica / orden
    r'N[uú]mero\s+de\s+documento\s*:?\s*' + _NUM,
    r'(?<![A-Za-z])Documento\s*:\s*' + _NUM,                                                   # Virrey Solis / Salud Total
    r'N[°º.o]*\.?\s*Documento\s*:?\s*' + _TIPO_DOC + r'?\s*' + _NUM,
    r'Documento\s+de\s+identidad\s*:?\s*' + _TIPO_DOC + r'?\s*[:\-]?\s*' + _NUM,
    r'Documento\s+N[°º.]*\s*:?\s*' + _TIPO_DOC + r'\s*[:\-]?\s*' + _NUM,
    r'(?:Cot\w{3,8}|Afiliado|Paciente|Usuario)\s*[-:]?\s*' + _TIPO_DOC + r'\s*[-:]?\s*' + _NUM,
    r'HISTORIA\s+CL[IÍ]NICA\s+No\.?\s*CC\s*[-:\.]?\s*' + _NUM,
    r'No\.?\s*CC\s*[-:\.]?\s*' + _NUM,
    r'Identificaci[oó]n\s*:?\s*' + _TIPO_DOC + r'?\s*[-:.]?\s*' + _NUM,                         # Famisanar: "Identificación CC 1012..."
    r'\bCC\s*[-:\.]?\s*' + _NUM + r'\b',
    r'\*\s*(\d{6,11})\s*\*',
    r'Historia\s+Cl[ií]nica\s*:?\s*(\d{6,11})\b',
]

_ANCLAS_CEDULA_FALLBACK = [
    r'C[eé]dula(?:\s+de)?\s+ciudadan[ií]a\s*:?\s*' + _NUM,
    r'C[eé]dula\s*:?\s*' + _TIPO_DOC + r'?\s*[:\-]?\s*' + _NUM,
    r'(?:^|\n)\s*(\d{7,11})\s+[A-ZÁÉÍÓÚÑ]{3,}',
    r'\b' + _NUM + r'\s*\n?\s*(?:N[uú]mero\s+de\s+documento|Identificaci[oó]n|C[eé]dula)',
]

_MEDICO_CEDULA_PATTERNS = [
    r'Reg(?:istro|\.)?\s*(?:profesional|m[eé]dico|med\.?)?\s*[:#.]?\s*' + _NUM,
    r'\bR\.?M\.?\s*[:#]?\s*' + _NUM,
    r'Tar(?:jeta|\.)?\s*Prof\w*\.?\s*#?\s*:?\s*' + _NUM,
    r'Profesional[\s\S]{0,200}?Identificaci[oó]n\s*:?\s*(?:CC\s*[-:\.]?\s*)?' + _NUM,
    r'Profesional[^\n]{0,80}?CC\s*[-:]?\s*' + _NUM,
    r'Responsable\s*:[^\n]{0,60}\n?[^\n]{0,60}N[uú]mero\s+de\s+identificaci[oó]n\s*:?\s*' + _NUM,
    r'M[eé]dico\s*:?\s*' + _NUM + r'\s+[A-ZÁÉÍÓÚÑ]{3,}',
    r'Doc\.?\s*Ident\.?\s*:?\s*(?:CC\s*)?' + _NUM,
    r'Firmad\w*[^\n]{0,100}?CC\s*[-:]?\s*' + _NUM,
    r'Ciudadan[ií]a\s*' + _NUM + r'\s*\n?\s*M[EÉeé]DICO',
    r'(?:Firma|Especialidad)[\s\S]{0,200}?CC\s*[-:]?\s*' + _NUM,
]

_CEDULAS_MEDICOS_EXPLICITAS = {"1098682577"}

_PATRONES_EXCLUIR_CEDULA = [
    r'NIT[.:\s]*\d+', r'Tel[eé]fono[:\s]*\d+', r'No\.?\s*\d{10,}', r'\b20\d{12,}\b', r'\b9\d{9}\b',
    r'Consecutivo\D{0,15}\d+', r'Incapacidad\s+EPS\D{0,15}\d+', r'REPS\D{0,15}\d+', r'Aut\.?\s*Servicio\D{0,15}\d+',
]


def _numeros_excluidos(t: str, extra=()) -> set:
    ex = set(_NITS_EMPLEADOR) | {_dig(str(x)) for x in extra} | _CEDULAS_MEDICOS_EXPLICITAS
    for n in re.findall(r'\b(1098\d{6})\b', t):
        ex.add(n)
    for pat in _MEDICO_CEDULA_PATTERNS:
        for m in re.finditer(pat, t, re.IGNORECASE):
            ex.add(_dig(m.group(1)))
    for m in re.finditer(r'NIT[\s.:]*([\d.]{7,})', t, re.IGNORECASE):
        d = _dig(m.group(1))
        ex.add(d)
        ex.add(d[:9])
    for m in re.finditer(_NUM + r'\s*(?:Registro\s+M[eé]dico|Reg\.?\s*M[eé]d)', t, re.I):
        ex.add(_dig(m.group(1)))
    ex.discard("")
    return ex


def _extraer_cedula_generico(t: str, extra_excluir=()):
    excl = _numeros_excluidos(t, extra_excluir)

    def _ok(n):
        return 6 <= len(n) <= 11 and n not in excl

    for pat in _ANCLAS_CEDULA_PACIENTE:
        for m in re.finditer(pat, t, re.IGNORECASE | re.MULTILINE):
            n = _dig(m.group(1))
            if _ok(n):
                return n, True
    for pat in _ANCLAS_CEDULA_FALLBACK:
        for m in re.finditer(pat, t, re.IGNORECASE):
            n = _dig(m.group(1))
            if _ok(n):
                return n, True
    t2 = t
    for pat in _PATRONES_EXCLUIR_CEDULA:
        t2 = re.sub(pat, ' ', t2, flags=re.IGNORECASE)
    nums = [n for n in re.findall(r'\b\d{6,11}\b', t2) if n not in excl]
    if nums:
        return Counter(nums).most_common(1)[0][0], False
    return None, False


# ---- Nombre
_STOP_NOMBRE = {
    "FECHA", "DOCUMENTO", "TIPO", "EDAD", "SEXO", "CC", "TI", "CE", "PA", "RC", "NIT", "IPS", "EPS",
    "CEDULA", "CÉDULA", "IDENTIFICACION", "IDENTIFICACIÓN", "DIRECCION", "TELEFONO", "EMPRESA",
    "OCUPACION", "PABELLON", "HISTORIA", "ORDEN", "CATEGORIA", "CONTRATO", "ESTADO", "NUMERO",
    "NÚMERO", "CIUDAD", "PARENTESCO", "RESPONSABLE", "GENERO", "AFILIADO", "COTIZANTE", "EMPLEADOR",
    "DIAS", "DÍAS", "PRORROGA", "DIAGNOSTICO", "CONTRIBUTIVO", "SUBSIDIADO", "BENEFICIARIO", "OTRO",
    "PLAN", "USUARIO", "INCAPACIDAD", "ENFERMEDAD", "GENERAL", "MEDICINA", "LICENCIA", "CERTIFICADO",
    "MATERNIDAD", "EMISION", "NUEVA", "ORIGINAL", "COPIA", "FIRMA", "SELLO", "MEDICO", "MÉDICO",
}
_STOP_FALLBACK = _STOP_NOMBRE | {"CENTRO", "CLINICA", "HOSPITAL", "PACIENTE", "RESUMEN", "DATOS", "FIRMADO",
                                 "EMBARAZO", "SUPERVISION", "ALTO", "RIESGO", "SIN", "OTRA", "ESPECIFICACION",
                                 "SALUD", "COLOMBIA", "URGENCIAS", "CONSULTA", "EXTERNA", "AMBULATORIA",
                                 "IMPRESION", "SERVICIO", "PROFESIONAL", "PRESTADOR", "ENTIDAD", "FLORESTA"}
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
    for m in re.finditer(patron, t, re.IGNORECASE | re.MULTILINE):
        if excluir_nums:
            nums = [_dig(x) for x in re.findall(r'\d[\d.,]{5,13}', m.group(0))]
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
    (r'Informaci[oó]n\s+Paciente\s*:?\s*', False),
    (r'Paciente\s*[:,]\s*(?:' + _TIPO_DOC + r'\s*[-:]?\s*\d{6,11}\s*-?\s*)?', False),
    (r'^Paciente\s*$\s*', False),
    (r'(?:Cot\w{3,8}|Afiliado)\s*[-:]?\s*' + _TIPO_DOC + r'\s*[-:]?\s*\d{6,11}\s*-?\s*', False),
    (r'NOMBRES\s+Y\s+APELLIDOS\s*:?\s*', False),
    (r'\bNombre\s*:?\s*', False),
    (r'\bCC\s*[-:\.]?\s*\d{6,11}\s*-?\s*', False),
    (r'IDENTIFICACI[OÓ]N\s*:?\s*\d{6,11}\s*[-:]?\s*', False),
    (r'HISTORIA\s+CL[IÍ]NICA\s+No\.?\s*CC\s*[-:\.]?\s*\d{6,11}\s*[-:]?\s*', False),
]
_CTX_MEDICO = re.compile(r'profesional|m[eé]dico|firmad|impresi[oó]n|prescriptor|registro|responsable', re.I)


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
            n = cands[0] if len(set(cands)) == len(cands) else Counter(cands).most_common(1)[0][0]
            return _apellidos_primero(n) if (ap_primero and REORDENAR_APELLIDOS_PRIMERO) else n

    for m in re.finditer(r'\b([A-ZÁÉÍÓÚÑ]{3,}(?:[ \t]+[A-ZÁÉÍÓÚÑ]{3,}){1,4})\b', t):
        toks = m.group(1).split()
        if set(toks) & _STOP_FALLBACK:
            continue
        if _CTX_MEDICO.search(t[max(0, m.start() - 60):m.start()]):
            continue
        return " ".join(toks)       # el PRIMERO (el paciente va antes que el médico)
    return None


def _extraer_numero_solicitud_generico(t: str) -> Optional[str]:
    m = re.search(r'INCAPACIDAD\s*-\s*ENFERMEDAD\s*GENERAL\s*No\.?\s*(\d{8,})', t, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r'\b(20\d{10,})\b', t)
    return m.group(1) if m else None


_CTX_FECHA = r'inicio|inicia|fin\b|final|desde|hasta|incapacidad|licencia|vigencia'


def _par_por_dias(t: str, dias: int, ancla: Optional[Tuple[str, str]] = None):
    """Par de fechas que suma exactamente `dias`. Con `ancla` exige compartir una fecha con el par leído
    (un solo dígito mal leído); sin ancla exige contexto de etiqueta alrededor de cada fecha."""
    fechas = _todas_las_fechas(t, None if ancla else _CTX_FECHA)
    mejor = None
    for i, (p1, f1) in enumerate(fechas):
        for p2, f2 in fechas[i:]:
            if _dias_entre(f1, f2) != dias:
                continue
            if ancla and not ({f1, f2} & set(ancla)):
                continue
            if mejor is None or p2 - p1 < mejor[0]:
                mejor = (p2 - p1, f1, f2)
    return (mejor[1], mejor[2]) if mejor else None


def _extraer_datos_generico(t: str, extra_excluir=()):
    t = _limpiar_texto(t)
    excl = _numeros_excluidos(t, extra_excluir)
    cedula, anclada = _extraer_cedula_generico(t, extra_excluir)
    nombre = _extraer_nombre_generico(t, excl)
    dias = _extraer_dias_generico(t)
    pares = _extraer_fechas_generico(t)
    diag = _extraer_diagnostico_generico(t)
    num_sol = _extraer_numero_solicitud_generico(t)
    dias_leidos = dias

    if dias and len(pares) == 1 and _dias_entre(*pares[0]) != dias:
        par = _par_por_dias(t, dias, ancla=pares[0])
        if par:
            pares = [par]
    if not pares and dias:
        par = _par_por_dias(t, dias)
        if par:
            pares = [par]

    fi, ff = pares[0] if pares else (None, None)
    if dias is None and len(pares) == 1:
        calc = _dias_entre(fi, ff)
        if calc >= 1:
            dias = calc

    return SimpleNamespace(
        cedula=cedula, nombre=nombre, fecha_inicio=fi, fecha_fin=ff, pares=pares,
        dias_totales=dias, dias_pagar=None, diagnostico=diag, numero_solicitud=num_sol,
        cedula_anclada=anclada, dias_leidos=dias_leidos)


def _extraer_datos_virrey(t: str):
    """Virrey Solís / Salud Total: el paciente va entre 'DATOS DEL PACIENTE' y 'DATOS DE LA TRANSACCION'
    (el prescriptor también tiene 'Nombre:' y 'Teléfono', por eso se acota la sección)."""
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)
    i = re.search(r'DATOS\s+DEL\s+PACIENTE', t, re.I)
    if not i:
        return g
    sec = t[i.end(): i.end() + 800]
    j = re.search(r'DATOS\s+DE\s+LA\s+TRANSAC', sec, re.I)
    if j:
        sec = sec[:j.start()]
    m = re.search(r'(?<![A-Za-z])Documento\s*:\s*' + _NUM, sec, re.I)
    if m:
        g.cedula, g.cedula_anclada = _dig(m.group(1)), True
    nombres = _nombres_tras(r'Nombre\s*:\s*', sec)
    if nombres:
        g.nombre = nombres[0]
    return g


def _extraer_datos_colsubsidio(t: str):
    t = _limpiar_texto(t)
    medico = {m.group(1) for m in re.finditer(r'N[uú]mero\s+de\s+identificaci[oó]n\s*:?\s*(\d{6,11})', t, re.IGNORECASE)}
    g = _extraer_datos_generico(t, extra_excluir=medico)
    cands = re.findall(r'N[uú]mero\s+de\s+documento\s*:?\s*(\d{6,11})\b', t, re.IGNORECASE)
    if cands:
        g.cedula, g.cedula_anclada = Counter(cands).most_common(1)[0][0], True
    nombres = _nombres_tras(r'Nombre\s+del\s+paciente\s*:?\s*', t)
    if nombres:
        g.nombre = Counter(nombres).most_common(1)[0][0]
    return g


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
    dias = None
    m = re.search(r'D[ií]as\s+de\s+Incapacidad:?\s*(\d+)', t, re.IGNORECASE)
    if m:
        dias = int(m.group(1))
    diagnostico = None
    m = re.search(r'(?i:C[oó]digo Diagn[oó]stico|Diagn[oó]stico Principal|Diagn[oó]stico):?\s*([A-Z]\d{3}[A-Z0-9]?)', t)
    if m:
        diagnostico = m.group(1)
    return SimpleNamespace(
        cedula=cedula, nombre=nombre, fecha_inicio=fi, fecha_fin=ff, pares=[(fi, ff)] if fi and ff else [],
        dias_totales=dias, dias_pagar=None, diagnostico=diagnostico, numero_solicitud=None,
        cedula_anclada=bool(cand), dias_leidos=dias)


def _extraer_datos(t: str):
    t = t or ""
    if (re.search(r'COLSUBSIDIO', t, re.I) and re.search(r'Incapacidad\s+M[eé]dica', t, re.I)
            and re.search(r'Nombre\s+del\s+Paciente', t, re.I)):
        return _extraer_datos_colsubsidio(t)
    if re.search(r'ENTIDAD\s+RESPONSABLE\s+DEL\s+PAGO', t, re.I) and re.search(r'DATOS\s+DEL\s+PACIENTE', t, re.I):
        return _extraer_datos_virrey(t)
    d = _extraer_datos_generico(t)
    if (not d.cedula and not d.fecha_inicio and re.search(r'Nombre\s+del\s+[Pp]aciente', t)
            and re.search(r'Fecha\s+(?:de\s+)?Inicio\s+(?:de\s+)?Incapacidad', t, re.I)):
        return _extraer_datos_quirurgico(t)
    return d


# ---- Médico (informativo; best effort)
def _extraer_medico(t: str) -> Tuple[str, str]:
    nom, rm = "", ""
    pats_nom = [
        r'Firmad\w*\s+Electr[oó]nicamente\s*:?\s*([^\n,]{5,60}?)\s*,\s*CC',
        r'M[eé]dico\s*:\s*([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ ]{5,50}?)\s*(?:\n|Registro|Especialidad|$)',
        r'PRESCRIPTOR\s*\n?\s*Nombre\s*:\s*([^\n:]{5,60}?)\s*(?:\n|Tel[eé]fono|Cargo|$)',
        r'\n\s*([A-ZÁÉÍÓÚÑ]{3,}(?: [A-ZÁÉÍÓÚÑ]{3,}){1,4})\s*\n\s*C[eé]dula\s+de\s+Ciudadan[ií]a\s*\d',
        r'\n\s*([A-ZÁÉÍÓÚÑ]{3,}(?: [A-ZÁÉÍÓÚÑ]{3,}){1,4})\s*\n\s*Registro\s+M[eé]dico',
    ]
    for p in pats_nom:
        m = re.search(p, t)
        if m:
            nom = " ".join(m.group(1).split())[:50]
            break
    pats_rm = [r'Registro\s+M[eé]dico\s*:?\s*' + _NUM, r'Registro\s*:\s*' + _NUM,
               r'Reg\.?\s*profesional[\s\S]{0,120}?' + _NUM]
    for p in pats_rm:
        m = re.search(p, t, re.I)
        if m:
            rm = _dig(m.group(1))[:15]
            break
    return nom, rm


# ===========================================================================
# CLASIFICACIÓN (origen / licencias)
# ===========================================================================
_RX_CERT = re.compile(r'incapacidad|licencias?\b|ausencias?\b', re.I)
_RX_HC = re.compile(r'historia\s+cl[ií]nica|evoluci[oó]n|anamnesis|ficha\s+cl[ií]nica|motivo\s+de\s+consulta|'
                    r'signos\s+vitales|examen\s+f[ií]sico', re.I)
_RX_LABORAL = re.compile(r'presunto\s+origen[\s\S]{0,40}laboral|accidente\s+(?:de\s+)?trabajo|accidente\s+laboral|'
                         r'enfermedad\s+laboral|origen\s+profesional', re.I)
_RX_ARL = re.compile(r'riesgos\s+laborales|\bARL\b|positiva\s+compa|sura\s+riesgos|riesgos\s+sura', re.I)
_RX_COMUN = re.compile(r'enfermedad\s+general|origen\s+com[uú]n|presunto\s+origen[\s\S]{0,40}com[uú]n', re.I)


def _clasificar(texto: str, asunto: str):
    """-> (origen, contingencia, atencion, tramite, observ, advertencias)"""
    low = f"{asunto}\n{texto}".lower()
    adv: List[str] = []
    if "licencia" in low and "paternidad" in low:
        return ORIGEN_COMUN, CONT_PATERNIDAD, "1", TRAMITE_PATERNIDAD, "LICENCIA PATERNIDAD", ["Licencia de paternidad detectada"]
    if "licencia" in low and "maternidad" in low:
        return ORIGEN_COMUN, CONT_MATERNIDAD, "1", TRAMITE_MATERNIDAD, "LICENCIA MATERNIDAD", ["Licencia de maternidad detectada"]
    if (_RX_LABORAL.search(texto) or _RX_ARL.search(texto)) and not _RX_COMUN.search(texto):
        adv.append("Origen laboral (ARL) detectado: verificar contingencia")
        return ORIGEN_LABORAL, CONT_LABORAL, "1", TRAMITE_LABORAL, "ORIGEN LABORAL ARL", adv
    if re.search(r'accidente\s+de\s+tr[aá]nsito|FURIPS|SOAT', texto, re.I):
        adv.append("Posible accidente de tránsito: puede requerir FURIPS")
    return ORIGEN_COMUN, CONT_COMUN, "1", TRAMITE_COMUN, "", adv


# ===========================================================================
# VALIDACIÓN Y ARMADO DE REGISTROS
# ===========================================================================
def _reparar_fechas(fi: str, ff: str, dl: Optional[int]):
    if not (fi and ff and dl and 1 <= dl <= 366):
        return fi, ff, False
    try:
        d_i = datetime.strptime(fi, "%Y-%m-%d")
        d_f = datetime.strptime(ff, "%Y-%m-%d")
    except ValueError:
        return fi, ff, False
    if (d_f - d_i).days + 1 == dl:
        return fi, ff, False
    hoy = datetime.now()
    cerca = lambda d: abs((d - hoy).days) <= 200
    lejos = lambda d: abs((d - hoy).days) >= 365
    if lejos(d_i) and cerca(d_f):
        return (d_f - timedelta(days=dl - 1)).strftime("%Y-%m-%d"), ff, True
    if cerca(d_i) and lejos(d_f):
        return fi, (d_i + timedelta(days=dl - 1)).strftime("%Y-%m-%d"), True
    return fi, ff, False


def _registros_de_datos(d, texto: str, ctx, pagina: int):
    """-> (lista[(RegistroQuala, score_cedula)], pendientes[str])"""
    adv_base: List[str] = []
    pend: List[str] = []
    ced = _dig(d.cedula)
    anc = bool(getattr(d, "cedula_anclada", False))
    cc = ctx.cedula_correo

    if ced and ced in ctx.nums_correo:
        anc = True
    elif ced and cc and not anc and _hamming(ced, cc) <= 2:
        adv_base.append(f"Cédula corregida con la del correo ({ced}→{cc})")
        ced, anc = cc, True
    if not (6 <= len(ced) <= 11):
        if cc:
            adv_base.append("Cédula tomada del texto del correo")
            ced, anc = cc, True
        else:
            pend.append("Cédula no legible")
    elif EXIGIR_CEDULA_ANCLADA and not anc:
        pend.append("Cédula sin etiqueta confiable")
    elif cc and ced != cc and anc:
        adv_base.append(f"La cédula del documento ({ced}) difiere de la del correo ({cc})")
    if not d.nombre:
        adv_base.append("Nombre no legible")

    pares = list(dict.fromkeys(d.pares or []))
    if not pares and ctx.pares_correo and len(ctx.pares_correo) == 1:
        pares = list(ctx.pares_correo)
        adv_base.append("Fechas tomadas del texto del correo")
    if not pares:
        pend.append("Fechas no legibles")

    origen, cont, atenc, tram, obs, adv_cls = _clasificar(texto, ctx.asunto)
    med_nom, med_rm = _extraer_medico(texto)
    diag = d.diagnostico or "9999"
    if not d.diagnostico:
        adv_base.append("Diagnóstico no legible → se asigna 9999")

    regs = []
    for fi, ff in pares:
        adv = list(adv_base) + list(adv_cls)
        dl = getattr(d, "dias_leidos", None) if len(pares) == 1 else None
        fi2, ff2, rep = _reparar_fechas(fi, ff, dl)
        if rep:
            adv.append(f"Fechas corregidas por días leídos ({fi}→{fi2}, {ff}→{ff2})")
            fi, ff = fi2, ff2
        try:
            calc = _dias_entre(fi, ff)
            f_i = datetime.strptime(fi, "%Y-%m-%d")
        except ValueError:
            pend.append("Fechas con formato inválido")
            continue
        if f_i < ctx.ref - timedelta(days=365) or f_i > ctx.ref + timedelta(days=60):
            pend.append(f"Fecha inicio fuera de rango ({fi})")
        elif calc < 1:
            pend.append("Fecha fin menor a fecha inicio")
        elif calc > 366:
            pend.append(f"Rango de fechas sospechoso ({calc} días)")
        elif dl is not None and dl != calc:
            pend.append(f"Días leídos ({dl}) no coinciden con las fechas ({calc})")
        elif not pend or len(pares) > 1:
            if pend:
                adv.append("Otro bloque de fechas de la página tuvo problemas: " + "; ".join(pend))
            regs.append((RegistroQuala(
                cedula=ced, nombre=d.nombre, fecha_inicio=fi, fecha_fin=ff, dias_incapacidad=calc,
                diagnostico=diag, origen_enfermedad=origen, tipo_contingencia=cont, tipo_atencion=atenc,
                tramite=tram, observ=obs, txtmednom=med_nom, txtmedrm=med_rm, txtmednumide=med_rm,
                advertencias=adv, paginas=[pagina]), (2 if ced in ctx.nums_correo else 0) + (1 if anc else 0)))
    if regs and not any(p.startswith("Cédula") for p in pend):
        return regs, []
    return ([] if any(p.startswith("Cédula") for p in pend) else regs), pend


def _misma_persona(a: RegistroQuala, b: RegistroQuala) -> bool:
    if (a.fecha_inicio, a.fecha_fin) != (b.fecha_inicio, b.fecha_fin):
        return False
    if a.cedula == b.cedula:
        return True
    na, nb = set((a.nombre or "").split()), set((b.nombre or "").split())
    if _hamming(a.cedula or "", b.cedula or "") <= 2 and (not na or not nb or len(na & nb) >= 2):
        return True
    return bool(na and na == nb)


def _deduplicar(items):
    out = []
    for reg, sc in items:
        for k, (o, so) in enumerate(out):
            if _misma_persona(reg, o):
                paginas = sorted(set(o.paginas) | set(reg.paginas))
                if (sc, -len(reg.advertencias)) > (so, -len(o.advertencias)):
                    reg.paginas = paginas
                    out[k] = (reg, sc)
                else:
                    o.paginas = paginas
                break
        else:
            out.append((reg, sc))
    return out


# ===========================================================================
# ENTRADA: archivos -> PDF único
# ===========================================================================
_EXT_IMG = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".gif", ".heic", ".heif")


def _html_a_texto(h: str) -> str:
    h = re.sub(r'(?is)<(script|style).*?</\1>', ' ', h)
    h = re.sub(r'(?i)<br\s*/?>|</p>|</div>|</tr>', '\n', h)
    return _html.unescape(re.sub(r'<[^>]+>', ' ', h))


def _expandir_archivos(archivos, profundidad: int = 0):
    """-> ([(nombre, bytes|str, kind)], avisos). kind: pdf | img | txt"""
    out, avisos = [], []
    for nombre, data in archivos:
        if not data:
            continue
        low = (nombre or "").lower()
        try:
            if isinstance(data, str):
                out.append((nombre, data, "txt"))
            elif data[:5] == b"%PDF-":
                out.append((nombre, data, "pdf"))
            elif zipfile.is_zipfile(io.BytesIO(data)):
                z = zipfile.ZipFile(io.BytesIO(data))
                names = z.namelist()
                if "word/document.xml" in names:                       # .docx
                    xml = z.read("word/document.xml").decode("utf-8", "ignore")
                    xml = re.sub(r'</w:p>', '\n', xml)
                    txt = _html.unescape(re.sub(r'<[^>]+>', '', xml)).strip()
                    if txt:
                        out.append((nombre, txt, "txt"))
                    for n in names:
                        if n.startswith("word/media/"):
                            out.append((f"{nombre}:{Path(n).name}", z.read(n), "img"))
                elif profundidad < MAX_PROFUNDIDAD:                    # .zip
                    sub = [(Path(n).name, z.read(n)) for n in names if not n.endswith("/")]
                    o2, a2 = _expandir_archivos(sub, profundidad + 1)
                    out += o2
                    avisos += a2
                else:
                    avisos.append(f"'{nombre}': zip anidado demasiado profundo")
            elif low.endswith(".eml") and profundidad < MAX_PROFUNDIDAD:
                msg = email.message_from_bytes(data, policy=policy.default)
                body = msg.get_body(preferencelist=("plain", "html"))
                if body:
                    txt = body.get_content()
                    txt = _html_a_texto(txt) if body.get_content_type() == "text/html" else txt
                    out.append((nombre + ":cuerpo", txt, "txt"))
                sub = [(p.get_filename() or "adjunto", p.get_payload(decode=True)) for p in msg.iter_attachments()]
                o2, a2 = _expandir_archivos(sub, profundidad + 1)
                out += o2
                avisos += a2
            elif low.endswith(".msg"):
                avisos.append(f"'{nombre}': formato .msg no soportado (reenviar como PDF o imagen)")
            elif low.endswith((".txt", ".csv")):
                out.append((nombre, data.decode("utf-8", "ignore"), "txt"))
            elif low.endswith((".html", ".htm")):
                out.append((nombre, _html_a_texto(data.decode("utf-8", "ignore")), "txt"))
            else:
                try:
                    Image.open(io.BytesIO(data)).verify()
                    out.append((nombre, data, "img"))
                except Exception:
                    avisos.append(f"'{nombre}': formato no soportado")
        except Exception as e:
            avisos.append(f"'{nombre}': no se pudo abrir ({e})")
    return out, avisos


def _abrir_pdf(data: bytes, passwords: List[str]):
    doc = fitz.open(stream=data, filetype="pdf")
    if doc.needs_pass:
        for p in passwords:
            if doc.authenticate(p):
                return doc
        doc.close()
        return None
    return doc


def _paginas_texto(out, texto: str):
    lineas = []
    for ln in texto.splitlines():
        lineas += textwrap.wrap(ln, 110) or [""]
    for k in range(0, len(lineas), 70):
        pg = out.new_page()
        pg.insert_textbox(fitz.Rect(36, 36, 559, 806), "\n".join(lineas[k:k + 70]), fontsize=8)


def _armar_pdf_unico(items, passwords: List[str]) -> Tuple[bytes, List[str]]:
    if not fitz:
        raise OcrNoDisponible("PyMuPDF no está instalado.")
    out, avisos = fitz.open(), []
    for nombre, data, kind in items:
        try:
            if kind == "pdf":
                src = _abrir_pdf(data, passwords)
                if src is None:
                    avisos.append(f"'{nombre}': PDF protegido con contraseña")
                    continue
                out.insert_pdf(src)
                src.close()
            elif kind == "txt":
                if data.strip():
                    _paginas_texto(out, data)
            else:
                img = Image.open(io.BytesIO(data))
                n = getattr(img, "n_frames", 1)
                if n > 1:
                    frames = []
                    for i in range(min(n, 10)):
                        img.seek(i)
                        frames.append(img.convert("RGB"))
                else:
                    frames = [ImageOps.exif_transpose(img).convert("RGB")]
                for fr in frames:
                    if min(fr.size) < 400:          # logos / firmas del correo
                        continue
                    fr.thumbnail((3000, 3000))
                    buf = io.BytesIO()
                    fr.save(buf, "JPEG", quality=85)
                    pg = out.new_page(width=fr.width * 72 / _OCR_DPI, height=fr.height * 72 / _OCR_DPI)
                    pg.insert_image(pg.rect, stream=buf.getvalue())
        except Exception as e:
            avisos.append(f"'{nombre}': no se pudo leer ({e})")
    pdf = out.tobytes(garbage=3, deflate=True)
    out.close()
    return pdf, avisos


# ===========================================================================
# CONTEXTO DEL CORREO (asunto + cuerpo)
# ===========================================================================
def _cedula_correo(asunto: str, cuerpo: str) -> Optional[str]:
    m = re.search(r'(?:c[eé]dula(?:\s+de\s+ciudadan[ií]a)?|\bc\.?c\.?|documento|identificaci[oó]n)\s*(?:n[°ºo.]*)?\s*[:#-]?\s*'
                  + _NUM, cuerpo or "", re.I)
    if m and 6 <= len(_dig(m.group(1))) <= 11 and _dig(m.group(1)) not in _NITS_EMPLEADOR:
        return _dig(m.group(1))
    cands = {_dig(x) for x in re.findall(r'(?<![\d.])\d{7,11}(?![\d.])', asunto or "")}
    cands -= _NITS_EMPLEADOR
    return cands.pop() if len(cands) == 1 else None


def _pares_correo(cuerpo: str):
    pares = []
    for m in re.finditer(r'Del?\s+(' + _FECHA_ANY + r')\s*[,\-–]?\s*(?:al|hasta|a)\s+(' + _FECHA_ANY + r')', cuerpo or "", re.I):
        a, b = _parse_fecha(m.group(1)), _parse_fecha(m.group(2))
        if a and b and (a, b) not in pares:
            pares.append((a, b))
    return pares


def _ref(fecha_recepcion) -> datetime:
    try:
        return datetime.strptime(fecha_recepcion, "%Y-%m-%d")
    except Exception:
        return datetime.now()


# ===========================================================================
# LECTURA DE UNA PÁGINA
# ===========================================================================
def _leer_pagina(page):
    """-> (datos|None, texto, legible)"""
    nativo = page.get_text("text") or ""
    try:
        for w in page.widgets() or []:
            if w.field_value:
                nativo += f"\n{w.field_value}\n"
    except Exception:
        pass
    if _es_ruido_de_calendario(nativo):
        nativo = ""
    cands = [nativo] if len(nativo.strip()) > 40 else []
    score_nat = _puntaje_campos(nativo) if cands else 0
    if not cands or (score_nat < 4 and page.get_images()):
        verificar_ocr()
        info: dict = {}
        ocr = _ocr_pagina_variantes(page, 1, info)
        if _RX_CERT.search(ocr[0]) and _puntaje_campos(ocr[0]) < 5:
            ocr = _ocr_pagina_variantes(page, 8, info)
        if info.get("rot"):                                   # deja la página derecha en el PDF final
            try:
                page.set_rotation((page.rotation + info["rot"]) % 360)
            except Exception:
                pass
        if not cands or _puntaje_campos(ocr[0]) > score_nat:
            cands = ocr
    if not cands:
        return None, "", False
    texto = cands[0]
    legible = len(re.findall(r'[A-Za-zÁÉÍÓÚáéíóúñÑ]{4,}', texto)) >= 15
    d = _extraer_datos_votando(cands) if len(cands) > 1 else _extraer_datos(cands[0])
    return d, texto, legible


# ===========================================================================
# PROCESO PRINCIPAL POR CORREO
# ===========================================================================
def procesar_quala_correo_bytes(archivos, asunto: str = "", cuerpo: str = "", password: str = "",
                                fecha_recepcion: str = "") -> ResultadoQuala:
    res = ResultadoQuala(archivo=asunto or "correo")
    doc = None
    try:
        nums = {_dig(x) for x in re.findall(r'(?<![\d.])\d{1,3}(?:[.,]\d{3}){2}|\d{6,11}', f"{asunto} {cuerpo}")}
        nums = {n for n in nums if 6 <= len(n) <= 11} - _NITS_EMPLEADOR
        ctx = SimpleNamespace(ref=_ref(fecha_recepcion), nums_correo=nums, asunto=asunto or "",
                              cedula_correo=_cedula_correo(asunto, cuerpo), pares_correo=_pares_correo(cuerpo))

        items, avisos = _expandir_archivos(archivos)
        if not items:
            res.error = "Sin archivos procesables. " + "; ".join(avisos)
            return res
        passwords = list(dict.fromkeys([password or "", ""] + sorted(nums)))
        pdf, av2 = _armar_pdf_unico(items, passwords)
        avisos += av2
        doc = fitz.open(stream=pdf, filetype="pdf")
        if len(doc) == 0:
            res.error = "Sin páginas legibles. " + "; ".join(avisos)
            return res

        candidatos, pend_all = [], []
        textos_cert, hay_hc, hay_cert = [], False, False
        for i, page in enumerate(doc):
            if i >= MAX_PAGINAS:
                avisos.append(f"Se procesaron solo {MAX_PAGINAS} páginas")
                break
            try:
                d, texto, legible = _leer_pagina(page)
            except OcrNoDisponible:
                raise
            except Exception as e:
                avisos.append(f"pág. {i + 1}: error leyendo ({e})")
                continue
            if d is None:
                avisos.append(f"pág. {i + 1}: ilegible")
                continue
            es_cert = bool(_RX_CERT.search(texto))
            acepta = es_cert or bool(d.pares and d.cedula_anclada and d.dias_leidos is not None)
            if acepta and d.pares and (d.cedula or d.nombre):
                regs, pend = _registros_de_datos(d, texto, ctx, i)
                candidatos += regs
                if pend:
                    pend_all.append(f"pág. {i + 1}: {'; '.join(pend)}")
                hay_cert = True
            elif es_cert:
                textos_cert.append(texto)
                hay_cert = True
            elif _RX_HC.search(texto):
                hay_hc = True
            elif not legible:
                avisos.append(f"pág. {i + 1}: ilegible (podría ser una incapacidad)")

        if not candidatos and textos_cert:                       # incapacidad repartida en varias páginas
            texto = "\n".join(textos_cert)
            d = _extraer_datos(texto)
            regs, pend = _registros_de_datos(d, texto, ctx, 0)
            candidatos += regs
            if regs:
                regs[0][0].advertencias.append("Datos tomados de varias páginas")
            elif pend:
                pend_all.append("documento completo: " + "; ".join(pend))

        items_dd = _deduplicar(candidatos)
        regs = [r for r, _ in items_dd]
        pdf_final = doc.tobytes(garbage=3, deflate=True)
        res.pdf_base64 = base64.b64encode(pdf_final).decode()
        res.avisos = avisos

        if regs:
            regs[0].advertencias.extend(avisos)
            cedulas = sorted({r.cedula for r in regs})
            if len(cedulas) > 1:                                  # varias personas: PDF por persona
                owner, ultimo = {}, None
                paginas_cert = {p: r.cedula for r in regs for p in r.paginas}
                for p in range(len(doc)):
                    ultimo = paginas_cert.get(p, ultimo)
                    owner[p] = ultimo
                primero = next((o for o in owner.values() if o), None)
                for ced in cedulas:
                    sub = fitz.open()
                    for p in range(len(doc)):
                        if (owner[p] or primero) == ced:
                            sub.insert_pdf(doc, from_page=p, to_page=p)
                    b64 = base64.b64encode(sub.tobytes(garbage=3, deflate=True)).decode()
                    sub.close()
                    for r in regs:
                        if r.cedula == ced:
                            r.pdf_base64 = b64
            res.registros, res.es_incapacidad, res.exito = regs, True, True
        else:
            motivo = "; ".join(pend_all)
            if not motivo:
                motivo = ("Solo historia clínica, falta el certificado de incapacidad" if hay_hc and not hay_cert
                          else "No se detectó una incapacidad")
            res.error = "No se reconoció bien: " + motivo
    except Exception as e:
        logger.exception("Error procesando correo")
        res.error = str(e)
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
    return res


# ===========================================================================
# BASE DE DATOS
# ===========================================================================
def _fecha_causacion(fecha_inicio: str) -> str:
    d = datetime.strptime(fecha_inicio, "%Y-%m-%d")
    return d.replace(day=calendar.monthrange(d.year, d.month)[1]).strftime("%Y-%m-%d")


def _insertar_en_bd(res: ResultadoQuala, fecha_recepcion: str) -> List[str]:
    """Inserta cada registro por separado; devuelve la lista de errores por registro."""
    errores: List[str] = []
    conn = pymssql.connect(
        server=os.getenv("DB_SERVER"), user=os.getenv("DB_USERNAME"),
        password=os.getenv("DB_PASSWORD"), database=os.getenv("DB_DATABASE"),
        login_timeout=30, autocommit=True)
    try:
        cursor = conn.cursor()
        for reg in res.registros:
            try:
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
                        (no_radicacion, NIT_QUALA, cedula, fecha_recepcion, reg.fecha_inicio, reg.fecha_fin))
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
                    """, (no_radicacion, NIT_QUALA, cedula, fecha_recepcion, reg.fecha_inicio, reg.fecha_fin,
                          reg.dias_incapacidad, reg.diagnostico or "9999", reg.origen_enfermedad or "1",
                          reg.tipo_contingencia or "1", reg.tipo_atencion or "1", reg.tramite or "1",
                          reg.observ or "", reg.txtmednumide or "", reg.txtmednom or "", reg.txtmedrm or "",
                          reg.txtmedtelcto or "", reg.txtnuminceps or "",
                          _fecha_causacion(reg.fecha_inicio), "API_QUALA"))
                    row = cursor.fetchone()
                    if row:
                        logger.info("Insertado %s en SQL. Estado: %s", cedula, row[0])
            except Exception as e:
                logger.error("Error insertando %s: %s", reg.cedula, e)
                errores.append(f"{reg.cedula}: {e}")
                reg.advertencias.append(f"Falló la BD: {e}")
    finally:
        conn.close()
    return errores


async def _procesar_y_guardar(archivos, asunto, cuerpo, password, fecha_recepcion) -> ResultadoQuala:
    try:
        datetime.strptime(fecha_recepcion, "%Y-%m-%d")
    except ValueError:
        fecha_recepcion = datetime.now().strftime("%Y-%m-%d")
    res = await run_in_threadpool(procesar_quala_correo_bytes, archivos, asunto, cuerpo, password, fecha_recepcion)
    if res.exito and res.registros:
        try:
            errores = await run_in_threadpool(_insertar_en_bd, res, fecha_recepcion)
            if errores and len(errores) == len(res.registros):
                res.exito, res.registros = False, []
                res.error = "Datos extraídos, pero falló la BD: " + "; ".join(errores)
        except Exception as e:
            logger.error("Error conectando a SQL Server: %s", e)
            res.exito, res.registros = False, []
            res.error = f"Datos extraídos, pero falló la BD: {e}"
    return res


# ===========================================================================
# ENDPOINTS
# ===========================================================================
@router.post("/procesar-quala-correo", response_model=ResultadoQuala)
async def procesar_quala_correo(
    files: List[UploadFile] = File(...),
    asunto: str = Form(""),
    cuerpo: str = Form(""),
    password: str = Form(""),
    fecha_recepcion: str = Form(""),
):
    """Un correo = N archivos -> un PDF unido -> N incapacidades."""
    archivos = [(f.filename or "adjunto", await f.read()) for f in files]
    return await _procesar_y_guardar(archivos, asunto, cuerpo, password, fecha_recepcion)


@router.post("/procesar-quala", response_model=ResultadoQuala)
async def procesar_quala(
    file: UploadFile = File(...),
    asunto: str = Form(""),
    password: str = Form(""),
    incluir_pdf: bool = Form(False),
    fecha_recepcion: str = Form(""),
):
    """Compatibilidad: un solo archivo (usa el mismo motor)."""
    contenido = await file.read()
    res = await _procesar_y_guardar([(file.filename or "adjunto", contenido)], asunto, "", password, fecha_recepcion)
    if not incluir_pdf:
        res.pdf_base64 = None
    return res