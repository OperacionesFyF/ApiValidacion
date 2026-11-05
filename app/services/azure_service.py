import os
from typing import Optional
from azure.storage.blob import BlobServiceClient, ContentSettings


class AzureService:
    """
    Servicio Azure para adjuntar/descargar archivos de incapacidad.
    La cadena de conexión SOLO se lee de la variable de entorno
    AZURE_STORAGE_CONNECTION_STRING (nunca se escribe en el código).
    """

    def __init__(self):
        self.connection_string = os.getenv("AZURE_STORAGE_CONNECTION_STRING")
        if not self.connection_string:
            raise ValueError(
                "Falta la variable de entorno AZURE_STORAGE_CONNECTION_STRING"
            )
        self.container = os.getenv("AZURE_CONTAINER", "soportes")
        self.client = BlobServiceClient.from_connection_string(
            self.connection_string
        )
        self.container_client = self.client.get_container_client(self.container)

    # --------------------------------------------------------
    # Helpers de ruta
    # --------------------------------------------------------
    def _ruta(self, nit: str, cedula: str, nombre: str) -> str:
        return f"PROCESOS_RADICACION/{nit}/{cedula}/{nombre}"

    def existe_pdf(self, nit: str, cedula: str, nombre: str) -> bool:
        try:
            blob = self.container_client.get_blob_client(
                self._ruta(nit, cedula, nombre)
            )
            return blob.exists()
        except Exception:
            return False

    def descargar_pdf(self, nit: str, cedula: str, nombre: str) -> bytes:
        blob = self.container_client.get_blob_client(
            self._ruta(nit, cedula, nombre)
        )
        return blob.download_blob().readall()

    def fusionar_y_subir(
        self,
        nit: str,
        cedula: str,
        pdf_principal: bytes,
        nombre_pdf_destino: str,
        pdf_anterior: bytes,
    ) -> str:
        """Fusiona dos PDFs y sube el resultado. Devuelve la URL."""
        try:
            from io import BytesIO
            from pypdf import PdfWriter, PdfReader

            writer = PdfWriter()
            for contenido in (pdf_principal, pdf_anterior):
                if not contenido:
                    continue
                try:
                    reader = PdfReader(BytesIO(contenido))
                    for page in reader.pages:
                        writer.add_page(page)
                except Exception:
                    # Si no es PDF válido se ignora
                    continue

            out = BytesIO()
            writer.write(out)
            bytes_finales = out.getvalue()

            return self._subir_bytes(
                nit, cedula, nombre_pdf_destino, bytes_finales,
                "application/pdf",
            )
        except Exception as e:
            raise Exception(f"Error fusionando PDFs: {e}")

    def subir_soporte(
        self,
        nit: str,
        cedula: str,
        nombre_archivo: str,
        contenido: bytes,
    ) -> str:
        """Sube un archivo tal cual (imagen, pdf, etc.) como soporte."""
        extension = nombre_archivo.lower().rsplit(".", 1)[-1]
        content_types = {
            "pdf": "application/pdf",
            "png": "image/png",
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "tif": "image/tiff",
            "tiff": "image/tiff",
            "bmp": "image/bmp",
            "webp": "image/webp",
        }
        content_type = content_types.get(extension, "application/octet-stream")
        return self._subir_bytes(
            nit, cedula, nombre_archivo, contenido, content_type
        )

    def _subir_bytes(
        self, nit: str, cedula: str, nombre: str, contenido: bytes, content_type: str
    ) -> str:
        ruta = self._ruta(nit, cedula, nombre)
        blob = self.container_client.get_blob_client(ruta)
        blob.upload_blob(
            contenido,
            overwrite=True,
            content_settings=ContentSettings(content_type=content_type),
        )
        return blob.url