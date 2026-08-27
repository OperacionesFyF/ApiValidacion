import pdfplumber
import os
import re

def extraer_datos_desde_pdf(texto_plano):

    datos = {
        'numero_solicitud': None,
        'cedula': None,
        'nit_aportante': None,
        'fecha_inicio': None,
        'fecha_fin': None,
        'dias_pagar': 0,
        'dias_totales': 0,
        'numero_eps': None,
        'eps': 'SALUD TOTAL',
        'causal': 'Carga normal'
    }

    if re.search(r'Iniciales\s+sin\s+valor', texto_plano, re.IGNORECASE):
        datos['causal'] = 'Iniciales sin valor'

    match = re.search(r'No\.?\s*([A-Z0-9]+)', texto_plano)
    if match:
        datos['numero_solicitud'] = match.group(1)

    match = re.search(r'C\s+(\d{8,12})', texto_plano)
    if match:
        datos['cedula'] = match.group(1)
    else:
        match = re.search(r'Identificaci\u00f3n\s+(\d{8,12})', texto_plano)
        if match:
            datos['cedula'] = match.group(1)

    match = re.search(r'NIT\s*(\d{9,12})', texto_plano)
    if match:
        datos['nit_aportante'] = match.group(1)

    fechas = re.findall(r'(\d{2}/\d{2}/\d{4})', texto_plano)
    if len(fechas) >= 3:
        def convertir_fecha(fecha_str):
            dia, mes, anio = fecha_str.split('/')
            return f"{anio}-{mes}-{dia}"
        
        datos['fecha_inicio'] = convertir_fecha(fechas[1]) 
        datos['fecha_fin'] = convertir_fecha(fechas[2])   

    match = re.search(r'D\u00edas Totales\s+(\d+)', texto_plano)
    if match:
        datos['dias_totales'] = int(match.group(1))
    
    match = re.search(r'D\u00edas a Pagar\s+(\d+)', texto_plano)
    if match:
        datos['dias_pagar'] = int(match.group(1))
    else:
        if datos['causal'] == 'Iniciales sin valor':
            datos['dias_pagar'] = 0

    match = re.search(r'Contacto\s*(\d+)', texto_plano)
    if match:
        datos['numero_eps'] = match.group(1)

    return datos


pdfs = [
    r"C:\Users\CAREN\Desktop\ocr\PrestacionesCartaSolicitud-1140876967-06072026040902.pdf",
    r"C:\Users\CAREN\Desktop\ocr\PrestacionesP17257034-1140876967.pdf"
]

for pdf_path in pdfs:
    print(f"\n{'='*60}")
    print(f"PDF: {os.path.basename(pdf_path)}")
    print(f"{'='*60}")

    try:
        with pdfplumber.open(pdf_path) as pdf:
            texto_completo = ""
            
            for i, page in enumerate(pdf.pages):
                text = page.extract_text()
                if text:
                    texto_completo += text + "\n"
                
                tables = page.extract_tables()
                if tables:
                    for table in tables:
                        for row in table:
                            texto_completo += " ".join([str(cell) for cell in row if cell]) + "\n"

            if not texto_completo.strip():
                print("  No se pudo extraer texto ni tablas de este PDF.")
                continue

            datos = extraer_datos_desde_pdf(texto_completo)

            print("\n LLAMADA AL PROCEDIMIENTO ALMACENADO:")
            print("EXEC dbo.sp_gestionar_incapacidad")
            print(f"    @numero_solicitud    = '{datos['numero_solicitud']}',")
            print(f"    @cedula              = '{datos['cedula']}',")
            print(f"    @nit_aportante       = '{datos['nit_aportante']}',")
            print(f"    @fecha_inicio        = '{datos['fecha_inicio']}',")
            print(f"    @fecha_fin           = '{datos['fecha_fin']}',")
            print(f"    @dias_pagar          = {datos['dias_pagar']},")
            print(f"    @dias_totales        = {datos['dias_totales']},")
            print(f"    @numero_eps          = '{datos['numero_eps']}',")
            print(f"    @eps                 = '{datos['eps']}',")
            print(f"    @causal              = '{datos['causal']}';")

    except Exception as e:
        print(f" Error: {e}")

print("\nProcesamiento completado.")

 