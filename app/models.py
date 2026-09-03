from pydantic import BaseModel, validator
from typing import Optional
from datetime import datetime, date

class IncapacidadData(BaseModel):
    numero_solicitud: Optional[str] = None
    cedula: Optional[str] = None
    nit_aportante: Optional[str] = None
    fecha_inicio: Optional[str] = None
    fecha_fin: Optional[str] = None
    dias_pagar: Optional[int] = 0
    dias_totales: Optional[int] = 0
    numero_eps: Optional[str] = None
    eps: Optional[str] = 'SALUD TOTAL'
    causal: Optional[str] = None
    iniciales_sin_valor: Optional[bool] = False

    @validator('cedula')
    def validate_cedula(cls, v):
        if v and len(v) < 6:
            raise ValueError('Cédula muy corta')
        return v

    @validator('fecha_inicio', 'fecha_fin')
    def validate_fechas(cls, v):
        if v:
            try:
                datetime.strptime(v, '%Y-%m-%d')
            except ValueError:
                raise ValueError('Formato de fecha incorrecto, use YYYY-MM-DD')
        return v

    @validator('dias_pagar', 'dias_totales')
    def validate_dias(cls, v):
        if v is not None and v < 0:
            raise ValueError('Los días no pueden ser negativos')
        return v

class ProcesamientoResponse(BaseModel):
    exito: bool
    mensaje: str
    datos_extraidos: Optional[IncapacidadData] = None
    id_registro: Optional[int] = None
    error: Optional[str] = None