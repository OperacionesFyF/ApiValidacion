import sys
import argparse

from dotenv import load_dotenv

load_dotenv()

import pyodbc  

from app.database import DatabaseService  
from app.models import IncapacidadData  



def probar_variables_entorno(db: DatabaseService) -> bool:
    print("== 1. Variables de entorno ==")
    ok = True
    for nombre, valor in [
        ("DB_HOST", db.server),
        ("DB_NAME", db.database),
        ("DB_USER", db.username),
        ("DB_DRIVER", db.driver),
    ]:
        print(f"  {nombre} = {valor}")

    if not db.password:
        print("  DB_PASSWORD = (NO DEFINIDA) ")
        ok = False
    else:
        print("  DB_PASSWORD = ****** (definida)")

    return ok


def probar_conexion(db: DatabaseService):
    print("\n== 2. Conexión a Azure SQL ==")
    try:
        conn = db.get_connection()
    except Exception as e:
        print(f"  ERROR: no se pudo conectar -> {e}")
        return None

    cursor = conn.cursor()
    cursor.execute("SELECT @@VERSION AS version, DB_NAME() AS db_actual")
    row = cursor.fetchone()
    print("  Conexión OK")
    print(f"  Base de datos actual: {row.db_actual}")
    print(f"  Versión SQL Server:   {row.version.splitlines()[0]}")
    cursor.close()
    return conn


def probar_procedimiento_existe(conn) -> bool:
    print("\n== 3. Verificar que exista dbo.sp_gestionar_incapacidad ==")
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT 1
        FROM sys.procedures
        WHERE name = 'sp_gestionar_incapacidad' AND schema_id = SCHEMA_ID('dbo')
        """
    )
    existe = cursor.fetchone() is not None
    cursor.close()

    if existe:
        print("  OK: el procedimiento existe en la base de datos.")
    else:
        print(
            "  ADVERTENCIA: el procedimiento NO existe todavía.\n"
            "  Ejecuta sp_gestionar_incapacidad.sql en la base de datos primero."
        )
    return existe


def probar_insercion(db: DatabaseService):
    print("\n== 4. Ejecutar sp_gestionar_incapacidad con datos de prueba ==")

    datos_prueba = IncapacidadData(
        numero_solicitud="TEST-CONEXION-0001",
        cedula="1000000000",
        nit_aportante="900000000",
        fecha_inicio="01/08/2026",
        fecha_fin="05/08/2026",
        dias_pagar=5,
        dias_totales=5,
        iniciales_sin_valor=False,
        numero_eps="0000000000",
        eps="SALUD TOTAL",
        texto_completo="Registro generado por test_db.py",
    )

    resultado = db.ejecutar_procedimiento(datos_prueba)
    print(f"  Resultado: {resultado}")

    if resultado.get("exito"):
        print("  OK: inserción/actualización de prueba exitosa.")
    else:
        print("  ERROR: el procedimiento devolvió un fallo.")


def main():
    parser = argparse.ArgumentParser(description="Prueba la conexión a la base de datos.")
    parser.add_argument(
        "--insert",
        action="store_true",
        help="Además de probar la conexión, ejecuta el SP con un registro de prueba "
             "(NumeroSolicitud='TEST-CONEXION-0001').",
    )
    args = parser.parse_args()

    db = DatabaseService()

    if not probar_variables_entorno(db):
        print("\nCorrige las variables de entorno antes de continuar.")
        sys.exit(1)

    conn = probar_conexion(db)
    if conn is None:
        sys.exit(1)

    try:
        procedimiento_existe = probar_procedimiento_existe(conn)
    finally:
        conn.close()

    if args.insert:
        if not procedimiento_existe:
            print("\nNo se puede probar la inserción: el procedimiento no existe.")
            sys.exit(1)
        probar_insercion(db)

    print("\n== Listo ==")


if __name__ == "__main__":
    main()