#!/usr/bin/env python3
"""
Genera y envía por WhatsApp el reporte diario en Excel (.xlsx) a +51924120551:
- modo=checkin  (12:00 PM): Operadores con Check-In + Ausentes
- modo=checkout (12:00 AM): Operadores con Check-Out + Ausentes/Sin cierre + SOAT/RevTec/Mantenimiento
"""
import sys
import json
import base64
import urllib.request
from datetime import date, datetime
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

API_BASE = "http://127.0.0.1:8001/api/v1/heavy"
WA_GATEWAY = "http://127.0.0.1:3334"
DESTINO = "51924120551"


def fetch_json(url):
    with urllib.request.urlopen(url, timeout=15) as r:
        return json.loads(r.read().decode())


def style_header(ws):
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F2937")


def generar_excel(modo: str) -> tuple[bytes, str]:
    hoy = date.today().strftime("%Y-%m-%d")
    turnos = fetch_json(f"{API_BASE}/turnos?fecha_desde={hoy}")
    personal = fetch_json(f"{API_BASE}/personal")
    equipos = fetch_json(f"{API_BASE}/equipos")

    operadores_activos = [
        p for p in personal
        if (p.get("rol") or "").lower() == "operador" and (p.get("estado") or "").lower() == "activo"
    ]

    wb = Workbook()
    ws1 = wb.active

    if modo == "checkin":
        ws1.title = "Check-In"
        ws1.append(["OPERADOR", "HORA", "HOROMETRO INICIAL", "EQUIPO", "FRENTE"])
        style_header(ws1)

        reportaron_ids = set()
        for t in turnos:
            reportaron_ids.add(t.get("operador_id"))
            hora = (t.get("creado_en") or "")[11:16] or "-"
            ws1.append([
                t.get("operador_nombre"),
                hora,
                t.get("horometro_inicio"),
                t.get("equipo_codigo"),
                t.get("proyecto_nombre"),
            ])

        ws2 = wb.create_sheet("Ausentes")
        ws2.append(["NOMBRE COMPLETO", "DNI"])
        style_header(ws2)
        for p in sorted(operadores_activos, key=lambda x: x.get("nombres", "")):
            if p.get("id") not in reportaron_ids:
                ws2.append([f"{p.get('nombres', '')} {p.get('apellidos', '')}".strip(), p.get("dni")])

        filename = f"Reporte_CheckIn_{hoy}.xlsx"
        caption = f"📊 *REPORTE CHECK-IN ({hoy})*\n✅ Registrados: {len(turnos)}\n❌ Ausentes: {ws2.max_row - 1}"
    else:
        ws1.title = "Check-Out"
        ws1.append(["OPERADOR", "HORA", "HOROMETRO FINAL", "EQUIPO", "FRENTE"])
        style_header(ws1)

        cerrados_ids = set()
        en_turno_ids = set()
        for t in turnos:
            if t.get("horometro_fin") is not None:
                cerrados_ids.add(t.get("operador_id"))
                hora = (t.get("creado_en") or "")[11:16] or "-"
                ws1.append([
                    t.get("operador_nombre"),
                    hora,
                    t.get("horometro_fin"),
                    t.get("equipo_codigo"),
                    t.get("proyecto_nombre"),
                ])
            else:
                en_turno_ids.add(t.get("operador_id"))

        ws2 = wb.create_sheet("Ausentes_SinCierre")
        ws2.append(["NOMBRE COMPLETO", "DNI", "ESTADO"])
        style_header(ws2)
        for p in sorted(operadores_activos, key=lambda x: x.get("nombres", "")):
            pid = p.get("id")
            if pid not in cerrados_ids:
                est = "SOLO CHECK-IN (SIN CHECK-OUT)" if pid in en_turno_ids else "NO REPORTÓ"
                ws2.append([f"{p.get('nombres', '')} {p.get('apellidos', '')}".strip(), p.get("dni"), est])

        ws3 = wb.create_sheet("SOAT_RevTec_Mant")
        ws3.append(["EQUIPO", "HOROM. ACTUAL", "PROX. SERVICIO", "SEMAFORO", "SOAT", "REV. TECNICA"])
        style_header(ws3)
        for e in equipos:
            ws3.append([
                e.get("codigo_interno"),
                e.get("horometro_actual"),
                e.get("horometro_proximo_servicio"),
                e.get("semaforo_mantenimiento"),
                e.get("soat_vencimiento") or "-",
                e.get("revision_tecnica_vencimiento") or "-",
            ])

        filename = f"Reporte_CheckOut_{hoy}.xlsx"
        caption = f"🌙 *REPORTE CHECK-OUT ({hoy})*\n✅ Cerrados: {len(cerrados_ids)}\n⚠️ Sin cierre / Ausentes: {ws2.max_row - 1}"

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue(), filename, caption


def enviar_whatsapp(xlsx_bytes: bytes, filename: str, caption: str):
    payload = {
        "number": DESTINO,
        "filename": filename,
        "mimetype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "base64": base64.b64encode(xlsx_bytes).decode(),
        "caption": caption,
    }
    req = urllib.request.Request(
        f"{WA_GATEWAY}/send-document",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        print(r.read().decode())


if __name__ == "__main__":
    modo = sys.argv[1].lower() if len(sys.argv) > 1 else "checkin"
    xlsx, fname, cap = generar_excel(modo)
    enviar_whatsapp(xlsx, fname, cap)
