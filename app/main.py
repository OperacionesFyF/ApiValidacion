from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
# 1. Importa AMBOS routers
from app.routers import incapacidad 
from app.routers import quala  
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

# 2. Incluye AMBOS routers
app.include_router(incapacidad.router)
app.include_router(quala.router) # <--- Agrega esta línea

@app.get("/")
async def root():
    return {
        "message": "API de Incapacidades",
        "docs": "/docs",
        "endpoints": [
            {"method": "POST", "path": "/incapacidad/procesar-pdf", "description": "Procesar PDF de incapacidad"},
            {"method": "POST", "path": "/incapacidad/procesar-quala", "description": "Procesar PDF de Quala"} # <--- Actualiza la info
        ]
    }