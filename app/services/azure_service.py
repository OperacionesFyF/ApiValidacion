import os
from io import BytesIO
from pathlib import Path
from dotenv import load_dotenv
from azure.storage.fileshare import ShareServiceClient, ContentSettings
from azure.core.exceptions import ResourceNotFoundError, ResourceExistsError

# Cargar el archivo .env que está en la raíz del proyecto
load_dotenv(Path(__file__).resolve().parents[2] / ".env")


class AzureService:
    """
    Servicio Azure (File Share) para adjuntar/descargar archivos de incapacidad.
    Estructura: share 'soportes' -> NIT -> Cédula -> archivo
    """

    def __init__(self):
        self.connection_string = os.getenv("AZURE_STORAGE_CONNECTION_STRING")
        # Nombre del recurso compartido (File Share), no del contenedor Blob
        self.share_name = os.getenv("AZURE_CONTAINER", "soportes")

        if not self.connection_string:
            print(" ADVERTENCIA: Falta la variable AZURE_STORAGE_CONNECTION_STRING en el .env")
            self.client = None
            self.share = None
        else:
            self.client = ShareServiceClient.from_connection_string(self.connection_string)
            self.share = self.client.get_share_client(self.share_name)

    # --------------------------------------------------------
    # Helpers de ruta
    # --------------------------------------------------------
    def _ruta(self, nit: str, cedula: str, nombre: str) -> str:
        # Raíz del share -> NIT -> Cédula -> Archivo
        return f"{nit}/{cedula}/{nombre}"

    def _asegurar_directorios(self, nit: str, cedula: str):
        """En File Share las carpetas deben existir antes de subir el archivo."""
        for ruta in (nit, f"{nit}/{cedula}"):
            try:
                self.share.get_directory_client(ruta).create_directory()
            except ResourceExistsError:
                pass

    # --------------------------------------------------------
    # Operaciones
    # --------------------------------------------------------
    def existe_pdf(self, nit: str, cedula: str, nombre: str) -> bool:
        if self.share is None:
            return False
        try:
            self.share.get_file_client(
                self._ruta(nit, cedula, nombre)
            ).get_file_properties()
            return True
        except ResourceNotFoundError:
            return False
        # Cualquier otro error (credenciales, red) se propaga y no se oculta

    def descargar_pdf(self, nit: str, cedula: str, nombre: str) -> bytes:
        if self.share is None:
            raise ValueError("Azure no está configurado.")
        file_client = self.share.get_file_client(self._ruta(nit, cedula, nombre))
        return file_client.download_file().readall()

    def fusionar_y_subir(
        self,
        nit: str,
        cedula: str,
        pdf_principal: bytes,
        nombre_pdf_destino: str,
        pdf_anterior: bytes,
    ) -> str:
        """Fusiona dos PDFs y sube el resultado. Devuelve la URL."""
        if self.share is None:
            return ""

        try:
            from pypdf import PdfWriter, PdfReader

            writer = PdfWriter()
       
            for contenido in (pdf_anterior, pdf_principal):
                if not contenido:
                    continue
                reader = PdfReader(BytesIO(contenido))
                for page in reader.pages:
                    writer.add_page(page)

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
        if self.share is None:
            return ""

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
        if self.share is None:
            return ""

        self._asegurar_directorios(nit, cedula)
        file_client = self.share.get_file_client(self._ruta(nit, cedula, nombre))
        # upload_file sobrescribe si el archivo ya existe
        file_client.upload_file(
            contenido,
            content_settings=ContentSettings(content_type=content_type),
        )
        return file_client.url