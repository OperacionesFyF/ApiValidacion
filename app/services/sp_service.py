from app.database import get_db_connection
from app.models import IncapacidadData


class IncapacidadService:
    """Servicio para manejar la lógica de negocio de incapacidades"""

    def verificar_duplicado(self, numero_solicitud: str) -> bool:
        """Verifica si ya existe un registro con ese número de solicitud"""
        conn = get_db_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("""
                SELECT COUNT(*)
                FROM VALIDACION_CORREO_SISTEMA
                WHERE NumeroSolicitud = %s
            """, (numero_solicitud,))

            count = cursor.fetchone()[0]
            return count > 0

        except Exception as e:
            raise Exception(f"Error verificando duplicado: {str(e)}") from e

        finally:
            cursor.close()
            conn.close()

    def ejecutar_sp(self, datos: IncapacidadData) -> dict:
        """Ejecuta el procedimiento almacenado sp_gestionar_incapacidad"""
        # Verificar duplicado antes de abrir la conexión principal
        if datos.numero_solicitud:
            if self.verificar_duplicado(datos.numero_solicitud):
                return {
                    'id_registro': None,
                    'mensaje': f"El número de solicitud {datos.numero_solicitud} ya fue procesado anteriormente"
                }

        conn = get_db_connection()
        cursor = conn.cursor()

        try:
            mensaje_salida = None
            id_registro = None

            cursor.execute("""
                DECLARE @mensaje_out VARCHAR(200);
                DECLARE @id_out INT;

                EXEC dbo.sp_gestionar_incapacidad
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
                    @valor_pagado = %s,          -- NUEVO PARÁMETRO
                    @mensaje_salida = @mensaje_out OUTPUT,
                    @id_registro = @id_out OUTPUT;

                SELECT @mensaje_out AS mensaje_salida, @id_out AS id_registro;
            """, (
                datos.numero_solicitud,
                datos.cedula,
                datos.nit_aportante,
                datos.fecha_inicio,
                datos.fecha_fin,
                datos.dias_pagar,
                datos.dias_totales,
                datos.numero_eps,
                datos.eps,
                datos.causal,
                datos.valor_pagado            # NUEVO VALOR ENVIADO
            ))

            # Si el SP devuelve otros resultados, nos quedamos con el último SELECT
            row = None
            while True:
                if cursor.description:
                    row = cursor.fetchone()
                if not cursor.nextset():
                    break

            if row:
                mensaje_salida = row[0]
                id_registro = row[1]

            conn.commit()

            return {
                'id_registro': id_registro,
                'mensaje': mensaje_salida
            }

        except Exception as e:
            conn.rollback()
            raise Exception(f"Error ejecutando procedimiento almacenado: {str(e)}") from e

        finally:
            cursor.close()
            conn.close()

    def validar_datos(self, datos: IncapacidadData) -> None:
        """Validaciones de negocio antes de insertar"""
        if not datos.cedula:
            raise ValueError("La cédula es obligatoria")

        if not datos.nit_aportante:
            raise ValueError("El NIT del aportante es obligatorio")

        if datos.dias_pagar < 0 or datos.dias_totales < 0:
            raise ValueError("Los días no pueden ser negativos")

        # Validación de fechas
        if datos.fecha_inicio and datos.fecha_fin:
            from datetime import datetime
            try:
                fecha_inicio = datetime.strptime(datos.fecha_inicio, '%Y-%m-%d')
                fecha_fin = datetime.strptime(datos.fecha_fin, '%Y-%m-%d')
            except ValueError:
                # Si hay error al convertir, no validar
                return

            if fecha_inicio > fecha_fin:
                raise ValueError("La fecha de inicio no puede ser mayor a la fecha fin")