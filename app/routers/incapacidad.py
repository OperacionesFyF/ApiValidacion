from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from typing import List

from app.models import ResultadoLote, ResultadoPDF
from app.services import IncapacidadService

router = APIRouter(prefix="/incapacidad", tags=["Incapacidad"])


@router.post("/procesar-pdf", response_model=ResultadoLote)
async def procesar_pdf(
    archivos: List[UploadFile] = File(..., description="Uno o dos PDFs de incapacidad"),
    eps: str = Form("SALUD TOTAL"),
):
    """
    Procesa 1 o 2 PDFs de incapacidad.
    - Extrae datos del PDF
    - Ejecuta sp_gestionar_incapacidad
    - Si encuentra NO_RADICACION, fusiona el PDF con el existente en Azure
    """
    # Validaciones de entrada
    if not archivos:
        raise HTTPException(status_code=400, detail="Debe enviar al menos un PDF")

    if len(archivos) > 2:
        raise HTTPException(status_code=400, detail="Solo se permiten máximo 2 PDFs por solicitud")

    servicio = IncapacidadService()
    resultados: List[ResultadoPDF] = []

    for archivo in archivos:
        nombre = archivo.filename or "sin_nombre"

        # Validar extensión
        if not nombre.lower().endswith(".pdf"):
            resultados.append(ResultadoPDF(
                archivo=nombre,
                exito=False,
                error="El archivo no es un PDF",
            ))
            continue

        try:
            contenido = await archivo.read()

            if not contenido:
                resultados.append(ResultadoPDF(
                    archivo=nombre,
                    exito=False,
                    error="El archivo PDF está vacío",
                ))
                continue

            r = servicio.procesar_pdf_bytes(
                pdf_bytes=contenido,
                nombre_archivo=nombre,
                eps=eps,
            )
            resultados.append(r)

        except Exception as e:
            resultados.append(ResultadoPDF(
                archivo=nombre,
                exito=False,
                error=str(e),
            ))
        finally:
            # Liberar el buffer del archivo
            try:
                await archivo.close()
            except Exception:
                pass

    exitosos = sum(1 for r in resultados if r.exito)
    errores = len(resultados) - exitosos
    pdfs_adjuntados = sum(1 for r in resultados if r.pdf_adjuntado)

    return ResultadoLote(
        total=len(resultados),
        exitosos=exitosos,
        errores=errores,
        pdfs_adjuntados=pdfs_adjuntados,
        resultados=resultados,
        mensaje_general=(
            f"Procesados {len(resultados)} PDF(s): "
            f"{exitosos} OK, {errores} con error, "
            f"{pdfs_adjuntados} adjuntado(s) en Azure"
        ),
    )