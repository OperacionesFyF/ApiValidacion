import pypyodbc
import os
from dotenv import load_dotenv

load_dotenv()

def get_db_connection():
    # Verificar que todas las variables estén presentes
    required_vars = ['DB_DRIVER', 'DB_SERVER', 'DB_DATABASE', 'DB_USERNAME', 'DB_PASSWORD']
    missing = [var for var in required_vars if not os.getenv(var)]
    
    if missing:
        raise ValueError(f"Faltan variables de entorno: {', '.join(missing)}")
    
    connection_string = (
        f"DRIVER={os.getenv('DB_DRIVER')};"
        f"SERVER={os.getenv('DB_SERVER')};"
        f"DATABASE={os.getenv('DB_DATABASE')};"
        f"UID={os.getenv('DB_USERNAME')};"
        f"PWD={os.getenv('DB_PASSWORD')};"
        f"TrustServerCertificate=yes;"
        f"Encrypt=yes;"
        f"Connection Timeout=30;"
    )
    
    try:
        conn = pypyodbc.connect(connection_string)
        conn.autocommit = False
        return conn
    except Exception as e:
        raise Exception(f"Error conectando a la base de datos: {str(e)}")