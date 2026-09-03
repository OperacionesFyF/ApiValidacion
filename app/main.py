from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.routers import incapacidad  # ✅ Correcto

app = FastAPI(
    title="API Gestión Incapacidades",
    description="API para procesar PDFs de incapacidad y ejecutar el SP sp_gestionar_incapacidad",
    version="1.0.0"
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

@app.get("/")
async def root():
    return {
        "message": "API de Incapacidades - SALUD TOTAL",
        "docs": "/docs",
        "endpoints": [
            {"method": "POST", "path": "/incapacidad/procesar-pdf", "description": "Procesar PDF de incapacidad"},
            {"method": "POST", "path": "/incapacidad/datos-manuales", "description": "Ingreso manual de datos"}
        ]
    }
