from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.routers import incapacidad, quala

# Importamos la función de verificación de OCR desde el router de quala
from app.routers.quala import verificar_ocr

app = FastAPI(
    title="API Gestión Incapacidades",
    description="API para procesar PDFs de incapacidad y ejecutar el SP sp_gestionar_incapacidad",
    version="1.1.0"
)

# Configurar CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Incluir routers
app.include_router(incapacidad.router)
app.include_router(quala.router)

# Verificar OCR al arrancar el servicio (Paso 4)
@app.on_event("startup")
def _startup():
    verificar_ocr()


@app.get("/")
async def root():
    return {
        "message": "API de Incapacidades - SALUD TOTAL / QUALA",
        "docs": "/docs",
        "endpoints": [
            {"method": "POST", "path": "/incapacidad/procesar-pdf", "description": "Procesar PDF de incapacidad (Salud Total)"},
            {"method": "POST", "path": "/incapacidad/datos-manuales", "description": "Ingreso manual de datos"},
            {"method": "POST", "path": "/incapacidad/procesar-quala", "description": "Procesar adjunto QUALA (pdf o imagen)"}
        ]
    }