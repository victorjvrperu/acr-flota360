#!/usr/bin/env python3
"""
Genera y envía por WhatsApp el reporte diario en PDF a +51924120551:
- modo=checkin  (12:00 PM): Operadores con Check-In + Ausentes
- modo=checkout (12:00 AM): Operadores con Check-Out + Ausentes/Sin cierre + SOAT/RevTec/Mantenimiento
"""
import sys
import json
import base64
import urllib.request
from datetime import date, datetime, timedelta
from io import BytesIO
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

API_BASE = "http://127.0.0.1:8001/api/v1/heavy"
WA_GATEWAY = "http://127.0.0.1:3334"
DESTINOS = ["51924120551", "51913440093"]


def hora_peru(creado_en_str: str) -> str:
    if not creado_en_str:
        return "-"
    try:
        dt = datetime.fromisoformat(creado_en_str.replace("Z", "")) - timedelta(hours=5)
        return dt.strftime("%H:%M")
    except Exception:
        return creado_en_str[11:16] or "-"


def fetch_json(url):
    with urllib.request.urlopen(url, timeout=15) as r:
        return json.loads(r.read().decode())


def build_table(rows):
    t = Table(rows, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F2937")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#D1D5DB")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9FAFB")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return t


def generar_pdf(modo: str) -> tuple[bytes, str, str]:
    hoy = date.today().strftime("%Y-%m-%d")
    turnos = fetch_json(f"{API_BASE}/turnos?fecha_desde={hoy}")
    personal = fetch_json(f"{API_BASE}/personal")
    equipos = fetch_json(f"{API_BASE}/equipos")

    operadores_activos = [
        p for p in personal
        if (p.get("rol") or "").lower() == "operador" and (p.get("estado") or "").lower() == "activo"
    ]

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=24, rightMargin=24, topMargin=24, bottomMargin=24)
    styles = getSampleStyleSheet()
    story = []

    if modo == "checkin":
        story.append(Paragraph(f"ACR Flota 360 - Reporte Diario Check-In ({hoy})", styles["Title"]))
        story.append(Spacer(1, 8))

        rows1 = [["OPERADOR", "HORA", "HOROMETRO INICIAL", "EQUIPO", "FRENTE"]]
        reportaron_ids = set()
        for t in turnos:
            reportaron_ids.add(t.get("operador_id"))
            hora = hora_peru(t.get("creado_en") or "")
            rows1.append([
                t.get("operador_nombre") or "-",
                hora,
                f"{t.get('horometro_inicio', 0)} h",
                t.get("equipo_codigo") or "-",
                t.get("proyecto_nombre") or "-",
            ])
        story.append(Paragraph(f"Operadores con Check-In ({len(turnos)})", styles["Heading2"]))
        story.append(build_table(rows1))
        story.append(Spacer(1, 14))

        rows2 = [["NOMBRE COMPLETO", "DNI"]]
        for p in sorted(operadores_activos, key=lambda x: x.get("nombres", "")):
            if p.get("id") not in reportaron_ids:
                rows2.append([f"{p.get('nombres', '')} {p.get('apellidos', '')}".strip(), p.get("dni") or "-"])
        story.append(Paragraph(f"Operadores Ausentes ({len(rows2) - 1})", styles["Heading2"]))
        story.append(build_table(rows2))

        filename = f"Reporte_CheckIn_{hoy}.pdf"
        caption = f"📊 *REPORTE CHECK-IN ({hoy})*\n✅ Registrados: {len(turnos)}\n❌ Ausentes: {len(rows2) - 1}"
    else:
        story.append(Paragraph(f"ACR Flota 360 - Reporte Diario Check-Out ({hoy})", styles["Title"]))
        story.append(Spacer(1, 8))

        rows1 = [["OPERADOR", "HORA", "HOROMETRO FINAL", "EQUIPO", "FRENTE"]]
        cerrados_ids = set()
        en_turno_ids = set()
        for t in turnos:
            if t.get("horometro_fin") is not None:
                cerrados_ids.add(t.get("operador_id"))
                hora = hora_peru(t.get("creado_en") or "")
                rows1.append([
                    t.get("operador_nombre") or "-",
                    hora,
                    f"{t.get('horometro_fin', 0)} h",
                    t.get("equipo_codigo") or "-",
                    t.get("proyecto_nombre") or "-",
                ])
            else:
                en_turno_ids.add(t.get("operador_id"))
        story.append(Paragraph(f"Operadores con Check-Out ({len(cerrados_ids)})", styles["Heading2"]))
        story.append(build_table(rows1))
        story.append(Spacer(1, 14))

        rows2 = [["NOMBRE COMPLETO", "DNI", "ESTADO"]]
        for p in sorted(operadores_activos, key=lambda x: x.get("nombres", "")):
            pid = p.get("id")
            if pid not in cerrados_ids:
                est = "SOLO CHECK-IN (SIN CHECK-OUT)" if pid in en_turno_ids else "NO REPORTO"
                rows2.append([f"{p.get('nombres', '')} {p.get('apellidos', '')}".strip(), p.get("dni") or "-", est])
        story.append(Paragraph(f"Ausentes / Sin Cierre ({len(rows2) - 1})", styles["Heading2"]))
        story.append(build_table(rows2))
        story.append(Spacer(1, 14))

        rows3 = [["EQUIPO", "HOROM. ACTUAL", "PROX. SERVICIO", "SEMAFORO", "SOAT", "REV. TECNICA"]]
        for e in equipos:
            rows3.append([
                e.get("codigo_interno") or "-",
                f"{e.get('horometro_actual', 0)} h",
                f"{e.get('horometro_proximo_servicio', 0)} h",
                (e.get("semaforo_mantenimiento") or "-").upper(),
                e.get("soat_vencimiento") or "-",
                e.get("revision_tecnica_vencimiento") or "-",
            ])
        story.append(Paragraph("Estado de SOAT, Revision Tecnica y Mantenimiento", styles["Heading2"]))
        story.append(build_table(rows3))

        filename = f"Reporte_CheckOut_{hoy}.pdf"
        caption = f"🌙 *REPORTE CHECK-OUT ({hoy})*\n✅ Cerrados: {len(cerrados_ids)}\n⚠️ Sin cierre / Ausentes: {len(rows2) - 1}"

    doc.build(story)
    return buf.getvalue(), filename, caption


def enviar_whatsapp(pdf_bytes: bytes, filename: str, caption: str):
    b64 = base64.b64encode(pdf_bytes).decode()
    for dest in DESTINOS:
        payload = {
            "number": dest,
            "filename": filename,
            "mimetype": "application/pdf",
            "base64": b64,
            "caption": caption,
        }
        req = urllib.request.Request(
            f"{WA_GATEWAY}/send-document-base64",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            print(dest, r.read().decode())


if __name__ == "__main__":
    modo = sys.argv[1].lower() if len(sys.argv) > 1 else "checkin"
    pdf_bytes, fname, cap = generar_pdf(modo)
    enviar_whatsapp(pdf_bytes, fname, cap)
    try:
        from reporte_excel_mensual import generar_excel_mensual, enviar_whatsapp as enviar_xlsx
        xlsx_bytes, xname, xcap = generar_excel_mensual()
        enviar_xlsx(xlsx_bytes, xname, xcap)
    except Exception as e:
        print("Error enviando Excel mensual:", e)
