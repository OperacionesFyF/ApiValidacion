from fastapi import APIRouter, UploadFile, File, HTTPException, Form
from app.models import IncapacidadData, ProcesamientoResponse
from app.services.sp_service import IncapacidadService
from utils.pdf_extractor import extraer_datos_desde_pdf
import pdfplumber

router = APIRouter(
    prefix="/incapacidad",
    tags=["incapacidad"]
)

service = IncapacidadService()

@router.post("/procesar-pdf", response_model=ProcesamientoResponse)
async def procesar_pdf(
    archivo: UploadFile = File(...),
    eps: str = Form('SALUD TOTAL')
):
    """Procesa un PDF de incapacidad y extrae los datos"""
    try:
        # Procesar PDF
        with pdfplumber.open(archivo.file) as pdf:
            texto_completo = ""
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    texto_completo += text + "\n"
                
                tables = page.extract_tables()
                if tables:
                    for table in tables:
                        for row in table:
                            texto_completo += " ".join([str(cell) for cell in row if cell]) + "\n"
        
        if not texto_completo.strip():
            return ProcesamientoResponse(
                exito=False,
                mensaje="No se pudo extraer texto del PDF",
                error="PDF vacío o sin texto extraíble"
            )
        
        # Extraer datos estructurados
        datos = extraer_datos_desde_pdf(texto_completo, eps)
        
        # Validar datos
        service.validar_datos(datos)
        
        # Ejecutar procedimiento almacenado
        resultado = service.ejecutar_sp(datos)
        
        # Extraer el id_registro y mensaje del diccionario
        id_registro = resultado.get('id_registro') if isinstance(resultado, dict) else None
        mensaje_sp = resultado.get('mensaje') if isinstance(resultado, dict) else str(resultado)
        
        # Si ya existe duplicado, retornar mensaje
        if id_registro is None:
            return ProcesamientoResponse(
                exito=False,
                mensaje=mensaje_sp or 'El registro ya existe',
                datos_extraidos=datos,
                id_registro=None
            )
        
        return ProcesamientoResponse(
            exito=True,
            mensaje=f"PDF procesado exitosamente: {mensaje_sp}",
            datos_extraidos=datos,
            id_registro=id_registro
        )
        
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error interno: {str(e)}")