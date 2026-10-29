from app.models import ResultadoPDF


def procesar_pdf_bytes(
    self,
    pdf_bytes: bytes,
    nombre_archivo: str,
    eps: str = "SALUD TOTAL",
) -> ResultadoPDF:

    resultado = ResultadoPDF(archivo=nombre_archivo)

    try:
        # 1. Extraer texto
        from io import BytesIO
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(pdf_bytes))
        texto = ""
        for page in reader.pages:
            texto += page.extract_text() or ""

        # 2. Parsear
        from app.parser import extraer_datos_desde_pdf
        datos = extraer_datos_desde_pdf(texto, eps=eps)

        resultado.numero_solicitud = datos.numero_solicitud
        resultado.cedula = datos.cedula
        resultado.nit_aportante = datos.nit_aportante
        resultado.fecha_inicio = datos.fecha_inicio
        resultado.fecha_fin = datos.fecha_fin
        resultado.dias_pagar = datos.dias_pagar
        resultado.dias_totales = datos.dias_totales
        resultado.eps = datos.eps
        resultado.causal = datos.causal
        resultado.valor_pagado = datos.valor_pagado

        # 3. Validar
        self.validar_datos(datos)

        # 4. Ejecutar SP
        sp = self.ejecutar_sp(datos)
        resultado.id_registro = sp['id_registro']
        resultado.mensaje = sp['mensaje']
        resultado.estado_carga = sp['estado_carga']
        resultado.no_radicacion_encontrado = sp['no_radicacion_encontrado']
        resultado.id_incapacidad_encontrada = sp['id_incapacidad_encontrada']
        resultado.es_prorroga = sp['es_prorroga']

        # 5. Adjuntar PDF en Azure si hay NO_RADICACION
        if sp['no_radicacion_encontrado'] and datos.nit_aportante and datos.cedula:
            try:
                nit = datos.nit_aportante
                cedula = datos.cedula
                nombre_pdf_rad = f"{sp['no_radicacion_encontrado']}.pdf"

                if not self.azure.existe_pdf(nit, cedula, nombre_pdf_rad):
                    resultado.error_adjuntado = "PDF de la radicación no existe en Azure"
                else:
                    pdf_actual = self.azure.descargar_pdf(nit, cedula, nombre_pdf_rad)
                    url = self.azure.fusionar_y_subir(
                        nit=nit,
                        cedula=cedula,
                        pdf_principal=pdf_actual,
                        nombre_pdf_destino=nombre_pdf_rad,
                        pdf_anterior=pdf_bytes,
                    )
                    resultado.pdf_adjuntado = True
                    resultado.url_azure = url
            except Exception as e_adj:
                resultado.error_adjuntado = f"Error adjuntando PDF: {e_adj}"

        resultado.exito = True
        return resultado

    except Exception as e:
        resultado.error = str(e)
        resultado.exito = False
        return resultado