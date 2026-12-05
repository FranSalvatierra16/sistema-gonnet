"""Armado del resumen mensual de entradas y salidas (modelo cierre oficina)."""
import calendar
import logging
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db.models import Q, Sum

from inmobiliaria.models import (
    CategoriaGastoOficina,
    Disponibilidad,
    GastoOficina,
    LiquidacionPropietario,
    OperacionVenta,
    Vendedor,
)
from inmobiliaria.oficina_gastos import (
    RAICES_SUBCATEGORIAS_VENDEDOR,
    _norm_nombre_cat,
    nombre_raiz_es_extension_cierre,
    signo_fondo_oscar,
)
from inmobiliaria.views_honorarios import (
    _filas_honorarios_desde_caratulas_confirmadas,
    _filas_honorarios_desde_liquidaciones,
    _filas_honorarios_oficina_desde_caratulas_contrato,
    _filas_honorarios_oficina_desde_caratulas_reserva,
    _filtrar_filas_por_fecha,
    _keys_comisiones_contrato_cubiertas,
)

logger = logging.getLogger(__name__)

MESES_ES = (
    '', 'ENERO', 'FEBRERO', 'MARZO', 'ABRIL', 'MAYO', 'JUNIO',
    'JULIO', 'AGOSTO', 'SEPTIEMBRE', 'OCTUBRE', 'NOVIEMBRE', 'DICIEMBRE',
)


def _cotizacion_dolar_ultimo_dia_mes(sucursal, fecha_hasta):
    """
    Cotización ARS/USD de la caja del último día del mes.
    Toma la última caja de ese día con cotización cargada; si no hay,
    la última del mes con cotización.
    """
    from inmobiliaria.models import Caja

    if not sucursal or not fecha_hasta:
        return None
    base = (
        Caja.objects.filter(
            sucursal=sucursal,
            cotizacion_dolar__isnull=False,
            cotizacion_dolar__gt=0,
        )
        .order_by('-fecha_apertura', '-numero')
    )
    caja = base.filter(fecha_apertura__date=fecha_hasta).first()
    if caja is None:
        inicio_mes = date(fecha_hasta.year, fecha_hasta.month, 1)
        caja = base.filter(
            fecha_apertura__date__gte=inicio_mes,
            fecha_apertura__date__lte=fecha_hasta,
        ).first()
    if caja is None:
        return None
    try:
        cotiz = Decimal(str(caja.cotizacion_dolar))
    except Exception:
        return None
    return cotiz if cotiz > 0 else None

# Subcategorías de Ingresos (seed PDF) alimentadas desde honorarios/liquidaciones.
ETIQUETA_COMISION_VENTAS = 'Comisión por ventas'
ETIQUETA_TASACION = 'Tasación'
ETIQUETA_FONDO_NO_ASOCIADO = 'No asociado'
ETIQUETA_24 = '24 meses'
ETIQUETA_TEMPORARIOS = 'Com. alq. temporarios'
ETIQUETA_ANIO_INVIERNO = 'Com. alq. año e invierno'
ETIQUETA_GESTION_COB = 'Honorarios gestión cob.'


def _rango_mes(anio, mes):
    ultimo = calendar.monthrange(anio, mes)[1]
    return date(anio, mes, 1), date(anio, mes, ultimo)


def _totales_gastos_por_categoria_ids(gastos_qs):
    ag = (
        gastos_qs.values('categoria_id')
        .annotate(total=Sum('monto'))
        .order_by()
    )
    return {row['categoria_id']: row['total'] or Decimal('0') for row in ag}


def _desglose_liquidacion_vendedores(sucursal, anio, mes):
    """
    Lo liquidado a cada productor, partido para el cierre:

    - Con comisiones del mes → «COMISIONES VENDEDORES» = total a cobrar
      (comisiones + básico). Ej. Carla $1.904.288,87.
    - Solo básico, sin comisión → «SUELDOS» (no inventar una comisión).
      Ej. Funes $100.000 en noviembre.

    Siempre recalcula en vivo (no usa la foto vieja de LiquidacionProductoresCierre
    en formato vid→monto, que metía el básico en Comisiones).
    """
    from inmobiliaria.oficina_liquidacion_productores import (
        _desglose_fila_liquidacion_vendedor,
        construir_liquidacion_productores,
    )
    from inmobiliaria.models import Vendedor

    data = construir_liquidacion_productores(sucursal, anio, mes)
    comisiones = {}
    basicos = {}
    nombres = {}
    for fila in data.get('filas') or ():
        v = fila.get('vendedor')
        if not v:
            continue
        parts = _desglose_fila_liquidacion_vendedor(fila)
        nombres[v.id] = (
            fila.get('nombre')
            or f'{(v.apellido or "").strip()}, {(v.nombre or "").strip()}'.strip(', ')
            or str(v)
        )
        # Discriminar por actividad del mes (fila.comisiones), no por el residual
        # total−básico: con el tilde «no suma si superan», si comis < piso el pago
        # es solo el piso y residual=0 → mal caían en SUELDOS (Sebastián/Gerónimo).
        comis_mes = Decimal(str(fila.get('comisiones') or 0)).quantize(Decimal('0.01'))
        if comis_mes != 0:
            comisiones[v.id] = parts['total']
        elif parts['basico'] != 0:
            basicos[v.id] = parts['basico']
    # Completar nombres por si hace falta al armar filas del resumen.
    faltan = (set(comisiones) | set(basicos)) - set(nombres)
    if faltan:
        for v in Vendedor.objects.filter(id__in=faltan).only('id', 'nombre', 'apellido'):
            nombres[v.id] = str(v)
    return {'comisiones': comisiones, 'basicos': basicos, 'nombres': nombres}


def _filas_bloque_productores(montos_por_vid, nombres_por_vid=None):
    """Arma filas {nombre, monto} ordenadas por nombre."""
    nombres_por_vid = nombres_por_vid or {}
    filas = []
    for vid, monto in montos_por_vid.items():
        monto = Decimal(str(monto or 0)).quantize(Decimal('0.01'))
        if monto == 0:
            continue
        nombre = nombres_por_vid.get(vid) or f'Vendedor #{vid}'
        filas.append({'nombre': nombre, 'monto': monto})
    filas.sort(key=lambda f: (f['nombre'] or '').lower())
    return filas


def aplicar_desglose_productores_en_resumen(resumen, sucursal, anio, mes):
    """
    Reescribe SUELDOS / COMISIONES VENDEDORES del resumen con el desglose vivo.
    Sirve para meses abiertos y para fotos de cierre que aún tenían el básico
    de Funes dentro de Comisiones.
    """
    if not resumen or not sucursal:
        return resumen
    try:
        desglose = _desglose_liquidacion_vendedores(sucursal, anio, mes)
    except Exception:
        logger.exception(
            'aplicar_desglose_productores: falló liquidación (sucursal_id=%s %s-%02d)',
            getattr(sucursal, 'pk', None),
            anio,
            mes,
        )
        return resumen

    comisiones = desglose.get('comisiones') or {}
    basicos = desglose.get('basicos') or {}
    nombres = desglose.get('nombres') or {}

    bloques = list(resumen.get('bloques_egresos') or [])
    total_egresos_prev = Decimal(str(resumen.get('total_egresos') or 0))
    delta = Decimal('0')
    nuevos = []
    vistos = set()

    for bloque in bloques:
        titulo = (bloque.get('titulo') or '').strip().upper()
        if titulo == 'COMISIONES VENDEDORES':
            vistos.add('COMISIONES VENDEDORES')
            viejo = Decimal(str(bloque.get('total') or 0))
            filas = _filas_bloque_productores(comisiones, nombres)
            nuevo_total = sum((f['monto'] for f in filas), Decimal('0'))
            delta += nuevo_total - viejo
            nuevos.append({
                **bloque,
                'filas': filas,
                'total': nuevo_total,
            })
        elif titulo == 'SUELDOS':
            vistos.add('SUELDOS')
            viejo = Decimal(str(bloque.get('total') or 0))
            # Conservar filas de sueldos que no vienen de la liquidación
            # (cargas manuales / GastoOficina sin productor liquidado).
            vids_basico = set(basicos)
            nombres_basico = {
                (nombres.get(vid) or '').strip().lower()
                for vid in vids_basico
            }
            nombres_comisiones = {
                (nombres.get(vid) or '').strip().lower()
                for vid in comisiones
            }
            filas_keep = []
            for f in (bloque.get('filas') or []):
                nom = (f.get('nombre') or '').strip()
                nom_l = nom.lower()
                if nom_l in nombres_basico:
                    continue
                # Productor que va en COMISIONES: no dejarlo también en SUELDOS.
                if nom_l in nombres_comisiones:
                    continue
                filas_keep.append({
                    'nombre': nom,
                    'monto': Decimal(str(f.get('monto') or 0)).quantize(Decimal('0.01')),
                })
            filas_basico = _filas_bloque_productores(basicos, nombres)
            filas = filas_keep + filas_basico
            filas = [f for f in filas if f['monto'] != 0]
            filas.sort(key=lambda f: (f['nombre'] or '').lower())
            nuevo_total = sum((f['monto'] for f in filas), Decimal('0'))
            delta += nuevo_total - viejo
            nuevos.append({
                **bloque,
                'filas': filas,
                'total': nuevo_total,
            })
        else:
            nuevos.append(bloque)

    if 'COMISIONES VENDEDORES' not in vistos and comisiones:
        filas = _filas_bloque_productores(comisiones, nombres)
        total = sum((f['monto'] for f in filas), Decimal('0'))
        nuevos.append({
            'titulo': 'COMISIONES VENDEDORES',
            'filas': filas,
            'total': total,
        })
        delta += total
    if 'SUELDOS' not in vistos and basicos:
        filas = _filas_bloque_productores(basicos, nombres)
        total = sum((f['monto'] for f in filas), Decimal('0'))
        # Insertar SUELDOS antes de comisiones si se puede.
        insert_at = 0
        for i, b in enumerate(nuevos):
            if (b.get('titulo') or '').upper() == 'COMISIONES VENDEDORES':
                insert_at = i
                break
        else:
            insert_at = len(nuevos)
        nuevos.insert(insert_at, {
            'titulo': 'SUELDOS',
            'filas': filas,
            'total': total,
        })
        delta += total

    resumen['bloques_egresos'] = nuevos
    nuevo_total_eg = (total_egresos_prev + delta).quantize(Decimal('0.01'))
    resumen['total_egresos'] = nuevo_total_eg
    reciclables = Decimal(str(resumen.get('total_reciclables') or 0))
    resumen['total_egresos_normales'] = (nuevo_total_eg - reciclables).quantize(Decimal('0.01'))
    ingresos = Decimal(str(resumen.get('total_ingresos') or 0))
    resumen['saldo'] = (ingresos - nuevo_total_eg).quantize(Decimal('0.01'))
    return resumen


def _totales_liquidacion_vendedores(sucursal, anio, mes):
    """Compat: vid → total liquidado (comisiones + básico)."""
    d = _desglose_liquidacion_vendedores(sucursal, anio, mes)
    out = {}
    for vid in set(d.get('comisiones') or ()) | set(d.get('basicos') or ()):
        out[vid] = (
            Decimal(str((d.get('comisiones') or {}).get(vid, 0) or 0))
            + Decimal(str((d.get('basicos') or {}).get(vid, 0) or 0))
        ).quantize(Decimal('0.01'))
    return out


def _etiqueta_ingreso_desde_fila_honorario(fila):
    """
    Asigna una fila de honorarios a la subcategoría de Ingresos del cierre.
    Fondo y cochera no van acá: van a «Recaudación fondos».
    Gastos bancarios / Honorarios Marbella quedan para carga manual
    (Tasación sale del módulo Tasaciones).
    """
    tipo = (fila.get('tipo') or '').strip()
    cat = (fila.get('categoria_operacion') or '').strip().lower()

    # Fondo / cochera → Recaudación fondos (no son comisión de oficina).
    if tipo in ('fondo', 'cochera'):
        return None

    if tipo not in ('comision', 'comisiones_locador_locatario'):
        return None

    if cat in ('dia', 'estudiante'):
        return ETIQUETA_TEMPORARIOS
    if cat in ('invierno', '6'):
        return ETIQUETA_ANIO_INVIERNO
    if cat == '24':
        return ETIQUETA_24
    if cat in ('venta', 'ventas'):
        return ETIQUETA_COMISION_VENTAS
    # Sin tipo claro: ventas / genérico.
    return ETIQUETA_COMISION_VENTAS


def _filas_honorarios_para_cierre(sucursal, fecha_desde, fecha_hasta):
    """
    Mismas fuentes que el listado de honorarios de oficina
    (liq + carátulas + reversiones por anulación, incl. legacy sin liquidación).
    """
    from inmobiliaria.honorarios_anulacion import (
        filas_honorarios_reserva_anulada_legacy,
        ids_reservas_cubiertas_por_liquidaciones,
        queryset_reservas_anuladas_legacy,
    )
    from inmobiliaria.views_honorarios import (
        _fila_comisiones_locador_locatario,
        _propiedad_txt,
    )

    qs = (
        LiquidacionPropietario.objects.filter(sucursal=sucursal)
        .select_related('propietario', 'propiedad', 'reserva', 'contrato')
    )
    # Incluir anulación por fecha_eliminacion: la liq suele quedar en el mes
    # original y al anular ya no se marca cancelada (caja/liq intactas).
    qs = qs.filter(
        Q(fecha_creacion__date__gte=fecha_desde, fecha_creacion__date__lte=fecha_hasta)
        | Q(fecha_desde__gte=fecha_desde, fecha_desde__lte=fecha_hasta)
        | Q(reserva__fecha_inicio__gte=fecha_desde, reserva__fecha_inicio__lte=fecha_hasta)
        | Q(reserva__fecha_creacion__date__gte=fecha_desde, reserva__fecha_creacion__date__lte=fecha_hasta)
        | Q(contrato__fecha_inicio__gte=fecha_desde, contrato__fecha_inicio__lte=fecha_hasta)
        | Q(
            fecha_procesamiento__date__gte=fecha_desde,
            fecha_procesamiento__date__lte=fecha_hasta,
            estado='cancelada',
        )
        | Q(
            reserva__fecha_eliminacion__date__gte=fecha_desde,
            reserva__fecha_eliminacion__date__lte=fecha_hasta,
        )
        | Q(
            reserva__comisiones_vendedor__fecha_operacion__date__gte=fecha_desde,
            reserva__comisiones_vendedor__fecha_operacion__date__lte=fecha_hasta,
        )
        | Q(
            contrato__comisiones_vendedor__fecha_operacion__date__gte=fecha_desde,
            contrato__comisiones_vendedor__fecha_operacion__date__lte=fecha_hasta,
        )
    ).distinct()

    filas_liq = _filtrar_filas_por_fecha(
        _filas_honorarios_desde_liquidaciones(qs),
        fecha_desde,
        fecha_hasta,
    )
    cubiertos = _keys_comisiones_contrato_cubiertas(filas_liq)

    reservas_cubiertas = ids_reservas_cubiertas_por_liquidaciones(qs)
    filas_legacy = []
    for reserva in queryset_reservas_anuladas_legacy(sucursal, fecha_desde, fecha_hasta):
        if reserva.id in reservas_cubiertas:
            continue
        filas_legacy.extend(
            filas_honorarios_reserva_anulada_legacy(
                reserva, _propiedad_txt, _fila_comisiones_locador_locatario
            )
        )
    filas_legacy = _filtrar_filas_por_fecha(filas_legacy, fecha_desde, fecha_hasta)

    filas_car = _filas_honorarios_desde_caratulas_confirmadas(
        sucursal, fecha_desde, fecha_hasta, cubiertos
    )
    filas_oficina_res = _filas_honorarios_oficina_desde_caratulas_reserva(
        sucursal, fecha_desde, fecha_hasta
    )
    filas_oficina_cto = _filas_honorarios_oficina_desde_caratulas_contrato(
        sucursal, fecha_desde, fecha_hasta
    )
    return _filtrar_filas_por_fecha(
        list(filas_liq)
        + list(filas_car)
        + list(filas_oficina_res)
        + list(filas_oficina_cto)
        + list(filas_legacy),
        fecha_desde,
        fecha_hasta,
    )


def _honorarios_ventas_cerradas(sucursal, fecha_desde, fecha_hasta):
    """Honorarios ARS de ventas cerradas confirmadas en el mes (fecha de venta)."""
    if not sucursal or not fecha_desde or not fecha_hasta:
        return Decimal('0')
    from inmobiliaria.views_ventas import _reparar_honorarios_ars_operacion

    ops = list(
        OperacionVenta.objects.filter(
            sucursal=sucursal,
            estado='confirmada',
            fecha_venta__gte=fecha_desde,
            fecha_venta__lte=fecha_hasta,
        )
    )
    total = Decimal('0')
    for op in ops:
        _reparar_honorarios_ars_operacion(op, persistir=True)
        total += Decimal(str(op.honorarios_ars or 0))
    return total


def _total_tasaciones(sucursal, fecha_desde, fecha_hasta):
    """Monto ARS de tasaciones confirmadas en el mes (fecha de la tasación)."""
    from inmobiliaria.models import Tasacion

    if not sucursal or not fecha_desde or not fecha_hasta:
        return Decimal('0')
    total = (
        Tasacion.objects.filter(
            sucursal=sucursal,
            estado='confirmada',
            fecha__gte=fecha_desde,
            fecha__lte=fecha_hasta,
        ).aggregate(t=Sum('monto_ars'))['t']
        or Decimal('0')
    )
    return Decimal(str(total))


def _es_concepto_gestion_cobranza(concepto_caja_id=None, descripcion=None):
    """True si es el concepto de gestión de cobranza (catálogo ~19 o por nombre)."""
    cid = str(concepto_caja_id or '').strip()
    if cid == '19':
        return True
    n = _norm_nombre_cat(descripcion)
    if not n:
        return False
    return 'gestion cobran' in n


def _total_gestion_cobranza_liquidaciones(sucursal, fecha_desde, fecha_hasta):
    """
    Suma en ARS del concepto «gestión cobranza» cargado en liquidaciones
    (GastoPropietario), que suele no generar MovimientoCaja.
    """
    from inmobiliaria.models import GastoPropietario

    qs = GastoPropietario.objects.filter(sucursal=sucursal).filter(
        Q(fecha_gasto__gte=fecha_desde, fecha_gasto__lte=fecha_hasta)
        | Q(
            fecha_gasto__isnull=True,
            fecha_creacion__date__gte=fecha_desde,
            fecha_creacion__date__lte=fecha_hasta,
        )
    ).filter(
        Q(concepto_caja_id='19')
        | Q(descripcion__icontains='gestion cobran')
        | Q(descripcion__icontains='gestión cobran')
    )

    total = Decimal('0')
    for g in qs.only('monto', 'moneda', 'concepto_caja_id', 'descripcion'):
        if not _es_concepto_gestion_cobranza(g.concepto_caja_id, g.descripcion):
            continue
        moneda = (getattr(g, 'moneda', None) or 'ARS').upper()
        if moneda in ('USD', 'U$S', 'DOLAR', 'DOLARES', 'DÓLAR', 'DÓLARES'):
            continue
        monto = Decimal(str(g.monto or 0)).quantize(Decimal('0.01'))
        if monto <= 0:
            continue
        total += monto
    return total.quantize(Decimal('0.01'))


def _honorarios_por_etiqueta(sucursal, fecha_desde, fecha_hasta):
    """
    Totales de comisiones de oficina por etiqueta de Ingresos, más fondo/cochera
    (para Recaudación fondos y usos auxiliares).
    Retorna ``(mapa_ingresos, total_fondo, total_cochera)``.
    """
    try:
        filas = _filas_honorarios_para_cierre(sucursal, fecha_desde, fecha_hasta)
        totales = defaultdict(lambda: Decimal('0'))
        total_fondo = Decimal('0')
        total_cochera = Decimal('0')
        ops_comision_contrato = {
            (f.get('operacion_kind'), f.get('operacion_pk'))
            for f in filas
            if f.get('tipo') == 'comision'
            and f.get('operacion_kind') == 'contrato'
            and f.get('operacion_pk')
        }
        for f in filas:
            try:
                monto = Decimal(str(f.get('monto') or 0))
            except Exception:
                continue
            if monto == 0:
                continue
            tipo = (f.get('tipo') or '').strip()
            if tipo == 'fondo':
                total_fondo += monto
                continue
            if tipo == 'cochera':
                total_cochera += monto
                continue
            etiqueta = _etiqueta_ingreso_desde_fila_honorario(f)
            if not etiqueta:
                continue
            # Contratos: inmobiliaria ya es locador+locatario; no contar las dos.
            if (
                tipo == 'comisiones_locador_locatario'
                and f.get('operacion_kind') == 'contrato'
                and (f.get('operacion_kind'), f.get('operacion_pk')) in ops_comision_contrato
            ):
                continue
            totales[etiqueta] += monto

        # Ventas cerradas (OperacionVenta): honorarios en pesos → Comisión por ventas
        ventas_ars = _honorarios_ventas_cerradas(sucursal, fecha_desde, fecha_hasta)
        if ventas_ars:
            totales[ETIQUETA_COMISION_VENTAS] += ventas_ars

        tasaciones_ars = _total_tasaciones(sucursal, fecha_desde, fecha_hasta)
        if tasaciones_ars:
            totales[ETIQUETA_TASACION] += tasaciones_ars

        # Gestión cobranza (concepto liquidación / catálogo 19)
        try:
            gestion = _total_gestion_cobranza_liquidaciones(
                sucursal, fecha_desde, fecha_hasta
            )
            if gestion:
                totales[ETIQUETA_GESTION_COB] += gestion
        except Exception:
            logger.exception(
                'resumen_cierre: falló gestión cobranza (sucursal_id=%s)',
                getattr(sucursal, 'pk', None),
            )

        return dict(totales), total_fondo.quantize(Decimal('0.01')), total_cochera.quantize(
            Decimal('0.01')
        )
    except Exception:
        logger.exception(
            'resumen_cierre: falló honorarios (sucursal_id=%s, %s-%02d)',
            getattr(sucursal, 'pk', None),
            fecha_desde.year if fecha_desde else '?',
            fecha_desde.month if fecha_desde else 0,
        )
        return {}, Decimal('0'), Decimal('0')


def _monto_honorarios_etiqueta(honorarios_map, nombre_categoria):
    """Busca monto por nombre exacto o normalizado (ej. Comisión por ventas)."""
    if not honorarios_map:
        return Decimal('0')
    if nombre_categoria in honorarios_map:
        return honorarios_map.get(nombre_categoria) or Decimal('0')
    clave = _norm_nombre_cat(nombre_categoria)
    for k, v in honorarios_map.items():
        if _norm_nombre_cat(k) == clave:
            return v or Decimal('0')
    return Decimal('0')


def _monto_absoluto_cat(totales_por_cat, cat_id):
    return abs(totales_por_cat.get(cat_id, Decimal('0')) or Decimal('0'))


def _monto_firmado_ingreso_extension(totales_por_cat, cat_id):
    """
    En extensión (Recaudación), los ingresos se guardan negativos.
    Devuelve ingresos − egresos (positivo si entró más de lo que salió).
    """
    return (-(totales_por_cat.get(cat_id, Decimal('0')) or Decimal('0'))).quantize(
        Decimal('0.01')
    )


def _hijos_activos(raiz):
    hijos = [
        h
        for h in raiz.subcategorias.all()
        if h.activa and not getattr(h, 'eliminada', False)
    ]
    hijos.sort(key=lambda x: (x.orden, x.nombre))
    return hijos


def _liquidacion_solapa_rango(liq, d1, d2):
    """True si el período de la liquidación intersecta [d1, d2]."""
    from inmobiliaria.liquidacion_operacion import liquidacion_solapa_periodo

    return liquidacion_solapa_periodo(liq, d1, d2)


def _saldo_cierre_dptos_tomados(sucursal, fecha_desde, fecha_hasta):
    """
    Saldo del reporte de departamentos tomados (asegurados) en el mes:
    suma (liquidado al propietario − monto asegurado) en ARS.
    El liquidado se prorratea por días de solape con cada disponibilidad.
    """
    from inmobiliaria.liquidacion_operacion import monto_propietario_en_periodo

    try:
        disps = list(
            Disponibilidad.objects.filter(
                asegurado=True,
                propiedad__sucursal=sucursal,
                fecha_inicio__lte=fecha_hasta,
                fecha_fin__gte=fecha_desde,
            ).select_related('propiedad')
        )
    except Exception:
        logger.exception(
            'resumen_cierre: falló listado dptos. tomados (sucursal_id=%s)',
            getattr(sucursal, 'pk', None),
        )
        return Decimal('0')

    if not disps:
        return Decimal('0')

    prop_ids = {d.propiedad_id for d in disps if d.propiedad_id}
    liqs_por_prop = defaultdict(list)
    if prop_ids:
        for liq in (
            LiquidacionPropietario.objects.filter(
                propiedad_id__in=prop_ids,
                sucursal=sucursal,
            )
            .exclude(estado='cancelada')
            .select_related('reserva', 'contrato')
        ):
            liqs_por_prop[liq.propiedad_id].append(liq)

    tot_saldo = Decimal('0')
    for disp in disps:
        if (disp.moneda_asegurado or 'ARS').upper() != 'ARS':
            continue
        pagado = Decimal(str(disp.monto_asegurado or 0))
        cobrado = Decimal('0')
        d1, d2 = disp.fecha_inicio, disp.fecha_fin
        for liq in liqs_por_prop.get(disp.propiedad_id, ()):
            cobrado += monto_propietario_en_periodo(liq, d1, d2)
        tot_saldo += (cobrado - pagado).quantize(Decimal('0.01'))
    return tot_saldo.quantize(Decimal('0.01'))


def _bloque_extension_suma(
    raiz, totales_por_cat, titulo=None, extras_por_nombre=None, firmar_ingresos=False,
):
    """Filas con monto de extensión (abs, o firmado ingresos−egresos si firmar_ingresos)."""
    extras_por_nombre = extras_por_nombre or {}
    _monto_fn = (
        _monto_firmado_ingreso_extension if firmar_ingresos else _monto_absoluto_cat
    )
    filas = []
    for hijo in _hijos_activos(raiz):
        monto = _monto_fn(totales_por_cat, hijo.id)
        extra = Decimal('0')
        clave = _norm_nombre_cat(hijo.nombre)
        for nombre_extra, monto_extra in extras_por_nombre.items():
            if _norm_nombre_cat(nombre_extra) == clave:
                extra = Decimal(str(monto_extra or 0))
                break
        monto = (monto + extra).quantize(Decimal('0.01'))
        filas.append({'nombre': hijo.nombre, 'monto': monto, 'signo': 1})
    if not filas and not raiz.subcategorias.exists():
        monto = _monto_fn(totales_por_cat, raiz.id)
        filas.append({'nombre': raiz.nombre, 'monto': monto, 'signo': 1})
    # Si no hay subcategoría «Fondo mantenimiento» pero sí hay total de honorarios, forzar fila.
    usados = {_norm_nombre_cat(f['nombre']) for f in filas}
    for nombre_extra, monto_extra in extras_por_nombre.items():
        monto_e = Decimal(str(monto_extra or 0))
        if monto_e == 0:
            continue
        if _norm_nombre_cat(nombre_extra) in usados:
            continue
        filas.append({'nombre': nombre_extra, 'monto': monto_e, 'signo': 1})
    total = sum((f['monto'] for f in filas), Decimal('0'))
    return {
        'titulo': (titulo or raiz.nombre or '').upper(),
        'filas': filas,
        'total': total,
    }


def _bloque_fondo_oscar(raiz, totales_por_cat, extras_por_nombre=None):
    """
    extras_por_nombre: montos del reporte de deptos propios
    (por día / invierno / 24 meses) que alimentan las filas de alquileres.
    """
    extras = extras_por_nombre or {}
    extras_norm = {_norm_nombre_cat(k): v for k, v in extras.items()}
    filas = []
    total = Decimal('0')
    usados = set()
    for hijo in _hijos_activos(raiz):
        signo = signo_fondo_oscar(hijo.nombre)
        clave = _norm_nombre_cat(hijo.nombre)
        if clave in extras_norm:
            monto = Decimal(str(extras_norm[clave] or 0)).quantize(Decimal('0.01'))
        else:
            monto = _monto_absoluto_cat(totales_por_cat, hijo.id)
        firmado = (monto * Decimal(signo)).quantize(Decimal('0.01'))
        filas.append({
            'nombre': hijo.nombre,
            'monto': monto,
            'monto_firmado': firmado,
            'signo': signo,
        })
        total += firmado
        usados.add(clave)
    # Si falta la subcategoría (p. ej. 24 meses aún no sincronizada), igual mostrar fila.
    # Van debajo de la última fila de alquileres propios.
    pos = 0
    for i, f in enumerate(filas):
        if _norm_nombre_cat(f['nombre']).startswith('alquileres propios'):
            pos = i + 1
    for nombre_extra, monto_e in extras.items():
        clave = _norm_nombre_cat(nombre_extra)
        if clave in usados:
            continue
        monto = Decimal(str(monto_e or 0)).quantize(Decimal('0.01'))
        signo = signo_fondo_oscar(nombre_extra)
        firmado = (monto * Decimal(signo)).quantize(Decimal('0.01'))
        filas.insert(pos, {
            'nombre': nombre_extra,
            'monto': monto,
            'monto_firmado': firmado,
            'signo': signo,
        })
        pos += 1
        total += firmado
    return {
        'titulo': 'FONDO OSCAR',
        'filas': filas,
        'total': total.quantize(Decimal('0.01')),
    }


ETIQUETA_FONDO_GASTOS_DEPTOS = 'Gastos totales deptos'
ETIQUETA_FONDO_GASTOS_DEPTOS_RECICLADOS = 'Gastos totales deptos reciclados'


def _separar_ingresos_gastos_fondo_oscar(bloque, gastos_deptos, gastos_deptos_reciclables=None):
    """
    Fondo Oscar en dos partes: ingresos (día / invierno / 24 / no asociado = total ingresos)
    y gastos (gastos de los deptos sin reciclables, gastos reciclados de los deptos
    + ítems «−»). El total es la diferencia.
    """
    gastos_deptos = Decimal(str(gastos_deptos or 0)).quantize(Decimal('0.01'))
    reciclados = Decimal(str(gastos_deptos_reciclables or 0)).quantize(Decimal('0.01'))
    reciclados = min(max(reciclados, Decimal('0')), gastos_deptos) if gastos_deptos > 0 else Decimal('0')
    normales = (gastos_deptos - reciclados).quantize(Decimal('0.01'))
    filas_ingresos = []
    filas_gastos = [
        {
            'nombre': ETIQUETA_FONDO_GASTOS_DEPTOS,
            'monto': normales,
            'monto_firmado': -normales,
            'signo': -1,
        },
        {
            'nombre': ETIQUETA_FONDO_GASTOS_DEPTOS_RECICLADOS,
            'monto': reciclados,
            'monto_firmado': -reciclados,
            'signo': -1,
            'reciclable': True,
        },
    ]
    for f in bloque.get('filas') or []:
        if int(f.get('signo') or 1) < 0:
            filas_gastos.append(f)
        else:
            filas_ingresos.append(f)
    total_ingresos = sum(
        (Decimal(str(f.get('monto') or 0)) for f in filas_ingresos), Decimal('0')
    ).quantize(Decimal('0.01'))
    total_gastos = sum(
        (Decimal(str(f.get('monto') or 0)) for f in filas_gastos), Decimal('0')
    ).quantize(Decimal('0.01'))
    bloque['filas'] = filas_ingresos + filas_gastos
    bloque['filas_ingresos'] = filas_ingresos
    bloque['filas_gastos'] = filas_gastos
    bloque['total_ingresos'] = total_ingresos
    bloque['total_gastos'] = total_gastos
    bloque['total'] = (total_ingresos - total_gastos).quantize(Decimal('0.01'))
    return bloque


def construir_resumen_cierre(sucursal, anio, mes):
    # El sync de categorías lo hace la vista con try/except; no repetirlo acá
    # (IntegrityError / unique en sync tumba la pantalla con 500).
    fecha_desde, fecha_hasta = _rango_mes(anio, mes)

    gastos_qs = GastoOficina.objects.filter(
        sucursal=sucursal,
        fecha__gte=fecha_desde,
        fecha__lte=fecha_hasta,
    )
    try:
        from inmobiliaria.oficina_gastos import (
            reimputar_gastos_sueldo_mes_anterior,
            sincronizar_gastos_oficina_desde_conceptos_caja,
        )

        reimputar_gastos_sueldo_mes_anterior(sucursal, fecha_desde, fecha_hasta)
        sincronizar_gastos_oficina_desde_conceptos_caja(sucursal, fecha_desde, fecha_hasta)
        gastos_qs = GastoOficina.objects.filter(
            sucursal=sucursal,
            fecha__gte=fecha_desde,
            fecha__lte=fecha_hasta,
        )
    except Exception:
        logger.exception(
            'resumen_cierre: falló sync conceptos→oficina (sucursal_id=%s)',
            getattr(sucursal, 'pk', None),
        )
    totales_por_cat = _totales_gastos_por_categoria_ids(gastos_qs)
    # Veraz / 22 / 24: primero a 0 (no arrastrar GastoOficina basura), luego neto de caja
    # con el mismo criterio que el reporte (id + importe de línea).
    # Neto de caja: egreso +, ingreso −.
    cats_mapeadas_ids = set()
    try:
        from inmobiliaria.oficina_gastos import (
            CONCEPTOS_MANUAL_SIEMPRE_GASTO,
            MAPA_CONCEPTOS_CAJA_A_OFICINA,
            MAPA_NOMBRE_CONCEPTO_A_OFICINA,
            _fecha_dia_carga_movimiento,
            _neto_gastos_oficina_desde_caja_mapeada,
            _norm_nombre_cat as _norm_of,
            _reubicar_gastos_bancarios_mal_categorizados,
            movimiento_cuenta_en_neto_caja_mapeada,
            resolver_categoria_oficina_por_ruta,
        )

        nombres_mapeados = {
            _norm_of(sub)
            for _r, sub in (
                set(MAPA_CONCEPTOS_CAJA_A_OFICINA.values())
                | set(MAPA_NOMBRE_CONCEPTO_A_OFICINA.values())
            )
        }
        cats_mapeadas_ids = set()
        for cat in CategoriaGastoOficina.objects.filter(
            sucursal=sucursal, activa=True, parent__isnull=False
        ).only('id', 'nombre'):
            if _norm_of(cat.nombre) in nombres_mapeados:
                cats_mapeadas_ids.add(cat.id)
                totales_por_cat[cat.id] = Decimal('0')
        for raiz_n, sub_n in (
            set(MAPA_CONCEPTOS_CAJA_A_OFICINA.values())
            | set(MAPA_NOMBRE_CONCEPTO_A_OFICINA.values())
        ):
            cat = resolver_categoria_oficina_por_ruta(sucursal, raiz_n, sub_n)
            if cat:
                cats_mapeadas_ids.add(cat.id)
                totales_por_cat[cat.id] = Decimal('0')

        try:
            _reubicar_gastos_bancarios_mal_categorizados(
                sucursal, fecha_desde, fecha_hasta
            )
        except Exception:
            logger.exception(
                'resumen_cierre: falló reubicar gastos bancarios (sucursal_id=%s)',
                getattr(sucursal, 'pk', None),
            )

        cats_siempre_gasto = set()
        for cid_sg in CONCEPTOS_MANUAL_SIEMPRE_GASTO:
            ruta_sg = MAPA_CONCEPTOS_CAJA_A_OFICINA.get(cid_sg)
            cat_sg = resolver_categoria_oficina_por_ruta(sucursal, *ruta_sg) if ruta_sg else None
            if cat_sg:
                cats_siempre_gasto.add(cat_sg.id)
        cat_bancarios = resolver_categoria_oficina_por_ruta(
            sucursal, 'Ingresos', 'Gastos bancarios'
        )
        cat_bancarios_id = cat_bancarios.id if cat_bancarios else None

        netos_mapa = _neto_gastos_oficina_desde_caja_mapeada(
            sucursal, fecha_desde, fecha_hasta
        )
        for cat_id, neto in netos_mapa.items():
            totales_por_cat[cat_id] = neto
        if cats_mapeadas_ids:
            # Carga manual de oficina en la categoría (ej. Pago IIBB), salvo que su
            # movimiento ya esté en el neto de caja del concepto.
            for g in (
                GastoOficina.objects.filter(
                    sucursal=sucursal,
                    categoria_id__in=cats_mapeadas_ids,
                    fecha__gte=fecha_desde,
                    fecha__lte=fecha_hasta,
                )
                .exclude(observaciones__icontains='Vinculado automáticamente')
                .select_related(
                    'movimiento_caja',
                    'gasto_relacionado__movimiento_caja',
                    'categoria__parent',
                )
            ):
                if g.movimiento_caja_id and movimiento_cuenta_en_neto_caja_mapeada(
                    g.movimiento_caja
                ):
                    continue
                cid = g.categoria_id
                monto_manual = Decimal(str(g.monto or 0))
                raiz_g = getattr(g.categoria, 'parent', None)
                if cid == cat_bancarios_id:
                    # Solo el día de carga del movimiento. La fecha del gasto puede
                    # ser la de la transferencia y no debe meter el mes.
                    mov_b = g.movimiento_caja
                    if mov_b is None and getattr(g, 'gasto_relacionado_id', None):
                        mov_b = getattr(g.gasto_relacionado, 'movimiento_caja', None)
                    if mov_b is not None:
                        dia_b = _fecha_dia_carga_movimiento(mov_b)
                        if (
                            not dia_b
                            or dia_b < fecha_desde
                            or dia_b > fecha_hasta
                        ):
                            continue
                elif cid in cats_siempre_gasto:
                    # Pago IIBB: siempre suma como gasto.
                    monto_manual = abs(monto_manual)
                elif raiz_g and _norm_of(raiz_g.nombre) == 'ingresos':
                    # En Ingresos el bloque resta el neto: la carga manual siempre suma como ingreso.
                    monto_manual = -abs(monto_manual)
                totales_por_cat[cid] = (
                    Decimal(str(totales_por_cat.get(cid, 0) or 0))
                    + monto_manual
                ).quantize(Decimal('0.01'))
    except Exception:
        logger.exception(
            'resumen_cierre: falló neto caja mapeada (sucursal_id=%s)',
            getattr(sucursal, 'pk', None),
        )

    try:
        # Productores con comisión → total a cobrar en COMISIONES.
        # Solo básico (sin comisión del mes) → SUELDOS.
        desglose_liq = _desglose_liquidacion_vendedores(sucursal, anio, mes)
        liquidacion_comisiones = desglose_liq.get('comisiones') or {}
        liquidacion_basicos = desglose_liq.get('basicos') or {}
        liquidacion_nombres = desglose_liq.get('nombres') or {}
    except Exception:
        logger.exception(
            'resumen_cierre: falló liquidación productores (sucursal_id=%s)',
            getattr(sucursal, 'pk', None),
        )
        liquidacion_comisiones = {}
        liquidacion_basicos = {}
        liquidacion_nombres = {}
    honorarios_map, total_fondo_mant, total_fondos_cochera = _honorarios_por_etiqueta(
        sucursal, fecha_desde, fecha_hasta
    )

    # Alquileres propios liquidados (día / invierno / 24) → Fondo Oscar.
    # Consulta liviana: no armar el reporte completo de cada depto.
    extras_fondo_oscar = {}
    gastos_deptos_fondo_oscar = Decimal('0')
    gastos_deptos_reciclables_fondo_oscar = Decimal('0')
    try:
        from inmobiliaria.oficina_reporte_deptos import (
            totales_alquileres_propios_para_fondo_oscar,
        )

        tarifas = totales_alquileres_propios_para_fondo_oscar(sucursal, anio, mes)
        extras_fondo_oscar = {
            'Alquileres propios por día': tarifas.get('total_tarifa_dia') or Decimal('0'),
            'Alquileres propios temp. inv': tarifas.get('total_tarifa_invierno') or Decimal('0'),
            'Alquileres propios 24 meses': tarifas.get('total_tarifa_24') or Decimal('0'),
        }
        no_asociado = tarifas.get('total_no_asociado') or Decimal('0')
        if no_asociado > Decimal('0.009'):
            extras_fondo_oscar[ETIQUETA_FONDO_NO_ASOCIADO] = no_asociado
        gastos_deptos_fondo_oscar = tarifas.get('total_gastos') or Decimal('0')
        gastos_deptos_reciclables_fondo_oscar = tarifas.get('total_gastos_reciclables') or Decimal('0')
    except Exception:
        logger.exception(
            'resumen_cierre: falló alquileres propios liquidados (sucursal_id=%s, %s-%02d)',
            getattr(sucursal, 'pk', None),
            anio,
            mes,
        )

    vendedores_map = {
        v.id: v
        for v in Vendedor.objects.filter(sucursal=sucursal).only('id', 'nombre', 'apellido')
    }

    bloques_egresos = []
    bloque_ingresos = None
    total_egresos = Decimal('0')
    total_ingresos = Decimal('0')

    bloque_recaudacion = None
    bloque_cierre_tomados = None
    bloque_fondo_oscar = None
    bloque_gastos_oscar = None
    cats_egresos_ids = set()

    raices = CategoriaGastoOficina.objects.filter(
        sucursal=sucursal,
        parent__isnull=True,
        activa=True,
        eliminada=False,
    ).prefetch_related('subcategorias').order_by('orden', 'nombre')

    for raiz in raices:
        nombre_raiz = (raiz.nombre or '').strip()
        nombre_norm = _norm_nombre_cat(nombre_raiz)

        if nombre_raiz_es_extension_cierre(nombre_raiz):
            if nombre_norm == 'recaudacion fondos':
                bloque_recaudacion = _bloque_extension_suma(
                    raiz,
                    totales_por_cat,
                    titulo='RECAUDACIÓN FONDOS',
                    extras_por_nombre={
                        'Fondo mantenimiento': total_fondo_mant,
                        'Fondos cochera': total_fondos_cochera,
                    },
                    firmar_ingresos=True,
                )
            elif nombre_norm in ('cierre dptos. tomados', 'cierre dptos tomados'):
                bloque = _bloque_extension_suma(
                    raiz, totales_por_cat, titulo='CIERRE DPTOS. TOMADOS'
                )
                if bloque['total'] == 0:
                    auto = _saldo_cierre_dptos_tomados(sucursal, fecha_desde, fecha_hasta)
                    bloque['filas'] = [{
                        'nombre': 'Cierre dptos. tomados',
                        'monto': auto,
                        'signo': 1,
                    }]
                    bloque['total'] = auto
                    bloque['origen'] = 'reporte_asegurados'
                else:
                    bloque['origen'] = 'caja'
                bloque_cierre_tomados = bloque
            elif nombre_norm == 'fondo oscar':
                bloque_fondo_oscar = _bloque_fondo_oscar(
                    raiz, totales_por_cat, extras_por_nombre=extras_fondo_oscar
                )
            elif nombre_norm == 'gastos oscar':
                bloque_gastos_oscar = _bloque_extension_suma(
                    raiz, totales_por_cat, titulo='GASTOS OSCAR'
                )
            continue

        if nombre_raiz.lower() == 'ingresos':
            from inmobiliaria.oficina_gastos import _norm_nombre_cat as _norm_ing

            filas = []
            hijos = _hijos_activos(raiz)
            for hijo in hijos:
                monto_gasto = totales_por_cat.get(hijo.id, Decimal('0'))
                monto_hon = _monto_honorarios_etiqueta(honorarios_map, hijo.nombre)
                monto = monto_hon
                if _norm_ing(hijo.nombre) == 'gastos bancarios':
                    # Mismo signo que el listado de oficina: ingreso en negativo.
                    monto = Decimal(str(monto_gasto or 0))
                elif hijo.id in cats_mapeadas_ids:
                    # Ingresos − egresos (ej. líneas de caja que restan).
                    monto -= monto_gasto
                elif monto_gasto < 0:
                    monto += abs(monto_gasto)
                elif monto_gasto > 0:
                    monto += monto_gasto
                filas.append({'nombre': hijo.nombre, 'monto': monto})
            total_bloque = sum((f['monto'] for f in filas), Decimal('0'))
            total_ingresos += total_bloque
            bloque_ingresos = {
                'titulo': 'INGRESOS',
                'filas': filas,
                'total': total_bloque,
            }
            continue

        filas = []
        hijos = _hijos_activos(raiz)
        for hijo in hijos:
            if nombre_raiz == 'Comisiones vendedores' and hijo.vendedor_id:
                # Solo comisiones del mes (Liquidación productores), no el básico.
                monto = liquidacion_comisiones.get(hijo.vendedor_id, Decimal('0'))
            elif nombre_raiz == 'Sueldos' and hijo.vendedor_id:
                # Si tuvo comisión del mes, el total a cobrar va en COMISIONES.
                if hijo.vendedor_id in liquidacion_comisiones:
                    monto = Decimal('0')
                else:
                    # Solo básico (sin comisión) → SUELDOS; si no hay, GastoOficina.
                    basico_liq = liquidacion_basicos.get(hijo.vendedor_id, Decimal('0'))
                    monto_gasto = totales_por_cat.get(hijo.id, Decimal('0'))
                    monto = basico_liq if basico_liq else monto_gasto
                cats_egresos_ids.add(hijo.id)
            else:
                monto = totales_por_cat.get(hijo.id, Decimal('0'))
                cats_egresos_ids.add(hijo.id)
            # Incluir netos ≠ 0 (ej. Veraz con egresos e ingresos de caja).
            if monto != 0:
                filas.append({'nombre': hijo.nombre, 'monto': monto})

        if nombre_raiz == 'Comisiones vendedores':
            usados = {h.vendedor_id for h in hijos if h.vendedor_id}
            for vid, monto in liquidacion_comisiones.items():
                if vid in usados or monto <= 0:
                    continue
                v = vendedores_map.get(vid)
                nombre = liquidacion_nombres.get(vid) or (str(v) if v else f'Vendedor #{vid}')
                filas.append({'nombre': nombre, 'monto': monto})
        elif nombre_raiz == 'Sueldos':
            usados = {h.vendedor_id for h in hijos if h.vendedor_id}
            for vid, monto in liquidacion_basicos.items():
                if vid in usados or monto <= 0:
                    continue
                v = vendedores_map.get(vid)
                nombre = liquidacion_nombres.get(vid) or (str(v) if v else f'Vendedor #{vid}')
                filas.append({'nombre': nombre, 'monto': monto})

        total_bloque = sum((f['monto'] for f in filas), Decimal('0'))
        if filas or nombre_raiz in RAICES_SUBCATEGORIAS_VENDEDOR:
            bloques_egresos.append({
                'titulo': nombre_raiz.upper(),
                'filas': filas,
                'total': total_bloque,
            })
            total_egresos += total_bloque

    # Fallbacks si aún no se sincronizó el árbol de extensión.
    if bloque_recaudacion is None:
        filas_fondo = []
        total_rec = Decimal('0')
        if total_fondo_mant:
            filas_fondo.append({
                'nombre': 'Fondo mantenimiento',
                'monto': total_fondo_mant,
                'signo': 1,
            })
            total_rec += total_fondo_mant
        if total_fondos_cochera:
            filas_fondo.append({
                'nombre': 'Fondos cochera',
                'monto': total_fondos_cochera,
                'signo': 1,
            })
            total_rec += total_fondos_cochera
        bloque_recaudacion = {
            'titulo': 'RECAUDACIÓN FONDOS',
            'filas': filas_fondo,
            'total': total_rec.quantize(Decimal('0.01')),
        }
    if bloque_cierre_tomados is None:
        auto = _saldo_cierre_dptos_tomados(sucursal, fecha_desde, fecha_hasta)
        bloque_cierre_tomados = {
            'titulo': 'CIERRE DPTOS. TOMADOS',
            'filas': [{'nombre': 'Cierre dptos. tomados', 'monto': auto, 'signo': 1}],
            'total': auto,
            'origen': 'reporte_asegurados',
        }
    if bloque_fondo_oscar is None:
        if extras_fondo_oscar:
            filas_fo = []
            total_fo = Decimal('0')
            for nombre_extra, monto_e in extras_fondo_oscar.items():
                monto = Decimal(str(monto_e or 0)).quantize(Decimal('0.01'))
                signo = signo_fondo_oscar(nombre_extra)
                firmado = (monto * Decimal(signo)).quantize(Decimal('0.01'))
                filas_fo.append({
                    'nombre': nombre_extra,
                    'monto': monto,
                    'monto_firmado': firmado,
                    'signo': signo,
                })
                total_fo += firmado
            bloque_fondo_oscar = {
                'titulo': 'FONDO OSCAR',
                'filas': filas_fo,
                'total': total_fo.quantize(Decimal('0.01')),
            }
        else:
            bloque_fondo_oscar = {'titulo': 'FONDO OSCAR', 'filas': [], 'total': Decimal('0')}
    if bloque_gastos_oscar is None:
        bloque_gastos_oscar = {'titulo': 'GASTOS OSCAR', 'filas': [], 'total': Decimal('0')}
    _separar_ingresos_gastos_fondo_oscar(
        bloque_fondo_oscar,
        gastos_deptos_fondo_oscar,
        gastos_deptos_reciclables=gastos_deptos_reciclables_fondo_oscar,
    )

    gastos_reciclables = list(
        gastos_qs.filter(reciclable=True, categoria_id__in=cats_egresos_ids)
        .select_related('categoria', 'categoria__parent')
        .order_by('fecha', 'id')
    )
    total_reciclables = sum(
        (Decimal(str(g.monto or 0)) for g in gastos_reciclables), Decimal('0')
    ).quantize(Decimal('0.01'))
    total_egresos_normales = (total_egresos - total_reciclables).quantize(Decimal('0.01'))

    # Movimientos de caja marcados reciclables que no son gasto de oficina.
    from inmobiliaria.models.caja import MovimientoCaja, TipoMovimientoCajaEnum

    movs_reciclables = []
    total_movs_reciclables = Decimal('0')
    qs_movs = (
        MovimientoCaja.objects.filter(
            sucursal=sucursal,
            reciclable=True,
            fecha__date__gte=fecha_desde,
            fecha__date__lte=fecha_hasta,
        )
        .filter(gastos_oficina_vinculados__isnull=True)
        .select_related('propiedad')
        .order_by('fecha', 'id')
    )
    for m in qs_movs:
        pesos = sum(
            (Decimal(str(getattr(m, f) or 0)) for f in (
                'monto_efectivo', 'monto_cheque', 'monto_tarjeta', 'monto_deposito',
            )),
            Decimal('0'),
        ).quantize(Decimal('0.01'))
        signo = Decimal('-1') if m.tipo == TipoMovimientoCajaEnum.INGRESO else Decimal('1')
        monto = (pesos * signo).quantize(Decimal('0.01'))
        total_movs_reciclables += monto
        movs_reciclables.append({
            'id': m.id,
            'fecha': m.fecha,
            'concepto': (m.concepto or '').strip(),
            'monto': monto,
            'dolares': Decimal(str(m.monto_dolares or 0)) * signo if not pesos else None,
        })
    total_movs_reciclables = total_movs_reciclables.quantize(Decimal('0.01'))

    saldo = total_ingresos - total_egresos
    total_gral_ofic_fondo_tomados = (
        saldo + bloque_recaudacion['total'] + bloque_cierre_tomados['total']
    ).quantize(Decimal('0.01'))
    resultado_financiero_oscar = (
        total_gral_ofic_fondo_tomados
        + bloque_fondo_oscar['total']
        - bloque_gastos_oscar['total']
    ).quantize(Decimal('0.01'))

    # % del saldo sobre ingresos + equivalente USD con cotización de caja
    # del último día del mes.
    porcentaje_saldo = None
    if total_ingresos and abs(total_ingresos) > Decimal('0.009'):
        porcentaje_saldo = (
            (saldo / total_ingresos) * Decimal('100')
        ).quantize(Decimal('0.01'))

    cotizacion_cierre = _cotizacion_dolar_ultimo_dia_mes(sucursal, fecha_hasta)
    saldo_usd = None
    resultado_financiero_oscar_usd = None
    if cotizacion_cierre and cotizacion_cierre > 0:
        saldo_usd = (saldo / cotizacion_cierre).quantize(Decimal('0.01'))
        resultado_financiero_oscar_usd = (
            resultado_financiero_oscar / cotizacion_cierre
        ).quantize(Decimal('0.01'))

    return {
        'anio': anio,
        'mes': mes,
        'mes_label': f'{MESES_ES[mes]} {anio}',
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'bloques_egresos': bloques_egresos,
        'bloque_ingresos': bloque_ingresos,
        'total_egresos': total_egresos,
        'total_egresos_normales': total_egresos_normales,
        'total_reciclables': total_reciclables,
        'gastos_reciclables': gastos_reciclables,
        'movs_reciclables': movs_reciclables,
        'total_movs_reciclables': total_movs_reciclables,
        'total_reciclables_general': (total_reciclables + total_movs_reciclables).quantize(Decimal('0.01')),
        'total_ingresos': total_ingresos,
        'saldo': saldo,
        'porcentaje_saldo': porcentaje_saldo,
        'cotizacion_cierre': cotizacion_cierre,
        'saldo_usd': saldo_usd,
        'bloque_recaudacion': bloque_recaudacion,
        'bloque_cierre_tomados': bloque_cierre_tomados,
        'total_gral_ofic_fondo_tomados': total_gral_ofic_fondo_tomados,
        'bloque_fondo_oscar': bloque_fondo_oscar,
        'bloque_gastos_oscar': bloque_gastos_oscar,
        'resultado_financiero_oscar': resultado_financiero_oscar,
        'resultado_financiero_oscar_usd': resultado_financiero_oscar_usd,
        'sucursal': sucursal,
    }
