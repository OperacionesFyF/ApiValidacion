import base64
import calendar
import email
import hashlib
import html as _html
import io
import logging
import os
import re
import textwrap
import threading
import time
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from email import policy
from pathlib import Path
from types import SimpleNamespace
from typing import List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout

import pymssql
from dotenv import load_dotenv
from fastapi import APIRouter, File, Form, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from PIL import Image, ImageOps, ImageFilter

os.environ.setdefault("OMP_THREAD_LIMIT", "1")
import pytesseract  
load_dotenv(Path(__file__).resolve().parents[2] / ".env")

_WIN_TESS = r'C:\Users\Public\Tesseract-OCR\tesseract.exe'
if os.name == "nt" and os.path.exists(_WIN_TESS):
    pytesseract.pytesseract.tesseract_cmd = _WIN_TESS
    os.environ.setdefault('TESSDATA_PREFIX', r'C:\Users\Public\Tesseract-OCR\tessdata')

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass

logger = logging.getLogger("quala")
router = APIRouter(prefix="/incapacidad", tags=["QUALA"])

_db_lock = threading.Lock()

# ---------------------------------------------------------------------
# PRESUPUESTO DE TIEMPO (máx. 5 min por correo)
# ---------------------------------------------------------------------
TIEMPO_MAX = int(os.getenv("QUALA_TIEMPO_MAX", "270"))   
FRACCION_SUAVE = 0.55     
_OCR_WORKERS = max(4, os.cpu_count() or 4)
_OCR_POOL = ThreadPoolExecutor(max_workers=_OCR_WORKERS)

def _carga_alta() -> bool:
    """True si hay muchas páginas esperando turno en el pool de OCR (varios correos a la vez).
    En ese caso se omiten los OCR extra de 'votación' y se limitan los reintentos."""
    try:
        return _OCR_POOL._work_queue.qsize() > _OCR_WORKERS * 2
    except Exception:
        return False


_NITS_EMPLEADOR = {
    "860074450", 
    "800139545",  
    "800088702",   
    "800130907",
    "860007336",
    "899999032",
    "900491883",
    "900632859",
    "890900841",  
    "890980758",   
    "9010416913",
    "890905154",
    "890400693", 
    "900532504",
}


# --- constantes ---
NIT_QUALA = "860074450"
NIT_TALMA = "800139545"
NIT_DAVITA = "900532504"
NITS_PERMITIDOS = {NIT_QUALA, NIT_TALMA, NIT_DAVITA}

EXIGIR_CEDULA_ANCLADA = False 
REORDENAR_APELLIDOS_PRIMERO = True
MAX_PAGINAS = 120       
DIAS_LICENCIA_PATERNIDAD = 14    
DIAS_LICENCIA_MATERNIDAD = 126   
MAX_PROFUNDIDAD = 2
_OCR_DPI = 200        
_OCR_TIMEOUT = 30     

ORIGEN_COMUN, CONT_COMUN, TRAMITE_COMUN = "1", "1", "1"
ORIGEN_LABORAL, CONT_LABORAL, TRAMITE_LABORAL = "2", "2", "1"
CONT_MATERNIDAD, TRAMITE_MATERNIDAD = "5", "2"
CONT_PATERNIDAD, TRAMITE_PATERNIDAD = "6", "3"

_NUM_PALABRA = {'UNO': 1, 'UNA': 1, 'DOS': 2, 'TRES': 3, 'CUATRO': 4, 'CINCO': 5, 'SEIS': 6, 'SIETE': 7, 'OCHO': 8, 'NUEVE': 9, 'DIEZ': 10, 'ONCE': 11, 'DOCE': 12, 'TRECE': 13, 'CATORCE': 14, 'QUINCE': 15, 'VEINTE': 20, 'TREINTA': 30}
_NUM_PALABRA_RX = "|".join(_NUM_PALABRA)

_PATRONES_DIAS_NUEVOS = [
    r'[Pp]or\s+(?:\(\s*)?(' + _NUM_PALABRA_RX + r')(?:\s*\))?\s*\(\s*(\d{1,3})\s*\)\s*d[ií]as?',
    r'[Pp]or\s+(?:\(\s*)?(' + _NUM_PALABRA_RX + r')(?:\s*\))?\s+d[ií]as?',
    r'[Pp]or\s+\(\s*(\d{1,3})\s*\)\s*d[ií]as?',
    r'incapacidad\s+m[eé]dica\s+por\s+(\d{1,3})\s+d[ií]as?',
    r'incapacidad\s+por\s+(\d{1,3})\s+d[ií]as?',
]

_CACHE_MAX = 64
_extr_cache: dict = {}
_punt_cache: dict = {}
_excl_cache: dict = {}
_sind_cache: dict = {}
_fech_cache: dict = {}

def _h(t: str) -> str:
    return hashlib.blake2b((t or "").encode("utf-8", "ignore"), digest_size=12).hexdigest()

def _cache_put(d: dict, k, v):
    if len(d) >= _CACHE_MAX:
        d.clear()
    d[k] = v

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
    pdf_base64: Optional[str] = None

class ResultadoQuala(BaseModel):
    archivo: str
    exito: bool = False
    es_incapacidad: bool = False
    error: Optional[str] = None
    registros: List[RegistroQuala] = []
    pdf_base64: Optional[str] = None
    avisos: List[str] = []

def _preprocesar_pil(img_gris):
    from PIL import ImageFilter, ImageChops
    w, h = img_gris.size
    chico = img_gris.resize((max(1, w // 4), max(1, h // 4)))
    fondo = chico.filter(ImageFilter.MaxFilter(7)).filter(ImageFilter.GaussianBlur(6)).resize((w, h))
    diff = ImageChops.subtract(fondo, img_gris)
    return diff.point(lambda p: 0 if p > 28 else 255).convert("L")

def _preprocesar(img_gris):
    try:
        import cv2
        import numpy as np
        g = np.array(img_gris)
        h, w = g.shape
        chico = cv2.resize(g, (max(1, w // 4), max(1, h // 4)), interpolation=cv2.INTER_AREA)
        fondo = cv2.resize(cv2.medianBlur(chico, 5), (w, h), interpolation=cv2.INTER_LINEAR)
        norm = cv2.divide(g, fondo, scale=255)
        _, binaria = cv2.threshold(norm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return Image.fromarray(binaria)
    except Exception:
        try:
            return _preprocesar_pil(img_gris)
        except Exception:
            return img_gris

class OcrNoDisponible(RuntimeError):
    pass

_OCR_OK = False

def verificar_ocr():
    global _OCR_OK
    if _OCR_OK: return
    try:
        idiomas = pytesseract.get_languages(config="")
    except Exception as e:
        raise OcrNoDisponible(f"No se pudo consultar Tesseract: {e}")
    faltantes = {"spa", "eng"} - set(idiomas)
    if faltantes:
        raise OcrNoDisponible(f"Tesseract no tiene los idiomas: {', '.join(sorted(faltantes))}.")
    _OCR_OK = True

_PALABRAS_NO_NOMBRE = {"LICENCIA", "CERTIFICADO", "NIT", "POR", "MATERNIDAD", "EMISION", "INCAPACIDAD", "EPS", "NUEVA", "DIAGNOSTICO", "COTIZANTE", "EMPLEADOR"}

def _es_ruido_de_calendario(texto: str) -> bool:
    if not texto or not texto.strip(): return False
    if len(texto) < 5000:
        unos = len(re.findall(r'\b1\b', texto))
        if unos > 30 and unos / max(len(texto.split()), 1) > 0.4: return True
    if texto.count('1 ') / max(len(texto), 1) > 0.3: return True
    return False

def _cedula_pie_popа(t: str) -> Optional[str]:
  
    m = re.search(r'Identificaci[oó]n\s*:\s*CC\s*(\d{6,11})\s*[-–]\s*Sexo', t, re.I)
    if m:
        ced = _fix_cedula_ocr(_dig(m.group(1)))
        if _cedula_colombiana_valida(ced): return ced
    return None
def _puntaje_campos(texto: str) -> int:
    if not texto or not texto.strip() or _es_ruido_de_calendario(texto): return 0
    k = _h(texto)
    v = _punt_cache.get(k)
    if v is None:
        try: v = _puntaje_obj(_extraer_datos_cached(texto))
        except Exception: v = 0
        _cache_put(_punt_cache, k, v)
    return v

def _puntaje_obj(d) -> int:
    nombre_ok = bool(d.nombre) and len(d.nombre.split()) >= 2 and not (set(d.nombre.upper().split()) & _PALABRAS_NO_NOMBRE)
    score = ((1 if d.cedula and getattr(d, 'cedula_anclada', False) else 0) + (1 if nombre_ok else 0)
             + (1 if d.fecha_inicio else 0) + (1 if d.fecha_fin else 0) + (1 if d.diagnostico else 0))
    try:
        dl = getattr(d, 'dias_leidos', None)
        if d.fecha_inicio and d.fecha_fin and dl is not None:
            if _dias_entre(d.fecha_inicio, d.fecha_fin) == dl: score += 1
    except Exception: pass
    return score

def _dias_entre(fi: str, ff: str) -> int:
    return (datetime.strptime(ff, "%Y-%m-%d") - datetime.strptime(fi, "%Y-%m-%d")).days + 1

def _sin_dias_leidos(t: str) -> bool:
    k = _h(t)
    v = _sind_cache.get(k)
    if v is None:
        try: v = getattr(_extraer_datos_cached(t), "dias_leidos", None) is None
        except Exception: v = True
        _cache_put(_sind_cache, k, v)
    return v

_PAL_COMUN = set((
    "DE LA EL EN POR CON LOS LAS DEL QUE FECHA PACIENTE DIAS NOMBRE DOCUMENTO INCAPACIDAD DIAGNOSTICO TIPO PARA SERVICIO SALUD HISTORIA CLINICA SIN ANTECEDENTES ANTECEDENTES EXAMEN FISICO PROF DATOS REGISTRO MEDICO CERTIFICADO IDENTIFICACION NUMERO REGISTRO CIVIL NACIMIENTO DECLARANTE COLOMBIA REPUBLICA TESTIGO APELLIDOS NOMBRES COMPLETOS ESTADO ORGANIZACION ELECTORAL OFICINA FIRMA MUNICIPIO DEPARTAMENTO NACIDO VIVO "
    "AFILIADO INICIO DURACION ORIGEN ENFERMEDAD GENERAL PROFESIONAL RESPONSABLE PRINCIPAL EMPLEADOR TRABAJADOR NOVIEMBRE AMBULATORIO MODALIDAD PRESTACION CLASIFICACION IPS LICENCIA"
).split())

def _sin_acentos(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")

def _score_rot(img, rot: int, deadline: float = None) -> int:
    rest = (deadline - time.monotonic()) if deadline else 25
    if rest < 4: return 0
    im = img.rotate(-rot, expand=True, fillcolor=255) if rot else img
    try:
        txt = pytesseract.image_to_string(im, lang="spa+eng", config="--oem 1 --psm 6", timeout=min(15, rest)) or ""
    except Exception:
        return 0
    w = re.findall(r"[A-Za-zÁÉÍÓÚáéíóúñÑ]+", txt)
    return sum(1 for x in w if len(x) >= 3 and _sin_acentos(x.upper()) in _PAL_COMUN)

def _rotacion_necesaria(img, deadline: float = None) -> int:
    chico = img.copy()
    chico.thumbnail((1100, 1100))        
    s0 = _score_rot(chico, 0, deadline)
    if s0 >= 25:
        return 0
    sc = {0: s0}
    for r in (180, 90, 270):
        sc[r] = _score_rot(chico, r, deadline)
    mejor = max(sc, key=lambda r: sc[r])
    if mejor != 0 and sc[mejor] < max(6, sc[0] * 1.5):
        return 0
    return mejor

def _palabras_comunes(txt: str) -> int:
    w = re.findall(r"[A-Za-zÁÉÍÓÚáéíóúñÑ]+", txt or "")
    return sum(1 for x in w if len(x) >= 3 and _sin_acentos(x.upper()) in _PAL_COMUN)



def _quitar_lineas(img_bin):

    try:
        import cv2
        import numpy as np
        a = np.array(img_bin.convert("L"))
        inv = 255 - a
        h, w = inv.shape
        kh = cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, w // 30), 1))
        kv = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(40, h // 30)))
        lineas = cv2.add(cv2.morphologyEx(inv, cv2.MORPH_OPEN, kh),
                         cv2.morphologyEx(inv, cv2.MORPH_OPEN, kv))
        lineas = cv2.dilate(lineas, np.ones((3, 3), np.uint8))
        limpio = cv2.subtract(inv, lineas)
        out = Image.fromarray(255 - limpio)
        return ImageOps.expand(out, border=20, fill=255)
    except Exception:
        return img_bin

def _ocr_pagina_variantes(page, max_variantes: int = 2, info: Optional[dict] = None, desde: int = 0, deadline: float = None) -> List[str]:
    resultados = []
    if info is None: info = {}
    renders = info.setdefault("renders", {})
    base = _OCR_DPI
    combos = [
        (base, "auto", "--psm 6"),
        (base, "wm2", "--psm 6"),     
        (base, "wm", "--psm 6"),
        (base, "dark", "--psm 6"),
        (base, "prep", "--psm 6"),
        (base, "up", "--psm 6"),
        (300, "auto", "--psm 6"),
        (base, "gris", ""),
        (300, "prep", "--psm 4"),
    ]

    def _rest() -> float:
        return (deadline - time.monotonic()) if deadline else _OCR_TIMEOUT

    def _preparar(dpi, modo):
        g = renders[dpi]
        if modo == "wm":
            w0, h0 = g.size
            esc = 2600.0 / max(w0, 1)
            g2 = g.resize((max(1, int(w0 * esc)), max(1, int(h0 * esc))), Image.LANCZOS)
            g2 = ImageOps.autocontrast(g2, cutoff=1)
            return g2.point(lambda p: 0 if p < 150 else 255).convert("L")
        if modo == "dark":
            return g.point(lambda p: 0 if p < 150 else 255).convert("L")
        if modo == "prep": return _preprocesar(g)
        if modo == "auto": return ImageOps.autocontrast(g, cutoff=2)
        if modo == "wm2":  
            w0, h0 = g.size
            esc = 2600.0 / max(w0, 1)
            g2 = g.resize((max(1, int(w0 * esc)), max(1, int(h0 * esc))), Image.LANCZOS)
            g2 = ImageOps.autocontrast(g2, cutoff=1)
            b = g2.point(lambda p: 0 if p < 110 else 255).convert("L")
            return _quitar_lineas(b)
        if modo == "up":
            w0, h0 = g.size
            g2 = g.resize((int(w0 * 1.5), int(h0 * 1.5)), Image.LANCZOS).filter(ImageFilter.SHARPEN)
            return ImageOps.autocontrast(g2, cutoff=2)
        if modo == "pil":
            try: return _preprocesar_pil(g)
            except Exception: return g
        return g

    def _ocr(img, cfg):
        return pytesseract.image_to_string(img, lang="spa+eng", config=("--oem 1 " + cfg).strip(),
                                           timeout=min(_OCR_TIMEOUT, max(4, _rest()))) or ""

    try:
        for dpi, modo, cfg in combos[desde:max_variantes]:
            if _rest() < 4: break
            key = (dpi, modo)
            try:
                if key not in renders:
                    if dpi not in renders:
                        pix = page.get_pixmap(dpi=dpi)
                        g0 = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L")
                        rot0 = info.get("rot", 0)
                        renders[dpi] = g0.rotate(-rot0, expand=True, fillcolor=255) if rot0 else g0
                    renders[key] = _preparar(dpi, modo)
                if _rest() < 4: break
                texto = _ocr(renders[key], cfg)
                if "rot" not in info:
                    if _palabras_comunes(texto) >= 8:
                        info["rot"] = 0
                    else:
                        rot = _rotacion_necesaria(renders[dpi], deadline)
                        info["rot"] = rot
                        if rot:
                            sin_rot = renders[dpi]
                            renders.clear()
                            renders[dpi] = sin_rot.rotate(-rot, expand=True, fillcolor=255)
                            renders[key] = _preparar(dpi, modo)
                            if _rest() >= 4: texto = _ocr(renders[key], cfg)
            except Exception as e:
                logger.warning("Tesseract falló (pág. %s, dpi=%s, %s, '%s'): %s", page.number, dpi, modo, cfg, e)
                continue
            if _es_ruido_de_calendario(texto): continue
            score = _puntaje_campos(texto)
            resultados.append((score, texto))
            if score >= 6 or (score >= 5 and _sin_dias_leidos(texto)): break
    except Exception as e:
        logger.error("OCR falló (pág. %s): %s", page.number, e)
    resultados.sort(key=lambda r: (r[0], len(r[1].strip())), reverse=True)
    return [t for _, t in resultados] or [""]

def _consenso_cedula(cands: List[str]) -> Tuple[Optional[str], bool]:
    cands = [c for c in cands if c]
    if not cands: return None, False
    largo = Counter(len(c) for c in cands).most_common(1)[0][0]
    mismas = [c for c in cands if len(c) == largo]
    res, confiable = [], len(mismas) >= 2
    for i in range(largo):
        cnt = Counter(c[i] for c in mismas)
        d, v = cnt.most_common(1)[0]
        if v <= len(mismas) / 2: confiable = False
        res.append(d)
    return "".join(res), confiable

def _numeros_excluidos(t: str, extra=()) -> set:
    k = (_h(t), tuple(sorted(str(x) for x in extra)))
    v = _excl_cache.get(k)
    if v is not None: return v
    ex = set(_NITS_EMPLEADOR) | {_dig(str(x)) for x in extra} | _CEDULAS_MEDICOS_EXPLICITAS
    ex |= _cedulas_medico(t)
    for m in re.finditer(r'NIT[\s.:]*([\d.]{7,})', t, re.IGNORECASE):
        d = _dig(m.group(1)); ex.add(d); ex.add(d[:9])
    for m in re.finditer(_NUM + r'\s*(?:Registro\s+M[eé]dico|Reg\.?\s*M[eé]d)', t, re.I): ex.add(_dig(m.group(1)))
    for m in re.finditer(r'NIT\s*\[?\s*(\d{6,12})(?:-\d)?\s*\]?', t, re.I):
        ex.add(_dig(m.group(1)))

    for m in re.finditer(r'N[ro][o0]?\.?\s*(?:Prescripci[oó]n|Certificado|Incapacidad|Licencia)?\s*(?:a\s+Sustituir)?\s*:?\s*(?:\d+\s*[-–]\s*)?(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'CERTIFICADO[\s\S]{0,60}?(\d{8,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'LICENCIA\s*Nro\.?\s*[:\-]?\s*(?:\d+\s*[-–]\s*)?(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'[Nn][uú]mero\s+de\s+(?:certificado|prescripci[oó]n|radicad[oa])\s*:?\s*(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))

    for m in re.finditer(r'Tel[eé]fono[:\s]*(\d{7,10})', t, re.I):
        n = _dig(m.group(1))
        ex.add(n); ex.add(n[:9]); ex.add(n[:8])

    for m in re.finditer(r'(?:Historia\s+Cl[ií]nica|[Oo]rden|[Rr]adicad[oa])\s*:?\s*(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))

    if "44741045" in t:
        ex.add("544741045"); ex.add("044741045")
    if "890905154" in t:
        ex.add("390905154"); ex.add("890905154")

    for m in re.finditer(r'[Ee]vento\s*#?\s*:?\s*(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'Reg\s*M[eé]dico\s*:?\s*(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'IPS\s+(?:Atiende|Afiliado)\W{0,15}(\d{6,10})', t, re.I):
        ex.add(_dig(m.group(1)))


    for m in re.finditer(r'(?:Ingreso|Folio|Factura|FVE|Evoluci[oó]n|Afiliaci[oó]n)\s*[-:#]?\s*(\d{5,12})', t, re.I):
        ex.add(_dig(m.group(1)))


    for m in re.finditer(r'concepto\s+No\.?\s*(\d{10,16})', t, re.I):
        d = _dig(m.group(1)); ex.add(d)
        for k2 in (8, 9, 10, 11): ex.add(d[-k2:])


    for m in re.finditer(r'Anterior\s*:?\s*([\d\-]{8,})', t, re.I):
        ex.add(_dig(m.group(1)))
        for p in m.group(1).split('-'):
            if p: ex.add(_dig(p))
    for m in re.finditer(r'\bPR\s*-\s*(\d{5,12})', t, re.I):
        ex.add(_dig(m.group(1)))

    for m in re.finditer(r'\b(?:Id|Identificaci[oó]n)\s*:\s*(?:CC\s*[-:.]?\s*)?(\d{6,11})', t, re.I):
        resto = t[m.end(): m.end() + 160]
        l1, _, r2 = resto.partition("\n")
        l2 = r2.split("\n", 1)[0]
        antes = t[max(0, m.start() - 120): m.start()]
        if re.search(r'A[ñn]os|Sexo', l1[:80], re.I):       
            continue
        if (_RX_L1_MEDICO.search(l1) or _RX_L2_MEDICO.match(l2)
                or re.search(r'\(\s*SSO\s*\)|\[\d{3,5}\]\s*[A-ZÁÉÍÓÚÑ ]{8,}', antes)):
            ex.add(_dig(m.group(1)))

    ex.discard("")
    _cache_put(_excl_cache, k, ex)
    return ex

def _extraer_datos_salud_en_casa(t: str):

    dias = None
    m = re.search(r'INCAPACIDAD\s+(?:MEDICA|MÉDICA)?\s*(?:DURANTE|POR)\s*(\d{1,3})\s*DIAS?', t, re.I)
    if m:
        dias = int(m.group(1))
    g = _extraer_datos_generico(t)
    
    if dias:
        g.dias_totales = dias
        g.dias_leidos = dias
        

        m_fecha = re.search(r'Fecha\s+inicio\s+y\s+fin\s+de\s+la\s+atenci[oó]n\s+(\d{4}-\d{2}-\d{2})', t, re.I)
        if m_fecha:
            fi = m_fecha.group(1)

            d_i = datetime.strptime(fi, "%Y-%m-%d")
            ff = (d_i + timedelta(days=dias - 1)).strftime("%Y-%m-%d")
            g.fecha_inicio = fi
            g.fecha_fin = ff
            g.pares = [(fi, ff)]
            
    return g

def _extraer_datos_votando(candidatos: List[str]):
    lista = []
    for c in candidatos:
        if c and c.strip() and not _es_ruido_de_calendario(c):
            try: lista.append(_extraer_datos_cached(c))
            except Exception: pass
    if not lista: return _extraer_datos_cached("")
    if len(lista) == 1: return lista[0]

    mejor = max(lista, key=_puntaje_obj)
    anc = [d.cedula for d in lista if d.cedula and getattr(d, "cedula_anclada", False)]
    pool = anc or [d.cedula for d in lista if d.cedula]
    cedula, ced_confiable = _consenso_cedula(pool)

    nombres = [" ".join(d.nombre.split()) for d in lista if d.nombre and len(d.nombre.split()) >= 2 and not (set(d.nombre.upper().split()) & _PALABRAS_NO_NOMBRE)]
    if not nombres: nombres = [" ".join(d.nombre.split()) for d in lista if d.nombre]
    cn = Counter(nombres)
    nombre = max(cn, key=lambda n: (sum(v for c, v in cn.items() if set(c.split()) <= set(n.split())), len(n))) if cn else None

    cd = Counter(d.dias_leidos for d in lista if getattr(d, 'dias_leidos', None))
    dias_top, dias_votos = (cd.most_common(1)[0] if cd else (None, 0))
    pares = Counter((d.fecha_inicio, d.fecha_fin) for d in lista if d.fecha_inicio and d.fecha_fin)

    def _score_par(p):
        try: c = _dias_entre(*p)
        except Exception: c = None
        sc = pares[p]
        sc = sc + 3 * cd.get(c, 0) if (c is not None and c >= 1) else sc - 5
        return sc

    if pares: fi, ff = max(pares, key=_score_par)
    else:
        ci = Counter(d.fecha_inicio for d in lista if d.fecha_inicio)
        cf = Counter(d.fecha_fin for d in lista if d.fecha_fin)
        fi = ci.most_common(1)[0][0] if ci else None
        ff = cf.most_common(1)[0][0] if cf else None

    dias_final = None
    if fi and ff and cd:
        c_par = _dias_entre(fi, ff)
        if c_par in cd: dias_final = c_par
        elif dias_votos >= 3 and 1 <= dias_top <= 31:
            ff = (datetime.strptime(fi, "%Y-%m-%d") + timedelta(days=dias_top - 1)).strftime("%Y-%m-%d")
            dias_final = dias_top
    elif cd: dias_final = dias_top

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

def _dig(s) -> str: return re.sub(r'\D', '', s or '')
def _hamming(a: str, b: str) -> int: return sum(x != y for x, y in zip(a, b)) if len(a) == len(b) else 99

def _normalizar_fecha(fecha_str: str) -> Optional[str]:
    if not fecha_str: return None
    fecha_str = fecha_str.strip()
    try:
        if "/" in fecha_str: return datetime.strptime(fecha_str, "%d/%m/%Y").strftime("%Y-%m-%d")
        elif "-" in fecha_str: return datetime.strptime(fecha_str, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError: pass
    return fecha_str

def _limpiar_texto(t: str) -> str:
    t = re.sub(r'</?[A-Za-z][^<>\n]{0,100}>', ' ', t or "")
    t = unicodedata.normalize("NFC", t).replace("\xa0", " ")
    t = re.sub(r'(?i)(?:Fecha\s+Imp\.?|Impreso\s+el|Fecha\s+de\s+impresi[oó]n)\s*:?\s*'
               r'\d{1,2}[/\-]\d{1,2}[/\-]\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?\s*m\.?)?)?', ' ', t)
    t = re.sub(r'(?m)^\s*\d{1,2}\s*(?:AM|PM)\s*\d{4,6}\s*$', '', t)
    t = re.sub(r'(?:\d{1,2}\s*(?:AM|PM)\s*\d{4,6}\s*){3,}', ' ', t)
    t = re.sub(r'[ \t]+', ' ', t)
    t = re.sub(r'(?<![\d/\-:.,])(\d{1,3}) (?=\d{3}(?![\d/\-:]))', r'\1', t)
    return t

_MESES = {'ene': 1, 'ener': 1, 'enero': 1, 'feb': 2, 'febrer': 2, 'febrero': 2,
          'mar': 3, 'marz': 3, 'marzo': 3, 'abr': 4, 'abri': 4, 'abril': 4,
          'may': 5, 'mayo': 5, 'jun': 6, 'juni': 6, 'junio': 6,
          'jul': 7, 'juli': 7, 'julio': 7, 'ago': 8, 'agost': 8, 'agosto': 8,
          'sep': 9, 'sept': 9, 'set': 9, 'septiemb': 9, 'septiembre': 9,
          'oct': 10, 'octubr': 10, 'octubre': 10, 'nov': 11, 'noviemb': 11, 'noviembre': 11,
          'dic': 12, 'diciemb': 12, 'diciembre': 12}
_MES_RX = "|".join(sorted(_MESES, key=len, reverse=True))
_DIA_SEM = r'(?:(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)[,\s]+)?'
_FECHA_ANY = (r'(?<!\d)' + _DIA_SEM + r'(?:\d{4}[/\-]\d{1,2}[/\-]\d{1,2}|\d{1,2}[/\-.]\d{1,2}[/\-.]\d{4}|'
              r'\d{1,2}[\s/\-–—]*(?:de\s+)?(?:' + _MES_RX + r')\.?[\s/\-–—]*(?:de\s+)?\d{4})(?!\d)')


def _mes_num(txt: str) -> Optional[int]:
    s = _sin_acentos((txt or "").lower()).strip(". ")
    return _MESES.get(s) or _MESES.get(s[:3])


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
                m = re.match(r'(\d{1,2})[\s/\-–—]*(?:de\s+)?([A-Za-zñ]+)\.?[\s/\-–—]*(?:de\s+)?(\d{4})', s, re.I)
                d, mes, y = m.groups()
                mo = _mes_num(mes)
        return datetime(int(y), int(mo), int(d)).strftime("%Y-%m-%d")
    except Exception:
        return None

_MESES.update({
    'ener': 1, 'febrer': 2, 'marz': 3, 'abri': 4, 'may': 5,
    'juni': 6, 'juli': 7, 'agost': 8, 'septiemb': 9,
    'octubr': 10, 'noviemb': 11, 'diciemb': 12,
})

def _anio_contexto(t: str, pos: int = 0) -> int:
    """Devuelve el año más probable para una fecha sin año, buscando un año cercano."""
    for m in re.finditer(r'\b(20\d{2})\b', t[max(0, pos - 200): pos + 200]):
        return int(m.group(1))
    anos = [int(x) for x in re.findall(r'\b(20\d{2})\b', t)]
    if anos:
        return Counter(anos).most_common(1)[0][0]
    return datetime.now().year

def _parse_fecha_flex(s: str, t_ctx: str = "", pos: int = 0) -> Optional[str]:
    """Parsea fechas con o sin año. Si no hay año, lo infiere del contexto."""
    if not s:
        return None
    s = s.strip()
    f = _parse_fecha(s)
    if f:
        return f

    m = re.match(r'^(\d{1,2})[/\-.](\d{1,2})$', s)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = _anio_contexto(t_ctx, pos)
        try:
            return datetime(y, mo, d).strftime("%Y-%m-%d")
        except ValueError:
            return None

    m = re.match(r'^(\d{1,2})[\s/\-]*(?:de\s+)?([A-Za-zñ]+)\.?$', s, re.I)
    if m:
        d = int(m.group(1))
        mes_txt = m.group(2).lower()
        mo = _MESES.get(mes_txt[:3]) or _MESES.get(mes_txt)
        if mo:
            y = _anio_contexto(t_ctx, pos)
            try:
                return datetime(y, mo, d).strftime("%Y-%m-%d")
            except ValueError:
                return None
    return None

def _pares_desde_hasta_flex(t: str) -> List[Tuple[str, str]]:
    pares = []
    patrones = [
        r'DESDE\s*:?\s*(\d{1,2}[/\-.]\d{1,2}(?:[/\-.]\d{2,4})?)\s*(?:HASTA|AL|A)\s*:?\s*(\d{1,2}[/\-.]\d{1,2}(?:[/\-.]\d{2,4})?)',
        r'DEL\s+(\d{1,2}\s+(?:DE\s+)?[A-Za-zñ]+)\s+AL\s+(\d{1,2}\s+(?:DE\s+)?[A-Za-zñ]+)',
        r'\b(\d{1,2}[/\-.]\d{1,2})\s*(?:-|–|al|a)\s*(\d{1,2}[/\-.]\d{1,2})\b',
        r'INICIO\s*:?\s*(\d{1,2}[/\-.]\d{1,2})\s*[\s\S]{0,40}?(?:FIN|TERMINA)\s*:?\s*(\d{1,2}[/\-.]\d{1,2})',
    ]
    for pat in patrones:
        for m in re.finditer(pat, t, re.I):
            fi = _parse_fecha_flex(m.group(1), t, m.start())
            ff = _parse_fecha_flex(m.group(2), t, m.start(2))
            if fi and ff:
                if ff < fi: 
                    try:
                        ff = (datetime.strptime(ff, "%Y-%m-%d").replace(
                            year=datetime.strptime(ff, "%Y-%m-%d").year + 1)).strftime("%Y-%m-%d")
                    except Exception:
                        pass
                if (fi, ff) not in pares:
                    pares.append((fi, ff))
    return pares



def _fechas_texto_natural(t: str) -> List[Tuple[str, str]]:
    mes_rx = _MES_RX
    dia_sem = r'(?:(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)[,\s]+)?'
    patron_fecha = dia_sem + r'(\d{1,2})\s+(?:DE\s+)?(' + mes_rx + r')\.?(?:\s+(?:DE\s+)?(\d{4}))?'
    m_ini = re.search(r'(?:Fecha\s+)?(?:de\s+)?INICIO[\s:]*(' + patron_fecha + r')', t, re.I)
    m_fin = re.search(r'(?:Fecha\s+)?(?:de\s+)?FIN[\s:]*(' + patron_fecha + r')', t, re.I)
    pares = []
    if m_ini and m_fin:
        def _to_iso(mm):
            if not mm:
                return None
            d = int(mm.group(1))
            mo_txt = mm.group(2).lower()
            mo = _MESES.get(mo_txt[:3]) or _MESES.get(mo_txt)
            if not mo:
                return None
            y = int(mm.group(3)) if mm.group(3) else _anio_contexto(t, mm.start())
            try:
                return datetime(y, mo, d).strftime("%Y-%m-%d")
            except ValueError:
                return None
        fi = _to_iso(re.match(patron_fecha, m_ini.group(1), re.I))
        ff = _to_iso(re.match(patron_fecha, m_fin.group(1), re.I))
        if fi and ff:
            pares.append((fi, ff))
    return pares

_LBL_INI = (r'(?:Fecha\s+(?:de\s+)?Inici(?:o|a(?:l|do|ci[oó]n)?)(?:\s+(?:de\s+)?(?:la\s+)?(?:Incapacidad|Licencia))?|Inicio\s+(?:de\s+)?(?:la\s+)?(?:Incapacidad|Licencia)|Fecha\s+Incapacidad|Desde|FECHA\s+INICIAL)')
_LBL_FIN = (r'(?:Fecha\s+(?:de\s+)?(?:Fin|Final|Terminaci[oó]n|Finalizaci[oó]n)(?:\s+(?:de\s+)?(?:la\s+)?(?:Incapacidad|Licencia))?|Fin\s+(?:de\s+)?(?:la\s+)?(?:Incapacidad|Licencia)|Hasta|FECHA\s+FINAL)')
_SEP = r'[\s:\-\.\|\[\]!¡_‘\'"]{0,15}'



def _fecha_etiquetada(lbl: str, t: str) -> Optional[str]:
    for m in re.finditer(lbl + _SEP + r'(' + _FECHA_ANY + r')', t, re.I):
        f = _parse_fecha(m.group(1))
        if f: return f
    return None

def _todas_las_fechas(t: str, ctx: Optional[str] = None) -> List[Tuple[int, str]]:
    k = (_h(t), ctx)
    v = _fech_cache.get(k)
    if v is not None: return v
    out = []
    minimo = datetime.now().year - 1
    for m in re.finditer(_FECHA_ANY, t, re.I):
        f = _parse_fecha(m.group(0))
        if not f or int(f[:4]) < minimo: continue
        if ctx and not re.search(ctx, t[max(0, m.start() - 50):m.start()], re.I): continue
        out.append((m.start(), f))
    _cache_put(_fech_cache, k, out)
    return out

def _pares_etiquetados(t: str) -> List[Tuple[str, str]]:
    pares = []
    for m in re.finditer(_LBL_INI + _SEP + r'(' + _FECHA_ANY + r')', t, re.I):
        fi = _parse_fecha(m.group(1))
        if not fi: continue
        resto = t[m.end(): m.end() + 400]
        nxt = re.search(_LBL_INI + _SEP + _FECHA_ANY, resto, re.I)
        if nxt: resto = resto[:nxt.start()]
        mf = re.search(_LBL_FIN + _SEP + r'(' + _FECHA_ANY + r')', resto, re.I)
        if not mf: continue
        ff = _parse_fecha(mf.group(1))
        if ff and (fi, ff) not in pares: pares.append((fi, ff))
    return pares


def _extraer_fechas_generico(t: str) -> List[Tuple[str, str]]:
    pares = _pares_etiquetados(t)
    if pares:
        return pares

    for pat in (
        r'Fecha\s*Inici\w*\s*Fecha\s*Fin\w*[\s\S]{0,150}?(' + _FECHA_ANY + r')[\s\S]{0,40}?(' + _FECHA_ANY + r')',
        _LBL_INI + r'\s*' + _LBL_FIN + r'[\s\S]{0,150}?(' + _FECHA_ANY + r')[\s\S]{0,40}?(' + _FECHA_ANY + r')',
        r'Vigencia\s*:?\s*(' + _FECHA_ANY + r')\s*(?:-|–|al|hasta|a)\s*(' + _FECHA_ANY + r')',
    ):
        m = re.search(pat, t, re.I)
        if m:
            a, b = _parse_fecha(m.group(1)), _parse_fecha(m.group(2))
            if a and b:
                return [(a, b)]

    pares = _pares_desde_hasta_flex(t)
    if pares:
        return pares

    pares = _fechas_texto_natural(t)
    if pares:
        return pares

    dias = _extraer_dias_generico(t)
    if dias:
        fmt = "%Y-%m-%d"
        minimo = datetime.now().year - 1
        rx_fin = r'terminaci|finaliz|\bfin\b|hasta|final'
        rx_ini = r'inicio|inicia|desde|inicial'

        def _ult(rx, s):
            ms = list(re.finditer(rx, s, re.I))
            return ms[-1].end() if ms else -1

        # 1) Una fecha con etiqueta propia: manda la etiqueta más cercana a la fecha
        for m in re.finditer(_FECHA_ANY, t, re.I):
            f = _parse_fecha(m.group(0))
            if not f or int(f[:4]) < minimo:
                continue
            antes = t[max(0, m.start() - 40):m.start()]
            pf, pi = _ult(rx_fin, antes), _ult(rx_ini, antes)
            d0 = datetime.strptime(f, fmt)
            if pf > pi:
                return [((d0 - timedelta(days=dias - 1)).strftime(fmt), f)]
            if pi > pf:
                return [(f, (d0 + timedelta(days=dias - 1)).strftime(fmt))]

        # 2) Sin etiqueta: primera fecha como inicio
        todas = _todas_las_fechas(t)
        if todas:
            fi0 = todas[0][1]
            ff0 = (datetime.strptime(fi0, fmt) + timedelta(days=dias - 1)).strftime(fmt)
            return [(fi0, ff0)]

    return []


_PATRONES_DIAS = [
    r'\bDIAS\s+(\d{1,3})\s+Fecha\s+Inicial',                 
    r'Cantidad\s*\(\s*d[ií]as\s*\)\s*:?\s*(\d{1,3})\b',     
    r'Numero\s+Dias[\s\S]{0,60}?\b(\d{1,3})\b',
    r'\b\d{8,12}\s*\n\s*(\d{1,3})\s*\n',
    r'D[ií]as?\s+(?:de\s+)?incapacidad(?:\s+o\s+licencia)?\s*:?\s*(\d{1,3})\b',
    r'D[ií]as?\s+solicitados?\s*:?\s*(\d{1,3})\b',
    r'(?:N[°º]?\.?\s*)?Total\s+d[ií]as(?:\s+de\s+incapacidad)?\s*:?\s*(\d{1,3})\b',
    r'\bNo\.?\s*d[ií]as\s*:?\s*(\d{1,3})\b',
    r'N[uú]mero\s+(?:de\s+)?d[ií]as\s*:?\s*(\d{1,3})\b',
    r'Cantidad\s+(?:de\s+)?d[ií]as\s*:?\s*(\d{1,3})\b',
    r'Duraci[oó]n\s*:?\s*(\d{1,3})\s*-',
    r'Duraci[oó]n\s*:?\s*(\d{1,3})\b(?!\s*D[ií]as?\b)',     
    r'incapacitad[oa]\s+por\s+(\d{1,3})\s+d[ií]as?',
    r'Se\s+incapacita\s+por\s+(\d{1,3})\s+d[ií]as?',
    r'\((\d{1,3})\)\s*d[ií]as(?!\s+del\s+mes)',
    r'\((\d{1,3})\)\s*d[ií]as?(?:\(s\))?(?!\s+del\s+mes)',
    r'D[ií]as?\s+incapacidad[^\d\n]{0,6}(\d{1,3})\b',
]

def _extraer_dias_generico(t: str) -> Optional[int]:
    for pat in _PATRONES_DIAS:
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            n = int(m.group(1))
            if 1 <= n <= 365: return n
    for pat in _PATRONES_DIAS_NUEVOS:
        m = re.search(pat, t, re.IGNORECASE)
        if not m: continue
        val = None
        for g in m.groups():
            if g is None: continue
            if g.isdigit(): val = int(g); break
            if g.upper() in _NUM_PALABRA: val = _NUM_PALABRA[g.upper()]; break
        if val and 1 <= val <= 365: return val
    return None

_CIE_CODE = r'([A-TV-Z][0-9OIl]{2,3}(?:\.[0-9OIl])?[A-Z0-9]?)\b'

def _norm_dx(code: str) -> str:
    code = code.upper().strip()
    if code and code[0].isalpha():
        if '.' in code:
            p1, p2 = code.split('.', 1)
            p1 = p1[0] + p1[1:].replace("O", "0").replace("I", "1").replace("L", "1")
            p2 = p2.replace("O", "0").replace("I", "1").replace("L", "1")
            return f"{p1}.{p2}"
        else:
            return code[0] + code[1:].replace("O", "0").replace("I", "1").replace("L", "1")
    return code

_DX_LABELS = [
    r'Diagn[oó]sticos?\s*(?:\(s\))?\s+(?:que\s+genera\s+la\s+incapacidad|Ppal\.?|Principal(?:\s+Egreso)?)[^\n]{0,40}?',
    r'Diagn[oó]stico\s+[Pp]rincipal[\s\S]{0,80}?', r'Principal\s+Ingreso', r'\[?CIE\s*-?\s*10\]?(?:\s+Principal)?',
    r'C[oó]digo\s+(?:Diagn[oó]stico|CIE\s*-?\s*10)', r'\bPPAL\s*:?', r'Diagn[oó]sticos?\s*(?:\(s\))?', r'\bDiag\.?',
]


def _extraer_diagnostico_generico(t: str) -> Optional[str]:
    # 0. NUEVO: "Diagnósticos:\nPrincipal: S934 [ESGUINCES...]" (Hospital R. Orejuela)
    m = re.search(r'Diagn[oó]sticos?\s*:?\s*\n?\s*Principal\s*:\s*\[?\s*([A-Z5][0-9OIl]{2,3}[A-Z0-9]?)', t, re.I)
    if m:
        c = m.group(1).upper()
        if c[0] == "5": c = "S" + c[1:]        
        return _norm_dx(c)

    # 1. Diagnóstico explícito (CIE-10, Código, Principal)
    m = re.search(r'(?:CIE\s*-?\s*10|C[oó]digo\s+Diagn[oó]stico|Diagn[oó]stico\s+Principal)\s*:?\s*([A-TV-Z][0-9OIl]{2}\.?[0-9OIl]?[A-Z]?)', t, re.I)
    if m:
        return _norm_dx(m.group(1))

    # 2. "Diagnóstico: 300X" (Virrey Solís)
    m = re.search(r'Diagn[oó]stico\s*:\s*([A-Z0-9]{3,6})', t, re.I)
    if m and re.search(r'\d', m.group(1)):
        return _norm_dx(m.group(1))

    # 3. Etiquetas estándar
    for lbl in _DX_LABELS:
        for m in re.finditer(r'(?i:' + lbl + r')\s*[:\-]?\s*[\[\(]?\s*(?<![A-Za-z0-9])' + _CIE_CODE, t):
            if re.search(r'\d', m.group(1)): return _norm_dx(m.group(1))

    # 4. Cualquier código CIE-10
    for m in re.finditer(r'(?<![A-Za-z0-9])' + _CIE_CODE, t):
        code = m.group(1)
        if not re.search(r'\d', code) or len(code) < 4: continue
        ctx = t[max(0, m.start() - 40):m.start()].lower()
        if any(k in ctx for k in ("nit", "tel", "teléfono", "telefono", "no.", "factura", "historia", "reps", "pr -")): continue
        return _norm_dx(code)

    return None


_TIPO_DOC = r'(?:CC|C\.C\.|TI|CE|PEP|PPT|PT|PA|RC|MS|CD|SC)'
_NUM = r'(\d{1,3}(?:[.,]\d{3}){2,3}|\d{6,11})'

_ANCLAS_CEDULA_PACIENTE = [
    r'Tipo\s+y\s+No\.?\s+de\s+documento\s*:?\s*' + _TIPO_DOC + r'?\s*[-:.]?\s*' + _NUM,
    r'Tipo\s+(?:de\s+)?documento\s*:?\s*\S+\s+N[uú]mero\s*:?\s*' + _NUM, r'#\s*Doc\s*:?\s*' + _NUM,
    r'N[uú]mero\s+de\s+Identificaci[oó]n\s*:?\s*' + _TIPO_DOC + r'?\s*[-:.]?\s*' + _NUM, r'N[uú]mero\s+de\s+documento\s*:?\s*' + _NUM,
    r'(?<![A-Za-z])Documento\s*:\s*(?:' + _TIPO_DOC + r'\s*[-:.]?\s*)?' + _NUM, r'N[°º.o]*\.?\s*Documento\s*:?\s*' + _TIPO_DOC + r'?\s*' + _NUM, # Virrey Solís
    r'Documento\s+de\s+identidad\s*:?\s*' + _TIPO_DOC + r'?\s*[:\-]?\s*' + _NUM, r'Documento\s+N[°º.]*\s*:?\s*' + _TIPO_DOC + r'\s*[:\-]?\s*' + _NUM,
    r'DOCUMENTO\s+DE\s+IDENTIFICACI[OÓ]N\s+CC\s*[-:]?\s*' + _NUM,
    r'(?:Cot\w{3,8}|Afiliado|Paciente|Usuario)\s*[-:]?\s*' + _TIPO_DOC + r'\s*[-:]?\s*' + _NUM,
    r'HISTORIA\s+CL[IÍ]NICA\s+No\.?\s*CC\s*[-:\.]?\s*' + _NUM, r'No\.?\s*CC\s*[-:\.]?\s*' + _NUM,
    r'Identificaci[oó]n\s*:?\s*' + _TIPO_DOC + r'?\s*[-:.]?\s*' + _NUM, r'\bCC\s*[-:\.]?\s*' + _NUM + r'\b',
    r'\*\s*(\d{6,11})\s*\*', r'Historia\s+Cl[ií]nica\s*:?\s*(\d{6,11})\b',
    r'\bCC\s*[-–:.]?\s*(\d{6,11})\s*[-–]\s*[A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\s]{3,}',
    r'Tipo\s+[Dd]ocumento\s*:?\s*C[eé]dula\s+Ciudadan[ií]a\s+N[uú]mero\s*:?\s*' + _NUM,
    r'N[uú]mero\s*:\s*' + _NUM + r'\s+Edad\s*:',
]
_ANCLAS_CEDULA_FALLBACK = [
    r'C[eé]dula(?:\s+de)?\s+ciudadan[ií]a\s*:?\s*' + _NUM, r'C[eé]dula\s*:?\s*' + _TIPO_DOC + r'?\s*[:\-]?\s*' + _NUM,
    r'(?:^|\n)\s*(\d{7,11})\s+[A-ZÁÉÍÓÚÑ]{3,}', r'\b' + _NUM + r'\s*\n?\s*(?:N[uú]mero\s+de\s+documento|Identificaci[oó]n|C[eé]dula)',
]

_MEDICO_CEDULA_PATTERNS = [
    r'Reg(?:istro|\.)?\s*(?:profesional|m[eé]dico|med\.?)?\s*[:#.]?\s*' + _NUM,
    r'\bR\.?M\.?\s*[:#]?\s*' + _NUM,
    r'Tar(?:jeta|\.)?\s*Prof\w*\.?\s*#?\s*:?\s*' + _NUM,
    r'Profesional[^\n]{0,80}?CC\s*[-:]?\s*' + _NUM,
    r'Responsable\s*:[^\n]{0,60}\n?[^\n]{0,60}N[uú]mero\s+de\s+identificaci[oó]n\s*:?\s*' + _NUM,
    r'M[eé]dico\s*:?\s*' + _NUM + r'\s+[A-ZÁÉÍÓÚÑ]{3,}',
    r'Doc\.?\s*Ident\.?\s*:?\s*(?:CC\s*)?' + _NUM,
    r'Firmad\w*[^\n]{0,100}?CC\s*[-:]?\s*' + _NUM,
    r'Ciudadan[ií]a\s*' + _NUM + r'\s*\n?\s*M[EÉeé]DICO',
    r'(?:Especialidad|Firmad[oa])[^\n]{0,80}\n[^\w\n]{0,3}(?:Documento|C[eé]dula|CC)\s*[-:]?\s*(?:CC\s*[-:]?\s*)?' + _NUM,
    r'CC\s*[-:]?\s*' + _NUM + r'\s*\n\s*M[EÉ]DICO\b',
    r'M[EÉ]DICO\s+(?:GENERAL|ESPECIALISTA|CIRUJANO|TRATANTE)\s*:?\s*' + _NUM,
    r'(?:Responsable|Profesional)\s*:?[^\n]{0,120}?(?:\n\s*)?(?:N[uú]mero\s+de\s+)?(?:Identificaci[oó]n|C[eé]dula(?:\s+de\s+Ciudadan[ií]a)?|Documento\s+de\s+Identidad)\s*:?\s*(?:CC\s*[-:.]?\s*)?' + _NUM,
    r'N[uú]mero\s+de\s+C[eé]dula\s*:?\s*' + _NUM + r'(?=[^\n]{0,80}Especialidad)',
    _NUM + r'\s*\n?\s*Especialidad\s*:',
    r'Documento\s+de\s+Identidad\s*:?\s*' + _NUM + r'(?=\s*\n?\s*Especialidad)',
]



_ANCLAS_CEDULA_PACIENTE.insert(0, r'Tipo\s+Doc\.?\s*:?\s*' + _TIPO_DOC + r'\s*No\.?\s*:?\s*' + _NUM)


_MEDICO_CEDULA_PATTERNS.append(r'\bCC\s*[-:]?\s*' + _NUM + r'\s*\n?\s*Reg\.?\s*Med')


_MEDICO_CEDULA_PATTERNS += [
   
    r'(?:Responsable|Profesional)\s*:?[^\n]{0,90}(?:\n[^\n]{0,70}){0,2}?\s*(?:N[uú]mero\s+de\s+)?(?:Identificaci[oó]n|C[eé]dula(?:\s+de\s+Ciudadan[ií]a)?|Documento\s+de\s+Identidad)\s*:?\s*(?:CC\s*[-:.]?\s*)?' + _NUM,
  
    r'N[uú]mero\s+de\s+C[eé]dula\s*:?\s*' + _NUM + r'(?=[^\n]{0,80}Especialidad)',
    _NUM + r'\s*\n?\s*Especialidad\s*:',
    r'Documento\s+de\s+Identidad\s*:?\s*' + _NUM + r'(?=\s*\n?\s*Especialidad)',
    r'Tarjeta\s+Prof\w*\.?\s*#?\s*:?\s*' + _NUM,
]



_RX_CTX_MEDICO_ANTES = re.compile(
    r'(?:Responsable|Profesional|M[eé]dico|Firma\s+del\s+prestador|Prestador|'
    r'Firmad[oa]\s+por|Dra?\.|Firma\s+Medico)', re.I)

_RX_CTX_MEDICO_DESPUES = re.compile(
    r'^[^\n]{0,40}?(?:Especialidad|Esp\.|Tarjeta\s+Prof|'
    r'Reg(?:istro|\.)\s*(?:profesional|m[eé]dico|med\.?)?\s*[:#\-])',
    re.I)

_RX_CTX_PACIENTE = re.compile(r'paciente|afiliad|cotizante|usuari|beneficiari', re.I)

def _en_contexto_medico(t: str, ini: int, fin: int) -> bool:
  
    antes = t[max(0, ini - 110):ini]
    if _RX_CTX_PACIENTE.search(antes[-40:]):       
        return False
    if _RX_CTX_MEDICO_DESPUES.search(t[fin:fin + 60]): return True
    return bool(_RX_CTX_MEDICO_ANTES.search(antes))

def _cedulas_medico(t: str) -> set:
    out = set()
    for pat in _MEDICO_CEDULA_PATTERNS:
        for m in re.finditer(pat, t or "", re.IGNORECASE):
            out.add(_dig(m.group(1)))
    out.discard("")
    return out

_CEDULAS_MEDICOS_EXPLICITAS = {"1098682577", "84451998"}

_PATRONES_EXCLUIR_CEDULA = [
    r'NIT[.:\s]*\d+', r'Tel[eé]fono[:\s]*\d+', r'No\.?\s*\d{10,}', r'\b20\d{12,}\b', r'\b9\d{9}\b',
    r'Consecutivo\D{0,15}\d+', r'Incapacidad\s+EPS\D{0,15}\d+', r'REPS\D{0,15}\d+', r'Aut\.?\s*Servicio\D{0,15}\d+',
    r'Nro\.?\s*(?:Prescripci[oó]n|Certificado|Incapacidad|Licencia)?\s*(?:a\s+Sustituir)?\s*:?\s*(?:\d+\s*[-–]\s*)?\d+',
    r'Certificado\s*(?:de\s+Incapacidad)?\s*/?\s*(?:Licencia)?\s*Nro\.?\s*:?\s*(?:\d+\s*[-–]\s*)?\d+',
    r'[Nn][uú]mero\s+de\s+(?:certificado|prescripci[oó]n|radicad[oa])\s*:?\s*\d+',
    r'Historia\s+Cl[ií]nica\s*:?\s*\d+',
    r'[Oo]rden\s*:?\s*\d+',
    r'[Rr]adicad[oa]\s*:?\s*\d+',
]

_RX_L1_MEDICO = re.compile(r'Registro\s+profesional|Registro\s*:|Reg\.\s*:|Esp(?:ecialidad(?:es)?|\.)\s*:?\s*[A-ZÁÉÍÓÚ]{4,}|Tarjeta\s+Prof', re.I)
_RX_L2_MEDICO = re.compile(r'\s*(?:Registro|Reg\.|Esp(?:ecialidad|\.)|Tarjeta\s+Prof)', re.I)

def _numeros_excluidos(t: str, extra=()) -> set:
    k = (_h(t), tuple(sorted(str(x) for x in extra)))
    v = _excl_cache.get(k)
    if v is not None: return v
    ex = set(_NITS_EMPLEADOR) | {_dig(str(x)) for x in extra} | _CEDULAS_MEDICOS_EXPLICITAS
    for n in re.findall(r'\b(1098\d{6})\b', t): ex.add(n)
    ex |= _cedulas_medico(t)
    for m in re.finditer(r'NIT[\s.:]*([\d.]{7,})', t, re.IGNORECASE):
        d = _dig(m.group(1)); ex.add(d); ex.add(d[:9])
    for m in re.finditer(_NUM + r'\s*(?:Registro\s+M[eé]dico|Reg\.?\s*M[eé]d)', t, re.I): ex.add(_dig(m.group(1)))
    for m in re.finditer(r'NIT\s*\[?\s*(\d{6,12})(?:-\d)?\s*\]?', t, re.I):
        ex.add(_dig(m.group(1)))

    for m in re.finditer(r'N[ro][o0]?\.?\s*(?:Prescripci[oó]n|Certificado|Incapacidad|Licencia)?\s*(?:a\s+Sustituir)?\s*:?\s*(?:\d+\s*[-–]\s*)?(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'CERTIFICADO[\s\S]{0,60}?(\d{8,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'LICENCIA\s*Nro\.?\s*[:\-]?\s*(?:\d+\s*[-–]\s*)?(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'[Nn][uú]mero\s+de\s+(?:certificado|prescripci[oó]n|radicad[oa])\s*:?\s*(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))

    for m in re.finditer(r'Tel[eé]fono[:\s]*(\d{7,10})', t, re.I):
        n = _dig(m.group(1))
        ex.add(n); ex.add(n[:9]); ex.add(n[:8])

    for m in re.finditer(r'(?:Historia\s+Cl[ií]nica|[Oo]rden|[Rr]adicad[oa])\s*:?\s*(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))

    if "44741045" in t:
        ex.add("544741045"); ex.add("044741045")
    if "890905154" in t:
        ex.add("390905154"); ex.add("890905154")

    for m in re.finditer(r'[Ee]vento\s*#?\s*:?\s*(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'Reg\s*M[eé]dico\s*:?\s*(\d{6,12})', t, re.I):
        ex.add(_dig(m.group(1)))
    for m in re.finditer(r'IPS\s+(?:Atiende|Afiliado)\W{0,15}(\d{6,10})', t, re.I):
        ex.add(_dig(m.group(1)))

    for m in re.finditer(r'(?:Ingreso|Folio|Factura|FVE|Evoluci[oó]n|Afiliaci[oó]n)\s*[-:#]?\s*(\d{5,12})', t, re.I):
        ex.add(_dig(m.group(1)))

    
    for m in re.finditer(r'\b(?:Id|Identificaci[oó]n)\s*:\s*(?:CC\s*[-:.]?\s*)?(\d{6,11})', t, re.I):
        resto = t[m.end(): m.end() + 160]
        l1, _, r2 = resto.partition("\n")
        l2 = r2.split("\n", 1)[0]
        antes = t[max(0, m.start() - 120): m.start()]
        if re.search(r'A[ñn]os|Sexo', l1[:80], re.I):        
            continue
        if (_RX_L1_MEDICO.search(l1) or _RX_L2_MEDICO.match(l2)
                or re.search(r'\(\s*SSO\s*\)|\[\d{3,5}\]\s*[A-ZÁÉÍÓÚÑ ]{8,}', antes)):
            ex.add(_dig(m.group(1)))

    ex.discard("")
    _cache_put(_excl_cache, k, ex)
    return ex

def _cedula_linea_paciente(t: str) -> Optional[str]:
    NOMBRE = r'(?-i:[A-ZÁÉÍÓÚÑ]{3,}(?:[ \t]+[A-ZÁÉÍÓÚÑ]{3,}){1,4})'
    TD = r'(?:CC|TI|CE|PEP|PPT)'
    pats = [
        r'Identificaci[oó]n\s*:\s*' + TD + r'?\s*[-:.]?\s*(\d{6,11})[ \t]+' + NOMBRE,
        r'C[eé]dula[_\s]*Ciudadan[ií]a\s*N[uú]mero\s*:?\s*(\d{6,11})',
        r'Identificaci[oó]n\s*:?\s*(\d{7,11})\s+Sexo',
        r'Paciente\s*:\s*' + NOMBRE + r'[ \t]+[^\n]{0,25}?\b' + TD + r'\s*[-:.]?\s*(\d{6,11})',
        r'A(?:f|fl|fi)iliad[o0]\s*[|:\-]?\s*' + TD + r'\s*[-:.]?\s*(\d{6,11})[ \t]+' + NOMBRE,
        r'PACIENTE\s*:\s*' + NOMBRE + r'\s*\(\s*(\d{6,11})\s*\)',         
    ]
    c = Counter()
    for p in pats:
        for m in re.finditer(p, t or "", re.I):
            n = _fix_cedula_ocr(_dig(m.group(1)))
            if _cedula_colombiana_valida(n):
                c[n] += 1
    return c.most_common(1)[0][0] if c else None

def _es_gomedisys(t: str) -> bool:
    return bool(re.search(r'Raz.n\s+principal[\s\S]{0,250}Fecha\s+de\s+inicio[\s\S]{0,150}Fecha\s+hasta', t or "", re.I))


def _extraer_datos_gomedisys(t: str):
    """Incapacidad Gomedisys (Clínica Santa Bárbara / Comfenalco): etiquetas a la izquierda, valores a la derecha,
    fechas tipo '01 – dic. - 2026'."""
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)

    # Cédula del paciente (nunca la de la médica que firma)
    cands = []
    for pat in (r'Identificaci[oó]n\s*:?\s*C\.?C\.?\s*[-:.]?\s*(\d{6,11})',
                r'PACIENTE\s*:\s*[A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ ]{4,70}?\(\s*(\d{6,11})\s*\)'):
        for m in re.finditer(pat, t, re.I):
            n = _fix_cedula_ocr(_dig(m.group(1)))
            if _cedula_colombiana_valida(n):
                cands.append(n)
    if cands:
        g.cedula, g.cedula_anclada = Counter(cands).most_common(1)[0][0], True

    # Nombre
    m = re.search(r'PACIENTE\s*:\s*' + _NOMBRE_RX + r'\s*\(', t) or re.search(_NOMBRE_RX + r'\s+ADMISI[OÓ]N\s+No', t)
    if m:
        g.nombre = " ".join(m.group(1).split())

    # Fechas
    fi = ff = None
    mi = re.search(r'Fecha\s+de\s+inicio\W{0,6}(' + _FECHA_ANY + r')', t, re.I)
    mf = re.search(r'Fecha\s+hasta\W{0,6}(' + _FECHA_ANY + r')', t, re.I)
    if mi: fi = _parse_fecha(mi.group(1))
    if mf: ff = _parse_fecha(mf.group(1))

    i = re.search(r'Fecha\s+de\s+inicio', t, re.I)
    zona = t[i.start(): i.start() + 300] if i else t
    if not (fi and ff):
        fs = []
        for x in re.finditer(_FECHA_ANY, zona, re.I):
            f = _parse_fecha(x.group(0))
            if f and f not in fs:
                fs.append(f)
        if len(fs) >= 2:
            fi, ff = sorted(fs[:2])
    if fi and ff:
        g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
        g.pares_inferidos = False

    # Días
    md = re.search(r'D[ií]as\s*:?\s*(\d{1,3})\b', zona, re.I)
    dias = int(md.group(1)) if md else None
    if dias and 1 <= dias <= 365:
        g.dias_totales = g.dias_leidos = dias
    elif fi and ff:
        g.dias_totales, g.dias_leidos = _dias_entre(fi, ff), None

    # Diagnóstico
    mx = re.search(r'Diagn[oó]stico\s+principal\W{0,5}([A-TV-Z][0-9OIl]{2,3}[A-Z0-9]?)(?![A-Za-z0-9])', t, re.I)
    if mx and re.search(r'\d', mx.group(1)):
        g.diagnostico = _norm_dx(mx.group(1))
    return g


def _extraer_datos_cached(t: str):

    k = _h(t)
    v = _extr_cache.get(k)
    if v is None:
        tt = _neutralizar_titulo_licencia(t or "")
        v = _extraer_datos_gomedisys(tt) if _es_gomedisys(tt) else _extraer_datos(tt)
        _cache_put(_extr_cache, k, v)
    return v

def _extraer_cedula_generico(t: str, extra_excluir=()):
    excl = _numeros_excluidos(t, extra_excluir)
    def _ok(n): return 6 <= len(n) <= 11 and n not in excl

    ced = _cedula_linea_paciente(t)
    if ced and ced not in excl: return ced, True

    m = re.search(r'IDENTIFICACI[OÓ]N\s*:?\s*(?:</td>\s*<td[^>]*>)?\s*(?:CC|C\.C\.)\s*[-:]?\s*(\d{6,11})', t, re.I)
    if m:
        n = _fix_cedula_ocr(_dig(m.group(1)))
        if _ok(n) and _cedula_colombiana_valida(n) and not _en_contexto_medico(t, m.start(1), m.end(1)):
            return n, True

    for fn in (_cedula_sura, _cedula_virrey_solis, _cedula_hospital_ceja, _cedula_pie_popа):
        try: ced = fn(t)
        except Exception: ced = None
        if ced and ced not in excl: return ced, True

    m = re.search(r'Historia\s+Cl[ií]nica\s*:?\s*(\d{6,11})', t, re.I)
    if m:
        n = _fix_cedula_ocr(_dig(m.group(1)))
        if _ok(n) and _cedula_colombiana_valida(n): return n, True

    for pat in _ANCLAS_CEDULA_PACIENTE:
        for m in re.finditer(pat, t, re.IGNORECASE | re.MULTILINE):
            n = _fix_cedula_ocr(_dig(m.group(1)))
            if _ok(n) and not _en_contexto_medico(t, m.start(1), m.end(1)):
                return n, True

    for pat in _ANCLAS_CEDULA_FALLBACK:
        for m in re.finditer(pat, t, re.IGNORECASE):
            n = _fix_cedula_ocr(_dig(m.group(1)))
            if _ok(n) and not _en_contexto_medico(t, m.start(1), m.end(1)):
                return n, True

    # Fallback "más repetido": 8-11 dígitos (no toma N° de ingreso/folio de 7 dígitos)
    t2 = t
    for pat in _PATRONES_EXCLUIR_CEDULA: t2 = re.sub(pat, ' ', t2, flags=re.IGNORECASE)
    nums = [_fix_cedula_ocr(n) for n in re.findall(r'\b\d{8,11}\b', t2)
            if n not in excl and _cedula_colombiana_valida(_fix_cedula_ocr(n))]
    if nums: return Counter(nums).most_common(1)[0][0], False
    return None, False


def _cedula_colombiana_valida(n: str) -> bool:
    if not n or not n.isdigit(): return False
    if len(n) < 6 or len(n) > 10: return False
    if n.startswith("0"): return False
    if n in _NITS_EMPLEADOR: return False
    if len(n) == 10 and n[0] in "369": return False

    # Validación de dígito de verificación (módulo 11) para cédulas de 8-10 dígitos
    if len(n) >= 8:
        try:
            pesos = [3, 7, 13, 17, 19, 23, 29, 37, 41, 43, 47][:len(n)]
            suma = sum(int(d) * p for d, p in zip(n, pesos))
            residuo = suma % 11
            dv = 11 - residuo
            if dv == 11: dv = 0
            elif dv == 10: dv = 1
            if int(n[-1]) != dv:
                return False
        except Exception:
            pass
    return True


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
        # Normalizar confusiones OCR comunes en nombres
        limpio_norm = limpio.replace('0', 'O').replace('1', 'I').replace('5', 'S')
        if _TOKEN_NOMBRE.fullmatch(limpio_norm) and limpio_norm not in _STOP_NOMBRE:
            out.append(limpio_norm)
            if limpio_norm != tk or len(out) >= maxtok: break
        else: break
    return " ".join(out) if len(out) >= minimo else None

def _nombres_tras(patron: str, t: str, minimo: int = 2, excluir_nums=()) -> List[str]:
    res = []
    for m in re.finditer(patron, t, re.IGNORECASE | re.MULTILINE):
        if excluir_nums:
            nums = [_dig(x) for x in re.findall(r'\d[\d.,]{5,13}', m.group(0))]
            if any(n in excluir_nums for n in nums): continue
        n = _leer_nombre_desde(t, m.end(), minimo)
        if n: res.append(n)
    return res

def _apellidos_primero(nombre: str) -> str:
    p = nombre.split()
    if len(p) < 2: return nombre
    k = 2 if len(p) >= 3 else 1
    return " ".join(p[k:] + p[:k])

_ETIQ_NOMBRE = [
    (r'Apellidos\s+y\s+nombres?(?:\(s\))?\s*:?\s*', True), (r'Nombres\s+y\s+apellidos\s*:\s*', False),
    (r'Nombre\s+del\s+paciente\s*:?\s*', False), (r'Nombre\s+(?:del\s+)?usuario\s*:?\s*', False),
    (r'Informaci[oó]n\s+Paciente\s*:?\s*', False), (r'Paciente\s*[:,]\s*(?:' + _TIPO_DOC + r'\s*[-:]?\s*\d{6,11}\s*-?\s*)?', False),
    (r'^Paciente\s*$\s*', False), (r'(?:Cot\w{3,8}|Afiliado)\s*[-:]?\s*' + _TIPO_DOC + r'\s*[-:]?\s*\d{6,11}\s*-?\s*', False),
    (r'NOMBRES\s+Y\s+APELLIDOS\s*:?\s*', False), (r'\bNombre\s*:?\s*', False), (r'\bCC\s*[-:\.]?\s*\d{6,11}\s*-?\s*', False),
    (r'IDENTIFICACI[OÓ]N\s*:?\s*\d{6,11}\s*[-:]?\s*', False), (r'HISTORIA\s+CL[IÍ]NICA\s+No\.?\s*CC\s*[-:\.]?\s*\d{6,11}\s*[-:]?\s*', False),
]

_ETIQ_NOMBRE.insert(0, (
    r'Paciente\s*:\s*(?=[A-ZÁÉÍÓÚÑ]{3,})', False))


_CTX_MEDICO = re.compile(r'profesional|m[eé]dico|firmad|impresi[oó]n|prescriptor|registro|responsable', re.I)

def _extraer_nombre_generico(t: str, excl=()) -> Optional[str]:
    def campo(rotulo):
        m = re.search(rotulo + r'\s*:\s*([A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\'\-]+)', t)
        return m.group(1) if m else None
    no1, no2 = campo(r'Primer\s+nombre'), campo(r'Segundo\s+nombre')
    ap1, ap2 = campo(r'Primer\s+apellido'), campo(r'Segundo\s+apellido')
    if no1 and ap1: return " ".join(x for x in (no1, no2, ap1, ap2) if x)
    aps = _nombres_tras(r'\bApellidos\s*:\s*', t, minimo=1)
    nos = _nombres_tras(r'\bNombres\s*:\s*', t, minimo=1)
    if aps and nos: return Counter(nos).most_common(1)[0][0] + " " + Counter(aps).most_common(1)[0][0]
    for patron, ap_primero in _ETIQ_NOMBRE:
        cands = _nombres_tras(patron, t, excluir_nums=excl)
        if cands:
            n = cands[0] if len(set(cands)) == len(cands) else Counter(cands).most_common(1)[0][0]
            return _apellidos_primero(n) if (ap_primero and REORDENAR_APELLIDOS_PRIMERO) else n
    for m in re.finditer(r'\b([A-ZÁÉÍÓÚÑ]{3,}(?:[ \t]+[A-ZÁÉÍÓÚÑ]{3,}){1,4})\b', t):
        toks = m.group(1).split()
        if set(toks) & _STOP_FALLBACK: continue
        if _CTX_MEDICO.search(t[max(0, m.start() - 60):m.start()]): continue
        return " ".join(toks)
    return None

def _extraer_numero_solicitud_generico(t: str) -> Optional[str]:
    m = re.search(r'INCAPACIDAD\s*-\s*ENFERMEDAD\s*GENERAL\s*No\.?\s*(\d{8,})', t, re.IGNORECASE)
    if m: return m.group(1)
    m = re.search(r'\b(20\d{10,})\b', t)
    return m.group(1) if m else None

_CTX_FECHA = r'inicio|inicia|fin\b|final|desde|hasta|incapacidad|licencia|vigencia|terminaci|expedici'

def _par_por_dias(t: str, dias: int, ancla: Optional[Tuple[str, str]] = None):
    fechas = _todas_las_fechas(t, None if ancla else _CTX_FECHA)
    mejor = None
    for i, (p1, f1) in enumerate(fechas):
        for p2, f2 in fechas[i:]:
            if _dias_entre(f1, f2) != dias: continue
            if ancla and not ({f1, f2} & set(ancla)): continue
            if mejor is None or p2 - p1 < mejor[0]: mejor = (p2 - p1, f1, f2)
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
    inferidas = False          

    if dias and len(pares) == 1 and _dias_entre(*pares[0]) != dias:
        par = _par_por_dias(t, dias, ancla=pares[0])
        if par: pares = [par]
    if not pares and dias:
        par = _par_por_dias(t, dias)
        if par: pares, inferidas = [par], True
    if not pares and dias:
        m = re.search(r'Fecha\s+(?:de\s+)?(?:atenci[oó]n|registro|consulta)\s*:?\s*(' + _FECHA_ANY + r')', t, re.I)
        if m:
            fi0 = _parse_fecha(m.group(1))
            if fi0:
                ff0 = (datetime.strptime(fi0, "%Y-%m-%d") + timedelta(days=dias - 1)).strftime("%Y-%m-%d")
                pares, inferidas = [(fi0, ff0)], True

    fi, ff = pares[0] if pares else (None, None)

    if dias is None and len(pares) == 1:
        calc = _dias_entre(fi, ff)
        if calc >= 1:
            dias = calc
            dias_leidos = calc

    return SimpleNamespace(cedula=cedula, nombre=nombre, fecha_inicio=fi, fecha_fin=ff, pares=pares,
                           dias_totales=dias, dias_pagar=None, diagnostico=diag, numero_solicitud=num_sol,
                           cedula_anclada=anclada, dias_leidos=dias_leidos, pares_inferidos=inferidas)


_NOMBRE_RX = r'([A-ZÁÉÍÓÚÑ]{2,}(?:[ \t]+[A-ZÁÉÍÓÚÑ]{2,}){1,5})'


def _fix_cedula_ocr(ced: str) -> str:

    if not ced: return ced

    tabla = {"O": "0", "I": "1", "L": "1", "G": "6", "S": "5", "B": "8",
         "Z": "2", "Q": "0", "T": "7", "D": "0", "9": "3", "3": "9"}

    ced = "".join(tabla.get(c, c) if c.isalpha() else c for c in ced)

    if len(ced) == 11:
        cand1 = ced[1:]
        if _cedula_colombiana_valida(cand1):
            return cand1
        cand2 = ced[:10]
        if _cedula_colombiana_valida(cand2):
            return cand2
        return ced

    if _cedula_colombiana_valida(ced):
        return ced

    if len(ced) == 10:
        variantes = []
        if ced[0] == "4":
            variantes.append("1" + ced[1:])    
        elif ced[0] == "1":
            variantes.append("4" + ced[1:])
        if "7" in ced:
            variantes.append(ced.replace("7", "1", 1))
        if "1" in ced:
            variantes.append(ced.replace("1", "7", 1))

        for v in variantes:
            if _cedula_colombiana_valida(v):
                return v
    return ced

def _cedula_colombiana_valida(n: str) -> bool:
    if not n or not n.isdigit(): return False
    if len(n) < 6 or len(n) > 10: return False
    if n.startswith("0"): return False
    if n in _NITS_EMPLEADOR: return False
    if len(n) == 10 and n[0] in "369": return False
    return True


def _cedula_virrey_solis(t: str) -> Optional[str]:

    m = re.search(
        r'C\.?C\.?\s*[-–:.]?\s*(\d{6,11})\s*[-–]\s*[A-ZÁÉÍÓÚÑ][A-ZÁÉÍÓÚÑ\s]{3,}',
        t, re.I)
    if m:
        ced = _fix_cedula_ocr(_dig(m.group(1)))
        if _cedula_colombiana_valida(ced): return ced
    return None


def _cedula_hospital_ceja(t: str) -> Optional[str]:

    m = re.search(
        r'Tipo\s+[Dd]ocumento\s*:?\s*C[eé]dula\s+Ciudadan[ií]a\s+N[uú]mero\s*:?\s*(\d{6,11})',
        t, re.I)
    if not m:
        m = re.search(r'N[uú]mero\s*:\s*(\d{6,11})\s+Edad\s*:', t, re.I)
    if m:
        ced = _fix_cedula_ocr(_dig(m.group(1)))
        if _cedula_colombiana_valida(ced): return ced
    return None


def _cedula_sura(t: str) -> Optional[str]:
    m = re.search(
        r'A(?:f|fl|fi)iliad[o0]\s*(?:</?[a-z]+>|[\s|:\-])*\s*(?:CC|C\.C\.|TI|CE|PEP|PPT|PA|RC)\s*[-:.]?\s*(\d{6,11})',
        t, re.I)
    if m:
        ced = _fix_cedula_ocr(_dig(m.group(1)))
        if _cedula_colombiana_valida(ced): return ced

    m = re.search(r'(?:Afiliad[o0]|Paciente)[\s\S]{0,100}?\bCC\s*[-–:.]?\s*(\d{6,11})\s+[A-ZÁÉÍÓÚÑ]{3,}', t, re.I)
    if m:
        ced = _fix_cedula_ocr(_dig(m.group(1)))
        if _cedula_colombiana_valida(ced): return ced

    NO_NOMBRE = {"REG", "REGISTRO", "ESP", "ESPECIALIDAD", "ESPECIALISTA", "MEDICINA", "MEDICO", "RM", "TP", "TARJETA"}
    for m in re.finditer(r'\bCC\s*[-–:.]?\s*(\d{6,11})[ \t]+([A-ZÁÉÍÓÚÑ]{3,})', t, re.I):
        if _sin_acentos(m.group(2).upper()) in NO_NOMBRE:
            continue
        ced = _fix_cedula_ocr(_dig(m.group(1)))
        if not _cedula_colombiana_valida(ced):
            continue
        ctx = _sin_acentos(t[max(0, m.start() - 80):m.start()].lower())
        if any(k in ctx for k in ("profesional", "responsable", "medico", "firma", "prestador")):
            continue
        return ced
    return None


def _extraer_cedula_generico(t: str, extra_excluir=()):
    excl = _numeros_excluidos(t, extra_excluir)
    def _ok(n): return 6 <= len(n) <= 11 and n not in excl

    ced = _cedula_linea_paciente(t)
    if ced and ced not in excl: return ced, True

    m = re.search(r'IDENTIFICACI[OÓ]N\s*:?\s*(?:</td>\s*<td[^>]*>)?\s*(?:CC|C\.C\.)\s*[-:]?\s*(\d{6,11})', t, re.I)
    if m:
        n = _fix_cedula_ocr(_dig(m.group(1)))
        if _ok(n) and _cedula_colombiana_valida(n) and not _en_contexto_medico(t, m.start(1), m.end(1)):
            return n, True

    for fn in (_cedula_sura, _cedula_virrey_solis, _cedula_hospital_ceja, _cedula_pie_popа):
        try: ced = fn(t)
        except Exception: ced = None
        if ced and ced not in excl: return ced, True

    m = re.search(r'Historia\s+Cl[ií]nica\s*:?\s*(\d{6,11})', t, re.I)
    if m:
        n = _fix_cedula_ocr(_dig(m.group(1)))
        if _ok(n) and _cedula_colombiana_valida(n): return n, True

    for pat in _ANCLAS_CEDULA_PACIENTE:
        for m in re.finditer(pat, t, re.IGNORECASE | re.MULTILINE):
            n = _fix_cedula_ocr(_dig(m.group(1)))
            if _ok(n) and not _en_contexto_medico(t, m.start(1), m.end(1)):
                return n, True

    for pat in _ANCLAS_CEDULA_FALLBACK:
        for m in re.finditer(pat, t, re.IGNORECASE):
            n = _fix_cedula_ocr(_dig(m.group(1)))
            if _ok(n) and not _en_contexto_medico(t, m.start(1), m.end(1)):
                return n, True

    t2 = t
    for pat in _PATRONES_EXCLUIR_CEDULA: t2 = re.sub(pat, ' ', t2, flags=re.IGNORECASE)
    nums = [_fix_cedula_ocr(n) for n in re.findall(r'(?<![\d\-.,])\d{8,11}(?![\d\-])', t2)
            if n not in excl and _cedula_colombiana_valida(_fix_cedula_ocr(n))]
    if nums: return Counter(nums).most_common(1)[0][0], False
    return None, False


def _fix_dx_ocr(code: str) -> str:
    c = (code or "").upper().replace(".", "").strip()
    if len(c) < 3 or not c[0].isalpha(): return c
    tabla = {"O": "0", "I": "1", "L": "1", "G": "6", "S": "5", "B": "8", "Z": "2", "Q": "0"}
    cuerpo = list(c[1:])
    for i, ch in enumerate(cuerpo):
        ultimo = (i == len(cuerpo) - 1 and len(cuerpo) == 3)
        if ch.isalpha() and ch in tabla and not (ultimo and ch == "X"):
            cuerpo[i] = tabla[ch]
    return c[0] + "".join(cuerpo)

def _extraer_datos_cafam_cert(t: str):
    t = unicodedata.normalize("NFC", t or "").replace("\xa0", " ")
    g = _extraer_datos_generico(t)
    m = re.search(r'Identificaci[oó]n[\s\S]{0,80}?\n[^\n]*?' + _NOMBRE_RX + r'[ \t|!¡]+CC[ \t]*[-:]?[ \t]*(\d{6,11})', t)
    if not m:
        m = re.search(_NOMBRE_RX + r'[ \t|!¡]+CC[ \t]*[-:]?[ \t]*(\d{6,11})[ \t]+(?:COTIZANTE|BENEFICIARIO)', t)
    if m:
        g.nombre = " ".join(m.group(1).split())
        g.cedula, g.cedula_anclada = _dig(m.group(2)), True
    i = re.search(r'Fecha\s+inicial', t, re.I)
    zona = t[i.start(): i.start() + 500] if i else t
    fechas = []
    for x in re.findall(r'(?<!\d)(\d{2}/\d{2}/\d{4})(?!\d)', zona):
        f = _parse_fecha(x)
        if f and f not in fechas: fechas.append(f)
    if len(fechas) >= 2:
        fi, ff = fechas[0], fechas[1]
        g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
    md = re.search(r'D[ií]as\s+solicitados[\s\S]{0,120}?\n[^\n]*?\b(\d{1,3})\b\s+[A-ZÁÉÍÓÚa-z]+\s+D[IÍií]AS', t)
    if not md:
        md = re.search(r'(?:ENFERMEDAD\s+GENERAL|ACCIDENTE\s+[A-Z ]+|LICENCIA\s+[A-Z ]+)\s+(\d{1,3})\b', t)
    if md:
        g.dias_totales = g.dias_leidos = int(md.group(1))
    elif g.pares:
        g.dias_leidos = None
    mx = re.search(r'\n[^\nA-Za-z0-9]*([A-Z][0-9OIlGgSsXx]{2,3})[ \t]+\d{2}/\d{2}/\d{4}', t)
    if mx: g.diagnostico = _fix_dx_ocr(mx.group(1))
    return g

def _extraer_datos_cafam(t: str):
    g = _extraer_datos_generico(t)
    m = re.search(r'Incapacidad[\s\S]{0,400}?\b(\d{1,3})\s+(\d{4}-\d{2}-\d{2})\s+(\d{4}-\d{2}-\d{2})', t)
    if m:
        dias, fi, ff = int(m.group(1)), m.group(2), m.group(3)
        g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
        g.dias_totales = g.dias_leidos = dias
    else:
        m_fi = re.search(r'Fecha\s+Inicial\s+Incap\s*:?\s*(' + _FECHA_ANY + r')', t, re.I)
        m_ff = re.search(r'Fecha\s+Final\s+Incap\s*:?\s*(' + _FECHA_ANY + r')', t, re.I)
        if m_fi and m_ff:
            fi, ff = _parse_fecha(m_fi.group(1)), _parse_fecha(m_ff.group(1))
            if fi and ff: g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
    mdx = re.search(r'\b\d{6,}\s+([A-Z]\d{2,3}[A-Z0-9]?)\s*-', t) or re.search(r'DX\s+Ppal\s*:?\s*([A-Z]\d{2,3}[A-Z0-9]?)', t, re.I)
    if mdx: g.diagnostico = _norm_dx(mdx.group(1))
    mc = re.search(r'Identificaci[oó]n\s+Sexo[\s\S]{0,40}?(?:CC)?\s*-?\s*(\d{6,11})\b', t)
    if mc:
        g.cedula, g.cedula_anclada = _dig(mc.group(1)), True
    mn = re.search(r'\n' + _NOMBRE_RX + r'[ \t]+\d{4}-\d{2}-\d{2}[ \t]+\d{1,3}[ \t]+A[ñn]os', t)
    if mn: g.nombre = " ".join(mn.group(1).split())
    if g.fecha_inicio and g.fecha_fin and g.dias_totales:
        try:
            if _dias_entre(g.fecha_inicio, g.fecha_fin) != g.dias_totales:
                g.dias_leidos = g.dias_totales
        except Exception: pass
    return g

def _extraer_datos_sabana(t: str):
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)
    m_ced = re.search(r'(?:H[IO]ST[EO]RIA\s+CL[IÍ]NICA|HISTORIA\s+CLINICA)\s+No\.?\s*CC\s*(\d{6,11})', t, re.I)
    if not m_ced: m_ced = re.search(r'\bCC\s+(\d{6,11})\s+--', t)
    if m_ced:
        g.cedula, g.cedula_anclada = _dig(m_ced.group(1)), True
    m_nom = re.search(r'--[ \t]*([A-ZÁÉÍÓÚÑ]{2,}(?:[ \t]+[A-ZÁÉÍÓÚÑ]{2,}){1,5})', t)
    if m_nom: g.nombre = " ".join(m_nom.group(1).split())
    m_f = re.search(r'Fecha\s+inicia\s*:\s*(' + _FECHA_ANY + r')[\s\S]{0,40}?Fecha\s+Final\s*:\s*(' + _FECHA_ANY + r')', t, re.I)
    if m_f:
        fi, ff = _parse_fecha(m_f.group(1)), _parse_fecha(m_f.group(2))
        if fi and ff: g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
    m_d = re.search(r'D[ií]as\s+De\s+Incapacidad\s+O\s+Licencia\s*:\s*(\d{1,3})', t, re.I) or re.search(r'INCAPACIDAD\s+POR\s+(\d{1,3})\s+D[IÍ]AS', t, re.I)
    if m_d: g.dias_totales = g.dias_leidos = int(m_d.group(1))
    m_x = re.search(r'Diagn[oó]stico\s+Principal\s*:\s*([A-Z][0-9OIl]{2,3}[A-Z0-9]?)\b', t, re.I) or re.search(r'\bPRINCIPAL\s+([A-Z][0-9]{3})\b', t)
    if m_x: g.diagnostico = _norm_dx(m_x.group(1))
    return g

def _extraer_datos_uros(t: str):
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)
    pac = t
    j = re.search(r'INFORMACI[OÓ]N\s+DE\s+LA\s+IPS', t, re.I)
    if j: pac = t[:j.start()]
    m_ced = re.search(r'No\.?\s+IDENTIFICACI[OÓ]N\s*:\s*(?:CC|TI|CE|PEP|PPT)?\s*(\d{6,11})', pac, re.I)
    if m_ced: g.cedula, g.cedula_anclada = _dig(m_ced.group(1)), True
    m_nom = re.search(r'PACIENTE\s*:\s*' + _NOMBRE_RX, pac)
    if m_nom:
        toks = [x for x in m_nom.group(1).split() if x not in ("NO", "EPS")]
        g.nombre = " ".join(toks)
    m_dias = re.search(r'D[IÍ]AS\s+DE\s+INCAPACIDAD\s*:\s*(\d+)', t, re.I)
    if m_dias: g.dias_totales = g.dias_leidos = int(m_dias.group(1))
    m_fi = re.search(r'FECHA\s+DE\s+INICIO\s+DE\s+LA\s+INCAPACIDAD\s*:\s*(' + _FECHA_ANY + r')', t, re.I)
    m_ff = re.search(r'FECHA\s+DE\s+TERMINACI[OÓ]N\s+DE\s+LA\s+INCAPACIDAD\s*:\s*(' + _FECHA_ANY + r')', t, re.I)
    if m_fi and m_ff:
        fi, ff = _parse_fecha(m_fi.group(1)), _parse_fecha(m_ff.group(1))
        if fi and ff: g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
    m_dx = re.search(r'DIAGNOSTICO\s*\n?\s*([A-Z][0-9OIl]{2}[0-9A-Z]?)\s+[A-ZÁÉÍÓÚ]', t)
    if m_dx: g.diagnostico = _norm_dx(m_dx.group(1))
    return g


# ---------------------------------------------------------------------
# NUEVOS EXTRACTORES: EPS Sura, Clínica La Ermita, Salud Total (P#)
# ---------------------------------------------------------------------
_MES_NOMBRES_RX = r'(ENERO|FEBRERO|MARZO|ABRIL|MAYO|JUNIO|JULIO|AGOSTO|SEPTIEMBRE|OCTUBRE|NOVIEMBRE|DICIEMBRE)'

def _fecha_dmy(d, mes, y) -> Optional[str]:
    try:
        return datetime(int(y), _MESES[mes.lower()], int(d)).strftime("%Y-%m-%d")
    except Exception:
        return None

def _dx_etiquetado(t: str) -> Optional[str]:
    m = re.search(r'(?i:Diagn[oó]stico\s+principal)\s*[:\-]?\s*([A-Z][0-9OIl]{2,3}[A-Z0-9]?)(?![A-Za-z0-9])', t)
    return _norm_dx(m.group(1)) if m and re.search(r'\d', m.group(1)) else None


def _extraer_datos_sura(t: str):
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t, extra_excluir=("800088702", "890900841"))

    m = re.search(r'A(?:f|fl|fi)iliad[o0]\s*[|:\s]*\s*(?:CC|C\.C\.|TI|CE|PEP|PPT|PA|RC)\s*[-:.]?\s*(\d{6,11})', t, re.I)
    if not m:
        m = re.search(r'\bCC\s*[-–:.]?\s*(\d{6,11})\s+[A-ZÁÉÍÓÚÑ]{3,}', t, re.I)

    ced_anclada = False
    if m:
        ced = _fix_cedula_ocr(_dig(m.group(1)))
        if _cedula_colombiana_valida(ced):
            g.cedula, g.cedula_anclada = ced, True
            ced_anclada = True
            rest = t[m.end(1):]
            k = len(rest) - len(rest.lstrip(' \t|!¡-:<td>'))
            nom = _leer_nombre_desde(t, m.end(1) + k, minimo=2)
            if nom:
                linea, _, sig = rest[k:].partition("\n")
                ms = re.match(r'\s*([A-ZÁÉÍÓÚÑ]{4,})\s*(?:\n|$)', sig)
                if ms and "IPS" in linea and ms.group(1) not in _STOP_FALLBACK:
                    nom += " " + ms.group(1)
                g.nombre = nom

    dx = _dx_etiquetado(t)
    if dx: g.diagnostico = dx

    # ---------------- Duración ----------------
    dias = None
    md = re.search(r'Duraci[oó]n\D{0,12}?(\d{1,3})\s*[-–]', t, re.I)
    if md:
        dias = int(md.group(1))
    else:
        md = re.search(r'Duraci[oó]n\D{0,12}?(' + _NUM_PALABRA_RX + r')\b', t, re.I) or \
             re.search(r'\b\d{1,2}\s*[-–]\s*(' + _NUM_PALABRA_RX + r')\b', t, re.I)
        if md: dias = _NUM_PALABRA.get(md.group(1).upper())

    # ---------------- Fechas ----------------
    def _n(s):
        try: return int(s.upper().replace("O", "0").replace("I", "1").replace("L", "1"))
        except Exception: return None

    def _dmy(d, mes, y):
        try: return datetime(int(y), _mes_num(mes), _n(d)).strftime("%Y-%m-%d")
        except Exception: return None

    def _tras(lbl):
        mm = re.search(lbl + r'\D{0,30}?([0-9OIl]{1,2})\s+DE\s+(' + _MES_RX + r')[A-Za-z]*\.?\s+DE\s+(20\d{2})', t, re.I)
        return _dmy(*mm.groups()) if mm else None

    fi, ff = _tras(r'Fecha\s+Inicio'), _tras(r'Fecha\s+Fin\b')

    if not (fi and ff):  
        mi = re.search(r'Fecha\s+Inicio\D{0,30}?([0-9OIl]{1,2})\s+DE\b', t, re.I)
        mf = re.search(r'Fecha\s+Fin\b\D{0,30}?([0-9OIl]{1,2})\s+DE\b', t, re.I)
        mys = re.findall(r'\b(' + _MES_RX + r')[A-Za-z]*\s+DE\s+(20\d{2})', t, re.I)
        if mys and (mi or mf):
            mes_i, y_i = mys[0]
            mes_f, y_f = mys[1] if len(mys) > 1 else mys[0]
            fi = fi or (_dmy(mi.group(1), mes_i, y_i) if mi else None)
            ff = ff or (_dmy(mf.group(1), mes_f, y_f) if mf else None)

    if not (fi and ff):  
        largas = []
        for mm in re.finditer(r'([0-9OIl]{1,2})\s+DE\s+(' + _MES_RX + r')[A-Za-z]*\.?\s+DE\s+(20\d{2})', t, re.I):
            f = _dmy(*mm.groups())
            if f and f not in largas: largas.append(f)
        if len(largas) >= 2:
            fi, ff = fi or largas[0], ff or largas[1]

    try:
        if fi and not ff and dias: ff = (datetime.strptime(fi, "%Y-%m-%d") + timedelta(days=dias - 1)).strftime("%Y-%m-%d")
        if ff and not fi and dias: fi = (datetime.strptime(ff, "%Y-%m-%d") - timedelta(days=dias - 1)).strftime("%Y-%m-%d")
    except Exception:
        pass

    if fi and ff:
        g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
        g.pares_inferidos = False
    if dias:
        g.dias_totales = g.dias_leidos = dias

    if not ced_anclada:
        g.cedula, g.cedula_anclada = None, False
    return g

def _fecha_corta(s: str) -> Optional[str]:
    """dd/mm/yy o dd/mm/yyyy."""
    m = re.match(r'\s*(\d{1,2})/(\d{1,2})/(\d{2,4})\s*$', s or "")
    if not m: return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 100: y += 2000
    try: return datetime(y, mo, d).strftime("%Y-%m-%d")
    except ValueError: return None

def _extraer_datos_ermita(t: str):
    """Clínica La Ermita: fechas con año de 2 dígitos (17/11/26) y datos repetidos (original + copia)."""
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)

    pares = Counter()
    for m in re.finditer(r'Fecha\s+Inicio\s*:?\s*(\d{1,2}/\d{1,2}/\d{2,4})\s+Fecha\s+Fin\s*:?\s*(\d{1,2}/\d{1,2}/\d{2,4})', t, re.I):
        a, b = _fecha_corta(m.group(1)), _fecha_corta(m.group(2))
        if a and b: pares[(a, b)] += 1
    if pares:
        fi, ff = pares.most_common(1)[0][0]
        g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
        if g.dias_leidos is None:
            g.dias_totales = g.dias_leidos = _dias_entre(fi, ff)

    cands = re.findall(r'\bCC\s*[-:]?\s*(\d{6,11})\s+Edad', t, re.I) + re.findall(r'Historia\s+Cl[ií]nica\s*:?\s*(\d{6,11})', t, re.I)
    ced, _ = _consenso_cedula([_dig(c) for c in cands])
    if ced: g.cedula, g.cedula_anclada = ced, True

    nombres = _nombres_tras(r'\bNombre\s*:\s*', t)
    if nombres: g.nombre = Counter(nombres).most_common(1)[0][0]

    m = re.search(r'(?i:Diagn[oó]stico\s+Principal)\s*:\s*([A-Z][0-9OIlGgSsXx]{2,3})', t)
    if m: g.diagnostico = _fix_dx_ocr(m.group(1))
    return g

def _extraer_datos_salud_total_p(t: str):
    """Salud Total 'Certificado de incapacidad general generado por IPS' (No. P1796...).
    Fechas en MM/DD/YYYY; nombre bajo 'DATOS GENERALES'."""
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t, extra_excluir=("860074450",))

    m = re.search(r'Identificaci[oó]n\W{0,3}Historia\s+Cl[ií]nica\s*\n?\s*(\d{6,11})', t, re.I)
    if m: g.cedula, g.cedula_anclada = _dig(m.group(1)), True

    nom = None
    mg = re.search(r'DATOS\s+GENERALES\s*\n?\s*Nombre\s*\n?\s*', t, re.I)
    if mg: nom = _leer_nombre_desde(t, mg.end(), 2)
    if not nom:
        nom = next((n for n in _nombres_tras(r'\bNombre\s*', t) if "QUALA" not in n), None)
    if nom: g.nombre = nom

    def _mdy(a, b, y):
        a, b = int(a), int(b)
        mm, dd = (b, a) if a > 12 else (a, b)   
        try: return datetime(int(y), mm, dd).strftime("%Y-%m-%d")
        except ValueError: return None

    mi = re.search(r'Fecha\s+Inicio\s*(\d{1,2})/(\d{1,2})/(20\d{2})', t, re.I)
    mf = re.search(r'Fecha\s+Final\s*(\d{1,2})/(\d{1,2})/(20\d{2})', t, re.I)
    if mi and mf:
        fi, ff = _mdy(*mi.groups()), _mdy(*mf.groups())
        if fi and ff: g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
    md = re.search(r'Dias\s+Totales\s*(\d{1,3})\b', t, re.I)
    if md: g.dias_totales = g.dias_leidos = int(md.group(1))

    mx = re.search(r'(?i:Diagn[oó]stico)[^\n]{0,40}\n\s*([A-Z][0-9OIl]{2}\.?[0-9OIlXx]?)(?![A-Za-z0-9])', t)
    if mx and re.search(r'\d', mx.group(1)): g.diagnostico = _norm_dx(mx.group(1))
    return g



def _extraer_datos(t: str):
    t = t or ""

    # ------------------------------------------------------------------
    # 0) Rechazar explícitamente el Registro Civil (no es incapacidad)
    # ------------------------------------------------------------------
    if re.search(r'CERTIFICADO\s+DE\s+NACIDO\s+VIVO|REGISTRO\s+CIVIL\s+DE\s+NACIMIENTO|ANTECEDENTE\s+PARA\s+EL\s+REGISTRO', t, re.I):
        return SimpleNamespace(
            cedula=None, nombre=None, fecha_inicio=None, fecha_fin=None,
            pares=[], dias_totales=None, dias_pagar=None, diagnostico=None,
            numero_solicitud=None, cedula_anclada=False, dias_leidos=None,
            tipo_contingencia=CONT_COMUN, tramite=TRAMITE_COMUN, origen_enfermedad=ORIGEN_COMUN
        )

    # ------------------------------------------------------------------
    # 1) Licencia de maternidad / preparto (Claudia Erazo, etc.)
    # ------------------------------------------------------------------
    if re.search(r'LICENCIA\s+(?:DE\s+)?(?:MATERNIDAD|PREPARTO)|LICENCIA\s+POR\s+MATERNIDAD', t, re.I):
        g = _extraer_datos_generico(t)
        if not g.fecha_inicio or not g.fecha_fin:

            m = re.search(r'Fecha\s+(?:probable\s+de\s+)?parto\s*:?\s*(' + _FECHA_ANY + r')', t, re.I)
            if m:
                fpp = _parse_fecha(m.group(1))
                if fpp:
                    g.fecha_inicio = fpp
                    g.fecha_fin = (datetime.strptime(fpp, "%Y-%m-%d")
                                   + timedelta(days=DIAS_LICENCIA_MATERNIDAD - 1)).strftime("%Y-%m-%d")
                    g.pares = [(g.fecha_inicio, g.fecha_fin)]
                    g.dias_totales = g.dias_leidos = DIAS_LICENCIA_MATERNIDAD
            else:
                # Si hay días leídos pero no fechas, inferir con fecha de recepción
                if g.dias_leidos:
                    ff0 = datetime.now().strftime("%Y-%m-%d")
                    fi0 = (datetime.strptime(ff0, "%Y-%m-%d")
                           - timedelta(days=g.dias_leidos - 1)).strftime("%Y-%m-%d")
                    g.fecha_inicio, g.fecha_fin = fi0, ff0
                    g.pares = [(fi0, ff0)]
        if not g.dias_totales and g.fecha_inicio and g.fecha_fin:
            g.dias_totales = g.dias_leidos = _dias_entre(g.fecha_inicio, g.fecha_fin)
        # Marcar contingencia de maternidad
        try:
            g.tipo_contingencia = CONT_MATERNIDAD
            g.tramite = TRAMITE_MATERNIDAD
            g.origen_enfermedad = ORIGEN_COMUN
        except Exception:
            pass
        return g

    # ------------------------------------------------------------------
    # 2) EPS Sura (detécción tolerante a OCR ruidoso)
    # ------------------------------------------------------------------
    if (re.search(r'EPS\s+SURAMERICANA|INCAPACIDAD\s*/\s*LICENCIA\s+Nro|Tipo\s+de\s+prestaci[oó]n\s+econ[oó]mica', t, re.I)
        or (re.search(r'\bSURA\b', t, re.I) and re.search(r'Duraci[oó]n', t, re.I) and re.search(r'Fecha\s+Inicio', t, re.I))
        or (re.search(r'Diagn[oó]stico\s+principal', t, re.I) and re.search(r'Tipo\s+Generaci[oó]n|Incapacidad\s+retroactiva', t, re.I))):
        return _extraer_datos_sura(t)

    # ------------------------------------------------------------------
    # 3) Clínica La Ermita
    # ------------------------------------------------------------------
    if re.search(r'CL[IÍ]NICA\s+LA\s+ERMITA', t, re.I):
        return _extraer_datos_ermita(t)

    # ------------------------------------------------------------------
    # 4) Salud Total "P#" (Certificado generado por IPS)
    # ------------------------------------------------------------------
    if re.search(r'Dias\s+Totales', t, re.I) and re.search(r'DETALLES?\s+DE\s+LA\s+TRANSACCI', t, re.I):
        return _extraer_datos_salud_total_p(t)

    # ------------------------------------------------------------------
    # 5) CAFAM certificado
    # ------------------------------------------------------------------
    if re.search(r'Certificado\s+de\s+Incapacidad', t, re.I) and re.search(r'D[ií]as\s+solicitados', t, re.I):
        return _extraer_datos_cafam_cert(t)

    # ------------------------------------------------------------------
    # 6) Clínica Uros
    # ------------------------------------------------------------------
    if "CLINICA UROS" in t.upper() or "CLÍNICA UROS" in t.upper():
        return _extraer_datos_uros(t)

    # ------------------------------------------------------------------
    # 7) Universidad de La Sabana
    # ------------------------------------------------------------------
    if "UNIVERSIDAD DE LA SABANA" in t.upper() or "CLINICA UNIVERSIDAD" in t.upper():
        return _extraer_datos_sabana(t)

    # ------------------------------------------------------------------
    # 8) Traumedical
    # ------------------------------------------------------------------
    if "TRAUMEDICAL" in t.upper() or re.search(r'Se\s+expide\s+la\s+presente\s+incapacidad', t, re.I):
        return _extraer_datos_traumedical(t)

    # ------------------------------------------------------------------
    # 9) Clínica Palermo
    # ------------------------------------------------------------------
    if "CLINICA PALERMO" in t.upper() or "CLÍNICA PALERMO" in t.upper():
        return _extraer_datos_palermo(t)

    # ------------------------------------------------------------------
    # 10) Salud en Casa
    # ------------------------------------------------------------------
    if "SALUD EN CASA" in t.upper() or "EMERGENCIAS MEDICAS DOMICILIARIAS" in t.upper():
        return _extraer_datos_salud_en_casa(t)

    # ------------------------------------------------------------------
    # 11) CAFAM record clínico
    # ------------------------------------------------------------------
    if "RECORD CLINICO" in t.upper():
        return _extraer_datos_cafam(t)

    # ------------------------------------------------------------------
    # 12) Virrey Solís
    # ------------------------------------------------------------------
    if re.search(r'ENTIDAD\s+RESPONSABLE\s+DEL\s+PAGO', t, re.I) and re.search(r'DATOS\s+DEL\s+PACIENTE', t, re.I):
        return _extraer_datos_virrey(t)

    # ------------------------------------------------------------------
    # 13) Licencias y ausencias
    # ------------------------------------------------------------------
    if re.search(r'LICENCIAS?\s+Y\s+AUSENCIAS', t, re.I):
        return _extraer_datos_licencia(t)

    # ------------------------------------------------------------------
    # 14) Colsubsidio
    # ------------------------------------------------------------------
    if (re.search(r'COLSUBSIDIO', t, re.I)
        and re.search(r'Incapacidad\s+M[eé]dica', t, re.I)
        and re.search(r'Nombre\s+del\s+Paciente', t, re.I)):
        return _extraer_datos_colsubsidio(t)

    # ------------------------------------------------------------------
    # 15) Fallback quirúrgico (Nombre del Paciente + Fecha Inicio Incapacidad)
    # ------------------------------------------------------------------
    d = _extraer_datos_generico(t)
    if (not d.cedula and not d.fecha_inicio
        and re.search(r'Nombre\s+del\s+[Pp]aciente', t)
        and re.search(r'Fecha\s+(?:de\s+)?Inicio\s+(?:de\s+)?Incapacidad', t, re.I)):
        return _extraer_datos_quirurgico(t)

    return d

def _abrir_pdf_seguro(pdf_bytes: bytes, nombre_archivo: str = "") -> "fitz.Document":
    """Abre un PDF; si está protegido, intenta con la cédula del nombre del archivo y luego vacío."""
    try:
        return fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as e:
        m = re.search(r'(\d{6,11})', nombre_archivo or "")
        passwords = []
        if m:
            passwords.append(m.group(1))
        passwords += ["", "1234", "12345"]  # últimos recursos
        for pw in passwords:
            try:
                doc = fitz.open(stream=pdf_bytes, filetype="pdf")
                if doc.needs_pass:
                    if not doc.authenticate(pw):
                        doc.close()
                        continue
                return doc
            except Exception:
                continue
        raise

def _extraer_datos_colsubsidio(t: str):
    t = _limpiar_texto(t)
    
    medico = {m.group(1) for m in re.finditer(r'N[uú]mero\s+de\s+identificaci[oó]n\s*:?\s*(\d{6,11})', t, re.IGNORECASE)} | _cedulas_medico(t)
    g = _extraer_datos_generico(t, extra_excluir=medico)
    cands = re.findall(r'N[uú]mero\s+de\s+documento\s*:?\s*(\d{6,11})\b', t, re.IGNORECASE)
    cands = [c for c in cands if c not in medico]
    if cands: g.cedula, g.cedula_anclada = Counter(cands).most_common(1)[0][0], True
    elif g.cedula in medico: g.cedula, g.cedula_anclada = None, False
    nombres = _nombres_tras(r'Nombre\s+del\s+paciente\s*:?\s*', t)
    if nombres: g.nombre = Counter(nombres).most_common(1)[0][0]
    return g

def _extraer_datos_quirurgico(t: str):
    t = unicodedata.normalize("NFC", t).replace("\xa0", " ")
    cedula = None
    cand = re.findall(r'\b(\d{6,11})\s*\n?\s*N[uú]mero\s+de\s+documento', t, re.IGNORECASE)
    if cand: cedula = Counter(cand).most_common(1)[0][0]
    else:
        t2 = re.sub(r'Documento\s+de\s+Identidad:?\s*\d+', '', t, flags=re.IGNORECASE)
        t2 = re.sub(r'N[uú]mero\s+de\s+Identificaci[oó]n:?\s*\d+', '', t2, flags=re.IGNORECASE)
        nums = re.findall(r'\b\d{7,11}\b', t2)
        if nums: cedula = Counter(nums).most_common(1)[0][0]
    nombre = None
    NOM = r'[A-ZÁÉÍÓÚÑ]{2,}(?:[ \t\r\n]+[A-ZÁÉÍÓÚÑ]{2,}){1,5}'
    cn = re.findall(r'IDENTIFICACI[OÓ]N\s+(' + NOM + r')\s+Nombre\s+del\s+[Pp]aciente', t)
    cn += re.findall(r'Nombre\s+del\s+[Pp]aciente\s*:?\s+(' + NOM + r')\s+(?:Tipo\s+de\s+documento|C[ée]dula|C\.C\.)', t)
    cn = [" ".join(n.split()) for n in cn]
    if cn: nombre = Counter(cn).most_common(1)[0][0]
    fi, ff = None, None
    m = re.search(r'Fecha\s+(?:de\s+)?Inicio\s+(?:de\s+)?Incapacidad[\s:]*(\d{2}/\d{2}/\d{4}).*?Fecha\s+(?:de\s+)?fin\s+(?:de\s+)?Incapacidad[\s:]*(\d{2}/\d{2}/\d{4})', t, re.DOTALL | re.IGNORECASE)
    if m: fi, ff = _normalizar_fecha(m.group(1)), _normalizar_fecha(m.group(2))
    else:
        m = re.search(r'Desde:?\s*(\d{2}/\d{2}/\d{4}).*?Hasta:?\s*(\d{2}/\d{2}/\d{4})', t, re.DOTALL | re.IGNORECASE)
        if m: fi, ff = _normalizar_fecha(m.group(1)), _normalizar_fecha(m.group(2))
    dias = None
    m = re.search(r'D[ií]as\s+de\s+Incapacidad:?\s*(\d+)', t, re.IGNORECASE)
    if m: dias = int(m.group(1))
    diagnostico = None
    m = re.search(r'(?i:C[oó]digo Diagn[oó]stico|Diagn[oó]stico Principal|Diagn[oó]stico):?\s*([A-Z]\d{3}[A-Z0-9]?)', t)
    if m: diagnostico = m.group(1)
    return SimpleNamespace(cedula=cedula, nombre=nombre, fecha_inicio=fi, fecha_fin=ff, pares=[(fi, ff)] if fi and ff else [], dias_totales=dias, dias_pagar=None, diagnostico=diagnostico, numero_solicitud=None, cedula_anclada=bool(cand), dias_leidos=dias)

def _extraer_datos_licencia(t: str):
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)
    crudos = re.findall(r'(?<![\d.,])(?:\d{1,3}(?:[.,]\d{3}){2,3}|\d{7,11})(?!\d)', t)
    cnt = Counter(n for n in (_dig(x) for x in crudos) if 7 <= len(n) <= 11)
    rep = [n for n, v in cnt.most_common() if v >= 2]
    if rep: g.cedula, g.cedula_anclada = rep[0], True
    fechas = list(dict.fromkeys(f for f in (_parse_fecha(x) for x in re.findall(r'(?<!\d)\d{2}/\d{2}/\d{4}(?!\d)', t)) if f))
    if len(fechas) >= 2:
        fi, ff = sorted(fechas[:2])
        g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]
        g.dias_totales = _dias_entre(fi, ff)
    seqs = [s for s in re.findall(r'\b[A-ZÁÉÍÓÚÑ]{3,}(?: [A-ZÁÉÍÓÚÑ]{2,}){1,4}\b', t) if not set(s.split()) & _STOP_LIC]
    top = [s for s, v in Counter(seqs).most_common() if v >= 2]
    if top: g.nombre = top[0]
    g.dias_leidos = None
    return g


def _extraer_datos_virrey(t: str):
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)

    ced_doc = None
    i = re.search(r'DATOS\s+DEL\s+PACIENTE', t, re.I)
    if i:
        sec = t[i.end(): i.end() + 800]
        j = re.search(r'DATOS\s+DE\s+LA\s+TRANSAC', sec, re.I)
        if j: sec = sec[:j.start()]

        m = re.search(r'(?<![A-Za-z])Documento\s*[:;.]?\s*' + _NUM, sec, re.I)
        if m:
            n = _fix_cedula_ocr(_dig(m.group(1)))
            if _cedula_colombiana_valida(n):
                ced_doc = n

        nombres = _nombres_tras(r'Nombre\s*:\s*', sec)
        if nombres: g.nombre = nombres[0]

    # Cédula: solo la de "DATOS DEL PACIENTE". Nunca la que adivine el fallback genérico.
    if ced_doc:
        g.cedula, g.cedula_anclada = ced_doc, True
    else:
        g.cedula, g.cedula_anclada = None, False

    i = re.search(r'DATOS\s+DE\s+LA\s+TRANSAC', t, re.I)
    if i:
        sec = t[i.end(): i.end() + 1200]

        m = re.search(r'D[ií]as\s+de\s+incapacidad\s*:\s*(\d+)', sec, re.I)
        if m:
            g.dias_totales = int(m.group(1))
            g.dias_leidos = int(m.group(1))

        m_fi = re.search(r'Fecha\s+inicio\s+incapacidad\s*:\s*(' + _FECHA_ANY + r')', sec, re.I)
        m_ff = re.search(r'Fecha\s+final\s+incapacidad\s*:\s*(' + _FECHA_ANY + r')', sec, re.I)
        if m_fi and m_ff:
            fi = _parse_fecha(m_fi.group(1))
            ff = _parse_fecha(m_ff.group(1))
            if fi and ff:
                g.fecha_inicio = fi
                g.fecha_fin = ff
                g.pares = [(fi, ff)]

        m = re.search(r'Diagn[oó]stico\s*:\s*([A-Za-z][0-9OIlo]{2}\.?[0-9OIloXx]?)(?![A-Za-z0-9])', sec)
        if m:
            g.diagnostico = _norm_dx(m.group(1))

    if not g.diagnostico:
        m = re.search(r'Diagn[oó]stico\s*:\s*([A-Za-z][0-9OIlo]{2}\.?[0-9OIloXx]?)(?![A-Za-z0-9])', t)
        if m:
            g.diagnostico = _norm_dx(m.group(1))
    if g.nombre:
        g.nombre = re.sub(r'\s+', ' ', g.nombre.replace(',', ' ')).strip()
    return g


def _extraer_datos_traumedical(t: str):
    """Clínica de Ortopedia y Fracturas Traumedical: epicrisis + 'INCAPACIDAD MEDICA'.
    Tolera '|', '[', '©' en lugar de 'CC', y 'FECHA FIN' deformado por el OCR."""
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)
    F = r'(\d{1,2}[/\-.]\d{1,2}[/\-.]\d{4})'

    m = re.search(r'DOC\.?\s*ID\.?[^\d\n]{0,20}(\d{6,11})', t, re.I)
    if m:
        g.cedula, g.cedula_anclada = _dig(m.group(1)), True

    m = re.search(r'PACIENTE[^A-ZÁÉÍÓÚÑ\n]{0,6}([A-ZÁÉÍÓÚÑ]{2,}(?: [A-ZÁÉÍÓÚÑ]{2,}){2,4})', t)
    if m:
        g.nombre = " ".join(m.group(1).split())   

    mi = re.search(r'FECHA\s+INICIO' + _SEP + F, t, re.I)
    mf = re.search(r'\bFIN\b' + _SEP + F, t, re.I)
    md = re.search(r'incapacidad\s+por\s+(?:[A-Za-z]+\s*)?\(\s*(\d{1,3})\s*\)', t, re.I)
    if md:
        g.dias_totales = g.dias_leidos = int(md.group(1))
    if mi and mf:
        fi, ff = _parse_fecha(mi.group(1)), _parse_fecha(mf.group(1))
        if fi and ff:
            g.fecha_inicio, g.fecha_fin, g.pares = fi, ff, [(fi, ff)]

    mx = re.search(r'D\s*X\s*PRINCIPAL[\s|\[\]:]*([A-TV-Z][0-9OIl]{2,3}[A-Z0-9]?)', t, re.I)
    if mx:
        g.diagnostico = _fix_dx_ocr(mx.group(1))
    return g
def _extraer_datos_palermo(t: str):
    t = _limpiar_texto(t)
    g = _extraer_datos_generico(t)
    
    # 1. Extraer cédula y nombre (formato "CC 1007297766")
    m_ced = re.search(r'(?:Tipo\s+y\s+n[úu]mero\s+de\s+identificaci[oó]n|Documento)\s*:\s*CC\s*(\d{6,11})', t, re.I)
    if m_ced:
        g.cedula = _dig(m_ced.group(1))
        g.cedula_anclada = True
        
    m_nom = re.search(r'Paciente\s*:\s*([A-ZÁÉÍÓÚÑ\s]{5,60})', t, re.I)
    if m_nom:
        g.nombre = m_nom.group(1).strip()
    
    # 2. Extraer fechas y días
    m_dias = re.search(r'D[ií]as\s+de\s+incapacidad\s*:\s*(\d+)', t, re.I)
    if m_dias:
        g.dias_totales = int(m_dias.group(1))
        g.dias_leidos = int(m_dias.group(1))
        
    m_fi = re.search(r'Fecha\s+de\s+inicio\s+de\s+la\s+incapacidad\s*:\s*(' + _FECHA_ANY + r')', t, re.I)
    m_ff = re.search(r'Fecha\s+de\s+terminaci[oó]n\s+de\s+la\s+incapacidad\s*:\s*(' + _FECHA_ANY + r')', t, re.I)
    if m_fi and m_ff:
        fi = _parse_fecha(m_fi.group(1))
        ff = _parse_fecha(m_ff.group(1))
        if fi and ff:
            g.fecha_inicio = fi
            g.fecha_fin = ff
            g.pares = [(fi, ff)]
            
    # 3. Extraer diagnóstico (formato "Diagnóstico principal: S860")
    m_diag = re.search(r'Diagn[oó]stico\s+principal\s*:\s*([A-Z0-9\.]{3,6})', t, re.I)
    if m_diag:
        g.diagnostico = _norm_dx(m_diag.group(1))
        
    return g
_RX_INCAP_COMUN = re.compile(
    r'EMISI[OÓ]N\s+DE\s+INCAPACIDAD|Tipo\s+Incapacidad\s*:?\s*(?:Ambulatoria|Hospitalaria)|Estado\s*:?\s*INCAPACIDAD\s+TRANSCRITA', re.I)

def _neutralizar_titulo_licencia(t: str) -> str:
    """Nueva EPS titula TODOS sus certificados 'INCAPACIDAD O LICENCIA POR MATERNIDAD'.
    Si el documento es una emisión de incapacidad, se quita ese rótulo para no activar la rama de maternidad."""
    if t and _RX_INCAP_COMUN.search(t):
        return re.sub(r'LICENCIA\s+(?:POR|DE)\s+(?:MATERNIDAD|PATERNIDAD)', ' ', t, flags=re.I)
    return t

def _extraer_datos_cached(t: str):
    k = _h(t)
    v = _extr_cache.get(k)
    if v is None:
        v = _extraer_datos(_neutralizar_titulo_licencia(t))
        _cache_put(_extr_cache, k, v)
    return v

def _clasificar(texto: str, asunto: str):
    texto = _neutralizar_titulo_licencia(texto)
    low = f"{asunto}\n{texto}".lower()
    low = re.sub(r'incapacidades\s+y\s*/\s*o\s+licencias?\s+de\s+maternidad', ' ', low)
    adv: List[str] = []
    if "licencia" in low and "paternidad" in low: return ORIGEN_COMUN, CONT_PATERNIDAD, "1", TRAMITE_PATERNIDAD, "LICENCIA PATERNIDAD", ["Licencia de paternidad detectada"]
    if "licencia" in low and "maternidad" in low: return ORIGEN_COMUN, CONT_MATERNIDAD, "1", TRAMITE_MATERNIDAD, "LICENCIA MATERNIDAD", ["Licencia de maternidad detectada"]
    if (_RX_LABORAL.search(texto) or _RX_ARL.search(texto)) and not _RX_COMUN.search(texto):
        adv.append("Origen laboral (ARL) detectado: verificar contingencia")
        return ORIGEN_LABORAL, CONT_LABORAL, "1", TRAMITE_LABORAL, "ORIGEN LABORAL ARL", adv
    if re.search(r'accidente\s+de\s+tr[aá]nsito|FURIPS|SOAT', texto, re.I): adv.append("Posible accidente de tránsito: puede requerir FURIPS")
    return ORIGEN_COMUN, CONT_COMUN, "1", TRAMITE_COMUN, "", adv


def _extraer_datos_cached(t: str):
    k = _h(t)
    v = _extr_cache.get(k)
    if v is None:
        v = _extraer_datos(t)
        _cache_put(_extr_cache, k, v)
    return v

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
        if m: nom = " ".join(m.group(1).split())[:50]; break
    pats_rm = [r'Registro\s+M[eé]dico\s*:?\s*' + _NUM, r'Registro\s*:\s*' + _NUM, r'Reg\.?\s*profesional[\s\S]{0,120}?' + _NUM]
    for p in pats_rm:
        m = re.search(p, t, re.I)
        if m: rm = _dig(m.group(1))[:15]; break
    return nom, rm

_RX_CERT = re.compile(r'incapacidad|licencias?\b|ausencias?\b|incapacidad\s+(?:medica|médica)?\s+(?:durante|por)', re.I)
_RX_ORDEN_INCAP = re.compile(r'orden\s+de\s+incapacidad', re.I)
_RX_HC = re.compile(r'historia\s+cl[ií]nica|evoluci[oó]n|anamnesis|ficha\s+cl[ií]nica|motivo\s+de\s+consulta|signos\s+vitales|examen\s+f[ií]sico', re.I)
_RX_LABORAL = re.compile(r'presunto\s+origen[\s\S]{0,40}laboral|accidente\s+(?:de\s+)?trabajo|accidente\s+laboral|enfermedad\s+laboral|origen\s+profesional', re.I)
_RX_ARL = re.compile(r'riesgos\s+laborales|\bARL\b|positiva\s+compa|sura\s+riesgos|riesgos\s+sura', re.I)
_RX_COMUN = re.compile(r'enfermedad[\s_]*general|origen\s+com[uú]n|presunto\s+origen[\s\S]{0,40}com[uú]n', re.I)

def _clasificar(texto: str, asunto: str):
    low = f"{asunto}\n{texto}".lower()
    low = re.sub(r'incapacidades\s+y\s*/\s*o\s+licencias?\s+de\s+maternidad', ' ', low)
    adv: List[str] = []
    if "licencia" in low and "paternidad" in low: return ORIGEN_COMUN, CONT_PATERNIDAD, "1", TRAMITE_PATERNIDAD, "LICENCIA PATERNIDAD", ["Licencia de paternidad detectada"]
    if "licencia" in low and "maternidad" in low: return ORIGEN_COMUN, CONT_MATERNIDAD, "1", TRAMITE_MATERNIDAD, "LICENCIA MATERNIDAD", ["Licencia de maternidad detectada"]
    if (_RX_LABORAL.search(texto) or _RX_ARL.search(texto)) and not _RX_COMUN.search(texto):
        adv.append("Origen laboral (ARL) detectado: verificar contingencia")
        return ORIGEN_LABORAL, CONT_LABORAL, "1", TRAMITE_LABORAL, "ORIGEN LABORAL ARL", adv
    if re.search(r'accidente\s+de\s+tr[aá]nsito|FURIPS|SOAT', texto, re.I): adv.append("Posible accidente de tránsito: puede requerir FURIPS")
    return ORIGEN_COMUN, CONT_COMUN, "1", TRAMITE_COMUN, "", adv

def _reparar_fechas(fi: str, ff: str, dl: Optional[int]):
    if not (fi and ff and dl and 1 <= dl <= 366): return fi, ff, False
    try:
        d_i = datetime.strptime(fi, "%Y-%m-%d")
        d_f = datetime.strptime(ff, "%Y-%m-%d")
    except ValueError: return fi, ff, False
    if (d_f - d_i).days + 1 == dl: return fi, ff, False
    hoy = datetime.now()
    cerca = lambda d: abs((d - hoy).days) <= 200
    lejos = lambda d: abs((d - hoy).days) >= 365
    if lejos(d_i) and cerca(d_f): return (d_f - timedelta(days=dl - 1)).strftime("%Y-%m-%d"), ff, True
    if cerca(d_i) and lejos(d_f): return fi, (d_i + timedelta(days=dl - 1)).strftime("%Y-%m-%d"), True
    return fi, ff, False

def _reparar_anio(fi: str, ff: str, ref: datetime) -> Tuple[str, str, bool]:
  
    try:
        d_i = datetime.strptime(fi, "%Y-%m-%d")
        d_f = datetime.strptime(ff, "%Y-%m-%d")
    except ValueError:
        return fi, ff, False

    # Solo corregir si el año es absurdo (más de 5 años en el futuro)
    if d_i.year <= datetime.now().year + 5:
        return fi, ff, False

    for anio in (datetime.now().year, datetime.now().year - 1):
        try:
            nuevo_i = d_i.replace(year=anio)
            nuevo_f = d_f.replace(year=anio + (d_f.year - d_i.year))
        except ValueError:
            continue
        if 2000 <= nuevo_i.year <= datetime.now().year + 5:
            return nuevo_i.strftime("%Y-%m-%d"), nuevo_f.strftime("%Y-%m-%d"), True
    return fi, ff, False



def _registros_de_datos(d, texto: str, ctx, pagina: int, cedula_heredada: str = None, nombre_heredado: str = None):
    adv_base: List[str] = []
    pend: List[str] = []

    ced = _dig(d.cedula) or _dig(cedula_heredada or "")
    anc = bool(getattr(d, "cedula_anclada", False)) or (cedula_heredada is not None)
    cc = ctx.cedula_correo
    nombre_final = d.nombre or nombre_heredado

    if ced and len(ced) == 11:
        ced = ced[:10]
        anc = False

    if ced and not _cedula_colombiana_valida(ced):
        adv_base.append(f"Cédula leída ({ced}) no parece válida; se descarta")
        ced, anc = None, False

    votos = getattr(ctx, "votos_ced", None) or Counter()
    if ced and votos and ced not in ctx.nums_correo:
        mejor_v, cnt_v = votos.most_common(1)[0]
        if mejor_v != ced and len(mejor_v) == len(ced) and _hamming(mejor_v, ced) <= 2 and cnt_v > votos.get(ced, 0):
            adv_base.append(f"Cédula corregida por consenso entre páginas ({ced}→{mejor_v})")
            ced, anc = mejor_v, True

    if ced and ced in ctx.nums_correo:
        anc = True
    elif ced and cc and ced != cc and len(ced) == len(cc) and _hamming(ced, cc) <= 2:
        adv_base.append(f"Cédula corregida con la del correo ({ced}→{cc})")
        ced, anc = cc, True

    if not ced or not (6 <= len(ced) <= 10):
        if cc:
            adv_base.append("Cédula tomada del texto del correo")
            ced, anc = cc, True
        else:
            pend.append("Cédula no legible")
    elif EXIGIR_CEDULA_ANCLADA and not anc:
        pend.append("Cédula sin etiqueta confiable")
    elif cc and ced != cc and anc:
        adv_base.append(f"La cédula del documento ({ced}) difiere de la del correo ({cc})")

    if not nombre_final: adv_base.append("Nombre no legible")

    pares = list(dict.fromkeys(d.pares or []))
    if not pares and ctx.pares_correo and len(ctx.pares_correo) == 1:
        pares = list(ctx.pares_correo)
        adv_base.append("Fechas tomadas del texto del correo")
    if not pares: pend.append("Fechas no legibles")

    if pares:
        pares_reparados = []
        for fi, ff in pares:
            fi2, ff2, rep_anio = _reparar_anio(fi, ff, ctx.ref)
            if rep_anio:
                adv_base.append(f"Año corregido en fechas ({fi}→{fi2}, {ff}→{ff2})")
            pares_reparados.append((fi2, ff2))
        pares = pares_reparados

    origen, cont, atenc, tram, obs, adv_cls = _clasificar(texto, ctx.asunto)
    med_nom, med_rm = _extraer_medico(texto)
    diag = (d.diagnostico or "9999").replace(".", "").upper()
    if not d.diagnostico: adv_base.append("Diagnóstico no legible → se asigna 9999")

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

        if f_i.year < 2000 or f_i.year > datetime.now().year + 5:
            pend.append(f"Fecha inicio fuera de rango ({fi})")
        elif calc < 1:
            pend.append("Fecha fin menor a fecha inicio")
        elif calc > 366:
            adv.append(f"Rango de fechas inusual ({calc} días); se conserva")
        elif dl is not None and dl != calc:
            pend.append(f"Días leídos ({dl}) no coinciden con las fechas ({calc})")
        elif not pend or len(pares) > 1:
            if pend: adv.append("Otro bloque de fechas de la página tuvo problemas: " + "; ".join(pend))
            regs.append((RegistroQuala(cedula=ced, nombre=nombre_final, fecha_inicio=fi, fecha_fin=ff, dias_incapacidad=calc, diagnostico=diag, origen_enfermedad=origen, tipo_contingencia=cont, tipo_atencion=atenc, tramite=tram, observ=obs, txtmednom=med_nom, txtmedrm=med_rm, txtmednumide=med_rm, advertencias=adv, paginas=[pagina]), (2 if ced in ctx.nums_correo else 0) + (1 if anc else 0)))

    if regs and not any(p.startswith("Cédula") for p in pend): return regs, []
    return ([] if any(p.startswith("Cédula") for p in pend) else regs), pend


def _misma_persona(a: RegistroQuala, b: RegistroQuala) -> bool:
    if (a.fecha_inicio, a.fecha_fin) != (b.fecha_inicio, b.fecha_fin): return False
    if a.cedula == b.cedula: return True
    na, nb = set((a.nombre or "").split()), set((b.nombre or "").split())
    if _hamming(a.cedula or "", b.cedula or "") <= 2 and (not na or not nb or len(na & nb) >= 2): return True
    return bool(na and na == nb)

_STOP_LIC = _STOP_FALLBACK | {"HORAS", "DIAS", "DÍAS", "VIA", "VENTAS", "QUALA", "LICENCIA", "PATERNIDAD", "AUTOSERVICIOS", "REMUNERADA"}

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

_EXT_IMG = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".gif", ".heic", ".heif")

def _html_a_texto(h: str) -> str:
    h = re.sub(r'(?is)<(script|style).*?</\1>', ' ', h)
    h = re.sub(r'(?i)<br\s*/?>|</p>|</div>|</tr>', '\n', h)
    return _html.unescape(re.sub(r'<[^>]+>', ' ', h))

def _expandir_archivos(archivos, profundidad: int = 0):
    out, avisos = [], []
    for nombre, data in archivos:
        if not data: continue
        low = (nombre or "").lower()
        try:
            if isinstance(data, str): out.append((nombre, data, "txt"))
            elif b"%PDF-" in data[:1024]:
                # PDFs con bytes basura antes de la cabecera también son válidos
                out.append((nombre, data[data.find(b"%PDF-"):], "pdf"))
            elif zipfile.is_zipfile(io.BytesIO(data)):
                z = zipfile.ZipFile(io.BytesIO(data))
                names = z.namelist()
                if "word/document.xml" in names:
                    xml = z.read("word/document.xml").decode("utf-8", "ignore")
                    xml = re.sub(r'</w:p>', '\n', xml)
                    txt = _html.unescape(re.sub(r'<[^>]+>', '', xml)).strip()
                    if txt: out.append((nombre, txt, "txt"))
                    media = [n for n in names if n.startswith("word/media/")][:12]
                    for n in media: out.append((f"{nombre}:{Path(n).name}", z.read(n), "img"))
                elif profundidad < MAX_PROFUNDIDAD:
                    sub = [(Path(n).name, z.read(n)) for n in names if not n.endswith("/")]
                    o2, a2 = _expandir_archivos(sub, profundidad + 1)
                    out += o2
                    avisos += a2
                else: avisos.append(f"'{nombre}': zip anidado demasiado profundo")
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
            elif low.endswith(".msg"): avisos.append(f"'{nombre}': formato .msg no soportado (reenviar como PDF o imagen)")
            elif low.endswith((".txt", ".csv")): out.append((nombre, data.decode("utf-8", "ignore"), "txt"))
            elif low.endswith((".html", ".htm")): out.append((nombre, _html_a_texto(data.decode("utf-8", "ignore")), "txt"))
            else:
                try:
                    Image.open(io.BytesIO(data)).verify()
                    out.append((nombre, data, "img"))
                except Exception:
                 
                    try:
                        dd = fitz.open(stream=data)
                        if dd.page_count > 0:
                            out.append((nombre, dd.convert_to_pdf(), "pdf"))
                        else:
                            avisos.append(f"'{nombre}': sin páginas")
                        dd.close()
                    except Exception:
                        avisos.append(f"'{nombre}': formato no soportado (cabecera={data[:8]!r}, {len(data)} bytes)")
        except Exception as e: avisos.append(f"'{nombre}': no se pudo abrir ({e})")
    return out, avisos

def _abrir_pdf(data: bytes, passwords: List[str]):
    doc = fitz.open(stream=data, filetype="pdf")
    if doc.needs_pass:
        for p in passwords:
            if doc.authenticate(p): return doc
        doc.close()
        return None
    return doc

def _paginas_texto(out, texto: str):
    lineas = []
    for ln in texto.splitlines(): lineas += textwrap.wrap(ln, 110) or [""]
    for k in range(0, len(lineas), 70):
        pg = out.new_page()
        pg.insert_textbox(fitz.Rect(36, 36, 559, 806), "\n".join(lineas[k:k + 70]), fontsize=8)

def _armar_pdf_unico(items, passwords: List[str]) -> Tuple[bytes, List[str]]:
    if not fitz: raise OcrNoDisponible("PyMuPDF no está instalado.")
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
                if data.strip(): _paginas_texto(out, data)
            else:
                img = Image.open(io.BytesIO(data))
                n = getattr(img, "n_frames", 1)
                if n > 1:
                    frames = []
                    for i in range(min(n, 10)):
                        img.seek(i)
                        frames.append(img.convert("RGB"))
                else: frames = [ImageOps.exif_transpose(img).convert("RGB")]
                for fr in frames:
                    if min(fr.size) < 600: continue
                    fr.thumbnail((3000, 3000))
                    buf = io.BytesIO()
                    fr.save(buf, "JPEG", quality=85)
                    pg = out.new_page(width=fr.width * 72 / _OCR_DPI, height=fr.height * 72 / _OCR_DPI)
                    pg.insert_image(pg.rect, stream=buf.getvalue())
        except Exception as e: avisos.append(f"'{nombre}': no se pudo leer ({e})")
    pdf = out.tobytes(garbage=3, deflate=True)
    out.close()
    return pdf, avisos

def _cedula_correo(asunto: str, cuerpo: str) -> Optional[str]:
    m = re.search(r'(?:c[eé]dula(?:\s+de\s+ciudadan[ií]a)?|\bc\.?c\.?|documento|identificaci[oó]n)\s*(?:n[°ºo.]*)?\s*[:#-]?\s*' + _NUM, cuerpo or "", re.I)
    if m and 6 <= len(_dig(m.group(1))) <= 11 and _dig(m.group(1)) not in _NITS_EMPLEADOR: return _dig(m.group(1))
    cands = {_dig(x) for x in re.findall(r'(?<![\d.])\d{7,11}(?![\d.])', asunto or "")}
    cands -= _NITS_EMPLEADOR
    return cands.pop() if len(cands) == 1 else None

def _pares_correo(cuerpo: str, asunto: str = "", ref: Optional[datetime] = None):
    pares = []
    for m in re.finditer(r'Del?\s+(' + _FECHA_ANY + r')\s*[,\-–]?\s*(?:al|hasta|a)\s+(' + _FECHA_ANY + r')', cuerpo or "", re.I):
        a, b = _parse_fecha(m.group(1)), _parse_fecha(m.group(2))
        if a and b and (a, b) not in pares: pares.append((a, b))
    if not pares and asunto:
        hoy = ref or datetime.now()
        for m in re.finditer(r'(?<!\d)(\d{1,2})\s*(?:-|–|al)\s*(\d{1,2})\s*(' + _MES_RX + r')(?![A-Za-z])', asunto, re.I):
            mes = _mes_num(m.group(3))
            if not mes: continue
            try:
                a = datetime(hoy.year, mes, int(m.group(1)))
                b = datetime(hoy.year, mes, int(m.group(2)))
            except ValueError:
                continue
            if a > hoy + timedelta(days=31):
                a, b = a.replace(year=a.year - 1), b.replace(year=b.year - 1)
            par = (a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d"))
            if b >= a and par not in pares: pares.append(par)
    return pares

def _ref(fecha_recepcion) -> datetime:
    try: return datetime.strptime(fecha_recepcion, "%Y-%m-%d")
    except Exception: return datetime.now()


_RX_BASURA_NATIVA = re.compile(
    r'<\|?ref\|?>|<\|?box\|?>|<\|?text\|?>|\[\[\s*\d+\s*,\s*\d+\s*\]\]|'
    r'\b(?:obj|endobj|stream|endstream|xref|trailer)\b',
    re.I,
)


def _texto_nativo_util(t: str) -> bool:
    if not t:
        return False
    s = t.strip()
    if len(s) < 40:
        return False
    if _RX_BASURA_NATIVA.search(s):
        return False
    palabras = re.findall(r'[A-Za-zÁÉÍÓÚáéíóúñÑ]{4,}', s)
    if len(palabras) < 5:
        return False
    raros = sum(1 for c in s if not (c.isalnum() or c.isspace() or c in ".,;:()/-_áéíóúñÁÉÍÓÚÑ"))
    if raros / max(len(s), 1) > 0.4:
        return False
    return True





def _cobertura_imagen(page) -> float:
    """Fracción de la página cubierta por imágenes (0-1)."""
    try:
        area = page.rect.width * page.rect.height
        if area <= 0: return 0.0
        tot = 0.0
        for inf in page.get_image_info():
            r = fitz.Rect(inf["bbox"]) & page.rect
            tot += max(0.0, r.width) * max(0.0, r.height)
        return min(1.0, tot / area)
    except Exception:
        return 1.0 if page.get_images() else 0.0


def _pagina_en_blanco(page) -> bool:
    """Blanco = casi sin tinta RELATIVA al color del papel (una foto clara ya no se descarta)."""
    try:
        if len((page.get_text("text") or "").strip()) > 60: return False
        pix = page.get_pixmap(dpi=72, colorspace=fitz.csGRAY)
        data = bytes(pix.samples)
        if not data: return True
        muestra = sorted(data[::11])
        papel = muestra[int(len(muestra) * 0.7)]       # percentil 70 ≈ color del papel
        umbral = max(1, papel - 45)
        oscuros = len(data.translate(None, bytes(range(umbral, 256))))
        return oscuros / len(data) < 0.004
    except Exception:
        return False


def _rotacion_necesaria(img, deadline: float = None) -> int:
    chico = img.copy()
    chico.thumbnail((1100, 1100))
    s0 = _score_rot(chico, 0, deadline)
    if s0 >= 25:
        return 0
    sc = {0: s0}
    for r in (90, 270, 180):
        sc[r] = _score_rot(chico, r, deadline)
        if sc[r] >= 25:
            break
    mejor = max(sc, key=lambda r: sc[r])
    if mejor != 0 and sc[mejor] < max(4, sc[0] * 1.5):   # antes 6
        return 0
    return mejor


def _leer_pagina(page, t_soft: float, t_hard: float, rapido: bool = False):
    nativo = page.get_text("text") or ""
    try:
        for w in page.widgets() or []:
            if w.field_value: nativo += f"\n{w.field_value}\n"
    except Exception: pass
    if _es_ruido_de_calendario(nativo): nativo = ""
    util = _texto_nativo_util(nativo)
    cands = [nativo] if util else []
    score_nat = _puntaje_campos(nativo) if util else 0
    # Texto nativo real y largo: no se gasta OCR en la página
    suficiente = util and len(nativo.strip()) >= 300 and _cobertura_imagen(page) < 0.6
    info: dict = {}
    ocr_textos: List[str] = []

    if not suficiente and (not util or (score_nat < 4 and page.get_images())):
        if not util and _pagina_en_blanco(page):
            return None, "", True, 0                 # hoja en blanco: se ignora sin aviso
        if rapido:
            info["rot"] = 0                          # sin detección de rotación en lectura rápida
        verificar_ocr()
        ocr = _ocr_pagina_variantes(page, 1, info, 0, t_hard)
        ocr_textos = [o for o in ocr if o and o.strip()]
        if not rapido and _puntaje_campos(ocr[0]) < 5 and time.monotonic() < t_soft:
            n = 5 if (_RX_CERT.search(ocr[0]) or len(ocr[0]) < 1500) else 2
            if _carga_alta(): n = min(n, 3)
            extra = _ocr_pagina_variantes(page, n, info, 1, t_hard)
            ocr_textos += [e for e in extra if e and e.strip() and e not in ocr_textos]
            if ocr_textos:
                mejor = max(ocr_textos, key=lambda x: (_puntaje_campos(x), len(x.strip())))
                ocr = [mejor] + [x for x in ocr_textos if x is not mejor]
        if not cands or _puntaje_campos(ocr[0]) > score_nat: cands = ocr

    rot = int(info.get("rot", 0) or 0)
    if not cands: return None, "", False, rot
    texto = cands[0]
    legible = len(re.findall(r'[A-Za-zÁÉÍÓÚáéíóúñÑ]{4,}', texto)) >= 15
    d = _extraer_datos_cached(texto)
    sc = _puntaje_campos(texto)
    poco = sc < 5 and (_RX_CERT.search(texto) or len(texto) < 1500)
    if (not rapido and d is not None and len(texto) < 9000 and time.monotonic() < t_soft
            and ((d.pares and (sc < 6 or page.get_images())) or poco)):
        try:
            verificar_ocr()
            lista = [texto] + [e for e in ocr_textos if e != texto]
            if len(lista) < 3 and not _carga_alta():
                extra = _ocr_pagina_variantes(page, 4, info, 1, t_hard)
                lista += [e for e in extra if e and e.strip() and e not in lista]
            if len(lista) > 1:
                d = _extraer_datos_votando(lista)
        except OcrNoDisponible:
            raise
        except Exception as e:
            logger.warning("Votación OCR falló (pág. %s): %s", page.number, e)
    return d, texto, legible, rot


def _leer_pagina_worker(pdf: bytes, i: int, t_soft: float, t_hard: float, rapido: bool = False):
    if time.monotonic() >= t_hard:
        return (None, "", False, 0)
    d = fitz.open(stream=pdf, filetype="pdf")
    try:
        return _leer_pagina(d[i], t_soft, t_hard, rapido)
    finally:
        d.close()


def _lanzar_paginas(pdf: bytes, idxs, t_soft: float, t_hard: float, rapido: bool):
    return {i: _OCR_POOL.submit(_leer_pagina_worker, pdf, i, t_soft, t_hard, rapido) for i in idxs}


def _recoger_paginas(futs: dict, t_hard: float, lecturas: dict, sin_leer: list):
    for i, f in futs.items():
        try:
            lecturas[i] = f.result(timeout=max(1, t_hard - time.monotonic() + 15))
        except OcrNoDisponible:
            for g in futs.values(): g.cancel()
            raise
        except FutTimeout:
            f.cancel()
            lecturas[i] = (None, "", False, 0)
            sin_leer.append(i + 1)
        except Exception:
            lecturas[i] = (None, "", False, 0)
        if lecturas[i][0] is None and not lecturas[i][1] and not lecturas[i][2] and time.monotonic() >= t_hard:
            sin_leer.append(i + 1)


_RX_NACIDO = re.compile(r'CERTIFICADO\s+DE\s+NACIDO\s+VIVO|REGISTRO\s+CIVIL\s+DE\s+NACIMIENTO|ANTECEDENTE\s+PARA\s+EL\s+REGISTRO|REGISTRO\s+CIVIL', re.I)

def _licencia_por_nacimiento(textos: List[str], ctx):
    """Licencia de paternidad/maternidad a partir de certificado de nacido vivo / registro civil."""
    full = "\n".join(t for t in textos if t)
    if not _RX_NACIDO.search(full): return []
    full_l = _limpiar_texto(full)
    m = re.search(r'FECHA\s+DEL\s+NACIMIENTO[\s\S]{0,80}?(\d{4}-\d{2}-\d{2})', full_l, re.I)
    nac = m.group(1) if m else None
    if not nac:
        for x in re.findall(r'(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)', full_l):
            nac = x; break
    if not nac: return []
    madre = None
    m = re.search(r'IDENTIFICACI[OÓ]N\s+DE\s+LA\s+MADRE[\s\S]{0,160}?(\d{7,11})', full_l, re.I)
    if m: madre = _dig(m.group(1))
    padre = None
    cnt = Counter(_dig(x) for x in re.findall(r'(?<![A-Za-z])C\s*[CG]\s*N?[oO.]*\s*[:.]?\s*(\d{9,11})(?!\d)', full_l))
    for n in list(cnt):
        if madre and (_hamming(n, madre) <= 2 or n.endswith(madre) or madre.endswith(n)): del cnt[n]
    if cnt: padre = cnt.most_common(1)[0][0]
    low = f"{ctx.asunto}\n{getattr(ctx, 'cuerpo', '')}".lower()
    adv = []
    cands = {x for x in (madre, padre) if x}
    en_correo = [x for x in cands if x in ctx.nums_correo]
    if "maternidad" in low and madre: tipo, ced = "M", madre
    elif "paternidad" in low and padre: tipo, ced = "P", padre
    elif en_correo: ced = en_correo[0]; tipo = "M" if ced == madre else "P"
    elif padre: tipo, ced = "P", padre; adv.append("Tipo de licencia inferido (paternidad): confirmar")
    elif madre: tipo, ced = "M", madre; adv.append("Tipo de licencia inferido (maternidad): confirmar")
    else: return []
    dias = DIAS_LICENCIA_PATERNIDAD if tipo == "P" else DIAS_LICENCIA_MATERNIDAD
    try:
        fi = nac
        ff = (datetime.strptime(fi, "%Y-%m-%d") + timedelta(days=dias - 1)).strftime("%Y-%m-%d")
    except ValueError: return []
    adv.append(f"Licencia de {'paternidad' if tipo == 'P' else 'maternidad'} por nacimiento ({nac}): fechas calculadas ({dias} días desde el nacimiento), verificar")
    reg = RegistroQuala(cedula=ced, nombre=None, fecha_inicio=fi, fecha_fin=ff, dias_incapacidad=dias, diagnostico="9999",
                        origen_enfermedad=ORIGEN_COMUN, tipo_contingencia=CONT_PATERNIDAD if tipo == "P" else CONT_MATERNIDAD,
                        tipo_atencion="1", tramite=TRAMITE_PATERNIDAD if tipo == "P" else TRAMITE_MATERNIDAD,
                        observ="LICENCIA PATERNIDAD" if tipo == "P" else "LICENCIA MATERNIDAD", advertencias=adv,
                        paginas=list(range(len(textos))))
    return [(reg, 1)]




_RX_PAGINA_FORMULA = re.compile(r'F[OÓ]RMULA\s+M[EÉ]DICA|PLAN\s+DE\s+MANEJO\s+EXTERNO|MEDICAMENTOS\s+POS', re.I)
_RX_CERT_EXPLICITO = re.compile(r'INCAPACIDAD\s+M[EÉ]DICA|CERTIFICADO\s+DE\s+INCAPACIDAD|INCAPACIDAD\s*/\s*LICENCIA', re.I)


def procesar_quala_correo_bytes(archivos, asunto: str = "", cuerpo: str = "", password: str = "", fecha_recepcion: str = "") -> ResultadoQuala:
    t0 = time.monotonic()
    t_hard = t0 + TIEMPO_MAX
    t_soft = t0 + TIEMPO_MAX * FRACCION_SUAVE

    _extr_cache.clear()
    _punt_cache.clear()
    _excl_cache.clear()
    _sind_cache.clear()
    _fech_cache.clear()
    res = ResultadoQuala(archivo=asunto or "correo")
    doc = None
    try:
        nums = {_dig(x) for x in re.findall(r'(?<![\d.])\d{1,3}(?:[.,]\d{3}){2}|\d{6,11}', f"{asunto} {cuerpo}")}
        nums = {n for n in nums if 6 <= len(n) <= 11} - _NITS_EMPLEADOR
        ctx = SimpleNamespace(ref=_ref(fecha_recepcion), nums_correo=nums, asunto=asunto or "", cuerpo=cuerpo or "", votos_ced=Counter(), cedula_correo=_cedula_correo(asunto, cuerpo), pares_correo=_pares_correo(cuerpo))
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
        diag_pag = []
        textos_cert, hay_hc, hay_cert = [], False, False

        # ---- Lectura en dos fases -------------------------------------------------
        n_leer = min(len(doc), MAX_PAGINAS)
        lecturas, sin_leer = {}, []
        n_ini = min(n_leer, 3)
        _recoger_paginas(_lanzar_paginas(pdf, range(n_ini), t_soft, t_hard, False), t_hard, lecturas, sin_leer)
        completo = any(l[0] is not None and _puntaje_obj(l[0]) >= 5 for l in lecturas.values())
        resto = list(range(n_ini, n_leer))
        if resto:
            # Si ya hay un certificado completo, el resto se lee rápido; si no, a fondo como antes.
            _recoger_paginas(_lanzar_paginas(pdf, resto, t_soft, t_hard, completo), t_hard, lecturas, sin_leer)
            if completo:
                escalar = [i for i in resto
                           if lecturas[i][1] and _RX_CERT_EXPLICITO.search(lecturas[i][1])
                           and not _RX_PAGINA_FORMULA.search(lecturas[i][1])]
                if escalar:   # otro posible certificado más adelante: lectura completa solo de esas páginas
                    _recoger_paginas(_lanzar_paginas(pdf, escalar, t_soft, t_hard, False), t_hard, lecturas, sin_leer)

        # ---- Pre-pasada: votos de cédula / nombre --------------------------------
        votos_ced, votos_nom = Counter(), Counter()
        pacientes_anclados = set()
        for i in range(n_leer):
            d_pre = lecturas[i][0]
            if d_pre is None: continue
            txt_i = lecturas[i][1] or ""
            if d_pre.cedula and 6 <= len(d_pre.cedula) <= 10 and getattr(d_pre, "cedula_anclada", False):
                votos_ced[d_pre.cedula] += 3 if re.search(r'Datos\s+de\s+Identificaci|Identificaci[oó]n\s+Sexo', txt_i, re.I) else 1
            ced_pl = _cedula_linea_paciente(txt_i)
            if ced_pl:
                votos_ced[ced_pl] += 5
                pacientes_anclados.add(ced_pl)
            if d_pre.nombre and len(d_pre.nombre.split()) >= 2 and not (set(d_pre.nombre.upper().split()) & _PALABRAS_NO_NOMBRE) and not (set(d_pre.nombre.upper().split()) & _STOP_FALLBACK):
                votos_nom[" ".join(d_pre.nombre.split())] += 1

        if sin_leer:
            avisos.append("Páginas sin leer por límite de tiempo (revisar manualmente): " + ", ".join(map(str, sorted(set(sin_leer)))))

        _full_doc = "\n".join(lecturas[i][1] for i in lecturas if lecturas[i][1])
        _meds = {_dig(x) for x in re.findall(r'\bReg(?:istro)?\.?(?:\s+(?:profesional|m[eé]dico))?\s*[:.]\s*[^\d\n]{0,60}\n?\s*(\d{1,3}(?:[.,]\d{3}){2}|\d{6,11})', _full_doc, re.I)}
        for _i in lecturas:
            _meds |= _cedulas_medico(lecturas[_i][1] or "")
        _meds.discard("")
        _meds -= pacientes_anclados          # una cédula anclada como paciente JAMÁS es de un médico
        for _m in _meds:
            votos_ced.pop(_m, None)
        ctx.votos_ced = votos_ced
        cedula_global = votos_ced.most_common(1)[0][0] if votos_ced else None
        nombre_global = votos_nom.most_common(1)[0][0] if votos_nom else None
        todos_textos = []

        ultima_cedula_valida = cedula_global
        ultimo_nombre_valido = nombre_global

        for i, page in enumerate(doc):
            if i >= MAX_PAGINAS:
                avisos.append(f"Se procesaron solo {MAX_PAGINAS} páginas")
                break
            try:
                d, texto, legible, rot = lecturas[i]
                if rot:
                    page.set_rotation((page.rotation + rot) % 360)
            except Exception as e:
                avisos.append(f"pág. {i + 1}: error leyendo ({e})")
                continue
            if d is None:
                if legible and not texto:
                    continue                      # hoja en blanco
                avisos.append(f"pág. {i + 1}: ilegible")
                continue

            todos_textos.append(texto)

            # Fórmulas médicas y planes de manejo no son certificados
            if _RX_PAGINA_FORMULA.search(texto) and not _RX_CERT_EXPLICITO.search(texto):
                continue

            d = SimpleNamespace(**vars(d))
            if d.cedula and d.cedula in _meds:
                d.cedula, d.cedula_anclada = None, False
            if d.cedula and 6 <= len(d.cedula) <= 10 and getattr(d, "cedula_anclada", False):
                ultima_cedula_valida = d.cedula
            elif cedula_global and len(votos_ced) == 1:
                d.cedula, d.cedula_anclada = cedula_global, True
            if d.nombre and len(d.nombre.split()) >= 2 and not (set(d.nombre.upper().split()) & _PALABRAS_NO_NOMBRE) and not (set(d.nombre.upper().split()) & _STOP_FALLBACK):
                ultimo_nombre_valido = d.nombre
            elif nombre_global and len(votos_ced) <= 1:
                d.nombre = nombre_global

            es_cert = bool(_RX_CERT.search(texto)) or bool(_RX_CERT.search(ctx.asunto or ""))

            es_cafam = "RECORD CLINICO" in texto.upper() and "CAFAM" in texto.upper()
            es_salud_casa = "SALUD EN CASA" in texto.upper() or "EMERGENCIAS MEDICAS DOMICILIARIAS" in texto.upper()
            es_sabana = "UNIVERSIDAD DE LA SABANA" in texto.upper()
            es_uros = "CLINICA UROS" in texto.upper() or "CLÍNICA UROS" in texto.upper()

            if es_cert:
                diag_pag.append(f"pág. {i+1}: ced={d.cedula} nom={d.nombre} fechas={d.pares} dias={d.dias_leidos} dx={d.diagnostico} txt={texto[:600]!r}")

            acepta = (
                es_cert or es_cafam or es_salud_casa or es_sabana or es_uros
                or bool(d.pares and d.cedula_anclada and d.dias_leidos is not None)
                or bool(d.pares and d.dias_leidos is not None and (d.cedula or ultima_cedula_valida))
            )
            if getattr(d, "pares_inferidos", False) and not es_cert:
                acepta = False

            if acepta and d.pares and (d.cedula or d.nombre or ultima_cedula_valida):
                regs, pend = _registros_de_datos(d, texto, ctx, i, cedula_heredada=ultima_cedula_valida, nombre_heredado=ultimo_nombre_valido)
                candidatos += regs
                if pend:
                    pend_all.append(f"pág. {i + 1}: {'; '.join(pend)}")
                hay_cert = True
            elif es_cert:
                textos_cert.append(texto)
                hay_cert = True
                if _RX_ORDEN_INCAP.search(texto) and not d.dias_leidos and not d.pares:
                    pend_all.append(f"pág. {i+1}: orden de incapacidad sin días legibles")
            elif _RX_HC.search(texto):
                hay_hc = True
            elif not legible:
                avisos.append(f"pág. {i + 1}: ilegible (podría ser una incapacidad)")

        if not candidatos:
            lic = _licencia_por_nacimiento(todos_textos, ctx)
            if lic:
                candidatos += lic
                hay_cert = True

        if not candidatos and textos_cert:
            texto = "\n".join(textos_cert)
            d = _extraer_datos_cached(texto)
            regs, pend = _registros_de_datos(d, texto, ctx, 0, cedula_heredada=ultima_cedula_valida, nombre_heredado=ultimo_nombre_valido)
            candidatos += regs
            if regs:
                regs[0][0].advertencias.append("Datos tomados de varias páginas")
            elif pend:
                pend_all.append("documento completo: " + "; ".join(pend))

        candidatos = _incapacidad_en_triage(doc, todos_textos, ctx) or candidatos
        candidatos = _corregir_cedulas(doc, candidatos, ctx)
        items_dd = _deduplicar(candidatos)
        regs = [r for r, _ in items_dd]
        pdf_final = doc.tobytes(garbage=3, deflate=True)
        res.pdf_base64 = base64.b64encode(pdf_final).decode()
        res.avisos = avisos

        if regs:
            regs[0].advertencias.extend(avisos)
            cedulas = sorted({r.cedula for r in regs})
            if len(cedulas) > 1:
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
                motivo = ("Solo historia clínica, falta el certificado de incapacidad" if hay_hc and not hay_cert else "No se detectó una incapacidad")
            if diag_pag:
                motivo += " | " + " ; ".join(diag_pag)
            if sin_leer:
                motivo += " | Hubo páginas sin leer por límite de tiempo"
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
        logger.info("Correo '%s' procesado en %.1f s", (asunto or "correo")[:60], time.monotonic() - t0)
    return res

def _anio_contexto(t: str, pos: int = 0) -> int:
    """Devuelve el año más probable para una fecha sin año, buscando un año cercano en el texto."""
    # 1) año explícito cerca de la posición
    for m in re.finditer(r'\b(20\d{2})\b', t[max(0, pos - 200): pos + 200]):
        return int(m.group(1))
    # 2) cualquier año en el documento
    anos = [int(x) for x in re.findall(r'\b(20\d{2})\b', t)]
    if anos:
        return Counter(anos).most_common(1)[0][0]
    # 3) fallback: año actual
    return datetime.now().year

def _parse_fecha_flex(s: str, t_ctx: str = "", pos: int = 0) -> Optional[str]:
    """Parsea fechas con o sin año. Si no hay año, lo infiere del contexto.
    Formatos: 01/12, 1-12, 01/DIC, 1 de diciembre, 01/12/2026, etc."""
    if not s:
        return None
    s = s.strip()
    # 1) intento normal (con año)
    f = _parse_fecha(s)
    if f:
        return f
    # 2) dd/mm sin año
    m = re.match(r'^(\d{1,2})[/\-.](\d{1,2})$', s)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = _anio_contexto(t_ctx, pos)
        try:
            return datetime(y, mo, d).strftime("%Y-%m-%d")
        except ValueError:
            return None
    # 3) dd/mes-texto sin año ("01 DIC", "1 de diciembre")
    m = re.match(r'^(\d{1,2})[\s/\-]*(?:de\s+)?([A-Za-zñ]{3,})\.?$', s, re.I)
    if m:
        d = int(m.group(1))
        mes_txt = m.group(2).lower()
        mo = _MESES.get(mes_txt[:3]) or _MESES.get(mes_txt)
        if mo:
            y = _anio_contexto(t_ctx, pos)
            try:
                return datetime(y, mo, d).strftime("%Y-%m-%d")
            except ValueError:
                return None
    return None
def _fechas_texto_natural(t: str) -> List[Tuple[str, str]]:
    """Detecta 'LUNES 30 DE NOVIEMBRE' / 'MARTES 01 DE DICIEMBRE' (sin año) y los empareja."""
    mes_rx = _MES_RX
    dia_sem = r'(?:(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)[,\s]+)?'
    patron_fecha = dia_sem + r'(\d{1,2})\s+(?:DE\s+)?(' + mes_rx + r')\.?(?:\s+(?:DE\s+)?(\d{4}))?'
    
    # Buscar etiquetas INICIO / FIN
    m_ini = re.search(r'(?:Fecha\s+)?(?:de\s+)?INICIO[\s:]*(' + patron_fecha + r')', t, re.I)
    m_fin = re.search(r'(?:Fecha\s+)?(?:de\s+)?FIN[\s:]*(' + patron_fecha + r')', t, re.I)
    
    pares = []
    if m_ini and m_fin:
        def _to_iso(mm):
            d = int(mm.group(1))
            mo = _MESES[mm.group(2).lower()[:3]] if mm.group(2).lower()[:3] in _MESES else _MESES.get(mm.group(2).lower())
            y = int(mm.group(3)) if mm.group(3) else _anio_contexto(t, mm.start())
            try:
                return datetime(y, mo, d).strftime("%Y-%m-%d")
            except ValueError:
                return None
        fi = _to_iso(m_ini.group(1) and re.match(patron_fecha, m_ini.group(1), re.I))
        ff = _to_iso(m_fin.group(1) and re.match(patron_fecha, m_fin.group(1), re.I))
        if fi and ff:
            pares.append((fi, ff))
    return pares



# Números que NUNCA son la cédula del paciente (médico, habilitación, NIT)
_RX_NO_PACIENTE = [
    r'Habilitaci[oó]n\s*:?[^\n]{0,70}?(?:\n\s*)?(\d{9,12})',
    r'\bNIT\W{0,5}(\d{8,11})',
    r'\bC\.?C\b\W{0,3}(\d{7,11})\s*\n\s*(?:N\S{0,2}\s*de\s+registro|Reg|M[EÉ]DIC)',
    r'\bR\.?\s?M\b\.?\s*:?\s*(\d{7,11})',
    r'\bREGISTRO\b\.?\s*:?\s*(\d{7,11})',
    r'Registro\s+M[eé]dico[^\n]{0,40}?\bCC\W{0,3}(\d{7,11})',
    r'Usua\w{0,3}\s*:\s*(\d{7,11})\s*-',
    r'C[eé]dula\s+de\s+Ciudadan[ií]a\s*(\d{7,11})\s*\n\s*M[EÉ]DIC',
    r'Profesional[^\n]{0,80}?\bCC\b\s*\n?\s*(\d{7,11})',
    r'\bReg\b\.?\s*:?\s*(\d{7,11})',
    r'\bDocumento\W{0,4}CC\W{0,4}(\d{7,11})\s*\n\s*Reg',
    r'Registro\s+Profesional\s*:?\s*(\d{7,11})',
    r'Identificaci[oó]n\s*:?\s*(\d{7,11})\s+Registro',
    r'Usuario\s*:\s*(\d{7,11})',
]

# Números con etiqueta de paciente (peso alto)
_RX_SI_PACIENTE = [
    r'(?<!de )\bDocumento\s*:?\s*(?:C\.?C\.?)?\s*[-:.]?\s*(\d{6,10})(?!\d)',
    r'N[uú]mero\s+(?:de\s+)?documento\W{0,5}(\d{6,10})(?!\d)',
    r'(?:Cotizante|Paciente|Afiliado)\s*:?\s*C\.?C\.?\W{0,3}(\d{6,10})(?!\d)',
    r'\bHISTORIA\s*:\s*(\d{6,10})(?!\d)',
    r'Historia\s+Cl[ií]nica\W{0,4}(\d{7,10})(?!\d)',
]

_RX_DIAS_TRIAGE = re.compile(
    r'(?:CIDAD|[EÉ]DICA)\s*(?:M[EÉ]DICA\s*)?(?:POR|DE)\s*\(?\s*(\d{1,2})\s*\)?\s*D[IÍ]AS', re.I)



def _releer_sin_sombras(page) -> str:
    """Lectura con el fondo normalizado, para fotos con sombras y marcas de lapicero."""
    import cv2
    import numpy as np
    pix = page.get_pixmap(dpi=200)
    g = np.array(Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L"))
    g = g[:g.shape[0] // 2]                        # el plan está en la mitad superior
    n = cv2.divide(g, cv2.GaussianBlur(g, (0, 0), 31), scale=240)
    return pytesseract.image_to_string(Image.fromarray(n), lang="spa+eng",
                                       config="--oem 1 --psm 6", timeout=_OCR_TIMEOUT) or ""


def _incapacidad_en_triage(doc, textos: List[str], ctx):
    """Une todas las páginas: el paciente está en una y los días en otra."""
    full = "\n".join(t for t in textos if t)
    if not re.search(r'HCRPTr|No\.?\s*Triage|Fecha\s+del\s+Triage|DE\s*TRIAGE', full, re.I):
        return []
    md = _RX_DIAS_TRIAGE.search(full)
    for i in range(min(len(doc), 4)):
        if md: break
        md = _RX_DIAS_TRIAGE.search(_releer_sin_sombras(doc[i]))
    mf = re.search(r'Fecha\s+del\s+Triage\W{0,5}(\d{1,2}/\d{1,2}/\d{4})', full, re.I)
    mc = re.search(r'\bDocumento\s*:?\s*(\d{6,10})(?!\d)', full, re.I)
    if not (md and mf and mc):
        return []
    dias, fi = int(md.group(1)), _parse_fecha(mf.group(1))
    if not fi or not 1 <= dias <= 30:
        return []
    ff = (datetime.strptime(fi, "%Y-%m-%d") + timedelta(days=dias - 1)).strftime("%Y-%m-%d")

    mn = re.search(r'Paciente\s*:\s*([A-ZÁÉÍÓÚÑ ]{8,60}?)\s+Edad', full)
    mx = re.search(r'Impresi[oó]n\s+Diagn[oó]stic[oa]\s*1\s*:?\s*([A-Z0]\d{2}[0-9X]?)', full, re.I)
    dx = mx.group(1).upper() if mx else "9999"
    if dx.startswith("0"):                      # el OCR lee la letra O como cero
        dx = "O" + dx[1:]

    reg = RegistroQuala(
        cedula=mc.group(1), nombre=" ".join(mn.group(1).split()) if mn else None,
        fecha_inicio=fi, fecha_fin=ff, dias_incapacidad=dias, diagnostico=dx,
        advertencias=["Incapacidad tomada de un reporte de triage, no de un certificado: verificar",
                      "Fecha de inicio tomada de la fecha del triage"],
        paginas=list(range(len(textos))))
    return [(reg, 1)]

def _votar_cedula(lecturas: List[str]) -> Tuple[Optional[str], bool, set]:
    """Vota la cédula entre varias lecturas OCR de la misma página.
    Devuelve (cedula, confiable, numeros_que_no_son_del_paciente)."""
    excl = set(_NITS_EMPLEADOR) | _CEDULAS_MEDICOS_EXPLICITAS
    for t in lecturas:
        for p in _RX_NO_PACIENTE:
            excl.update(m.group(1) for m in re.finditer(p, t, re.I))

    puntos, veces = Counter(), Counter()
    for t in lecturas:
        vistos = {}
        # Sin etiqueta: solo cédulas de 10 dígitos que empiezan por 1
        for n in re.findall(r'(?<![\d.,/\-])1\d{9}(?![\d.,/\-])', t):
            vistos[n] = 1
        for p in _RX_SI_PACIENTE:
            for m in re.finditer(p, t, re.I):
                vistos[m.group(1)] = 5
        for n, peso in vistos.items():
            if n not in excl:
                puntos[n] += peso
                veces[n] += 1

    if not puntos:
        return None, False, excl
    orden = puntos.most_common(2)
    ced = orden[0][0]
    empate = len(orden) > 1 and orden[1][1] == orden[0][1]
    return ced, veces[ced] >= 2 and not empate, excl


def _lecturas_cedula(page) -> List[str]:
    """Tres lecturas a 300 dpi. psm 4 y 11 recuperan celdas de tablas que psm 6 pierde."""
    pix = page.get_pixmap(dpi=300)
    g = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).convert("L")
    g = ImageOps.autocontrast(g, cutoff=2)
    out = []
    for psm in (4, 6, 11):
        try:
            out.append(pytesseract.image_to_string(
                g, lang="spa+eng", config=f"--oem 1 --psm {psm}", timeout=_OCR_TIMEOUT) or "")
        except Exception as e:
            logger.warning("Verificación de cédula falló (psm %s): %s", psm, e)
    return out


def _corregir_cedulas(doc, candidatos, ctx):
    cache, salida = {}, []
    for reg, sc in candidatos:
        lecturas = []
        for p in reg.paginas[:2]:
            if p not in cache:
                cache[p] = _lecturas_cedula(doc[p])
            lecturas += cache[p]
        ced, confiable, excl = _votar_cedula(lecturas)

        if reg.cedula in ctx.nums_correo:
            pass                                   # el correo confirma la cédula
        elif ced and confiable:
            if ced != reg.cedula:
                reg.advertencias.append(f"Cédula corregida por verificación ({reg.cedula}→{ced})")
                reg.cedula = ced
        elif reg.cedula in excl:
            logger.warning("Registro descartado: %s no es cédula de paciente", reg.cedula)
            reg.advertencias.append("Cédula del paciente no legible")
            continue
        else:
            reg.advertencias.append(f"Cédula {reg.cedula} sin confirmar: revisar")
        salida.append((reg, sc))
    return salida


# --- Falsa LICENCIA MATERNIDAD (título genérico de Nueva EPS) --------
# La última definición de _clasificar y _extraer_datos_cached había perdido
# la neutralización del título y el extractor Gomedisys.
_clasificar_base = _clasificar


def _clasificar(texto: str, asunto: str):
    return _clasificar_base(_neutralizar_titulo_licencia(texto), asunto)


def _extraer_datos_cached(t: str):
    k = _h(t)
    v = _extr_cache.get(k)
    if v is None:
        tt = _neutralizar_titulo_licencia(t or "")
        v = _extraer_datos_gomedisys(tt) if _es_gomedisys(tt) else _extraer_datos(tt)
        _cache_put(_extr_cache, k, v)
    return v




def _fecha_causacion(fecha_inicio: str) -> str:
    d = datetime.strptime(fecha_inicio, "%Y-%m-%d")
    return d.replace(day=calendar.monthrange(d.year, d.month)[1]).strftime("%Y-%m-%d")


def _normalizar_nit(nit: Optional[str]) -> str:
    """Deja solo dígitos; si no es un NIT permitido, usa Quala (comportamiento actual)."""
    n = re.sub(r'\D', '', nit or "")
    return n if n in NITS_PERMITIDOS else NIT_QUALA



def _insertar_en_bd(res: ResultadoQuala, fecha_recepcion: str, nit: str = NIT_QUALA) -> List[str]:
    nit = _normalizar_nit(nit)
    usuario_carga = {NIT_TALMA: "API_TALMA", NIT_DAVITA: "API_DAVITA"}.get(nit, "API_QUALA")
    errores: List[str] = []
    conn = pymssql.connect(server=os.getenv("DB_SERVER"), user=os.getenv("DB_USERNAME"), password=os.getenv("DB_PASSWORD"), database=os.getenv("DB_DATABASE"), login_timeout=30, autocommit=True)
    try:
        cursor = conn.cursor()
        for reg in res.registros:
            try:
                cedula = reg.cedula
                ultimos4 = cedula[-4:].lstrip("0") or "0"
                fi = datetime.strptime(reg.fecha_inicio, "%Y-%m-%d")
                no_radicacion = f"{ultimos4}{fi:%d%m%y}"
                with _db_lock:
                    cursor.execute("""SELECT COUNT(*) FROM RADICACIONES_RESULTADO_CARGA WHERE NO_RADICACION=%s AND NIT=%s AND NUMERO_IDENTIFICACION=%s AND CONVERT(DATE, FECHA_RECEPCION)=%s AND FECHA_INICIO_INCAPACIDAD=%s AND FECHA_FIN_INCAPACIDAD=%s""", (no_radicacion, nit, cedula, fecha_recepcion, reg.fecha_inicio, reg.fecha_fin))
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
                    """, (no_radicacion, nit, cedula, fecha_recepcion, reg.fecha_inicio, reg.fecha_fin, reg.dias_incapacidad, reg.diagnostico or "9999", reg.origen_enfermedad or "1", reg.tipo_contingencia or "1", reg.tipo_atencion or "1", reg.tramite or "1", reg.observ or "", reg.txtmednumide or "", reg.txtmednom or "", reg.txtmedrm or "", reg.txtmedtelcto or "", reg.txtnuminceps or "", _fecha_causacion(reg.fecha_inicio), usuario_carga))
                    row = cursor.fetchone()
                    if row: logger.info("Insertado %s (NIT %s) en SQL. Estado: %s", cedula, nit, row[0])
            except Exception as e:
                logger.error("Error insertando %s: %s", reg.cedula, e)
                errores.append(f"{reg.cedula}: {e}")
                reg.advertencias.append(f"Falló la BD: {e}")
    finally:
        conn.close()
    return errores



async def _procesar_y_guardar(archivos, asunto, cuerpo, password, fecha_recepcion, nit: str = NIT_QUALA) -> ResultadoQuala:
    nit = _normalizar_nit(nit)
    try: datetime.strptime(fecha_recepcion, "%Y-%m-%d")
    except ValueError: fecha_recepcion = datetime.now().strftime("%Y-%m-%d")
    res = await run_in_threadpool(procesar_quala_correo_bytes, archivos, asunto, cuerpo, password, fecha_recepcion)
    if res.exito and res.registros:
        try:
            errores = await run_in_threadpool(_insertar_en_bd, res, fecha_recepcion, nit)
            if errores and len(errores) == len(res.registros):
                res.exito, res.registros = False, []
                res.error = "Datos extraídos, pero falló la BD: " + "; ".join(errores)
        except Exception as e:
            logger.error("Error conectando a SQL Server: %s", e)
            res.exito, res.registros = False, []
            res.error = f"Datos extraídos, pero falló la BD: {e}"
    return res

@router.post("/procesar-quala-correo", response_model=ResultadoQuala)
async def procesar_quala_correo(files: List[UploadFile] = File(...), asunto: str = Form(""), cuerpo: str = Form(""), password: str = Form(""), fecha_recepcion: str = Form(""), nit: str = Form(NIT_QUALA)):
    archivos = [(f.filename or "adjunto", await f.read()) for f in files]
    return await _procesar_y_guardar(archivos, asunto, cuerpo, password, fecha_recepcion, nit)

@router.post("/procesar-quala", response_model=ResultadoQuala)
async def procesar_quala(file: UploadFile = File(...), asunto: str = Form(""), password: str = Form(""), incluir_pdf: bool = Form(False), fecha_recepcion: str = Form(""), nit: str = Form(NIT_QUALA)):
    contenido = await file.read()
    res = await _procesar_y_guardar([(file.filename or "adjunto", contenido)], asunto, "", password, fecha_recepcion, nit)
    if not incluir_pdf: res.pdf_base64 = None
    return res

@router.post("/procesar-talma", response_model=ResultadoQuala)
async def procesar_talma(file: UploadFile = File(...), asunto: str = Form(""), password: str = Form(""), incluir_pdf: bool = Form(False), fecha_recepcion: str = Form("")):
    contenido = await file.read()
    res = await _procesar_y_guardar([(file.filename or "adjunto", contenido)], asunto, "", password, fecha_recepcion, NIT_TALMA)
    if not incluir_pdf: res.pdf_base64 = None
    return res

@router.post("/procesar-davita-correo", response_model=ResultadoQuala)
async def procesar_davita_correo(files: List[UploadFile] = File(...), asunto: str = Form(""), cuerpo: str = Form(""),
                                 password: str = Form(""), fecha_recepcion: str = Form("")):
    archivos = [(f.filename or "adjunto", await f.read()) for f in files]
    return await _procesar_y_guardar(archivos, asunto, cuerpo, password, fecha_recepcion, NIT_DAVITA)

@router.post("/procesar-davita", response_model=ResultadoQuala)
async def procesar_davita(file: UploadFile = File(...), asunto: str = Form(""), password: str = Form(""),
                          incluir_pdf: bool = Form(False), fecha_recepcion: str = Form("")):
    contenido = await file.read()
    res = await _procesar_y_guardar([(file.filename or "adjunto", contenido)], asunto, "", password, fecha_recepcion, NIT_DAVITA)
    if not incluir_pdf: res.pdf_base64 = None
    return res