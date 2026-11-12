from typing import Optional
from app.models import ResultadoPDF
from app.services.azure_service import AzureService
from app.services.sp_service import SPService
import pyodbc
import os
from dotenv import load_dotenv

load_dotenv()

class ProcesadorIncapacidades:
    def __init__(self):
        self.azure = AzureService()
        self.sp_service = SPService()

    def _obtener_radicado_por_id(self, id_registro: int) -> Optional[str]:
        """
        Consulta la base de datos directamente para obtener el NO_RADICACION
        usando el ID insertado por el SP. (Plan de respaldo)
        """
        try:
            server = os.getenv("DB_SERVER")
            database = os.getenv("DB_DATABASE")
            username = os.getenv("DB_USERNAME")
            password = os.getenv("DB_PASSWORD")
            driver = os.getenv("DB_DRIVER", "{ODBC Driver 17 for SQL Server}")
            
            conn_str = f"DRIVER={driver};SERVER={server};DATABASE={database};UID={username};PWD={password}"
            conn = pyodbc.connect(conn_str)
            cursor = conn.cursor()
            
            cursor.execute("SELECT NO_RADICACION FROM VALIDACION_CORREO_SISTEMA WHERE ID = ?", id_registro)
            row = cursor.fetchone()
            conn.close()
            
            if row and row[0]:
                return str(row[0]).strip()
            return None
        except Exception as e:
            print(f"Error consultando respaldo de BD: {e}")
            return None

    def validar_datos(self, datos):
        if not datos.cedula:
            raise ValueError("No se pudo extraer la cédula del PDF")
        if not datos.nit_aportante:
            raise ValueError("No se pudo extraer el NIT del PDF")
        if not datos.fecha_inicio or not datos.fecha_fin:
            raise ValueError("No se pudieron extraer las fechas del PDF")

    def ejecutar_sp(self, datos) -> dict:
        return self.sp_service.ejecutar_sp(datos)

    def procesar_archivo_bytes(
        self,
        archivo_bytes: bytes,
        nombre_archivo: str,
        eps: str = "QUALA",
    ) -> ResultadoPDF:

        resultado = ResultadoPDF(archivo=nombre_archivo, eps=eps)
        ext = (
            nombre_archivo.lower().rsplit(".", 1)[-1]
            if "." in nombre_archivo
            else ""
        )

        try:
            datos = None

            # ── 1. PDF → parsear texto ────────────────────────
            if ext == "pdf":
                resultado.tipo_archivo = "pdf"
                try:
                    from io import BytesIO
                    from pypdf import PdfReader

                    reader = PdfReader(BytesIO(archivo_bytes))
                    texto = ""
                    for page in reader.pages:
                        texto += page.extract_text() or ""

                    from app.parser import extraer_datos_desde_pdf

                    datos = extraer_datos_desde_pdf(texto, eps=eps)
                except Exception as e_parse:
                    resultado.tipo_archivo = "pdf"
                    resultado.error = f"PDF no parseable: {e_parse}"
                    datos = None

            # ── 2. IMAGEN → sin parseo ────────────────────────
            elif ext in ("png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp"):
                resultado.tipo_archivo = "imagen"
                datos = None

            # ── 3. OTRO → sin parseo ──────────────────────────
            else:
                resultado.tipo_archivo = "otro"
                datos = None

            # ── 4. Si hay datos parseados → SP ────────────────
            if datos is not None:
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

                self.validar_datos(datos)

                sp = self.ejecutar_sp(datos)
                resultado.id_registro = sp.get("id_registro")
                resultado.mensaje = sp.get("mensaje")
                resultado.estado_carga = sp.get("estado_carga")
                resultado.no_radicacion_encontrado = sp.get("no_radicacion_encontrado")
                resultado.id_incapacidad_encontrada = sp.get("id_incapacidad_encontrada")
                resultado.es_prorroga = sp.get("es_prorroga", False)

                # 🔥 RESPALDO: Si el SP no devolvió el radicado, lo sacamos de la BD
                if not resultado.no_radicacion_encontrado and resultado.id_registro:
                    resultado.no_radicacion_encontrado = self._obtener_radicado_por_id(resultado.id_registro)

            # ── 5. Adjuntar a Azure ───────────────────────────
            if datos and datos.nit_aportante and datos.cedula:
                try:
                    nit = datos.nit_aportante
                    cedula = datos.cedula

                    # Si hay no_radicacion (ya sea del SP o del respaldo SQL)
                    if resultado.no_radicacion_encontrado:
                        nombre_pdf_rad = f"{resultado.no_radicacion_encontrado}.pdf"
                        
                        # ¿Existe en Azure?
                        if self.azure.existe_pdf(nit, cedula, nombre_pdf_rad):
                            # Descargar, fusionar y subir
                            pdf_existente = self.azure.descargar_pdf(nit, cedula, nombre_pdf_rad)
                            url = self.azure.fusionar_y_subir(
                                nit=nit,
                                cedula=cedula,
                                pdf_principal=archivo_bytes,
                                nombre_pdf_destino=nombre_pdf_rad,
                                pdf_anterior=pdf_existente,
                            )
                            resultado.pdf_adjuntado = True
                            resultado.url_azure = url
                        else:
                            # No existía, lo subimos con el nombre del radicado
                            url = self.azure.subir_soporte(
                                nit=nit,
                                cedula=cedula,
                                nombre_archivo=nombre_pdf_rad,
                                contenido=archivo_bytes,
                            )
                            resultado.pdf_adjuntado = True
                            resultado.url_azure = url
                    else:
                        # No hay radicado, se sube con el nombre original
                        url = self.azure.subir_soporte(
                            nit=nit,
                            cedula=cedula,
                            nombre_archivo=nombre_archivo,
                            contenido=archivo_bytes,
                        )
                        resultado.pdf_adjuntado = True
                        resultado.url_azure = url

                except Exception as e_adj:
                    resultado.error_adjuntado = f"Error adjuntando archivo: {e_adj}"

            resultado.exito = True
            return resultado

        except Exception as e:
            resultado.error = str(e)
            resultado.exito = False
            return resultado