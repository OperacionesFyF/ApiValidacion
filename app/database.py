import pymssql
import os
from dotenv import load_dotenv

load_dotenv()

def get_db_connection():
    # Verificar que todas las variables estén presentes
    required_vars = ['DB_SERVER', 'DB_DATABASE', 'DB_USERNAME', 'DB_PASSWORD']
    missing = [var for var in required_vars if not os.getenv(var)]

    if missing:
        raise ValueError(f"Faltan variables de entorno: {', '.join(missing)}")

    try:
        conn = pymssql.connect(
            server=os.getenv('DB_SERVER'),
            user=os.getenv('DB_USERNAME'),
            password=os.getenv('DB_PASSWORD'),
            database=os.getenv('DB_DATABASE'),
            login_timeout=30,
            autocommit=False
        )
        return conn
    except Exception as e:
        raise Exception(f"Error conectando a la base de datos: {str(e)}") from e