import pypyodbc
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
                WHERE NumeroSolicitud = ?
            """, (numero_solicitud,))
            
            count = cursor.fetchone()[0]
            return count > 0
            
        except Exception as e:
            raise Exception(f"Error verificando duplicado: {str(e)}")
        
        finally:
            cursor.close()
            conn.close()

    def ejecutar_sp(self, datos: IncapacidadData) -> dict:
        """Ejecuta el procedimiento almacenado sp_gestionar_incapacidad"""
        conn = get_db_connection()
        cursor = conn.cursor()
        
        try:
            # Verificar si ya existe un duplicado
            if datos.numero_solicitud:
                duplicado = self.verificar_duplicado(datos.numero_solicitud)
                if duplicado:
                    return {
                        'id_registro': None,
                        'mensaje': f"El número de solicitud {datos.numero_solicitud} ya fue procesado anteriormente"
                    }
            
            # Declarar variables para OUTPUT
            mensaje_salida = None
            id_registro = None
            
            # Ejecutar SP con OUTPUT
            cursor.execute("""
                DECLARE @mensaje_out VARCHAR(200);
                DECLARE @id_out INT;
                
                EXEC dbo.sp_gestionar_incapacidad
                    @numero_solicitud = ?,
                    @cedula = ?,
                    @nit_aportante = ?,
                    @fecha_inicio = ?,
                    @fecha_fin = ?,
                    @dias_pagar = ?,
                    @dias_totales = ?,
                    @numero_eps = ?,
                    @eps = ?,
                    @causal = ?,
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
                datos.causal
            ))
            
            # Capturar los OUTPUT
            row = cursor.fetchone()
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
            raise Exception(f"Error ejecutando procedimiento almacenado: {str(e)}")
        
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
                
                if fecha_inicio > fecha_fin:
                    raise ValueError("La fecha de inicio no puede ser mayor a la fecha fin")
            except ValueError:
                # Si hay error al convertir, no validar
                pass