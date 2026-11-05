class SPService:
    def __init__(self):
        # Aquí irá tu conexión real a SQL Server después
        pass

    def ejecutar_sp(self, datos) -> dict:
        print(f"Simulando SP en base de datos para: {datos.cedula}")
        return {
            "id_registro": 1,
            "mensaje": "Simulación OK",
            "estado_carga": "OK",
            "no_radicacion_encontrado": None,
            "id_incapacidad_encontrada": None,
            "es_prorroga": False
        }