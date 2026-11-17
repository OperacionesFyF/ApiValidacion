from pydantic import BaseModel, validator
from typing import Optional, List
from datetime import datetime
from typing import List, Optional, Any

class IncapacidadData(BaseModel):
    numero_solicitud: Optional[str] = None
    cedula: Optional[str] = None
    nit_aportante: Optional[str] = None
    fecha_inicio: Optional[str] = None
    fecha_fin: Optional[str] = None
    dias_pagar: Optional[int] = 0
    dias_totales: Optional[int] = 0
    numero_eps: Optional[str] = None
    eps: Optional[str] = "QUALA"
    causal: Optional[str] = None
    iniciales_sin_valor: Optional[bool] = False
    valor_pagado: Optional[int] = 0
    diagnostico: Optional[str] = None 

    @validator("cedula")
    def validate_cedula(cls, v):
        if v and len(v) < 6:
            raise ValueError("Cédula muy corta")
        return v

    @validator("fecha_inicio", "fecha_fin")
    def validate_fechas(cls, v):
        if v:
            try:
                datetime.strptime(v, "%Y-%m-%d")
            except ValueError:
                raise ValueError("Formato de fecha incorrecto, use YYYY-MM-DD")
        return v

    @validator("dias_pagar", "dias_totales")
    def validate_dias(cls, v):
        if v is not None and v < 0:
            raise ValueError("Los días no pueden ser negativos")
        return v

    @validator("valor_pagado")
    def validate_valor_pagado(cls, v):
        if v is not None and v < 0:
            raise ValueError("El valor pagado no puede ser negativo")
        return v


class ProcesamientoResponse(BaseModel):
    exito: bool
    mensaje: str
    datos_extraidos: Optional[IncapacidadData] = None
    id_registro: Optional[int] = None
    error: Optional[str] = None


class ResultadoPDF(BaseModel):
    archivo: str
    exito: bool = False
    tipo_archivo: Optional[str] = None 

    numero_solicitud: Optional[str] = None
    cedula: Optional[str] = None
    nit_aportante: Optional[str] = None
    fecha_inicio: Optional[str] = None
    fecha_fin: Optional[str] = None
    dias_pagar: Optional[int] = None
    dias_totales: Optional[int] = None
    eps: Optional[str] = None
    causal: Optional[str] = None
    valor_pagado: Optional[int] = None
    diagnostico: Optional[str] = None 

    id_registro: Optional[int] = None
    mensaje: Optional[str] = None
    estado_carga: Optional[str] = None
    no_radicacion_encontrado: Optional[str] = None
    id_incapacidad_encontrada: Optional[Any] = None
    es_prorroga: bool = False

    pdf_adjuntado: bool = False
    url_azure: Optional[str] = None
    error_adjuntado: Optional[str] = None

    error: Optional[str] = None


class ResultadoLote(BaseModel):
    total: int
    exitosos: int
    errores: int
    pdfs_adjuntados: int = 0
    resultados: List[ResultadoPDF] = []
    mensaje_general: Optional[str] = None