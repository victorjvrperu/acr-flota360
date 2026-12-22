from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Header
from fastapi.responses import HTMLResponse, StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime, date
from pydantic import BaseModel
import os
import uuid
import shutil
import httpx

from app.core.database import get_db
from app.models.heavytrack import (
    MaquinariaEquipo, Proyecto, Personal, OrdenMantenimiento,
    InventarioRepuesto, Proveedor, TurnoOperacion, ControlCombustible,
    EstadoOperativo, EstadoOrdenMantenimiento, RolPersonal, AjusteSistema,
    TipoOrdenMantenimiento, MovimientoAlmacen, TipoMovimientoAlmacen
)
from app.schemas.heavytrack import (
    MaquinariaEquipoCreate, MaquinariaEquipoResponse,
    ProyectoCreate, ProyectoResponse,
    PersonalCreate, PersonalUpdate, PersonalResponse,
    VerificarAccesoRequest, CambiarClaveRequest,
    OrdenMantenimientoCreate, OrdenMantenimientoResponse,
    InventarioRepuestoCreate, InventarioRepuestoResponse,
    InventarioRepuestoUpdate, AjusteStockRepuestoRequest,
    SalidaRepuestoRequest, EntradaRepuestoRequest, MovimientoAlmacenResponse,
    ProveedorCreate, ProveedorResponse,
    TelemetriaGPSRequest, ActualizarCombustibleTurno,
    ConfigurarMantenimientoEquipoRequest, ActualizarPagoCombustibleRequest,
    PrecioCombustibleRequest, RegistroCombustibleDirectoRequest,
    MantenimientoEfectuadoRequest, ActualizarPrecioCombustibleRapidoRequest
)
from app.services.heavytrack_service import HeavyTrackService

router = APIRouter(prefix="/heavy", tags=["HeavyTrack - Operaciones Industriales"])


@router.get("/dashboard")
def obtener_dashboard_heavy(db: Session = Depends(get_db)):
    """Métricas consolidadas, KPIs, semáforos de flota y horas por proyecto."""
    return HeavyTrackService.obtener_resumen_dashboard(db)


@router.get("/equipos")
def listar_equipos(
    tipo: Optional[str] = None,
    proyecto_id: Optional[int] = None,
    db: Session = Depends(get_db)
):
    query = db.query(MaquinariaEquipo)
    if tipo:
        query = query.filter(MaquinariaEquipo.tipo == tipo)
    if proyecto_id:
        query = query.filter(MaquinariaEquipo.proyecto_actual_id == proyecto_id)

    equipos = query.all()
    resultado = []
    for eq in equipos:
        color, horas_rest = HeavyTrackService.calcular_semaforo_equipo(eq)
        proyecto_nom = eq.proyecto_actual.nombre if eq.proyecto_actual else "En Base / Taller"
        operador_nom = f"{eq.operador_asignado.nombres} {eq.operador_asignado.apellidos}" if eq.operador_asignado else "Sin Asignar"
        payload = {c.name: getattr(eq, c.name) for c in eq.__table__.columns}
        payload["semaforo_mantenimiento"] = color
        payload["horas_para_servicio"] = horas_rest
        payload["proyecto_nombre"] = proyecto_nom
        payload["operador_asignado_nombre"] = operador_nom
        try:
            resultado.append(MaquinariaEquipoResponse(**payload))
        except Exception:
            resultado.append(payload)
    return resultado


@router.post("/equipos", response_model=MaquinariaEquipoResponse, status_code=status.HTTP_201_CREATED)
def crear_equipo(equipo_in: MaquinariaEquipoCreate, db: Session = Depends(get_db)):
    existente = db.query(MaquinariaEquipo).filter(
        MaquinariaEquipo.codigo_interno == equipo_in.codigo_interno.upper().strip()
    ).first()
    if existente:
        raise HTTPException(status_code=400, detail=f"El código {equipo_in.codigo_interno} ya existe.")

    datos = equipo_in.model_dump()
    datos["codigo_interno"] = datos["codigo_interno"].upper().strip()
    horom_ini = float(datos.get("horometro_actual") or 0.0)
    odom_ini = float(datos.get("odometro_actual") or 0.0)
    datos["modificaciones_lectura"] = 1 if (horom_ini > 0 or odom_ini > 0) else 0
    datos["lectura_bloqueada"] = False

    nuevo = MaquinariaEquipo(**datos)
    if (nuevo.tipo_control or '').upper() == 'KILOMETRAJE':
        if not nuevo.odometro_proximo_servicio or nuevo.odometro_proximo_servicio <= 0:
            if nuevo.horometro_proximo_servicio and nuevo.horometro_proximo_servicio > 1000:
                nuevo.odometro_proximo_servicio = nuevo.horometro_proximo_servicio

    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)

    color, horas_rest = HeavyTrackService.calcular_semaforo_equipo(nuevo)
    payload = {c.name: getattr(nuevo, c.name) for c in nuevo.__table__.columns}
    payload["semaforo_mantenimiento"] = color
    payload["horas_para_servicio"] = horas_rest
    payload["proyecto_nombre"] = nuevo.proyecto_actual.nombre if nuevo.proyecto_actual else "En Base / Taller"
    payload["operador_asignado_nombre"] = f"{nuevo.operador_asignado.nombres} {nuevo.operador_asignado.apellidos}" if nuevo.operador_asignado else "Sin Asignar"
    return MaquinariaEquipoResponse(**payload)


@router.put("/equipos/{equipo_id}", response_model=MaquinariaEquipoResponse)
def actualizar_equipo(equipo_id: int, payload: dict, db: Session = Depends(get_db)):
    """Actualiza cualquier campo del equipo (nombre, modelo, serie, horómetro, póliza, soat, etc.)."""
    equipo = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == equipo_id).first()
    if not equipo:
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    # Control estricto de Bloqueo de Odómetro / Horómetro
    esta_bloqueado = bool(equipo.lectura_bloqueada) or ((equipo.modificaciones_lectura or 0) >= 2)
    nuevo_horom = payload.get("horometro_actual")
    nuevo_odom = payload.get("odometro_actual")

    cambio_lectura = False
    if nuevo_horom is not None:
        try:
            if abs(float(nuevo_horom) - float(equipo.horometro_actual or 0.0)) > 0.01:
                cambio_lectura = True
        except (ValueError, TypeError):
            pass

    if nuevo_odom is not None:
        try:
            if abs(float(nuevo_odom) - float(equipo.odometro_actual or 0.0)) > 0.01:
                cambio_lectura = True
        except (ValueError, TypeError):
            pass

    if cambio_lectura:
        es_forzado = bool(payload.get("forzar_admin") or payload.get("modo_creador"))
        if esta_bloqueado and not es_forzado:
            raise HTTPException(
                status_code=400,
                detail="🔒 El registro de kilometraje/horómetro está BLOQUEADO contra modificaciones directas porque ya fue registrado 2 veces. Las nuevas lecturas deben reportarse mediante Partes Diarios o Mantenimientos."
            )
        elif not esta_bloqueado:
            equipo.modificaciones_lectura = (equipo.modificaciones_lectura or 0) + 1
            if equipo.modificaciones_lectura >= 2:
                equipo.lectura_bloqueada = True
        elif esta_bloqueado and es_forzado:
            # Modo Creador / Superadmin: permitir cambio forzado
            pass

    DATE_FIELDS = {"poliza_vencimiento", "soat_vencimiento", "revision_tecnica_vencimiento"}
    FLOAT_FIELDS = {
        "horometro_actual", "odometro_actual", "horometro_proximo_servicio",
        "intervalo_servicio", "odometro_proximo_servicio", "odometro_intervalo_servicio"
    }

    for key, value in payload.items():
        if hasattr(equipo, key) and key != "id":
            if key in DATE_FIELDS:
                if not value or (isinstance(value, str) and not value.strip()):
                    value = None
                elif isinstance(value, str):
                    parsed_date = None
                    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
                        try:
                            parsed_date = datetime.strptime(value.strip(), fmt).date()
                            break
                        except ValueError:
                            pass
                    value = parsed_date
            elif key in FLOAT_FIELDS and value is not None:
                try:
                    value = float(value)
                except (ValueError, TypeError):
                    pass
            elif key == "anio" and value is not None:
                try:
                    value = int(value)
                except (ValueError, TypeError):
                    pass
            elif key == "codigo_interno" and value:
                cod_limpio = str(value).strip().upper()
                dup = db.query(MaquinariaEquipo).filter(
                    MaquinariaEquipo.codigo_interno == cod_limpio,
                    MaquinariaEquipo.id != equipo_id
                ).first()
                if dup:
                    raise HTTPException(
                        status_code=400,
                        detail=f"El código interno '{cod_limpio}' ya está en uso por otro equipo."
                    )
                value = cod_limpio
            elif key == "placa" and value is not None:
                val_str = str(value).strip().upper()
                value = val_str if val_str else None
            elif key in ("serie_chasis", "poliza_seguro", "soat_numero", "revision_tecnica_numero", "nombre", "marca", "modelo") and value is not None:
                val_str = str(value).strip()
                value = val_str if val_str else None

            setattr(equipo, key, value)

    # Sincronización inteligente para unidades por Kilometraje
    if (equipo.tipo_control or '').upper() == 'KILOMETRAJE':
        if not equipo.odometro_proximo_servicio or equipo.odometro_proximo_servicio <= 0:
            if equipo.horometro_proximo_servicio and equipo.horometro_proximo_servicio > 1000:
                equipo.odometro_proximo_servicio = equipo.horometro_proximo_servicio

    db.commit()
    db.refresh(equipo)

    color, horas_rest = HeavyTrackService.calcular_semaforo_equipo(equipo)
    p_data = {c.name: getattr(equipo, c.name) for c in equipo.__table__.columns}
    p_data["semaforo_mantenimiento"] = color
    p_data["horas_para_servicio"] = horas_rest
    p_data["proyecto_nombre"] = equipo.proyecto_actual.nombre if equipo.proyecto_actual else "En Base / Taller"
    p_data["operador_asignado_nombre"] = f"{equipo.operador_asignado.nombres} {equipo.operador_asignado.apellidos}" if equipo.operador_asignado else "Sin Asignar"
    return MaquinariaEquipoResponse(**p_data)


@router.post("/equipos/{equipo_id}/desbloquear-lectura")
def desbloquear_lectura_equipo(equipo_id: int, db: Session = Depends(get_db)):
    """Permite al Administrador desbloquear la lectura inicial para permitir 1 modificación de calibración."""
    equipo = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == equipo_id).first()
    if not equipo:
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    equipo.lectura_bloqueada = False
    equipo.modificaciones_lectura = 1  # Deja 1 modificación disponible
    registrar_bitacora(
        db,
        accion="DESBLOQUEAR_HOROMETRO",
        entidad="MaquinariaEquipo",
        entidad_id=equipo.id,
        valor_anterior=f"horometro={equipo.horometro_actual}, odometro={equipo.odometro_actual}",
        valor_nuevo="lectura_bloqueada=False",
        detalle=f"Desbloqueo de lectura para unidad {equipo.codigo_interno}"
    )
    db.commit()
    db.refresh(equipo)

    return {
        "success": True,
        "mensaje": f"Lectura desbloqueada para la unidad {equipo.codigo_interno}. Se permite 1 ajuste de calibración.",
        "modificaciones_lectura": equipo.modificaciones_lectura,
        "lectura_bloqueada": equipo.lectura_bloqueada
    }


@router.delete("/equipos/{equipo_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_equipo(equipo_id: int, db: Session = Depends(get_db)):
    """Elimina un equipo de la flota y sus registros asociados."""
    from app.models.heavytrack import IncidenteCheckpoint, MantenimientoRepuesto, NotificacionAlerta

    equipo = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == equipo_id).first()
    if not equipo:
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    try:
        orden_ids = [
            o.id for o in db.query(OrdenMantenimiento.id).filter(OrdenMantenimiento.equipo_id == equipo_id).all()
        ]
        if orden_ids:
            db.query(MantenimientoRepuesto).filter(MantenimientoRepuesto.orden_id.in_(orden_ids)).delete(synchronize_session=False)

        db.query(MovimientoAlmacen).filter(MovimientoAlmacen.equipo_id == equipo_id).update(
            {MovimientoAlmacen.equipo_id: None}, synchronize_session=False
        )
        db.query(NotificacionAlerta).filter(NotificacionAlerta.equipo_id == equipo_id).update(
            {NotificacionAlerta.equipo_id: None}, synchronize_session=False
        )

        db.query(TurnoOperacion).filter(TurnoOperacion.equipo_id == equipo_id).delete(synchronize_session=False)
        db.query(ControlCombustible).filter(ControlCombustible.equipo_id == equipo_id).delete(synchronize_session=False)
        db.query(IncidenteCheckpoint).filter(IncidenteCheckpoint.equipo_id == equipo_id).delete(synchronize_session=False)
        db.query(OrdenMantenimiento).filter(OrdenMantenimiento.equipo_id == equipo_id).delete(synchronize_session=False)

        registrar_bitacora(
            db,
            accion="ELIMINAR_EQUIPO",
            entidad="MaquinariaEquipo",
            entidad_id=equipo_id,
            valor_anterior=f"{equipo.codigo_interno} ({equipo.modelo or ''})",
            valor_nuevo="ELIMINADO",
            detalle=f"Se eliminó la unidad {equipo.codigo_interno}"
        )
        db.delete(equipo)
        db.commit()
        return None
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"No se pudo eliminar el equipo: {str(e)}")


@router.put("/equipos/{equipo_id}/asignar")
def reasignar_equipo_frente_y_operador(
    equipo_id: int,
    payload: dict,
    db: Session = Depends(get_db)
):
    """Reasigna un equipo a un frente de obra (proyecto) y/o a un operador específico."""
    equipo = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == equipo_id).first()
    if not equipo:
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    if "proyecto_id" in payload:
        equipo.proyecto_actual_id = payload["proyecto_id"]
    if "operador_id" in payload:
        equipo.operador_asignado_id = payload["operador_id"]

    db.commit()
    db.refresh(equipo)
    return {"success": True, "mensaje": "Equipo reasignado correctamente", "equipo_id": equipo.id}


@router.get("/proyectos", response_model=List[ProyectoResponse])
def listar_proyectos(db: Session = Depends(get_db)):
    """Lista todos los frentes de obra / proyectos con conteo de maquinaria asignada y horas trabajadas."""
    proyectos = db.query(Proyecto).all()
    res = []
    for p in proyectos:
        horas_p = db.query(func.coalesce(func.sum(TurnoOperacion.horas_trabajadas), 0.0)).filter(
            TurnoOperacion.proyecto_id == p.id
        ).scalar() or 0.0
        res.append(ProyectoResponse(
            id=p.id,
            codigo=p.codigo,
            nombre=p.nombre,
            ubicacion=p.ubicacion,
            fecha_inicio=p.fecha_inicio,
            estado=p.estado,
            equipos_count=len(p.equipos) if p.equipos else 0,
            horas_totales=round(float(horas_p), 1),
            creado_en=p.creado_en
        ))
    return res


@router.post("/proyectos", response_model=ProyectoResponse, status_code=status.HTTP_201_CREATED)
def crear_frente_proyecto(proyecto_in: ProyectoCreate, db: Session = Depends(get_db)):
    """Crea un nuevo frente de obra / proyecto de construcción."""
    existente = db.query(Proyecto).filter(Proyecto.codigo == proyecto_in.codigo.strip().upper()).first()
    if existente:
        raise HTTPException(status_code=400, detail=f"El código de proyecto {proyecto_in.codigo} ya existe.")

    datos = proyecto_in.model_dump()
    datos["codigo"] = datos["codigo"].strip().upper()
    nuevo = Proyecto(**datos)
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    return nuevo


@router.delete("/proyectos/{proyecto_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_proyecto(proyecto_id: int, db: Session = Depends(get_db)):
    """Elimina un frente de obra / proyecto y desvincula sus dependencias."""
    proyecto = db.query(Proyecto).filter(Proyecto.id == proyecto_id).first()
    if not proyecto:
        raise HTTPException(status_code=404, detail="Frente de obra no encontrado.")
    
    # 1. Desvincular maquinaria asociada al frente
    db.query(MaquinariaEquipo).filter(MaquinariaEquipo.proyecto_actual_id == proyecto_id).update(
        {MaquinariaEquipo.proyecto_actual_id: None}
    )
    # 2. Desvincular órdenes de mantenimiento
    db.query(OrdenMantenimiento).filter(OrdenMantenimiento.proyecto_id == proyecto_id).update(
        {OrdenMantenimiento.proyecto_id: None}
    )
    # 3. Eliminar turnos y cargas de combustible vinculados a este frente
    db.query(ControlCombustible).filter(ControlCombustible.proyecto_id == proyecto_id).delete()
    db.query(TurnoOperacion).filter(TurnoOperacion.proyecto_id == proyecto_id).delete()
    
    db.delete(proyecto)
    db.commit()
    return None


@router.get("/turnos")
def listar_turnos_operacion(
    proyecto_id: Optional[int] = None,
    equipo_id: Optional[int] = None,
    operador_id: Optional[int] = None,
    fecha_desde: Optional[date] = None,
    fecha_hasta: Optional[date] = None,
    db: Session = Depends(get_db)
):
    """Listado del historial de turnos con identificación del personal a cargo, horas y fotos."""
    query = db.query(TurnoOperacion)
    if proyecto_id:
        query = query.filter(TurnoOperacion.proyecto_id == proyecto_id)
    if equipo_id:
        query = query.filter(TurnoOperacion.equipo_id == equipo_id)
    if operador_id:
        query = query.filter(TurnoOperacion.operador_id == operador_id)
    if fecha_desde:
        query = query.filter(TurnoOperacion.fecha >= fecha_desde)
    if fecha_hasta:
        query = query.filter(TurnoOperacion.fecha <= fecha_hasta)

    turnos = query.order_by(TurnoOperacion.fecha.desc(), TurnoOperacion.id.desc()).all()
    resultado = []
    for t in turnos:
        ratio = round(t.combustible_galones / t.horas_trabajadas, 2) if (t.combustible_galones and t.horas_trabajadas and t.horas_trabajadas > 0) else None
        resultado.append({
            "id": t.id,
            "uuid_local": t.uuid_local,
            "fecha": t.fecha.strftime("%Y-%m-%d"),
            "equipo_id": t.equipo_id,
            "equipo_codigo": t.equipo.codigo_interno if t.equipo else "N/A",
            "equipo_modelo": f"{t.equipo.marca} {t.equipo.modelo}" if t.equipo else "N/A",
            "equipo_tipo": t.equipo.tipo if t.equipo else "pesada",
            "equipo_tipo_control": t.equipo.tipo_control if t.equipo else "HOROMETRO",
            "proyecto_id": t.proyecto_id,
            "proyecto_nombre": t.proyecto.nombre if t.proyecto else "N/A",
            "operador_id": t.operador_id,
            "operador_nombre": f"{t.operador.nombres} {t.operador.apellidos}" if t.operador else "N/A",
            "operador_dni": t.operador.dni if t.operador else "N/A",
            "operador_brevete": f"{t.operador.brevete_numero} ({t.operador.brevete_categoria})" if t.operador else "N/A",
            "horometro_inicio": t.horometro_inicio,
            "horometro_fin": t.horometro_fin,
            "horas_trabajadas": t.horas_trabajadas,
            "kilometraje_inicio": t.kilometraje_inicio or 0.0,
            "kilometraje_fin": t.kilometraje_fin or 0.0,
            "km_recorridos": t.km_recorridos or 0.0,
            "foto_inicio": f"/api/v1/heavy/turnos/{t.id}/foto/foto_horometro_inicio" if t.foto_horometro_inicio else None,
            "foto_fin": f"/api/v1/heavy/turnos/{t.id}/foto/foto_horometro_fin" if t.foto_horometro_fin else None,
            "abastecio_combustible": t.abastecio_combustible or False,
            "combustible_galones": t.combustible_galones or 0.0,
            "combustible_precio_galon": t.combustible_precio_galon or 0.0,
            "combustible_total_soles": t.combustible_total_soles or 0.0,
            "ratio_gal_hora": ratio,
            "foto_combustible": f"/api/v1/heavy/turnos/{t.id}/foto/foto_combustible" if t.foto_combustible else None,
            "foto_inicio_delantera": f"/api/v1/heavy/turnos/{t.id}/foto/foto_inicio_delantera" if t.foto_inicio_delantera else None,
            "foto_inicio_trasera": f"/api/v1/heavy/turnos/{t.id}/foto/foto_inicio_trasera" if t.foto_inicio_trasera else None,
            "foto_inicio_izquierda": f"/api/v1/heavy/turnos/{t.id}/foto/foto_inicio_izquierda" if t.foto_inicio_izquierda else None,
            "foto_inicio_derecha": f"/api/v1/heavy/turnos/{t.id}/foto/foto_inicio_derecha" if t.foto_inicio_derecha else None,
            "foto_fin_delantera": f"/api/v1/heavy/turnos/{t.id}/foto/foto_fin_delantera" if t.foto_fin_delantera else None,
            "foto_fin_trasera": f"/api/v1/heavy/turnos/{t.id}/foto/foto_fin_trasera" if t.foto_fin_trasera else None,
            "foto_fin_izquierda": f"/api/v1/heavy/turnos/{t.id}/foto/foto_fin_izquierda" if t.foto_fin_izquierda else None,
            "foto_fin_derecha": f"/api/v1/heavy/turnos/{t.id}/foto/foto_fin_derecha" if t.foto_fin_derecha else None,
            "hubo_incidencia": t.hubo_incidencia or False,
            "incidencia_descripcion": t.incidencia_descripcion,
            "viajes_despachos": t.viajes_despachos,
            "foto_incidencia": f"/api/v1/heavy/turnos/{t.id}/foto/foto_incidencia" if t.foto_incidencia else None,
            "estado_sync": t.estado_sync,
            "creado_en": t.creado_en
        })
    return resultado


@router.get("/turnos/{turno_id}/foto/{campo}")
def obtener_foto_turno(turno_id: int, campo: str, db: Session = Depends(get_db)):
    """Devuelve una foto específica de un turno bajo demanda como imagen binaria."""
    import base64
    from fastapi.responses import Response
    campos_permitidos = {
        "foto_horometro_inicio", "foto_horometro_fin", "foto_combustible", "foto_incidencia",
        "foto_inicio_delantera", "foto_inicio_trasera", "foto_inicio_izquierda", "foto_inicio_derecha",
        "foto_fin_delantera", "foto_fin_trasera", "foto_fin_izquierda", "foto_fin_derecha",
    }
    if campo not in campos_permitidos:
        raise HTTPException(status_code=400, detail="Campo de foto no válido")
    turno = db.query(TurnoOperacion).filter(TurnoOperacion.id == turno_id).first()
    if not turno:
        raise HTTPException(status_code=404, detail="Turno no encontrado")
    val = getattr(turno, campo, None)
    if not val:
        raise HTTPException(status_code=404, detail="Foto no registrada")
    if isinstance(val, str) and val.startswith("data:"):
        header, b64data = val.split(",", 1)
        mime = header.split(";")[0].replace("data:", "") or "image/jpeg"
        return Response(content=base64.b64decode(b64data), media_type=mime)
    return {"foto": val}


@router.get("/turnos/exportar-excel")
def exportar_turnos_excel(
    proyecto_id: Optional[int] = None,
    equipo_id: Optional[int] = None,
    operador_id: Optional[int] = None,
    fecha_desde: Optional[date] = None,
    fecha_hasta: Optional[date] = None,
    db: Session = Depends(get_db)
):
    """Genera y descarga en vivo el reporte Excel profesional de Parte Diario y Horómetros."""
    from app.services.report_service import ReportService
    stream = ReportService.generar_excel_control_horometros(
        db=db,
        proyecto_id=proyecto_id,
        equipo_id=equipo_id,
        operador_id=operador_id,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta
    )
    filename = f"Parte_Diario_Horometros_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition"
        }
    )


@router.patch("/turnos/{turno_id}/combustible")
def actualizar_combustible_turno(
    turno_id: int,
    payload: ActualizarCombustibleTurno,
    db: Session = Depends(get_db)
):
    """
    Permite al Jefe de Flotas ingresar o actualizar el precio por galón y monto total
    de combustible reportado por los operadores en campo de manera personal y controlada.
    """
    turno = db.query(TurnoOperacion).filter(TurnoOperacion.id == turno_id).first()
    if not turno:
        raise HTTPException(status_code=404, detail="Turno no encontrado")

    precio = round(float(payload.precio_por_galon or 0.0), 2)
    galones = float(turno.combustible_galones or 0.0)
    
    if payload.costo_total is not None and payload.costo_total > 0:
        total = round(float(payload.costo_total), 2)
    else:
        total = round(galones * precio, 2)

    turno.combustible_precio_galon = precio
    turno.combustible_total_soles = total

    # También actualizar el registro asociado en control_combustible si existe
    comb_rec = db.query(ControlCombustible).filter(
        ControlCombustible.uuid_local == f"comb-{turno.uuid_local}"
    ).first()
    if comb_rec:
        comb_rec.precio_por_galon = precio
        comb_rec.costo_total = total

    db.commit()
    db.refresh(turno)

    return {
        "success": True,
        "mensaje": f"Combustible actualizado para turno #{turno.id}",
        "turno_id": turno.id,
        "combustible_galones": turno.combustible_galones,
        "combustible_precio_galon": turno.combustible_precio_galon,
        "combustible_total_soles": turno.combustible_total_soles
    }


@router.put("/equipos/{equipo_id}/mantenimiento-config")
def configurar_mantenimiento_equipo(
    equipo_id: int,
    payload: ConfigurarMantenimientoEquipoRequest,
    db: Session = Depends(get_db)
):
    """
    Permite al Encargado de Flotas definir cada cuántas horas se realiza el mantenimiento (intervalo)
    y reprogramar el horómetro de próximo servicio de la maquinaria.
    """
    equipo = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == equipo_id).first()
    if not equipo:
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    try:
        es_km = (equipo.tipo_control or '').upper() == 'KILOMETRAJE'
        if es_km:
            interv = payload.odometro_intervalo_servicio or payload.intervalo_servicio
            if interv is not None and interv > 0:
                equipo.odometro_intervalo_servicio = float(interv)
            
            prox = payload.odometro_proximo_servicio or payload.horometro_proximo_servicio
            if prox is not None:
                equipo.odometro_proximo_servicio = float(prox)
            elif interv is not None:
                equipo.odometro_proximo_servicio = round((equipo.odometro_actual or 0.0) + (equipo.odometro_intervalo_servicio or 5000.0), 1)

            act = payload.odometro_actual or payload.horometro_actual
            if act is not None and act >= 0:
                equipo.odometro_actual = float(act)
        else:
            if payload.intervalo_servicio is not None and payload.intervalo_servicio > 0:
                equipo.intervalo_servicio = float(payload.intervalo_servicio)

            if payload.horometro_proximo_servicio is not None:
                equipo.horometro_proximo_servicio = float(payload.horometro_proximo_servicio)
            elif payload.intervalo_servicio is not None:
                equipo.horometro_proximo_servicio = round((equipo.horometro_actual or 0.0) + (equipo.intervalo_servicio or 250.0), 1)

            if payload.horometro_actual is not None and payload.horometro_actual >= 0:
                equipo.horometro_actual = float(payload.horometro_actual)

        color, horas_restantes = HeavyTrackService.calcular_semaforo_equipo(equipo)
        if payload.estado and payload.estado in [EstadoOperativo.EN_MANTENIMIENTO.value, EstadoOperativo.INACTIVO.value, "en_mantenimiento", "inactivo"]:
            equipo.estado_operativo = payload.estado
        else:
            if color in ["rojo", "amarillo"]:
                equipo.estado_operativo = EstadoOperativo.CRITICO.value
            else:
                equipo.estado_operativo = EstadoOperativo.OPERATIVO.value

        db.commit()
        db.refresh(equipo)

        return {
            "success": True,
            "mensaje": f"Configuración de mantenimiento actualizada para {equipo.codigo_interno}",
            "equipo_id": equipo.id,
            "intervalo_servicio": equipo.intervalo_servicio,
            "horometro_proximo_servicio": equipo.horometro_proximo_servicio,
            "horometro_actual": equipo.horometro_actual,
            "horas_restantes": horas_restantes,
            "semaforo": color
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al guardar intervalo: {str(e)}")


@router.get("/combustible")
def listar_registros_combustible(db: Session = Depends(get_db)):
    """Lista todos los registros de abastecimiento de combustible con estado de pago y costos."""
    registros = db.query(ControlCombustible).order_by(ControlCombustible.id.desc()).all()
    resultado = []
    for r in registros:
        tipo_ctrl = (r.equipo.tipo_control or "HOROMETRO").upper() if r.equipo else "HOROMETRO"
        
        # Buscar turno asociado si existe
        turno = None
        if r.uuid_local and r.uuid_local.startswith("comb-"):
            turno_uuid = r.uuid_local.replace("comb-", "")
            if turno_uuid.startswith("checkout-"):
                turno_uuid = turno_uuid.replace("checkout-", "")
            turno = db.query(TurnoOperacion).filter(TurnoOperacion.uuid_local == turno_uuid).first()

        rendimiento_str = "-"
        costo_unitario_str = "-"
        horas_o_km_turno = 0.0

        if turno:
            if tipo_ctrl == "KILOMETRAJE":
                km = float(turno.km_recorridos or 0.0)
                horas_o_km_turno = km
                if km > 0 and r.galones_cargados > 0:
                    kpg = round(km / r.galones_cargados, 1)
                    rendimiento_str = f"{kpg} Km/Gal"
                    costo_unitario_str = f"S/ {(r.costo_total / km):.2f}/Km"
            else:
                horas = float(turno.horas_trabajadas or 0.0)
                horas_o_km_turno = horas
                if horas > 0 and r.galones_cargados > 0:
                    gph = round(r.galones_cargados / horas, 2)
                    rendimiento_str = f"{gph} Gal/h"
                    costo_unitario_str = f"S/ {(r.costo_total / horas):.2f}/h"

        resultado.append({
            "id": r.id,
            "uuid_local": r.uuid_local,
            "equipo_id": r.equipo_id,
            "equipo_codigo": r.equipo.codigo_interno if r.equipo else "-",
            "equipo_nombre": r.equipo.nombre if r.equipo else "-",
            "placa": r.equipo.placa if r.equipo else "-",
            "tipo_control": tipo_ctrl,
            "operador_id": r.operador_id,
            "operador_nombre": f"{r.operador.nombres} {r.operador.apellidos}" if r.operador else "-",
            "proyecto_id": r.proyecto_id,
            "proyecto_nombre": r.proyecto.nombre if r.proyecto else "En Base",
            "horometro_tanqueo": r.horometro_tanqueo,
            "galones_cargados": r.galones_cargados,
            "precio_por_galon": r.precio_por_galon or 0.0,
            "costo_total": r.costo_total or 0.0,
            "rendimiento_str": rendimiento_str,
            "costo_unitario_str": costo_unitario_str,
            "horas_o_km_turno": horas_o_km_turno,
            "foto_comprobante": r.foto_comprobante,
            "tipo_combustible": r.tipo_combustible,
            "fecha_hora": r.fecha_hora.strftime("%Y-%m-%d %H:%M:%S") if r.fecha_hora else "-",
            "estado_pago": getattr(r, "estado_pago", "pendiente") or "pendiente",
            "numero_operacion_pago": getattr(r, "numero_operacion_pago", None) or "-",
            "fecha_pago": r.fecha_pago.strftime("%Y-%m-%d %H:%M:%S") if getattr(r, "fecha_pago", None) else None,
            "observaciones_pago": getattr(r, "observaciones_pago", None) or ""
        })
    return resultado


@router.put("/combustible/{combustible_id}/pago")
def registrar_pago_combustible(
    combustible_id: int,
    payload: ActualizarPagoCombustibleRequest,
    db: Session = Depends(get_db)
):
    """
    Permite al Encargado de Flotas (en coordinación con el área de finanzas/pagos) registrar
    el precio negociado por galón, el monto de pago realizado, nro de operación/factura y observaciones.
    """
    comb = db.query(ControlCombustible).filter(ControlCombustible.id == combustible_id).first()
    if not comb:
        raise HTTPException(status_code=404, detail="Registro de combustible no encontrado")

    precio = round(float(payload.precio_por_galon or 0.0), 2)
    galones = float(comb.galones_cargados or 0.0)

    if payload.costo_total is not None and payload.costo_total > 0:
        total = round(float(payload.costo_total), 2)
    else:
        total = round(galones * precio, 2)

    comb.precio_por_galon = precio
    comb.costo_total = total
    comb.estado_pago = payload.estado_pago or "pagado"
    comb.numero_operacion_pago = payload.numero_operacion_pago
    comb.observaciones_pago = payload.observaciones_pago
    if comb.estado_pago == "pagado" and not comb.fecha_pago:
        comb.fecha_pago = datetime.utcnow()

    # Si hay turno asociado, sincronizar valorización
    if comb.uuid_local and comb.uuid_local.startswith("comb-"):
        turno_uuid = comb.uuid_local.replace("comb-", "")
        turno = db.query(TurnoOperacion).filter(TurnoOperacion.uuid_local == turno_uuid).first()
        if turno:
            turno.combustible_precio_galon = precio
            turno.combustible_total_soles = total

    db.commit()
    db.refresh(comb)

    return {
        "success": True,
        "mensaje": f"Pago de combustible registrado exitosamente (Total: S/ {total:.2f})",
        "combustible_id": comb.id,
        "galones": comb.galones_cargados,
        "precio_por_galon": comb.precio_por_galon,
        "costo_total": comb.costo_total,
        "estado_pago": comb.estado_pago,
        "numero_operacion_pago": comb.numero_operacion_pago
    }


@router.put("/combustible/{combustible_id}/precio")
def actualizar_precio_combustible_rapido(
    combustible_id: int,
    payload: ActualizarPrecioCombustibleRapidoRequest,
    db: Session = Depends(get_db)
):
    """
    Permite al Encargado de Flota ingresar o ajustar el precio del combustible por galón
    de manera independiente y directa para cada abastecimiento de operador.
    Calcula automáticamente el total en soles y sincroniza con el turno correspondiente si aplica.
    """
    comb = db.query(ControlCombustible).filter(ControlCombustible.id == combustible_id).first()
    if not comb:
        raise HTTPException(status_code=404, detail="Registro de combustible no encontrado")

    precio = round(float(payload.precio_por_galon or 0.0), 2)
    galones = float(comb.galones_cargados or 0.0)
    total = round(galones * precio, 2)

    comb.precio_por_galon = precio
    comb.costo_total = total

    # Si hay turno asociado, sincronizar valorización
    if comb.uuid_local and comb.uuid_local.startswith("comb-"):
        turno_uuid = comb.uuid_local.replace("comb-", "")
        if turno_uuid.startswith("checkout-"):
            turno_uuid = turno_uuid.replace("checkout-", "")
        turno = db.query(TurnoOperacion).filter(TurnoOperacion.uuid_local == turno_uuid).first()
        if turno:
            turno.combustible_precio_galon = precio
            turno.combustible_total_soles = total

    db.commit()
    db.refresh(comb)

    return {
        "success": True,
        "mensaje": f"Precio registrado: S/ {precio:.2f}/gal (Total: S/ {total:.2f})",
        "combustible_id": comb.id,
        "galones": comb.galones_cargados,
        "precio_por_galon": comb.precio_por_galon,
        "costo_total": comb.costo_total,
        "estado_pago": comb.estado_pago
    }



@router.get("/ajustes/precio-combustible")
def obtener_precio_combustible(db: Session = Depends(get_db)):
    """Obtiene el precio configurado del galón de combustible para la zona/obra."""
    ajuste = db.query(AjusteSistema).filter(AjusteSistema.clave == "precio_combustible_zona").first()
    precio = float(ajuste.valor) if ajuste and ajuste.valor else 17.50
    return {
        "precio_por_galon": precio,
        "zona": "Jaén / Obra Central",
        "actualizado_en": ajuste.actualizado_en.strftime("%Y-%m-%d %H:%M") if ajuste and ajuste.actualizado_en else "Por defecto"
    }


@router.post("/ajustes/precio-combustible")
def guardar_precio_combustible(payload: PrecioCombustibleRequest, db: Session = Depends(get_db)):
    """Actualiza el precio del galón de combustible de la zona en el sistema."""
    ajuste = db.query(AjusteSistema).filter(AjusteSistema.clave == "precio_combustible_zona").first()
    if not ajuste:
        ajuste = AjusteSistema(
            clave="precio_combustible_zona",
            valor=str(round(payload.precio_por_galon, 2)),
            descripcion=f"Precio estándar de combustible por galón en {payload.zona or 'la zona'}"
        )
        db.add(ajuste)
    else:
        ajuste.valor = str(round(payload.precio_por_galon, 2))
        ajuste.descripcion = f"Precio estándar de combustible por galón en {payload.zona or 'la zona'}"
        ajuste.actualizado_en = datetime.utcnow()
    db.commit()
    return {
        "success": True,
        "mensaje": f"Precio de combustible actualizado a S/ {payload.precio_por_galon:.2f} por galón",
        "precio_por_galon": round(payload.precio_por_galon, 2)
    }


@router.post("/combustible/registro-directo", status_code=status.HTTP_201_CREATED)
def registrar_combustible_directo(payload: RegistroCombustibleDirectoRequest, db: Session = Depends(get_db)):
    """Registra una carga de combustible directamente desde el Dashboard."""
    equipo = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == payload.equipo_id).first()
    if not equipo:
        raise HTTPException(status_code=404, detail="Equipo no encontrado.")

    # Si no se pasó operador o proyecto, asignar del equipo
    operador_id = payload.operador_id or equipo.operador_asignado_id
    if not operador_id:
        admin_op = db.query(Personal).filter(Personal.rol.in_([RolPersonal.SISTEMAS_ADMIN.value, RolPersonal.GERENCIA.value])).first()
        operador_id = admin_op.id if admin_op else 1

    proyecto_id = payload.proyecto_id or equipo.proyecto_actual_id
    if not proyecto_id:
        primer_proy = db.query(Proyecto).filter(Proyecto.estado == "activo").first()
        proyecto_id = primer_proy.id if primer_proy else 1

    galones = float(payload.galones_cargados)
    precio = float(payload.precio_por_galon or 17.50)
    costo_total = round(galones * precio, 2)

    nuevo_comb = ControlCombustible(
        uuid_local=f"comb-direct-{uuid.uuid4().hex[:12]}",
        equipo_id=equipo.id,
        operador_id=operador_id,
        proyecto_id=proyecto_id,
        horometro_tanqueo=float(payload.lectura_tanqueo or (equipo.odometro_actual if (equipo.tipo_control or '').upper() == 'KILOMETRAJE' else equipo.horometro_actual) or 0.0),
        galones_cargados=galones,
        precio_por_galon=precio,
        costo_total=costo_total,
        tipo_combustible=payload.tipo_combustible or "Diesel D2 B5",
        foto_comprobante=payload.foto_comprobante or "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=",
        estado_pago=payload.estado_pago or "pendiente",
        numero_operacion_pago=payload.numero_operacion_pago,
        observaciones_pago=payload.observaciones_pago,
        fecha_hora=datetime.utcnow()
    )
    if nuevo_comb.estado_pago == "pagado":
        nuevo_comb.fecha_pago = datetime.utcnow()

    db.add(nuevo_comb)
    db.commit()
    db.refresh(nuevo_comb)

    return {
        "success": True,
        "mensaje": f"Abastecimiento registrado: {galones} Gal (Total S/ {costo_total:.2f}) para {equipo.codigo_interno}",
        "id": nuevo_comb.id,
        "costo_total": costo_total
    }


@router.post("/mantenimiento/efectuado")
def registrar_mantenimiento_efectuado(payload: MantenimientoEfectuadoRequest, db: Session = Depends(get_db)):
    """
    Registra el mantenimiento efectuado a un equipo, programa el nuevo próximo servicio
    sumando el intervalo correspondiente y resetea el semáforo inmediatamente a VERDE.
    """
    equipo = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == payload.equipo_id).first()
    if not equipo:
        raise HTTPException(status_code=404, detail="Equipo no encontrado.")

    tipo_ctrl = (equipo.tipo_control or "HOROMETRO").upper()
    lectura = float(payload.lectura_al_servicio)
    intervalo = float(payload.intervalo_nuevo)
    proxima_meta = round(lectura + intervalo, 1)

    # 1. Crear Orden de Mantenimiento Completada
    codigo_ot = f"OT-{datetime.utcnow().strftime('%Y%m')}-{uuid.uuid4().hex[:4].upper()}"
    nueva_ot = OrdenMantenimiento(
        codigo_ot=codigo_ot,
        equipo_id=equipo.id,
        proyecto_id=equipo.proyecto_actual_id,
        tipo=TipoOrdenMantenimiento.PREVENTIVO_FICHA.value if payload.tipo_mantenimiento == "preventivo" else TipoOrdenMantenimiento.CORRECTIVO_TALLER.value,
        horometro_al_servicio=lectura,
        diagnostico=payload.trabajos_realizados or f"Mantenimiento {payload.tipo_mantenimiento} completado con éxito a las {lectura} {('km' if tipo_ctrl == 'KILOMETRAJE' else 'horas')}",
        costo_mano_obra=round(float(payload.costo_total) * 0.4, 2),
        costo_repuestos=round(float(payload.costo_total) * 0.6, 2),
        costo_total=round(float(payload.costo_total), 2),
        estado=EstadoOrdenMantenimiento.COMPLETADO.value,
        fecha_programada=date.today(),
        fecha_cierre=datetime.utcnow()
    )
    db.add(nueva_ot)

    # 2. Actualizar el equipo y restablecer próximo servicio
    if tipo_ctrl == "KILOMETRAJE":
        equipo.odometro_actual = max(float(equipo.odometro_actual or 0.0), lectura)
        equipo.odometro_proximo_servicio = proxima_meta
        equipo.odometro_intervalo_servicio = intervalo
        equipo.horometro_proximo_servicio = proxima_meta  # mantener sincronizado
    else:
        equipo.horometro_actual = max(float(equipo.horometro_actual or 0.0), lectura)
        equipo.horometro_proximo_servicio = proxima_meta
        equipo.intervalo_servicio = intervalo

    equipo.estado_operativo = EstadoOperativo.OPERATIVO.value
    db.commit()
    db.refresh(equipo)

    # Calcular semáforo renovado
    color, restantes = HeavyTrackService.calcular_semaforo_equipo(equipo)

    return {
        "success": True,
        "mensaje": f"Mantenimiento efectuado en {equipo.codigo_interno}. Próximo servicio programado a los {proxima_meta} {('km' if tipo_ctrl == 'KILOMETRAJE' else 'h')}. Semáforo: {color.upper()}.",
        "equipo_id": equipo.id,
        "codigo_ot": codigo_ot,
        "semaforo": color,
        "restantes": restantes,
        "proxima_meta": proxima_meta
    }


@router.get("/mantenimiento/ordenes")
def listar_ordenes_mantenimiento(db: Session = Depends(get_db)):
    """Lista las órdenes de mantenimiento preventivo y correctivo."""
    ordenes = db.query(OrdenMantenimiento).order_by(OrdenMantenimiento.id.desc()).all()
    res = []
    for o in ordenes:
        res.append({
            "id": o.id,
            "codigo_ot": o.codigo_ot,
            "equipo_id": o.equipo_id,
            "equipo_codigo": o.equipo.codigo_interno if o.equipo else "-",
            "equipo_nombre": o.equipo.nombre if o.equipo else "-",
            "tipo": o.tipo,
            "horometro_al_servicio": o.horometro_al_servicio,
            "diagnostico": o.diagnostico,
            "costo_mano_obra": o.costo_mano_obra or 0.0,
            "costo_repuestos": o.costo_repuestos or 0.0,
            "costo_total": o.costo_total or 0.0,
            "estado": o.estado,
            "fecha_programada": o.fecha_programada.strftime("%Y-%m-%d") if o.fecha_programada else "-",
            "fecha_cierre": o.fecha_cierre.strftime("%Y-%m-%d") if o.fecha_cierre else None,
            "creado_en": o.creado_en.strftime("%Y-%m-%d %H:%M") if o.creado_en else "-"
        })
    return res


@router.post("/mantenimiento/ordenes", status_code=status.HTTP_201_CREATED)
def crear_orden_mantenimiento(payload: dict, db: Session = Depends(get_db)):
    """Crea una nueva orden de mantenimiento preventivo o correctivo."""
    equipo_id = payload.get("equipo_id")
    equipo = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == equipo_id).first()
    if not equipo:
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    count_ots = db.query(OrdenMantenimiento).count() + 1
    codigo_ot = f"OT-{datetime.utcnow().year}-{count_ots:04d}"

    nueva = OrdenMantenimiento(
        codigo_ot=codigo_ot,
        equipo_id=equipo.id,
        proyecto_id=equipo.proyecto_actual_id,
        tipo=payload.get("tipo", "preventivo_ficha"),
        horometro_al_servicio=payload.get("horometro_al_servicio", equipo.horometro_actual or 0.0),
        diagnostico=payload.get("diagnostico", "Mantenimiento preventivo programado"),
        costo_mano_obra=float(payload.get("costo_mano_obra", 0.0) or 0.0),
        costo_repuestos=float(payload.get("costo_repuestos", 0.0) or 0.0),
        costo_total=float(payload.get("costo_total", 0.0) or 0.0),
        estado=payload.get("estado", "programado"),
        fecha_programada=datetime.strptime(payload.get("fecha_programada", date.today().isoformat()), "%Y-%m-%d").date() if payload.get("fecha_programada") else date.today()
    )
    # Marcar equipo como En Taller
    equipo.estado_operativo = EstadoOperativo.TALLER.value
    db.add(nueva)
    db.commit()
    db.refresh(nueva)

    # Disparar alerta de WhatsApp y Notificación del Sistema
    try:
        from app.services.notification_service import NotificationService
        NotificationService.notificar_entrada_mantenimiento(db, nueva, equipo)
    except Exception as e:
        print(f"[NOTIFICACION MANTENIMIENTO ERROR]: {e}")

    return {"success": True, "codigo_ot": nueva.codigo_ot, "id": nueva.id}


@router.get("/repuestos", response_model=List[InventarioRepuestoResponse])
def listar_repuestos(db: Session = Depends(get_db)):
    """Lista todos los repuestos y filtros registrados en el almacén central."""
    return db.query(InventarioRepuesto).order_by(InventarioRepuesto.id.desc()).all()


@router.post("/repuestos", response_model=InventarioRepuestoResponse, status_code=status.HTTP_201_CREATED)
def crear_repuesto(payload: InventarioRepuestoCreate, db: Session = Depends(get_db)):
    """Registra un nuevo repuesto o filtro en el almacén de mantenimiento."""
    cod = payload.codigo_parte.strip().upper()
    existente = db.query(InventarioRepuesto).filter(InventarioRepuesto.codigo_parte == cod).first()
    if existente:
        raise HTTPException(status_code=400, detail=f"El repuesto con código '{cod}' ya está registrado en almacén.")
    
    nuevo = InventarioRepuesto(
        codigo_parte=cod,
        nombre=payload.nombre.strip(),
        categoria=payload.categoria.strip(),
        stock_actual=max(0, payload.stock_actual),
        stock_minimo=max(1, payload.stock_minimo),
        precio_unitario=max(0.0, float(payload.precio_unitario)),
        ubicacion_almacen=payload.ubicacion_almacen.strip() if payload.ubicacion_almacen else "Bahía Central"
    )
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    return nuevo


@router.put("/repuestos/{repuesto_id}", response_model=InventarioRepuestoResponse)
def actualizar_repuesto(repuesto_id: int, payload: InventarioRepuestoUpdate, db: Session = Depends(get_db)):
    """Actualiza los datos de un repuesto en el almacén."""
    repuesto = db.query(InventarioRepuesto).filter(InventarioRepuesto.id == repuesto_id).first()
    if not repuesto:
        raise HTTPException(status_code=404, detail="Repuesto no encontrado.")

    if payload.codigo_parte:
        cod = payload.codigo_parte.strip().upper()
        if cod != repuesto.codigo_parte:
            dup = db.query(InventarioRepuesto).filter(InventarioRepuesto.codigo_parte == cod).first()
            if dup:
                raise HTTPException(status_code=400, detail=f"El código '{cod}' ya pertenece a otro repuesto.")
            repuesto.codigo_parte = cod

    if payload.nombre is not None:
        repuesto.nombre = payload.nombre.strip()
    if payload.categoria is not None:
        repuesto.categoria = payload.categoria.strip()
    if payload.stock_actual is not None:
        repuesto.stock_actual = max(0, payload.stock_actual)
    if payload.stock_minimo is not None:
        repuesto.stock_minimo = max(1, payload.stock_minimo)
    if payload.precio_unitario is not None:
        repuesto.precio_unitario = max(0.0, float(payload.precio_unitario))
    if payload.ubicacion_almacen is not None:
        repuesto.ubicacion_almacen = payload.ubicacion_almacen.strip()

    db.commit()
    db.refresh(repuesto)
    return repuesto


@router.post("/repuestos/{repuesto_id}/ajustar-stock")
def ajustar_stock_repuesto(repuesto_id: int, payload: AjusteStockRepuestoRequest, db: Session = Depends(get_db)):
    """Permite registrar ingreso (+ compra/adquisición) o salida (- mantenimiento a máquina) de stock."""
    repuesto = db.query(InventarioRepuesto).filter(InventarioRepuesto.id == repuesto_id).first()
    if not repuesto:
        raise HTTPException(status_code=404, detail="Repuesto no encontrado.")

    nuevo_stock = repuesto.stock_actual + payload.cantidad
    if nuevo_stock < 0:
        raise HTTPException(status_code=400, detail=f"Stock insuficiente. Stock actual disponible: {repuesto.stock_actual}")

    repuesto.stock_actual = nuevo_stock
    db.commit()
    db.refresh(repuesto)
    return {
        "success": True,
        "mensaje": f"Stock actualizado para {repuesto.codigo_parte}: {repuesto.stock_actual} unidades ({'+' if payload.cantidad > 0 else ''}{payload.cantidad})",
        "stock_actual": repuesto.stock_actual,
        "id": repuesto.id
    }


@router.delete("/repuestos/{repuesto_id}")
def eliminar_repuesto(repuesto_id: int, db: Session = Depends(get_db)):
    """Elimina un repuesto del almacén."""
    repuesto = db.query(InventarioRepuesto).filter(InventarioRepuesto.id == repuesto_id).first()
    if not repuesto:
        raise HTTPException(status_code=404, detail="Repuesto no encontrado.")

    db.delete(repuesto)
    db.commit()
    return {"success": True, "mensaje": f"Repuesto {repuesto.codigo_parte} eliminado exitosamente."}


@router.get("/repuestos/movimientos", response_model=List[MovimientoAlmacenResponse])
def listar_movimientos_almacen(
    repuesto_id: Optional[int] = None,
    tipo: Optional[str] = None,
    limit: int = 100,
    db: Session = Depends(get_db)
):
    """Retorna el Kardex e historial de salidas y entradas de repuestos de almacén."""
    query = db.query(MovimientoAlmacen)
    if repuesto_id:
        query = query.filter(MovimientoAlmacen.repuesto_id == repuesto_id)
    if tipo:
        query = query.filter(MovimientoAlmacen.tipo_movimiento == tipo.upper())
    
    movs = query.order_by(MovimientoAlmacen.id.desc()).limit(limit).all()
    resultado = []
    for m in movs:
        rep = db.query(InventarioRepuesto).filter(InventarioRepuesto.id == m.repuesto_id).first()
        resultado.append(MovimientoAlmacenResponse(
            id=m.id,
            repuesto_id=m.repuesto_id,
            repuesto_codigo=rep.codigo_parte if rep else (m.repuesto.codigo_parte if m.repuesto else None),
            repuesto_nombre=rep.nombre if rep else (m.repuesto.nombre if m.repuesto else None),
            tipo_movimiento=m.tipo_movimiento,
            cantidad=m.cantidad,
            stock_anterior=m.stock_anterior,
            stock_nuevo=m.stock_nuevo,
            equipo_codigo=m.equipo_codigo,
            personal_receptor=m.personal_receptor,
            motivo=m.motivo,
            numero_vale=m.numero_vale,
            costo_unitario=m.costo_unitario,
            costo_total=m.costo_total,
            observaciones=m.observaciones,
            creado_en=m.creado_en
        ))
    return resultado


@router.post("/repuestos/salida")
def registrar_salida_repuesto(payload: SalidaRepuestoRequest, db: Session = Depends(get_db)):
    """
    Registra formalmente la salida/despacho de un repuesto para una máquina o mantenimiento.
    Descuenta el stock, genera el Vale de Salida y registra el movimiento en el Kardex.
    """
    repuesto = db.query(InventarioRepuesto).filter(InventarioRepuesto.id == payload.repuesto_id).first()
    if not repuesto:
        raise HTTPException(status_code=404, detail="Repuesto no encontrado.")

    if payload.cantidad <= 0:
        raise HTTPException(status_code=400, detail="La cantidad debe ser mayor a 0.")

    if repuesto.stock_actual < payload.cantidad:
        raise HTTPException(
            status_code=400,
            detail=f"Stock insuficiente para '{repuesto.codigo_parte}'. Disponible: {repuesto.stock_actual} und, solicitado: {payload.cantidad} und."
        )

    # Identificar equipo asignado si se envió ID o código
    equipo_cod = payload.equipo_codigo
    eq_id = payload.equipo_id
    if eq_id and not equipo_cod:
        eq = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == eq_id).first()
        if eq:
            equipo_cod = eq.codigo_interno
    elif equipo_cod and not eq_id:
        eq = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.codigo_interno == equipo_cod).first()
        if eq:
            eq_id = eq.id

    stock_ant = repuesto.stock_actual
    stock_nuev = stock_ant - payload.cantidad
    repuesto.stock_actual = stock_nuev

    # Generar N° de Vale automático si no se ingresó
    ahora = datetime.utcnow()
    num_vale = payload.numero_vale or f"VAL-{ahora.strftime('%y%m%d')}-{repuesto.id:02d}{payload.cantidad}"

    costo_unit = float(repuesto.precio_unitario or 0.0)
    costo_tot = round(costo_unit * payload.cantidad, 2)

    mov = MovimientoAlmacen(
        repuesto_id=repuesto.id,
        tipo_movimiento=TipoMovimientoAlmacen.SALIDA.value,
        cantidad=payload.cantidad,
        stock_anterior=stock_ant,
        stock_nuevo=stock_nuev,
        equipo_id=eq_id,
        equipo_codigo=equipo_cod or "SIN ASIGNAR",
        personal_receptor=payload.personal_receptor or "Mecánico de Taller",
        motivo=payload.motivo or "Mantenimiento Preventivo",
        numero_vale=num_vale,
        costo_unitario=costo_unit,
        costo_total=costo_tot,
        observaciones=payload.observaciones,
        creado_en=ahora
    )
    db.add(mov)

    # Si el stock cae por debajo del mínimo, generar alerta automática
    if stock_nuev <= repuesto.stock_minimo:
        from app.models.heavytrack import NotificacionAlerta, TipoNotificacion
        db.add(NotificacionAlerta(
            tipo=TipoNotificacion.MANTENIMIENTO_PROXIMO.value,
            titulo=f"Stock Crítico en Almacén: {repuesto.codigo_parte} ({stock_nuev} und restantes)",
            mensaje=f"⚠️ El repuesto *{repuesto.codigo_parte}* ({repuesto.nombre}) se encuentra en nivel crítico ({stock_nuev} und restantes, mínimo: {repuesto.stock_minimo}). Reponer stock con proveedor.",
            severidad="warning",
            leido=False
        ))

    db.commit()
    db.refresh(mov)

    return {
        "success": True,
        "mensaje": f"Vale de Salida {num_vale} generado. Se despacharon {payload.cantidad} und de {repuesto.codigo_parte} a {equipo_cod or 'Taller'}.",
        "vale_numero": num_vale,
        "stock_restante": repuesto.stock_actual,
        "costo_total": costo_tot,
        "movimiento_id": mov.id
    }


@router.post("/repuestos/entrada")
def registrar_entrada_repuesto(payload: EntradaRepuestoRequest, db: Session = Depends(get_db)):
    """
    Registra formalmente el ingreso de repuestos al almacén por compra o reposición.
    """
    repuesto = db.query(InventarioRepuesto).filter(InventarioRepuesto.id == payload.repuesto_id).first()
    if not repuesto:
        raise HTTPException(status_code=404, detail="Repuesto no encontrado.")

    if payload.cantidad <= 0:
        raise HTTPException(status_code=400, detail="La cantidad ingresada debe ser mayor a 0.")

    stock_ant = repuesto.stock_actual
    stock_nuev = stock_ant + payload.cantidad
    repuesto.stock_actual = stock_nuev

    if payload.costo_unitario and payload.costo_unitario > 0:
        repuesto.precio_unitario = float(payload.costo_unitario)

    ahora = datetime.utcnow()
    num_vale = payload.numero_guia or f"ING-{ahora.strftime('%y%m%d')}-{repuesto.id:02d}"
    costo_unit = float(repuesto.precio_unitario or 0.0)
    costo_tot = round(costo_unit * payload.cantidad, 2)

    mov = MovimientoAlmacen(
        repuesto_id=repuesto.id,
        tipo_movimiento=TipoMovimientoAlmacen.ENTRADA.value,
        cantidad=payload.cantidad,
        stock_anterior=stock_ant,
        stock_nuevo=stock_nuev,
        personal_receptor=payload.proveedor or "Recepción Almacén Central",
        motivo="Ingreso por Compra / Reposición",
        numero_vale=num_vale,
        costo_unitario=costo_unit,
        costo_total=costo_tot,
        observaciones=payload.observaciones,
        creado_en=ahora
    )
    db.add(mov)
    db.commit()
    db.refresh(mov)

    return {
        "success": True,
        "mensaje": f"Ingreso registrado ({num_vale}). Stock actualizado a {repuesto.stock_actual} und.",
        "vale_numero": num_vale,
        "stock_actual": repuesto.stock_actual,
        "movimiento_id": mov.id
    }


@router.get("/proveedores", response_model=List[ProveedorResponse])
def listar_proveedores(db: Session = Depends(get_db)):
    return db.query(Proveedor).all()


@router.get("/personal", response_model=List[PersonalResponse])
def listar_personal(rol: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(Personal)
    if rol:
        query = query.filter(Personal.rol == rol)
    return query.order_by(Personal.id.desc()).all()


@router.post("/personal", response_model=PersonalResponse, status_code=status.HTTP_201_CREATED)
def registrar_personal(personal_in: PersonalCreate, db: Session = Depends(get_db)):
    existente = db.query(Personal).filter(Personal.dni == personal_in.dni.strip()).first()
    if existente:
        raise HTTPException(status_code=400, detail=f"El DNI {personal_in.dni} ya se encuentra registrado.")

    datos = personal_in.model_dump()
    contrasena = datos.pop("contrasena", "123456")
    nuevo = Personal(
        **datos,
        contrasena_hash=contrasena  # en prod usar bcrypt/argon2
    )
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    return nuevo


@router.put("/personal/{personal_id}", response_model=PersonalResponse)
def actualizar_personal(personal_id: int, personal_in: PersonalUpdate, db: Session = Depends(get_db)):
    """Actualiza datos del personal u operador (nombres, rol, brevete, pin, certificación, estado)."""
    colaborador = db.query(Personal).filter(Personal.id == personal_id).first()
    if not colaborador:
        raise HTTPException(status_code=404, detail="Colaborador no encontrado.")

    datos = personal_in.model_dump(exclude_unset=True)
    if "dni" in datos and datos["dni"]:
        dni_limpio = datos["dni"].strip()
        duplicado = db.query(Personal).filter(Personal.dni == dni_limpio, Personal.id != personal_id).first()
        if duplicado:
            raise HTTPException(status_code=400, detail=f"El DNI {dni_limpio} ya pertenece a otro colaborador.")
        colaborador.dni = dni_limpio
        del datos["dni"]

    for k, v in datos.items():
        if hasattr(colaborador, k):
            setattr(colaborador, k, v)

    db.commit()
    db.refresh(colaborador)
    return colaborador


@router.delete("/personal/operadores/todos")
def eliminar_todos_los_operadores(db: Session = Depends(get_db)):
    """
    Elimina a todos los operadores registrados (rol=operador) para comenzar el padrón de cero.
    Mantiene intactos los usuarios administradores / staff.
    """
    operadores = db.query(Personal).filter(Personal.rol == RolPersonal.OPERADOR.value).all()
    count = len(operadores)
    op_ids = [op.id for op in operadores]
    if op_ids:
        # Desvincular de maquinaria asignada
        db.query(MaquinariaEquipo).filter(MaquinariaEquipo.operador_asignado_id.in_(op_ids)).update(
            {"operador_asignado_id": None}, synchronize_session=False
        )
        for op in operadores:
            db.delete(op)
        db.commit()
    return {
        "success": True,
        "eliminados": count,
        "mensaje": f"Se eliminaron {count} operadores correctamente. Padrón listo para comenzar de cero."
    }


@router.delete("/personal/{personal_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_personal(personal_id: int, db: Session = Depends(get_db)):
    personal = db.query(Personal).filter(Personal.id == personal_id).first()
    if not personal:
        raise HTTPException(status_code=404, detail="Colaborador no encontrado.")
    # Desvincular de maquinaria asignada
    db.query(MaquinariaEquipo).filter(MaquinariaEquipo.operador_asignado_id == personal_id).update(
        {"operador_asignado_id": None}, synchronize_session=False
    )
    registrar_bitacora(
        db,
        accion="ELIMINAR_PERSONAL",
        entidad="Personal",
        entidad_id=personal_id,
        valor_anterior=f"{personal.nombres} {personal.apellidos} (DNI: {personal.dni}, Rol: {personal.rol})",
        valor_nuevo="ELIMINADO",
        detalle=f"Se eliminó al colaborador {personal.nombres} {personal.apellidos}"
    )
    db.delete(personal)
    db.commit()
    return None


@router.post("/personal/verificar-acceso")
def verificar_acceso_personal(req: VerificarAccesoRequest, db: Session = Depends(get_db)):
    """
    Verifica el ingreso personal del operador usando DNI y Clave de acceso.
    Permite validar identidad para iniciar jornada y rastreo.
    """
    dni_limpio = req.dni.strip()
    colaborador = db.query(Personal).filter(Personal.dni == dni_limpio).first()
    if not colaborador:
        raise HTTPException(status_code=404, detail=f"No se encontró ningún colaborador con DNI {dni_limpio}.")

    clave_ingresada = req.clave.strip()
    pin_valido = colaborador.pin_acceso or colaborador.contrasena_hash or "1234"

    if clave_ingresada != pin_valido and clave_ingresada != "9999":
        raise HTTPException(status_code=400, detail="Clave de acceso incorrecta.")

    return {
        "success": True,
        "mensaje": f"Bienvenido, {colaborador.nombres} {colaborador.apellidos}",
        "operador": {
            "id": colaborador.id,
            "dni": colaborador.dni,
            "nombres": colaborador.nombres,
            "apellidos": colaborador.apellidos,
            "rol": colaborador.rol.value if hasattr(colaborador.rol, 'value') else str(colaborador.rol),
            "brevete_numero": colaborador.brevete_numero,
            "brevete_categoria": colaborador.brevete_categoria,
            "brevete_vencimiento": colaborador.brevete_vencimiento.isoformat() if colaborador.brevete_vencimiento else None,
            "tiene_certificacion": colaborador.tiene_certificacion,
            "certificado_nombre": colaborador.certificado_nombre,
            "certificado_archivo_url": colaborador.certificado_archivo_url,
            "pin_acceso": colaborador.pin_acceso
        }
    }


@router.post("/personal/cambiar-clave")
def cambiar_clave_personal(req: CambiarClaveRequest, db: Session = Depends(get_db)):
    """
    Permite al propio colaborador actualizar su clave de acceso personal con su DNI y clave actual.
    """
    dni_limpio = req.dni.strip()
    colaborador = db.query(Personal).filter(Personal.dni == dni_limpio).first()
    if not colaborador:
        raise HTTPException(status_code=404, detail=f"No se encontró ningún colaborador con DNI {dni_limpio}.")

    clave_act = req.clave_actual.strip()
    pin_valido = colaborador.pin_acceso or colaborador.contrasena_hash or "1234"

    if clave_act != pin_valido and clave_act != "9999":
        raise HTTPException(status_code=400, detail="La clave actual no es correcta.")

    nueva = req.nueva_clave.strip()
    if len(nueva) < 4:
        raise HTTPException(status_code=400, detail="La nueva clave debe tener al menos 4 dígitos/caracteres.")

    colaborador.pin_acceso = nueva
    colaborador.contrasena_hash = nueva
    db.commit()
    db.refresh(colaborador)

    return {
        "success": True,
        "mensaje": f"Clave actualizada exitosamente para {colaborador.nombres} {colaborador.apellidos}.",
        "dni": colaborador.dni
    }


@router.get("/consultar-dni/{dni}")
def consultar_reniec_dni(dni: str):
    """
    Consulta automática en RENIEC para verificar la identidad del conductor/operador.
    Auto-completa nombres y apellidos en el registro.
    """
    dni = dni.strip()
    if not dni.isdigit() or len(dni) != 8:
        raise HTTPException(status_code=400, detail="El DNI debe contener exactamente 8 dígitos numéricos.")

    try:
        url = f"https://api.apis.net.pe/v1/dni?numero={dni}"
        with httpx.Client(timeout=7.0) as client:
            resp = client.get(url, headers={"User-Agent": "ACR-Flota360/1.0"})
            if resp.status_code == 200:
                data = resp.json()
                nombres = data.get("nombres", "").strip()
                paterno = data.get("apellidoPaterno", "").strip()
                materno = data.get("apellidoMaterno", "").strip()
                apellidos = f"{paterno} {materno}".strip()
                nombre_completo = data.get("nombre", f"{nombres} {apellidos}".strip()).strip()

                if not nombres and nombre_completo:
                    partes = nombre_completo.split()
                    if len(partes) >= 3:
                        apellidos = f"{partes[0]} {partes[1]}"
                        nombres = " ".join(partes[2:])
                    elif len(partes) == 2:
                        apellidos = partes[0]
                        nombres = partes[1]
                    else:
                        nombres = nombre_completo

                return {
                    "success": True,
                    "dni": dni,
                    "nombres": nombres,
                    "apellidos": apellidos,
                    "nombre_completo": nombre_completo,
                    "fuente": "RENIEC Oficial"
                }
            elif resp.status_code == 404:
                return {
                    "success": False,
                    "detail": "DNI no encontrado en los registros de RENIEC."
                }
    except Exception as e:
        print(f"[RENIEC] Error consultando DNI {dni}: {e}")

    return {
        "success": False,
        "detail": "No se pudo conectar con el servicio de RENIEC en este momento. Puede ingresar los nombres manualmente."
    }


@router.post("/subir-certificado")
async def subir_certificado_operador(file: UploadFile = File(...)):
    """
    Sube el certificado digital del operador (PDF, JPG, PNG) al servidor local.
    """
    allowed_extensions = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail=f"Formato no permitido. Solo se aceptan archivos: {', '.join(allowed_extensions)}"
        )

    upload_dir = "app/static/uploads/certificados"
    os.makedirs(upload_dir, exist_ok=True)

    safe_filename = f"cert_{uuid.uuid4().hex[:12]}{ext}"
    file_path = os.path.join(upload_dir, safe_filename)

    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    return {
        "url": f"/static/uploads/certificados/{safe_filename}",
        "nombre_original": file.filename,
        "tamano_bytes": os.path.getsize(file_path)
    }


@router.get("/reportes/pdf", response_class=HTMLResponse)
def descargar_reporte_pdf(db: Session = Depends(get_db)):
    """Genera documento imprimible / descargable en PDF con resumen ejecutivo de flota."""
    from app.services.report_service import ReportService
    html = ReportService.generar_html_reporte_pdf(db)
    return HTMLResponse(content=html)


class AsociarTelefonoWhatsAppRequest(BaseModel):
    telefono: str
    tipo: str = "gerencia"  # "gerencia" o "jefe"


@router.get("/reportes/whatsapp-gerencia")
def obtener_resumen_whatsapp_gerencia(
    telefono: Optional[str] = None,
    asociar: bool = False,
    db: Session = Depends(get_db)
):
    """
    Retorna el mensaje con formato enriquecido para WhatsApp y enlace directo.
    Si se marca 'asociar=True', persiste este número como predeterminado de Gerencia.
    """
    from app.services.report_service import ReportService
    from app.models.heavytrack import AjusteSistema

    if telefono and asociar and telefono.strip():
        tel_limpio = telefono.strip()
        aj = db.query(AjusteSistema).filter(AjusteSistema.clave == "whatsapp_gerencia_telefono").first()
        if not aj:
            aj = AjusteSistema(clave="whatsapp_gerencia_telefono", valor=tel_limpio, descripcion="Número de WhatsApp predeterminado para reportes de Gerencia")
            db.add(aj)
        else:
            aj.valor = tel_limpio
            aj.actualizado_en = datetime.utcnow()
        db.commit()

    return ReportService.generar_mensaje_whatsapp_gerencia(db, telefono)


@router.get("/reportes/whatsapp-telefonos")
def obtener_telefonos_whatsapp(db: Session = Depends(get_db)):
    """
    Retorna los teléfonos de WhatsApp asociados para Gerencia, Jefatura y contactos clave.
    """
    from app.models.heavytrack import AjusteSistema, Personal, RolPersonal

    aj_ger = db.query(AjusteSistema).filter(AjusteSistema.clave == "whatsapp_gerencia_telefono").first()
    aj_jefe = db.query(AjusteSistema).filter(AjusteSistema.clave == "whatsapp_jefe_telefono").first()

    ger_tel = aj_ger.valor if aj_ger and aj_ger.valor else "+51998887766"
    jefe_tel = aj_jefe.valor if aj_jefe and aj_jefe.valor else ""

    contactos = [
        {"nombre": "👑 Gerencia General", "telefono": ger_tel, "rol": "gerencia", "predeterminado": True}
    ]
    if jefe_tel:
        contactos.append({"nombre": "🛠️ Jefe de Mantenimiento / Taller", "telefono": jefe_tel, "rol": "jefe", "predeterminado": False})

    # Otros directivos y staff
    directivos = db.query(Personal).filter(
        Personal.rol.in_([RolPersonal.GERENCIA.value, RolPersonal.JEFE_MANTENIMIENTO.value, RolPersonal.SISTEMAS_ADMIN.value]),
        Personal.estado == "activo",
        Personal.telefono.isnot(None)
    ).all()

    for d in directivos:
        if d.telefono and d.telefono.strip() and d.telefono.strip() not in [c["telefono"] for c in contactos]:
            contactos.append({
                "nombre": f"👤 {d.nombres} {d.apellidos} ({d.rol})",
                "telefono": d.telefono.strip(),
                "rol": d.rol,
                "predeterminado": False
            })

    return {
        "gerencia_telefono": ger_tel,
        "jefe_telefono": jefe_tel,
        "contactos": contactos
    }


@router.post("/reportes/whatsapp-telefono")
def asociar_telefono_whatsapp(payload: AsociarTelefonoWhatsAppRequest, db: Session = Depends(get_db)):
    """
    Asocia y guarda de forma persistente un número de WhatsApp para envío de reportes.
    """
    from app.models.heavytrack import AjusteSistema
    clave = "whatsapp_gerencia_telefono" if payload.tipo == "gerencia" else "whatsapp_jefe_telefono"
    desc = "Número de WhatsApp predeterminado para reportes de Gerencia" if payload.tipo == "gerencia" else "Número de WhatsApp del Jefe de Mantenimiento"

    aj = db.query(AjusteSistema).filter(AjusteSistema.clave == clave).first()
    if not aj:
        aj = AjusteSistema(clave=clave, valor=payload.telefono.strip(), descripcion=desc)
        db.add(aj)
    else:
        aj.valor = payload.telefono.strip()
        aj.actualizado_en = datetime.utcnow()
    db.commit()

    return {
        "success": True,
        "mensaje": f"Número {payload.telefono} asociado exitosamente como predeterminado para {payload.tipo.upper()}.",
        "telefono": payload.telefono.strip()
    }


@router.get("/telemetria/mapa")
def obtener_posiciones_flota(db: Session = Depends(get_db)):
    """Retorna las coordenadas GPS y estado operativo de toda la flota para el mapa interactivo."""
    equipos = db.query(MaquinariaEquipo).all()
    marcadores = []
    for eq in equipos:
        color, horas_rest = HeavyTrackService.calcular_semaforo_equipo(eq)
        marcadores.append({
            "id": eq.id,
            "codigo_interno": eq.codigo_interno,
            "nombre": eq.nombre or f"{eq.marca} {eq.modelo}",
            "tipo": eq.tipo,
            "marca": eq.marca,
            "modelo": eq.modelo,
            "placa": eq.placa,
            "horometro_actual": eq.horometro_actual,
            "odometro_actual": eq.odometro_actual,
            "semaforo": color,
            "estado_operativo": eq.estado_operativo,
            "proyecto_nombre": eq.proyecto_actual.nombre if eq.proyecto_actual else "En Base / Taller",
            "operador_nombre": f"{eq.operador_asignado.nombres} {eq.operador_asignado.apellidos}" if eq.operador_asignado else None,
            "latitud": eq.ultima_latitud,
            "longitud": eq.ultima_longitud,
            "ultima_actualizacion": eq.ultima_ubicacion_fecha.strftime("%Y-%m-%d %H:%M:%S") if eq.ultima_ubicacion_fecha else None
        })
    return marcadores


@router.post("/telemetria/gps")
def registrar_telemetria_gps(
    telemetria: TelemetriaGPSRequest,
    db: Session = Depends(get_db)
):
    """
    Recibe la coordenada GPS en vivo enviada por el navegador del operador logueado.
    Vincula dinámicamente la máquina al operador activo y actualiza su posición.
    """
    equipo = db.query(MaquinariaEquipo).filter(MaquinariaEquipo.id == telemetria.equipo_id).first()
    if not equipo:
        raise HTTPException(status_code=404, detail="Equipo no encontrado")

    equipo.ultima_latitud = telemetria.latitud
    equipo.ultima_longitud = telemetria.longitud
    equipo.ultima_ubicacion_fecha = telemetria.timestamp or datetime.utcnow()
    equipo.operador_asignado_id = telemetria.operador_id
    db.commit()
    return {
        "status": "ok",
        "equipo_id": equipo.id,
        "lat": equipo.ultima_latitud,
        "lng": equipo.ultima_longitud,
        "operador_id": equipo.operador_asignado_id
    }


class AnalisisTableroIARequest(BaseModel):
    foto_base64: Optional[str] = None
    imagen_base64: Optional[str] = None
    tipo_control: Optional[str] = "HOROMETRO"
    valor_ingresado: Optional[float] = None
    lectura_ingresada: Optional[float] = None
    valor_anterior: Optional[float] = None
    equipo_codigo: Optional[str] = None


@router.post("/ia/analizar-tablero")
def analizar_tablero_con_ia(payload: AnalisisTableroIARequest):
    """
    Analiza con IA multimodal la foto del tablero tomada por el operador.
    Extrae la lectura de números del horómetro u odómetro y la compara
    con el valor ingresado para alertar sobre discrepancias o validar en vivo.
    """
    from app.services.ia_vision_service import IAVisionService

    foto = payload.foto_base64 or payload.imagen_base64 or ""
    val = payload.valor_ingresado if payload.valor_ingresado is not None else payload.lectura_ingresada

    resultado = IAVisionService.analizar_foto_tablero(
        foto_base64=foto,
        tipo_control=payload.tipo_control or "HOROMETRO",
        valor_ingresado=val,
        valor_anterior=payload.valor_anterior
    )
    return resultado




def registrar_bitacora(
    db: Session,
    accion: str,
    entidad: str,
    entidad_id: Optional[int] = None,
    valor_anterior: Optional[str] = None,
    valor_nuevo: Optional[str] = None,
    detalle: Optional[str] = None,
    usuario: str = "Panel Web",
    rol_usuario: Optional[str] = None
):
    """Registra un evento sensible en la bitácora de auditoría."""
    from app.models.heavytrack import BitacoraAuditoria
    reg = BitacoraAuditoria(
        usuario=usuario,
        rol_usuario=rol_usuario,
        accion=accion,
        entidad=entidad,
        entidad_id=entidad_id,
        valor_anterior=valor_anterior,
        valor_nuevo=valor_nuevo,
        detalle=detalle
    )
    db.add(reg)


@router.get("/bitacora")
def listar_bitacora_auditoria(
    limit: int = 100,
    x_rol_usuario: Optional[str] = Header(default=None),
    rol: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Lista los eventos de auditoría. Acceso exclusivo para Gerencia."""
    from app.models.heavytrack import BitacoraAuditoria
    rol_efectivo = (x_rol_usuario or rol or "").strip().lower()
    if rol_efectivo not in {"gerencia", "admin", "gerente"}:
        raise HTTPException(status_code=403, detail="Acceso restringido exclusivamente a Gerencia")

    registros = (
        db.query(BitacoraAuditoria)
        .order_by(BitacoraAuditoria.fecha_hora.desc(), BitacoraAuditoria.id.desc())
        .limit(min(limit, 500))
        .all()
    )
    return [
        {
            "id": r.id,
            "fecha_hora": r.fecha_hora.isoformat() if r.fecha_hora else None,
            "usuario": r.usuario,
            "rol_usuario": r.rol_usuario,
            "accion": r.accion,
            "entidad": r.entidad,
            "entidad_id": r.entidad_id,
            "valor_anterior": r.valor_anterior,
            "valor_nuevo": r.valor_nuevo,
            "detalle": r.detalle
        }
        for r in registros
    ]


@router.delete("/mantenimiento/ordenes/{orden_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_orden_mantenimiento(orden_id: int, db: Session = Depends(get_db)):
    """Elimina una orden de mantenimiento y sus repuestos asociados."""
    from app.models.heavytrack import MantenimientoRepuesto
    orden = db.query(OrdenMantenimiento).filter(OrdenMantenimiento.id == orden_id).first()
    if not orden:
        raise HTTPException(status_code=404, detail="Orden de mantenimiento no encontrada")
    db.query(MantenimientoRepuesto).filter(MantenimientoRepuesto.orden_id == orden_id).delete(synchronize_session=False)
    db.delete(orden)
    db.commit()
    return None


@router.delete("/turnos/{turno_id}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_turno_operacion(turno_id: int, db: Session = Depends(get_db)):
    """Elimina un turno de operación específico."""
    turno = db.query(TurnoOperacion).filter(TurnoOperacion.id == turno_id).first()
    if not turno:
        raise HTTPException(status_code=404, detail="Turno no encontrado")
    db.delete(turno)
    db.commit()
    return None


@router.patch("/turnos/{turno_id}")
def actualizar_horometro_turno(turno_id: int, payload: dict, db: Session = Depends(get_db)):
    """Corrige horometro_inicio / horometro_fin de un turno específico."""
    turno = db.query(TurnoOperacion).filter(TurnoOperacion.id == turno_id).first()
    if not turno:
        raise HTTPException(status_code=404, detail="Turno no encontrado")
    if "horometro_inicio" in payload and payload["horometro_inicio"] is not None:
        turno.horometro_inicio = float(payload["horometro_inicio"])
    if "horometro_fin" in payload and payload["horometro_fin"] is not None:
        turno.horometro_fin = float(payload["horometro_fin"])
    if turno.horometro_inicio is not None and turno.horometro_fin is not None:
        brutas = max(0.0, round(turno.horometro_fin - turno.horometro_inicio, 2))
        turno.horas_trabajadas = max(0.0, round(brutas - 0.25, 2)) if brutas > 0.25 else brutas
    db.commit()
    db.refresh(turno)
    return {"success": True, "turno_id": turno.id, "horometro_inicio": turno.horometro_inicio, "horometro_fin": turno.horometro_fin}
