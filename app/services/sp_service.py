import pymssql
import os
from dotenv import load_dotenv
from pathlib import Path
from typing import Dict, Any

# Cargar .env explícitamente
load_dotenv(Path(__file__).resolve().parents[2] / ".env")

class SPService:
    def __init__(self):
        self.server = os.getenv("DB_SERVER")
        self.database = os.getenv("DB_DATABASE")
        self.username = os.getenv("DB_USERNAME")
        self.password = os.getenv("DB_PASSWORD")
        
        if not all([self.server, self.database, self.username, self.password]):
            raise ValueError("Faltan variables de entorno para la conexión a SQL Server")

    def _get_connection(self):
        return pymssql.connect(
            server=self.server,
            user=self.username,
            password=self.password,
            database=self.database,
            login_timeout=30,
            autocommit=True
        )

    def ejecutar_sp(self, datos) -> Dict[str, Any]:
        """
        Ejecuta el SP [sp_gestionar_incapacidad] en SQL Server.
        """
        try:
            with self._get_connection() as conn:
                with conn.cursor(as_dict=True) as cursor:
                    # 1. Llamada al SP
                    cursor.execute(
                        """
                        DECLARE @mensaje_salida VARCHAR(200), @id_registro INT;
                        
                        EXEC [dbo].[sp_gestionar_incapacidad]
                            @numero_solicitud = %s,
                            @cedula = %s,
                            @nit_aportante = %s,
                            @fecha_inicio = %s,
                            @fecha_fin = %s,
                            @dias_pagar = %s,
                            @dias_totales = %s,
                            @numero_eps = %s,
                            @eps = %s,
                            @causal = %s,
                            @valor_pagado = %s,
                            @mensaje_salida = @mensaje_salida OUTPUT,
                            @id_registro = @id_registro OUTPUT;
                        """,
                        (
                            datos.numero_solicitud or "",
                            datos.cedula or "",
                            datos.nit_aportante or "",
                            datos.fecha_inicio or "",
                            datos.fecha_fin or "",
                            int(datos.dias_pagar or 0),
                            int(datos.dias_totales or 0),
                            datos.numero_eps or "",
                            datos.eps or "",
                            datos.causal or "",
                            int(datos.valor_pagado or 0)
                        )
                    )
                    
                    # 2. Capturamos el SELECT final que hace el SP
                    row = cursor.fetchone()
                    
                    # Si hay más result sets, avanzamos hasta el que tiene los datos
                    while cursor.nextset():
                        row = cursor.fetchone()

                    if not row:
                        return {
                            "id_registro": None,
                            "mensaje": "El SP no devolvió datos.",
                            "estado_carga": "ERROR",
                            "no_radicacion_encontrado": None,
                            "id_incapacidad_encontrada": None,
                            "es_prorroga": False
                        }

                    # 3. Mapeo de la respuesta
                    id_reg = row.get("id_registro")
                    no_rad = row.get("no_radicacion_encontrado")

                    # 🔥 RESPALDO: Si el SP no trae el radicado, consultamos la BD directo
                    if not no_rad and id_reg:
                        cursor.execute(
                            "SELECT NO_RADICACION FROM VALIDACION_CORREO_SISTEMA WHERE ID = %s", 
                            (id_reg,)
                        )
                        fallback_row = cursor.fetchone()
                        if fallback_row and fallback_row.get("NO_RADICACION"):
                            no_rad = str(fallback_row["NO_RADICACION"]).strip()

                    return {
                        "id_registro": id_reg,
                        "mensaje": row.get("mensaje_salida", "Sin mensaje"),
                        "estado_carga": row.get("estado_carga"),
                        "no_radicacion_encontrado": no_rad,
                        "id_incapacidad_encontrada": row.get("id_incapacidad_encontrada"),
                        "es_prorroga": bool(row.get("prorroga_exacta") or row.get("prorroga_no_exacta"))
                    }

        except Exception as e:
            print(f"Error ejecutando SP: {e}")
            return {
                "id_registro": None,
                "mensaje": f"Error en BD: {str(e)}",
                "estado_carga": "ERROR_BD",
                "no_radicacion_encontrado": None,
                "id_incapacidad_encontrada": None,
                "es_prorroga": False
            }