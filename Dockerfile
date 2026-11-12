
FROM python:3.11-slim-bookworm

# 1. Instalar dependencias del sistema (Tesseract, OpenCV, unixODBC)
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr tesseract-ocr-spa tesseract-ocr-eng tesseract-ocr-osd \
    libglib2.0-0 libgl1 \
    gcc g++ freetds-dev libssl-dev \
    curl gnupg2 apt-transport-https \
    unixodbc unixodbc-dev \
    && rm -rf /var/lib/apt/lists/*

# 2. Instalar el driver ODBC de Microsoft (Método moderno con .deb)
#    Esto reemplaza el uso de apt-key que ya no existe en Debian reciente.
RUN curl -sSL -O https://packages.microsoft.com/config/debian/12/packages-microsoft-prod.deb \
    && dpkg -i packages-microsoft-prod.deb \
    && rm packages-microsoft-prod.deb \
    && apt-get update \
    && ACCEPT_EULA=Y apt-get install -y msodbcsql18 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 3. Instalar dependencias de Python
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]