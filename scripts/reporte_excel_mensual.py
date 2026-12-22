#!/usr/bin/env python3
"""
Genera y envía por WhatsApp el Reporte Mensual de Operadores en Excel (.xlsx)
basado en la plantilla 'Reporte de operadores maquinaria ACR':
- Columnas: Item, Nombre Operador, Frente, Codigo Interno, Hor Inic. (ayer), Hor Final (hoy), 01..31
- Días 01..hoy: '✓' si hizo Check-In, 'X' si no hizo Check-In
- Detecta incongruencias entre Hor Final de ayer y Hor Inic. de hoy
"""
import json
import base64
import urllib.request
from datetime import date, datetime, timedelta
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

API_BASE = "http://127.0.0.1:8001/api/v1/heavy"
WA_GATEWAY = "http://127.0.0.1:3334"
DESTINOS = ["51924120551", "51913440093"]

MESES_ES = [
    "", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"
]


def fetch_json(url):
    with urllib.request.urlopen(url, timeout=20) as r:
        return json.loads(r.read().decode())


def generar_excel_mensual() -> tuple[bytes, str, str]:
    ahora_pe = datetime.utcnow() - timedelta(hours=5)
    hoy = ahora_pe.date()
    ayer = hoy - timedelta(days=1)
    primer_dia_mes = hoy.replace(day=1)

    turnos = fetch_json(f"{API_BASE}/turnos?fecha_desde={primer_dia_mes.strftime('%Y-%m-%d')}")
    personal = fetch_json(f"{API_BASE}/personal")

    operadores = sorted(
        [p for p in personal if (p.get("rol") or "").lower() == "operador" and (p.get("estado") or "").lower() == "activo"],
        key=lambda x: f"{x.get('nombres', '')} {x.get('apellidos', '')}"
    )

    # Indexar turnos por (operador_id, fecha)
    por_op_fecha = {}
    ultimo_turno_op = {}
    for t in turnos:
        op_id = t.get("operador_id")
        f_str = t.get("fecha")
        if op_id and f_str:
            por_op_fecha.setdefault(op_id, {})[f_str] = t
            if op_id not in ultimo_turno_op:
                ultimo_turno_op[op_id] = t

    wb = Workbook()
    ws = wb.active
    ws.title = "Hoja1"

    thin = Side(style="thin", color="D1D5DB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # Fila 1: Título + Fecha/Hora de generación
    ws.merge_cells("A1:AK1")
    ws["A1"] = f"Reporte de operadores maquinaria ACR  |  Generado: {ahora_pe.strftime('%d/%m/%Y %H:%M')}"
    ws["A1"].font = Font(bold=True, size=13, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor="111827")
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 26

    # Fila 3: Mes actual
    ws.merge_cells("G3:AK3")
    ws["G3"] = f"{MESES_ES[hoy.month]} {hoy.year}"
    ws["G3"].font = Font(bold=True, size=11, color="FFFFFF")
    ws["G3"].fill = PatternFill("solid", fgColor="1F2937")
    ws["G3"].alignment = Alignment(horizontal="center", vertical="center")

    # Fila 4: Encabezados
    headers = [
        "Item",
        "Nombre Operador",
        "Frente",
        "Codigo Interno del equipo",
        f"Hor Inic. ({ayer.strftime('%d/%m/%Y')})",
        f"Hor Final ({hoy.strftime('%d/%m/%Y')})",
    ] + [f"{d:02d}" for d in range(1, 32)]
    ws.append([])  # Fila 2 vacía
    if ws.max_row < 3:
        ws.append([])
    for col_idx, h in enumerate(headers, start=1):
        c = ws.cell(row=4, column=col_idx, value=h)
        c.font = Font(bold=True, size=9, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="374151")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
    ws.row_dimensions[4].height = 28

    ayer_str = ayer.strftime("%Y-%m-%d")
    hoy_str = hoy.strftime("%Y-%m-%d")
    alertas_incongruencia = []

    fill_ok = PatternFill("solid", fgColor="DCFCE7")
    font_ok = Font(bold=True, color="166534")
    fill_x = PatternFill("solid", fgColor="FEE2E2")
    font_x = Font(bold=True, color="991B1B")
    fill_warn = PatternFill("solid", fgColor="FEF3C7")
    font_warn = Font(bold=True, color="92400E")

    for idx, op in enumerate(operadores, start=1):
        r = 4 + idx
        op_id = op.get("id")
        nombre = f"{op.get('nombres', '')} {op.get('apellidos', '')}".strip()
        dias_map = por_op_fecha.get(op_id, {})
        t_ult = ultimo_turno_op.get(op_id)
        t_ayer = dias_map.get(ayer_str)
        t_hoy = dias_map.get(hoy_str)

        frente = (t_hoy or t_ayer or t_ult or {}).get("proyecto_nombre") or "-"
        equipo = (t_hoy or t_ayer or t_ult or {}).get("equipo_codigo") or "-"

        hor_ayer = None
        if t_ayer:
            hor_ayer = t_ayer.get("horometro_fin") if t_ayer.get("horometro_fin") is not None else t_ayer.get("horometro_inicio")
        hor_hoy_fin = t_hoy.get("horometro_fin") if t_hoy else None
        hor_hoy_ini = t_hoy.get("horometro_inicio") if t_hoy else None

        # Verificar incongruencia entre cierre de ayer e inicio de hoy
        incongruente = False
        if hor_ayer is not None and hor_hoy_ini is not None:
            if abs(float(hor_hoy_ini) - float(hor_ayer)) > 0.1:
                incongruente = True
                alertas_incongruencia.append(
                    f"⚠️ {nombre} ({equipo}): Ayer cerró en {hor_ayer} h, hoy inició en {hor_hoy_ini} h"
                )

        row_vals = [
            idx,
            nombre,
            frente,
            equipo,
            hor_ayer if hor_ayer is not None else "-",
            hor_hoy_fin if hor_hoy_fin is not None else ("En turno" if t_hoy else "-"),
        ]
        for col_idx, val in enumerate(row_vals, start=1):
            c = ws.cell(row=r, column=col_idx, value=val)
            c.border = border
            c.font = Font(size=9)
            c.alignment = Alignment(horizontal="center" if col_idx in (1, 5, 6) else "left", vertical="center")
            if incongruente and col_idx in (5, 6):
                c.fill = fill_warn
                c.font = font_warn

        # Columnas 01..31
        for d in range(1, 32):
            col_idx = 6 + d
            c = ws.cell(row=r, column=col_idx)
            c.border = border
            c.alignment = Alignment(horizontal="center", vertical="center")
            if d <= hoy.day:
                f_check = hoy.replace(day=d).strftime("%Y-%m-%d")
                if f_check in dias_map:
                    c.value = "✓"
                    c.fill = fill_ok
                    c.font = font_ok
                else:
                    c.value = "X"
                    c.fill = fill_x
                    c.font = font_x

    # Anchos de columna
    ws.column_dimensions["A"].width = 6
    ws.column_dimensions["B"].width = 32
    ws.column_dimensions["C"].width = 20
    ws.column_dimensions["D"].width = 24
    ws.column_dimensions["E"].width = 18
    ws.column_dimensions["F"].width = 18
    for d in range(1, 32):
        ws.column_dimensions[get_column_letter(6 + d)].width = 4

    buf = BytesIO()
    wb.save(buf)
    filename = f"Reporte_Operadores_{hoy_str}.xlsx"
    caption = f"📋 *REPORTE OPERADORES ACR ({ahora_pe.strftime('%d/%m/%Y %H:%M')})*"
    if alertas_incongruencia:
        caption += "\n\n🚨 *ALARMAS DE INCONGRUENCIA DE HORÓMETRO:*\n" + "\n".join(alertas_incongruencia)
    return buf.getvalue(), filename, caption


def enviar_whatsapp(xlsx_bytes: bytes, filename: str, caption: str):
    b64 = base64.b64encode(xlsx_bytes).decode()
    for dest in DESTINOS:
        payload = {
            "number": dest,
            "filename": filename,
            "mimetype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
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
    xlsx, fname, cap = generar_excel_mensual()
    enviar_whatsapp(xlsx, fname, cap)
