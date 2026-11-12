import re
from datetime import datetime

from app.models import IncapacidadData


# ============================================================
# UTILIDADES DE FECHA
# ============================================================
def _detectar_dayfirst(fechas: list, default: bool = True) -> bool:
    """
    Mira todas las fechas dd/mm/yyyy o mm/dd/yyyy del documento.
    - Si alguna tiene el primer número > 12  -> es DD/MM.
    - Si alguna tiene el segundo número > 12 -> es MM/DD.
    - Si todas son ambiguas se usa `default`.
    """
    for f in fechas:
        partes = f.split("/")
        if len(partes) != 3 or len(partes[0]) == 4:
            continue
        try:
            a, b = int(partes[0]), int(partes[1])
        except ValueError:
            continue
        if a > 12:
            return True
        if b > 12:
            return False
    return default


def _normalizar_fecha(fecha_str: str, dayfirst: bool = True):
    """Devuelve YYYY-MM-DD válido o None (nunca devuelve fechas imposibles)."""
    if not fecha_str:
        return None
    fecha_str = fecha_str.strip()
    formatos = (
        ["%Y/%m/%d", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"]
        if dayfirst
        else ["%Y/%m/%d", "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y"]
    )
    for fmt in formatos:
        try:
            return datetime.strptime(fecha_str, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


# ============================================================
# PARSER PRINCIPAL
# ============================================================
def extraer_datos_desde_pdf(texto_plano: str, eps: str = "QUALA") -> IncapacidadData:
    datos = IncapacidadData()
    datos.eps = eps
    eps_upper = eps.upper()

    # ── VALOR AUTORIZADO / PAGADO ─────────────────────────────
    match_valor = re.search(
        r"Valor\s*(?:Autorizado|Pagado)\s*\$?\s*([\d\.,]+)", texto_plano, re.IGNORECASE
    )
    if match_valor:
        valor_limpio = re.sub(r"[^\d]", "", match_valor.group(1))
        if valor_limpio.endswith("00"):
            datos.valor_pagado = int(valor_limpio[:-2] or 0)
        else:
            datos.valor_pagado = int(valor_limpio) if valor_limpio else 0

    # ── CAUSAL ────────────────────────────────────────────────
    if re.search(r"Iniciales\s+sin\s+valor", texto_plano, re.IGNORECASE):
        datos.causal = "Iniciales sin valor"
        datos.iniciales_sin_valor = True
    else:
        datos.causal = "Carga normal"

    # ============================================================
    # LÓGICA QUALA (tolerante a errores de OCR)
    # ============================================================
    if eps_upper == "QUALA":
        # Número de incapacidad: "INCAPACIDAD - ENFERMEDAD GENERAL No. 2026081111494198"
        match = (
            re.search(r"GENERAL\s+No\.?\s*:?\s*(\d{10,})", texto_plano, re.IGNORECASE)
            or re.search(r"\bNo\.\s*:?\s*(\d{10,})", texto_plano)
        )
        if match:
            datos.numero_solicitud = match.group(1)

        # Cédula del paciente (la primera "Identificación", no la del médico)
        match = re.search(
            r"Identificaci[óo0]n\s*:?\s*(?:CC|C\.C\.?)?\s*(\d{6,12})",
            texto_plano,
            re.IGNORECASE,
        )
        if match:
            datos.cedula = match.group(1)

        # NIT (del centro médico que emite el documento)
        match = re.search(r"\bNIT\.?\s*:?\s*([A-Z]?\s*\d{9,12})", texto_plano, re.IGNORECASE)
        if match:
            datos.nit_aportante = re.sub(r"[^\d]", "", match.group(1))

        # Fechas: "Desde: 11/08/2026 - Hasta: 12/08/2026" (tolera guiones largos/espacios)
        todas_fechas = re.findall(r"\d{2}/\d{2}/\d{4}", texto_plano)
        dayfirst = _detectar_dayfirst(todas_fechas, default=True)  # QUALA: DD/MM

        match_fechas = re.search(
            r"Desde\s*:?\s*(\d{2}/\d{2}/\d{4})\s*[-–—]*\s*Hasta\s*:?\s*(\d{2}/\d{2}/\d{4})",
            texto_plano,
            re.IGNORECASE,
        )
        if match_fechas:
            datos.fecha_inicio = _normalizar_fecha(match_fechas.group(1), dayfirst)
            datos.fecha_fin = _normalizar_fecha(match_fechas.group(2), dayfirst)
        else:
            fechas = re.findall(r"(\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2})", texto_plano)
            if len(fechas) >= 2:
                datos.fecha_inicio = _normalizar_fecha(fechas[0], dayfirst)
                datos.fecha_fin = _normalizar_fecha(fechas[1], dayfirst)

        # Días: "Días de incapacidad: 2 día(s)"
        match = re.search(r"D[ií]as\s+de\s+incapacidad\s*:?\s*(\d+)", texto_plano, re.IGNORECASE)
        if match:
            datos.dias_totales = int(match.group(1))
            datos.dias_pagar = int(match.group(1))
        else:
            match = re.search(
                r"Se\s+incapacita\s+por\s+(\d+)\s+d[ií]as?", texto_plano, re.IGNORECASE
            )
            if match:
                datos.dias_totales = int(match.group(1))
                datos.dias_pagar = int(match.group(1))
            else:
                match = re.search(r"D[ií]as\s+totales\s*:?\s*(\d+)", texto_plano, re.IGNORECASE)
                if match:
                    datos.dias_totales = int(match.group(1))
                match = re.search(
                    r"D[ií]as\s+(?:a\s+)?pagar\s*:?\s*(\d+)", texto_plano, re.IGNORECASE
                )
                if match:
                    datos.dias_pagar = int(match.group(1))

        # Diagnóstico CIE-10: "...genera la incapacidad: S934 Esguinces..." o "(S934)"
        match_dx = (
            re.search(
                r"genera\s+la\s+incapacidad\s*:?\s*([A-Z]\d{2,3}[A-Z0-9]?)\b",
                texto_plano,
                re.IGNORECASE,
            )
            or re.search(r"\(([A-Z]\d{3})\)", texto_plano)
        )
        if match_dx:
            datos.diagnostico = match_dx.group(1).upper()

    # ============================================================
    # LÓGICA SALUD TOTAL
    # ============================================================
    elif eps_upper == "SALUD TOTAL":
        # Número de solicitud (evitando capturar la palabra "DATOS")
        match = re.search(r"No\.?\s*([A-Z0-9]+)", texto_plano)
        if match and match.group(1).upper() not in ["DATOS", "DEL", "DE"]:
            datos.numero_solicitud = match.group(1)

        # Cédula
        match = re.search(r"C\s+(\d{8,12})", texto_plano)
        if not match:
            match = re.search(r"Identificaci[óo]n\s+(\d{8,12})", texto_plano)
        if match:
            datos.cedula = match.group(1)

        # NIT
        # 1. Intentar con la palabra "NIT"
        match = re.search(r"NIT\s*[A-Z]?\s*(\d{9,12})", texto_plano, re.IGNORECASE)
        if match:
            datos.nit_aportante = match.group(1)
        else:
            # 2. Patrón "N 900532504" (letra N sola)
            match = re.search(r"\bN\s+(\d{9,12})", texto_plano)
            if match:
                datos.nit_aportante = match.group(1)
            else:
                # 3. Cualquier número que parezca un NIT (9 a 12 dígitos)
                match = re.search(r"\b(\d{9,12})\b", texto_plano)
                if match:
                    datos.nit_aportante = match.group(1)

        # Fechas: el PDF de Salud Total viene normalmente como MM/DD/YYYY.
        # Si el documento contiene alguna fecha inequívoca (ej. 18/07/2026),
        # el detector ajusta el orden automáticamente.
        fechas = re.findall(r"(\d{2}/\d{2}/\d{4})", texto_plano)
        dayfirst = _detectar_dayfirst(fechas, default=False)  # Salud Total: MM/DD

        if len(fechas) >= 3:
            datos.fecha_inicio = _normalizar_fecha(fechas[1], dayfirst)
            datos.fecha_fin = _normalizar_fecha(fechas[2], dayfirst)
        elif len(fechas) >= 2:
            datos.fecha_inicio = _normalizar_fecha(fechas[0], dayfirst)
            datos.fecha_fin = _normalizar_fecha(fechas[1], dayfirst)

        # Seguridad: la fecha fin no puede ser anterior a la de inicio
        if datos.fecha_inicio and datos.fecha_fin and datos.fecha_fin < datos.fecha_inicio:
            datos.fecha_inicio = None
            datos.fecha_fin = None

        # Días Totales (pypdf a veces pega etiqueta y valor: "Días Totales2")
        match = re.search(r"D[ií]as\s*Totales\s*:?\s*(\d+)", texto_plano, re.IGNORECASE)
        if match:
            datos.dias_totales = int(match.group(1))

        # Días a Pagar
        match = re.search(r"D[ií]as\s*a\s*Pagar\s*:?\s*(\d+)", texto_plano, re.IGNORECASE)
        if match:
            datos.dias_pagar = int(match.group(1))
        elif datos.iniciales_sin_valor:
            datos.dias_pagar = 0

        # Número EPS (Contacto)
        match = re.search(r"Contacto\s*(\d+)", texto_plano)
        if match:
            datos.numero_eps = match.group(1)

    # ============================================================
    # LÓGICA GENÉRICA
    # ============================================================
    else:
        match = re.search(
            r"(?:No\.?|Número|Numero|Radicado)\s*:?\s*([A-Z0-9-]+)", texto_plano, re.IGNORECASE
        )
        if match:
            datos.numero_solicitud = match.group(1)

        match = re.search(
            r"(?:C\.?C\.?|Cédula|Cedula|Identificación|Identificacion|Documento)\s*:?\s*(\d{6,12})",
            texto_plano,
            re.IGNORECASE,
        )
        if match:
            datos.cedula = match.group(1)

        match = re.search(r"(?:NIT|Nit)\s*:?\s*[A-Z]?\s*(\d{9,12})", texto_plano, re.IGNORECASE)
        if match:
            datos.nit_aportante = match.group(1)

        fechas = re.findall(r"(\d{2}/\d{2}/\d{4})", texto_plano)
        dayfirst = _detectar_dayfirst(fechas, default=True)
        if len(fechas) >= 2:
            datos.fecha_inicio = _normalizar_fecha(fechas[0], dayfirst)
            datos.fecha_fin = _normalizar_fecha(fechas[1], dayfirst)

        match = re.search(
            r"(?:Días|Dias)\s*(?:Totales|totales)\s*:?\s*(\d+)", texto_plano, re.IGNORECASE
        )
        if match:
            datos.dias_totales = int(match.group(1))

        match = re.search(
            r"(?:Días|Dias)\s*(?:a\s*Pagar|a\s*pagar|Pagar|pagar)\s*:?\s*(\d+)",
            texto_plano,
            re.IGNORECASE,
        )
        if match:
            datos.dias_pagar = int(match.group(1))

    return datos