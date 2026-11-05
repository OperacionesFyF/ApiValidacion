<<<<<<< HEAD
import re
from app.models import IncapacidadData

def extraer_datos_desde_pdf(texto_plano: str, eps: str = 'SALUD TOTAL') -> IncapacidadData:


    datos = IncapacidadData()
    datos.eps = eps
    
    eps_upper = eps.upper()
    
    # ============================================
    # LÓGICA ESPECÍFICA PARA SALUD TOTAL
    # ============================================
    if eps_upper == 'SALUD TOTAL':
        # Extraer causal
        if re.search(r'Iniciales\s+sin\s+valor', texto_plano, re.IGNORECASE):
            datos.causal = 'Iniciales sin valor'
            datos.iniciales_sin_valor = True
        else:
            datos.causal = 'Carga normal'
        
        # Número de solicitud
        match = re.search(r'No\.?\s*([A-Z0-9]+)', texto_plano)
        if match:
            datos.numero_solicitud = match.group(1)
        
        # Cédula
        match = re.search(r'C\s+(\d{8,12})', texto_plano)
        if match:
            datos.cedula = match.group(1)
        else:
            match = re.search(r'Identificaci[óo]n\s+(\d{8,12})', texto_plano)
            if match:
                datos.cedula = match.group(1)
        
        # NIT
        match = re.search(r'NIT\s*[A-Z]?\s*(\d{9,12})', texto_plano, re.IGNORECASE)
        if match:
            datos.nit_aportante = match.group(1)
        else:
            match = re.search(r'(?:NIT|N)\s*(\d{9,12})', texto_plano, re.IGNORECASE)
            if match:
                datos.nit_aportante = match.group(1)
        
        # Fechas
        fechas = re.findall(r'(\d{2}/\d{2}/\d{4})', texto_plano)
        if len(fechas) >= 3:
            def convertir_fecha(fecha_str):
                partes = fecha_str.split('/')
                mes, dia, anio = partes
                return f"{anio}-{mes}-{dia}"
            
            datos.fecha_inicio = convertir_fecha(fechas[1])
            datos.fecha_fin = convertir_fecha(fechas[2])
        
        # Días
        match = re.search(r'D[ií]as Totales\s+(\d+)', texto_plano)
        if match:
            datos.dias_totales = int(match.group(1))
        
        match = re.search(r'D[ií]as a Pagar\s+(\d+)', texto_plano)
        if match:
            datos.dias_pagar = int(match.group(1))
        elif datos.iniciales_sin_valor:
            datos.dias_pagar = 0
        match = re.search(r'Contacto\s*(\d+)', texto_plano)
        if match:
            datos.numero_eps = match.group(1)
        else:
            pass
    

    else:
        # Extraer causal
        if re.search(r'Iniciales\s+sin\s+valor', texto_plano, re.IGNORECASE):
            datos.causal = 'Iniciales sin valor'
            datos.iniciales_sin_valor = True
        else:
            datos.causal = 'Carga normal'
        
        # Número de solicitud
        match = re.search(r'(?:No\.?|Número|Numero|Radicado)\s*:?\s*([A-Z0-9-]+)', texto_plano, re.IGNORECASE)
        if match:
            datos.numero_solicitud = match.group(1)
        
        # Cédula
        match = re.search(r'(?:C\.?C\.?|Cédula|Cedula|Identificación|Identificacion|Documento)\s*:?\s*(\d{6,12})', texto_plano, re.IGNORECASE)
        if match:
            datos.cedula = match.group(1)
        
        # NIT
        match = re.search(r'(?:NIT|Nit)\s*:?\s*[A-Z]?\s*(\d{9,12})', texto_plano, re.IGNORECASE)
        if match:
            datos.nit_aportante = match.group(1)
        
        # Fechas
        fechas = re.findall(r'(\d{2}/\d{2}/\d{4})', texto_plano)
        if len(fechas) >= 2:
            def convertir_fecha(fecha_str):
                partes = fecha_str.split('/')
                try:
                    dia, mes, anio = partes
                    if int(dia) > 12:
                        return f"{anio}-{mes}-{dia}"
                    else:
                        mes, dia, anio = partes
                        return f"{anio}-{mes}-{dia}"
                except:
                    return None
            
            datos.fecha_inicio = convertir_fecha(fechas[0])
            datos.fecha_fin = convertir_fecha(fechas[1])
        
        # Días
        match = re.search(r'(?:Días|Dias)\s+(?:Totales|totales)\s*:?\s*(\d+)', texto_plano, re.IGNORECASE)
        if match:
            datos.dias_totales = int(match.group(1))
        
        match = re.search(r'(?:Días|Dias)\s+(?:a\s+Pagar|a\s+pagar|Pagar|pagar)\s*:?\s*(\d+)', texto_plano, re.IGNORECASE)
        if match:
            datos.dias_pagar = int(match.group(1))
        
        # Número EPS
        match = re.search(r'(\d{10,12})', texto_plano)
        if match and len(match.group(1)) >= 10:
            datos.numero_eps = match.group(1)
    
=======
import re
from app.models import IncapacidadData

def extraer_datos_desde_pdf(texto_plano: str, eps: str = 'SALUD TOTAL') -> IncapacidadData:

    datos = IncapacidadData()
    datos.eps = eps
    
    eps_upper = eps.upper()

    # ============================================
    # EXTRACCIÓN DEL VALOR AUTORIZADO / PAGADO (APLICA PARA TODAS)
    # ============================================
    # Busca "Valor Autorizado" o "Valor Pagado" seguido de números, puntos y comas
    match_valor = re.search(r'Valor\s+(?:Autorizado|Pagado)\s*\$?\s*([\d\.,]+)', texto_plano, re.IGNORECASE)
    if match_valor:
        valor_texto = match_valor.group(1)
        # Limpiar el texto: quitamos puntos y comas
        valor_limpio = re.sub(r'[^\d]', '', valor_texto)
        
        # Si el valor termina en "00" (ej: 5835400), dividimos por 100 para quitar los centavos
        if valor_limpio.endswith('00'):
            datos.valor_pagado = int(valor_limpio[:-2])
        else:
            datos.valor_pagado = int(valor_limpio)

    # ============================================
    # LÓGICA ESPECÍFICA PARA SALUD TOTAL
    # ============================================
    if eps_upper == 'SALUD TOTAL':
        # Extraer causal
        if re.search(r'Iniciales\s+sin\s+valor', texto_plano, re.IGNORECASE):
            datos.causal = 'Iniciales sin valor'
            datos.iniciales_sin_valor = True
        else:
            datos.causal = 'Carga normal'
        
        # Número de solicitud
        match = re.search(r'No\.?\s*([A-Z0-9]+)', texto_plano)
        if match:
            datos.numero_solicitud = match.group(1)
        
        # Cédula
        match = re.search(r'C\s+(\d{8,12})', texto_plano)
        if match:
            datos.cedula = match.group(1)
        else:
            match = re.search(r'Identificaci[óo]n\s+(\d{8,12})', texto_plano)
            if match:
                datos.cedula = match.group(1)
        
        # NIT
        match = re.search(r'NIT\s*[A-Z]?\s*(\d{9,12})', texto_plano, re.IGNORECASE)
        if match:
            datos.nit_aportante = match.group(1)
        else:
            match = re.search(r'(?:NIT|N)\s*(\d{9,12})', texto_plano, re.IGNORECASE)
            if match:
                datos.nit_aportante = match.group(1)
        
        # Fechas
        fechas = re.findall(r'(\d{2}/\d{2}/\d{4})', texto_plano)
        if len(fechas) >= 3:
            def convertir_fecha(fecha_str):
                partes = fecha_str.split('/')
                mes, dia, anio = partes
                return f"{anio}-{mes}-{dia}"
            
            datos.fecha_inicio = convertir_fecha(fechas[1])
            datos.fecha_fin = convertir_fecha(fechas[2])
        
        # Días
        match = re.search(r'D[ií]as Totales\s+(\d+)', texto_plano)
        if match:
            datos.dias_totales = int(match.group(1))
        
        match = re.search(r'D[ií]as a Pagar\s+(\d+)', texto_plano)
        if match:
            datos.dias_pagar = int(match.group(1))
        elif datos.iniciales_sin_valor:
            datos.dias_pagar = 0
        
        # Número EPS
        match = re.search(r'Contacto\s*(\d+)', texto_plano)
        if match:
            datos.numero_eps = match.group(1)
        else:
            # Para Salud Total, NO usar la cédula como número EPS
            pass
    
    # ============================================
    # LÓGICA GENÉRICA PARA OTRAS EPS
    # ============================================
    else:
        # Extraer causal
        if re.search(r'Iniciales\s+sin\s+valor', texto_plano, re.IGNORECASE):
            datos.causal = 'Iniciales sin valor'
            datos.iniciales_sin_valor = True
        else:
            datos.causal = 'Carga normal'
        
        # Número de solicitud
        match = re.search(r'(?:No\.?|Número|Numero|Radicado)\s*:?\s*([A-Z0-9-]+)', texto_plano, re.IGNORECASE)
        if match:
            datos.numero_solicitud = match.group(1)
        
        # Cédula
        match = re.search(r'(?:C\.?C\.?|Cédula|Cedula|Identificación|Identificacion|Documento)\s*:?\s*(\d{6,12})', texto_plano, re.IGNORECASE)
        if match:
            datos.cedula = match.group(1)
        
        # NIT
        match = re.search(r'(?:NIT|Nit)\s*:?\s*[A-Z]?\s*(\d{9,12})', texto_plano, re.IGNORECASE)
        if match:
            datos.nit_aportante = match.group(1)
        
        # Fechas
        fechas = re.findall(r'(\d{2}/\d{2}/\d{4})', texto_plano)
        if len(fechas) >= 2:
            def convertir_fecha(fecha_str):
                partes = fecha_str.split('/')
                try:
                    dia, mes, anio = partes
                    if int(dia) > 12:
                        return f"{anio}-{mes}-{dia}"
                    else:
                        mes, dia, anio = partes
                        return f"{anio}-{mes}-{dia}"
                except:
                    return None
            
            datos.fecha_inicio = convertir_fecha(fechas[0])
            datos.fecha_fin = convertir_fecha(fechas[1])
        
        # Días
        match = re.search(r'(?:Días|Dias)\s+(?:Totales|totales)\s*:?\s*(\d+)', texto_plano, re.IGNORECASE)
        if match:
            datos.dias_totales = int(match.group(1))
        
        match = re.search(r'(?:Días|Dias)\s+(?:a\s+Pagar|a\s+pagar|Pagar|pagar)\s*:?\s*(\d+)', texto_plano, re.IGNORECASE)
        if match:
            datos.dias_pagar = int(match.group(1))
        
        # Número EPS
        match = re.search(r'(\d{10,12})', texto_plano)
        if match and len(match.group(1)) >= 10:
            datos.numero_eps = match.group(1)
    
>>>>>>> bd3973a4b2c5f5f8a9d20bffb1c156613eafc641
    return datos