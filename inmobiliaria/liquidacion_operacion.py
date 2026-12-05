"""Tipo de operación y nº de carpeta para liquidaciones y carátulas."""
from decimal import Decimal

from django.urls import reverse

MONEDA_ARS = 'ARS'
MONEDA_USD = 'USD'
_TOLERANCIA_LIQ = Decimal('0.05')


def normalizar_moneda(val):
    m = str(val or MONEDA_ARS).strip().upper()
    return MONEDA_USD if m == MONEDA_USD else MONEDA_ARS


def simbolo_moneda(moneda):
    return 'U$S' if normalizar_moneda(moneda) == MONEDA_USD else '$'


ETIQUETAS_TIPO_OPERACION = {
    'dia': 'Por día',
    'estudiante': 'Estudiante',
    'invierno': 'Invierno',
    '24': '24 meses',
    '6': '6 meses',
    'otro': 'Otro contrato',
}

TITULO_LIQUIDACION_POR_TIPO = {
    'dia': 'POR DÍA',
    'estudiante': 'ESTUDIANTE',
    'invierno': 'INVIERNO',
    '24': '24 MESES',
    '6': '6 MESES',
    'otro': 'COBRANZAS',
}


def _categoria_contrato(contrato):
    if hasattr(contrato, 'categoria_tipo_operacion'):
        return contrato.categoria_tipo_operacion()
    meses = int(getattr(contrato, 'duracion_meses', None) or 0)
    if meses == 9:
        return 'invierno'
    if meses >= 9:
        return '24'
    return 'otro'


def _categoria_reserva(reserva):
    """Reservas = alquiler por día (o estudiante); invierno/24 meses solo en contratos."""
    prop = getattr(reserva, 'propiedad', None)
    if prop and getattr(prop, 'tipo_cliente', None) == 'ESTUDIANTE':
        return 'estudiante'
    return 'dia'


def _numero_carpeta_contrato(contrato):
    if not contrato:
        return None
    raw = (getattr(contrato, 'numero_carpeta', None) or '').strip()
    if not raw or raw == '0':
        return None
    return raw


def contrato_desde_liquidacion(liquidacion):
    """Contrato vinculado: FK directo, operación principal o cuotas en operaciones_incluidas."""
    from inmobiliaria.models import ContratoAlquiler, CuotaMensual

    if getattr(liquidacion, 'contrato_id', None) and liquidacion.contrato_id:
        return liquidacion.contrato

    cuota_ids = []
    contrato_ids = []
    for op in liquidacion.operaciones_incluidas or []:
        if not isinstance(op, dict) or op.get('tipo') == 'division':
            continue
        tipo = (op.get('tipo') or '').strip().lower()
        try:
            pk = int(op['id'])
        except (KeyError, TypeError, ValueError):
            pk = None
        if tipo == 'contrato_operacion_principal' and pk:
            contrato_ids.append(pk)
        elif tipo == 'contrato' and pk:
            contrato_ids.append(pk)
            for cid in op.get('cuotas_ids') or []:
                try:
                    cuota_ids.append(int(cid))
                except (TypeError, ValueError):
                    pass
        elif tipo == 'contrato_cuota' and pk:
            cuota_ids.append(pk)
            for cid in op.get('cuotas_ids') or op.get('cuota_ids') or []:
                try:
                    cuota_ids.append(int(cid))
                except (TypeError, ValueError):
                    pass

    if len(contrato_ids) == 1:
        return ContratoAlquiler.objects.filter(pk=contrato_ids[0]).first()

    if not cuota_ids:
        return None

    cq = (
        CuotaMensual.objects.filter(id__in=cuota_ids)
        .select_related('contrato')
        .order_by('fecha_vencimiento')
        .first()
    )
    return cq.contrato if cq else None


def moneda_liquidacion(liquidacion):
    """Moneda efectiva de una liquidación (campo propio o contrato vinculado)."""
    if liquidacion and getattr(liquidacion, 'moneda', None):
        return normalizar_moneda(liquidacion.moneda)
    contrato = contrato_desde_liquidacion(liquidacion)
    if contrato:
        return normalizar_moneda(getattr(contrato, 'moneda', MONEDA_ARS))
    return MONEDA_ARS


def reserva_desde_liquidacion(liquidacion):
    from inmobiliaria.models import Reserva

    if getattr(liquidacion, 'reserva_id', None) and liquidacion.reserva_id:
        return liquidacion.reserva

    for op in liquidacion.operaciones_incluidas or []:
        if not isinstance(op, dict) or op.get('tipo') == 'division':
            continue
        if (op.get('tipo') or '').strip().lower() != 'reserva':
            continue
        try:
            pk = int(op['id'])
        except (KeyError, TypeError, ValueError):
            continue
        r = Reserva.objects.filter(pk=pk).first()
        if r:
            return r
    return None


def liquidaciones_activas_reserva(reserva):
    """Liquidaciones no canceladas de una reserva (FK o operaciones_incluidas)."""
    from inmobiliaria.models import LiquidacionPropietario

    if not reserva:
        return []
    rid = int(reserva.pk)
    candidatas = list(
        LiquidacionPropietario.objects.filter(reserva_id=rid)
        .exclude(estado='cancelada')
        .order_by('id')
    )
    vistos = {liq.pk for liq in candidatas}
    qs_extra = (
        LiquidacionPropietario.objects.filter(propiedad_id=reserva.propiedad_id)
        .exclude(estado='cancelada')
        .exclude(pk__in=vistos)
        .only(
            'id',
            'operaciones_incluidas',
            'monto_propietario',
            'monto_inmobiliaria',
            'monto_cochera',
            'monto_fondo_mantenimiento',
            'monto_a_pagar',
            'estado',
            'fecha_creacion',
        )
        .order_by('id')
    )
    for liq in qs_extra:
        for op in liq.operaciones_incluidas or []:
            if not isinstance(op, dict):
                continue
            if (op.get('tipo') or '').lower() != 'reserva':
                continue
            try:
                if int(op.get('id')) == rid:
                    candidatas.append(liq)
                    break
            except (TypeError, ValueError):
                continue
    candidatas.sort(key=lambda x: (x.id or 0))
    return candidatas


def _montos_asignados_en_liquidaciones(liquidaciones):
    """Suma de prop/inm/cochera/fondo cargados en liquidaciones activas."""
    prop = inm = coch = fondo = Decimal('0')
    for liq in liquidaciones or []:
        prop += Decimal(str(getattr(liq, 'monto_propietario', None) or 0))
        inm += Decimal(str(getattr(liq, 'monto_inmobiliaria', None) or 0))
        coch += Decimal(str(getattr(liq, 'monto_cochera', None) or 0))
        fondo += Decimal(str(getattr(liq, 'monto_fondo_mantenimiento', None) or 0))
    return (
        prop.quantize(Decimal('0.01')),
        inm.quantize(Decimal('0.01')),
        coch.quantize(Decimal('0.01')),
        fondo.quantize(Decimal('0.01')),
    )


def _reparto_asignado_en_liquidaciones(reserva, liquidaciones):
    """
    Armado de cuadrados a partir de lo cargado en liquidaciones.

    Retorna (total, prop, inm, coch, fondo) o None si no hay montos útiles.

    - Si la suma cierra el total de la operación → esos valores.
    - Si ya asignaron oficina/cochera/fondo y el propietario va parcial,
      propietario del cuadro = total − oficina (lo que le corresponde en el reparto).
    - Si solo hay monto al propietario (sin oficina), se muestran esos montos
      tal cual (el saldo pendiente sigue calculándose aparte).
    """
    if not liquidaciones:
        return None
    total_op = Decimal(str(getattr(reserva, 'precio_total', None) or 0)).quantize(Decimal('0.01'))
    prop_a, inm_a, coch_a, fondo_a = _montos_asignados_en_liquidaciones(liquidaciones)
    if prop_a <= 0 and inm_a <= 0 and coch_a <= 0 and fondo_a <= 0:
        return None

    oficina = (inm_a + coch_a + fondo_a).quantize(Decimal('0.01'))
    suma = (prop_a + oficina).quantize(Decimal('0.01'))

    if total_op <= 0:
        return Decimal('0.00'), prop_a, inm_a, coch_a, fondo_a

    if abs(suma - total_op) <= _TOLERANCIA_LIQ:
        return total_op, prop_a, inm_a, coch_a, fondo_a

    if oficina > 0 and oficina < total_op:
        prop_full = (total_op - oficina).quantize(Decimal('0.01'))
        return total_op, prop_full, inm_a, coch_a, fondo_a

    return total_op, prop_a, inm_a, coch_a, fondo_a


def monto_propietario_corresponde_reserva(reserva) -> Decimal:
    """
    Monto total al propietario por la operación.

    Prioridad:
    1) Override de carátula (``liq_monto_propietario``).
    2) Liquidaciones que cierran el total, o con oficina ya asignada
       (propietario = total − oficina).
    3) Overrides parciales + precio por día (toma) / paquete.
    """
    from inmobiliaria.neto_propietario_movimiento import reparto_liquidacion_reserva_por_dia

    if not reserva or not reserva.precio_total:
        return Decimal('0.00')

    if getattr(reserva, 'liq_monto_propietario', None) is not None:
        return Decimal(str(reserva.liq_monto_propietario)).quantize(Decimal('0.01'))

    total_op = Decimal(str(reserva.precio_total or 0)).quantize(Decimal('0.01'))
    liqs = liquidaciones_activas_reserva(reserva)
    if liqs and total_op > 0:
        prop_a, inm_a, coch_a, fondo_a = _montos_asignados_en_liquidaciones(liqs)
        oficina = (inm_a + coch_a + fondo_a).quantize(Decimal('0.01'))
        suma = (prop_a + oficina).quantize(Decimal('0.01'))
        if abs(suma - total_op) <= _TOLERANCIA_LIQ:
            return prop_a
        if oficina > 0 and oficina < total_op:
            return (total_op - oficina).quantize(Decimal('0.01'))

    total, prop, inm, _hay_toma = reparto_liquidacion_reserva_por_dia(reserva)
    _t, prop, _i, _c, _f = reserva.montos_liquidacion_efectivos(total, prop, inm)
    return Decimal(str(prop or 0)).quantize(Decimal('0.01'))


def montos_reparto_reserva_para_caratula(reserva):
    """
    Cuadrados de la carátula: total / propietario / inmobiliaria / cochera / fondo.

    Prioridad:
    1) Overrides guardados en la carátula (``liq_monto_*``), p. ej. corrección
       de super admin — solo afectan la vista de carátula.
    2) Montos de liquidaciones (si ya liquidaron).
    3) Toma por día + overrides parciales.
    """
    from inmobiliaria.neto_propietario_movimiento import reparto_liquidacion_reserva_por_dia

    if not reserva or not reserva.precio_total:
        z = Decimal('0.00')
        return z, z, z, z, z

    total_op = Decimal(str(reserva.precio_total or 0)).quantize(Decimal('0.01'))
    if getattr(reserva, 'liq_monto_propietario', None) is not None:
        prop = Decimal(str(reserva.liq_monto_propietario)).quantize(Decimal('0.01'))
        inm = Decimal(str(getattr(reserva, 'liq_monto_inmobiliaria', None) or 0)).quantize(
            Decimal('0.01')
        )
        coch = Decimal(str(getattr(reserva, 'liq_monto_cochera', None) or 0)).quantize(
            Decimal('0.01')
        )
        fondo = Decimal(str(getattr(reserva, 'liq_monto_fondo', None) or 0)).quantize(
            Decimal('0.01')
        )
        return total_op, prop, inm, coch, fondo

    liqs = liquidaciones_activas_reserva(reserva)
    if liqs:
        desde_liq = _reparto_asignado_en_liquidaciones(reserva, liqs)
        if desde_liq is not None:
            return desde_liq

    total, prop, inm, _hay = reparto_liquidacion_reserva_por_dia(reserva)
    return reserva.montos_liquidacion_efectivos(total, prop, inm)


def monto_propietario_ya_liquidado_reserva(reserva, liquidaciones=None) -> Decimal:
    """Suma de monto_propietario de liquidaciones activas de la reserva."""
    liqs = liquidaciones if liquidaciones is not None else liquidaciones_activas_reserva(reserva)
    total = Decimal('0')
    for liq in liqs:
        total += Decimal(str(getattr(liq, 'monto_propietario', None) or 0))
    return total.quantize(Decimal('0.01'))


def saldo_liquidacion_reserva(reserva, liquidaciones=None, excepto_liquidacion_id=None) -> dict:
    """
    Estado de liquidación parcial de una reserva.
    corresponde = total al propietario; liquidado = suma de liquidaciones; pendiente = resto.
    Si excepto_liquidacion_id, esa liquidación no cuenta (al editarla).
    """
    liqs = liquidaciones if liquidaciones is not None else liquidaciones_activas_reserva(reserva)
    excepto = None
    try:
        if excepto_liquidacion_id is not None:
            excepto = int(excepto_liquidacion_id)
    except (TypeError, ValueError):
        excepto = None
    if excepto:
        liqs = [liq for liq in liqs if getattr(liq, 'id', None) != excepto]
    corresponde = monto_propietario_corresponde_reserva(reserva)
    liquidado = monto_propietario_ya_liquidado_reserva(reserva, liqs)
    pendiente = (corresponde - liquidado).quantize(Decimal('0.01'))
    if pendiente < 0:
        pendiente = Decimal('0.00')
    completa = corresponde > 0 and pendiente <= _TOLERANCIA_LIQ
    return {
        'corresponde': corresponde,
        'liquidado': liquidado,
        'pendiente': pendiente,
        'completa': completa,
        'tiene_liquidaciones': bool(liqs),
        'liquidaciones': liqs,
        'cantidad': len(liqs),
    }


def _parse_fecha_parte_liq(valor):
    if not valor:
        return None
    if hasattr(valor, 'year') and hasattr(valor, 'month') and hasattr(valor, 'day'):
        return valor
    try:
        from datetime import datetime

        return datetime.strptime(str(valor)[:10], '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def _parte_creada_division(liq):
    """Dict de la parte que esta liquidación paga, si el pago está dividido."""
    for op in getattr(liq, 'operaciones_incluidas', None) or []:
        if not isinstance(op, dict) or (op.get('tipo') or '').lower() != 'division':
            continue
        partes = op.get('operaciones') or []
        parte_n = op.get('parte_creada')
        for p in partes:
            if isinstance(p, dict) and p.get('creada_en_esta_liquidacion'):
                return p
        if parte_n is not None:
            try:
                n = int(parte_n)
            except (TypeError, ValueError):
                n = None
            if n is not None:
                for p in partes:
                    if isinstance(p, dict) and int(p.get('numero') or 0) == n:
                        return p
    return None


def fecha_desde_parte_creada_liquidacion(liq):
    """Inicio del tramo que se paga en esta liquidación (mes en que cuenta)."""
    parte = _parte_creada_division(liq)
    if not parte:
        return None
    return _parse_fecha_parte_liq(parte.get('fecha_desde'))


def monto_parte_dividida_liquidacion(liq):
    """Monto de la parte que esta liquidación paga, si hay bloque division."""
    from inmobiliaria.decimal_utils import parse_decimal_monto

    parte = _parte_creada_division(liq)
    if not parte:
        return None
    raw = parte.get('monto')
    if raw is None or raw == '':
        return None
    try:
        monto = parse_decimal_monto(raw) if not isinstance(raw, Decimal) else Decimal(str(raw))
    except (TypeError, ValueError, Exception):
        try:
            monto = Decimal(str(raw).replace('.', '').replace(',', '.'))
        except Exception:
            return None
    if monto <= 0:
        return None
    return monto.quantize(Decimal('0.01'))


def monto_propietario_total_division_liquidacion(liq):
    """Total planificado del propietario en el bloque division (si existe)."""
    from inmobiliaria.decimal_utils import parse_decimal_monto

    for op in getattr(liq, 'operaciones_incluidas', None) or []:
        if not isinstance(op, dict) or (op.get('tipo') or '').lower() != 'division':
            continue
        raw = op.get('monto_propietario_total')
        if raw is None or raw == '':
            continue
        try:
            monto = parse_decimal_monto(raw) if not isinstance(raw, Decimal) else Decimal(str(raw))
        except (TypeError, ValueError, Exception):
            try:
                monto = Decimal(str(raw).replace('.', '').replace(',', '.'))
            except Exception:
                continue
        if monto > 0:
            return monto.quantize(Decimal('0.01'))
    return None


def reparar_montos_liquidaciones_divididas(*, dry_run=True, ids=None, sucursal=None):
    """
    Restaura monto_propietario de liquidaciones divididas que fueron pisadas
    con el total de la operación (p. ej. sync de carátula).

    Criterio: hay bloque division con monto de parte; el monto actual de la liq
    difiere de esa parte (típicamente quedó igual al total).
    """
    from inmobiliaria.models import LiquidacionPropietario

    qs = (
        LiquidacionPropietario.objects.exclude(estado='cancelada')
        .exclude(operaciones_incluidas=[])
        .order_by('id')
    )
    if ids:
        qs = qs.filter(id__in=list(ids))
    if sucursal is not None:
        qs = qs.filter(sucursal=sucursal)

    reparadas = []
    for liq in qs.iterator(chunk_size=200):
        ops = getattr(liq, 'operaciones_incluidas', None) or []
        if not any(
            isinstance(op, dict) and (op.get('tipo') or '').lower() == 'division'
            for op in ops
        ):
            continue
        parte_monto = monto_parte_dividida_liquidacion(liq)
        if parte_monto is None:
            continue
        actual = Decimal(str(liq.monto_propietario or 0)).quantize(Decimal('0.01'))
        if abs(actual - parte_monto) <= _TOLERANCIA_LIQ:
            continue
        total_div = monto_propietario_total_division_liquidacion(liq)
        # Solo el caso típico de corrupción: el monto quedó igual al total del mes.
        # Si el usuario editó la parte (ej. 1.050.000 → 1.150.000) NO se toca.
        if total_div is None or abs(actual - total_div) > _TOLERANCIA_LIQ:
            continue

        info = {
            'id': liq.id,
            'antes': actual,
            'despues': parte_monto,
            'total_division': total_div,
            'reserva_id': getattr(liq, 'reserva_id', None),
            'propiedad_id': getattr(liq, 'propiedad_id', None),
        }
        if not dry_run:
            liq.monto_propietario = parte_monto
            # Partes satélite no deberían llevar la comisión de oficina completa.
            parte = _parte_creada_division(liq)
            nro = None
            if parte:
                try:
                    nro = int(parte.get('numero') or 0)
                except (TypeError, ValueError):
                    nro = None
            if nro is not None and nro > 1:
                cero = Decimal('0')
                if Decimal(str(liq.monto_inmobiliaria or 0)) > 0:
                    liq.monto_inmobiliaria = cero
                if Decimal(str(liq.monto_cochera or 0)) > 0:
                    liq.monto_cochera = cero
                if Decimal(str(liq.monto_fondo_mantenimiento or 0)) > 0:
                    liq.monto_fondo_mantenimiento = cero
            if hasattr(liq, '_recalcular_monto_a_pagar_fields'):
                liq._recalcular_monto_a_pagar_fields()
            else:
                liq.calcular_monto_a_pagar()
            liq.save()
        reparadas.append(info)
    return reparadas


def _fecha_hasta_parte_creada_liquidacion(liq):
    """Fecha hasta de la parte liquidada en esta liquidación (división o campos de la liq.)."""
    parte = _parte_creada_division(liq)
    if parte:
        return _parse_fecha_parte_liq(parte.get('fecha_hasta'))
    return getattr(liq, 'fecha_hasta', None)


def _fecha_creacion_sola_liquidacion(liq):
    fc = getattr(liq, 'fecha_creacion', None)
    if not fc:
        return None
    try:
        from django.utils import timezone as dj_tz

        return dj_tz.localdate(fc)
    except (ValueError, TypeError, OverflowError):
        return fc.date() if hasattr(fc, 'date') else None


def rango_fechas_liquidacion(liq):
    """
    Período que cubre una liquidación para reportes (asegurado vs liq., cierres).

    Prioridad:
    1) tramo de la parte dividida creada en esta liq.
    2) fecha_desde / fecha_hasta de la liquidación
    3) fechas de la reserva o del contrato asociados
    4) fecha de alta (un solo día)
    """
    start = fecha_desde_parte_creada_liquidacion(liq)
    end = _fecha_hasta_parte_creada_liquidacion(liq) if start else None
    if start is None and end is None:
        start = getattr(liq, 'fecha_desde', None)
        end = getattr(liq, 'fecha_hasta', None)

    if start is None and end is None:
        reserva = getattr(liq, 'reserva', None)
        if reserva is not None:
            start = getattr(reserva, 'fecha_inicio', None)
            end = getattr(reserva, 'fecha_fin', None)
        if start is None and end is None:
            contrato = getattr(liq, 'contrato', None)
            if contrato is not None:
                start = getattr(contrato, 'fecha_inicio', None)
                end = getattr(contrato, 'fecha_fin', None)

    if start is None and end is None:
        fc = _fecha_creacion_sola_liquidacion(liq)
        if fc is None:
            return None, None
        return fc, fc

    if start is None:
        start = end
    if end is None:
        end = start
    if start > end:
        start, end = end, start
    return start, end


def liquidacion_solapa_periodo(liq, d1, d2):
    """True si el período de la liquidación intersecta [d1, d2] (inclusive)."""
    if d1 is None or d2 is None:
        return False
    if d1 > d2:
        d1, d2 = d2, d1
    start, end = rango_fechas_liquidacion(liq)
    if start is None or end is None:
        return False
    return start <= d2 and end >= d1


def _dias_inclusive(a, b):
    return (b - a).days + 1


def monto_propietario_en_periodo(liq, d1, d2):
    """
    Parte de monto_propietario atribuible a [d1, d2].

    Si la liquidación cubre un rango más amplio (p. ej. toda la temporada),
    se prorratea por días de solape. Así un asegurado de enero no suma
    también diciembre y febrero.
    """
    monto = Decimal(str(getattr(liq, 'monto_propietario', None) or 0))
    if monto == 0:
        return Decimal('0.00')
    if d1 is None or d2 is None:
        return Decimal('0.00')
    if d1 > d2:
        d1, d2 = d2, d1

    start, end = rango_fechas_liquidacion(liq)
    if start is None or end is None:
        return Decimal('0.00')
    if start > d2 or end < d1:
        return Decimal('0.00')

    overlap_start = max(start, d1)
    overlap_end = min(end, d2)
    dias_liq = _dias_inclusive(start, end)
    dias_ov = _dias_inclusive(overlap_start, overlap_end)
    if dias_liq <= 0 or dias_ov <= 0:
        return Decimal('0.00')
    if dias_ov >= dias_liq:
        return monto.quantize(Decimal('0.01'))
    return (monto * Decimal(dias_ov) / Decimal(dias_liq)).quantize(Decimal('0.01'))


def montos_liquidacion_en_periodo(liq, d1, d2):
    """
    Montos de la liquidación prorrateados al período [d1, d2].
    Devuelve (operacion, inmobiliaria, propietario) o ceros si no solapa.
    """
    prop = monto_propietario_en_periodo(liq, d1, d2)
    if prop == 0 and not liquidacion_solapa_periodo(liq, d1, d2):
        return Decimal('0.00'), Decimal('0.00'), Decimal('0.00')

    start, end = rango_fechas_liquidacion(liq)
    if start is None or end is None:
        return Decimal('0.00'), Decimal('0.00'), Decimal('0.00')

    dias_liq = _dias_inclusive(start, end)
    overlap_start = max(start, d1 if d1 <= d2 else d2)
    overlap_end = min(end, d2 if d1 <= d2 else d1)
    dias_ov = _dias_inclusive(overlap_start, overlap_end)
    if dias_liq <= 0 or dias_ov <= 0:
        return Decimal('0.00'), Decimal('0.00'), Decimal('0.00')

    factor = Decimal(1) if dias_ov >= dias_liq else (Decimal(dias_ov) / Decimal(dias_liq))
    op = (Decimal(str(getattr(liq, 'monto_total_operacion', None) or 0)) * factor).quantize(Decimal('0.01'))
    inm = (Decimal(str(getattr(liq, 'monto_inmobiliaria', None) or 0)) * factor).quantize(Decimal('0.01'))
    return op, inm, prop.quantize(Decimal('0.01'))


def fechas_periodo_pendiente_reserva(reserva):
    """
    Rango de fechas que queda por liquidar.
    Si ya hubo partes, el "desde" es el "hasta" de la última parte liquidada
    (ej. liquidó 18→25 → pendiente 25→fin).
    """
    inicio = getattr(reserva, 'fecha_inicio', None)
    fin = getattr(reserva, 'fecha_fin', None)
    saldo = saldo_liquidacion_reserva(reserva)
    if not saldo['tiene_liquidaciones'] or saldo['completa']:
        return inicio, fin

    max_hasta = None
    for liq in saldo['liquidaciones']:
        fh = _fecha_hasta_parte_creada_liquidacion(liq)
        if fh and (max_hasta is None or fh > max_hasta):
            max_hasta = fh

    desde = max_hasta if max_hasta else inicio
    hasta = fin
    if desde and hasta and desde > hasta:
        desde = hasta
    return desde, hasta


def encadenar_fechas_partes_division(partes):
    """
    Las partes pendientes (monto 0) arrancan en el "hasta" de la parte anterior.
    Mutates and returns the list of dicts.
    """
    if not partes:
        return partes
    for i in range(len(partes) - 1):
        actual = partes[i]
        siguiente = partes[i + 1]
        if not isinstance(actual, dict) or not isinstance(siguiente, dict):
            continue
        try:
            monto_sig = Decimal(str(siguiente.get('monto') or '0').replace(',', '.'))
        except Exception:
            monto_sig = Decimal('0')
        pendiente = bool(siguiente.get('pendiente')) or monto_sig <= 0
        if pendiente and actual.get('fecha_hasta'):
            siguiente['fecha_desde'] = actual['fecha_hasta']
    return partes


def reserva_ids_completamente_liquidadas(propiedad, excepto_liquidacion_id=None) -> set:
    """
    IDs de reserva cuya parte al propietario ya está cubierta al 100%
    (una o más liquidaciones no canceladas). Las parciales NO entran.
    Si excepto_liquidacion_id, esa liquidación no cuenta (útil al editarla).
    """
    from inmobiliaria.models import LiquidacionPropietario, Reserva

    if not propiedad:
        return set()
    excepto = None
    try:
        if excepto_liquidacion_id is not None:
            excepto = int(excepto_liquidacion_id)
    except (TypeError, ValueError):
        excepto = None
    candidatos = set()
    qs = LiquidacionPropietario.objects.filter(propiedad=propiedad).exclude(estado='cancelada')
    if excepto:
        qs = qs.exclude(pk=excepto)
    for liq in qs.only('reserva_id', 'operaciones_incluidas'):
        if liq.reserva_id:
            candidatos.add(int(liq.reserva_id))
        for op in liq.operaciones_incluidas or []:
            if not isinstance(op, dict):
                continue
            if (op.get('tipo') or '').lower() != 'reserva':
                continue
            try:
                candidatos.add(int(op['id']))
            except (KeyError, TypeError, ValueError):
                pass
    if not candidatos:
        return set()
    completas = set()
    for reserva in Reserva.objects.filter(id__in=candidatos, propiedad=propiedad).select_related(
        'propiedad'
    ):
        liqs = liquidaciones_activas_reserva(reserva)
        if excepto:
            liqs = [l for l in liqs if int(l.pk) != excepto]
        if saldo_liquidacion_reserva(reserva, liquidaciones=liqs)['completa']:
            completas.add(int(reserva.id))
    return completas


def confirmar_caratula_por_liquidacion(liquidacion) -> list:
    """
    Marca la/s carátula/s vinculadas a la liquidación como confirmada y acredita
    comisiones con fecha vencida. Solo se llama si el usuario lo pide explícitamente.
    """
    if not liquidacion or getattr(liquidacion, 'estado', None) == 'cancelada':
        return []

    from inmobiliaria.models import Reserva
    from inmobiliaria.models.comision import (
        _reserva_ids_desde_liquidacion,
        acreditar_comisiones_operacion_por_caratula,
    )

    confirmadas = []

    for rid in _reserva_ids_desde_liquidacion(liquidacion):
        reserva = Reserva.objects.filter(pk=rid).first()
        if not reserva:
            continue
        if getattr(reserva, 'eliminada', False) or getattr(reserva, 'estado', None) == 'cancelada':
            continue
        if (getattr(reserva, 'estado_confirmacion_caratula', None) or 'pendiente') == 'confirmada':
            acreditar_comisiones_operacion_por_caratula(reserva=reserva)
            continue
        reserva.estado_confirmacion_caratula = 'confirmada'
        reserva.save(update_fields=['estado_confirmacion_caratula'])
        acreditar_comisiones_operacion_por_caratula(reserva=reserva)
        confirmadas.append(f'reserva #{rid}')

    contrato = None
    if getattr(liquidacion, 'contrato_id', None):
        contrato = liquidacion.contrato
    if contrato is None:
        contrato = contrato_desde_liquidacion(liquidacion)
    if contrato is not None and getattr(contrato, 'estado', None) != 'rescindido':
        if (getattr(contrato, 'estado_confirmacion_caratula', None) or 'pendiente') != 'confirmada':
            contrato.estado_confirmacion_caratula = 'confirmada'
            contrato.save(update_fields=['estado_confirmacion_caratula'])
            acreditar_comisiones_operacion_por_caratula(contrato=contrato)
            confirmadas.append(f'contrato #{contrato.pk}')
        else:
            acreditar_comisiones_operacion_por_caratula(contrato=contrato)

    return confirmadas


def caratulas_pendientes_liquidacion(liquidacion) -> list:
    """
    Etiquetas de operaciones vinculadas cuya carátula sigue pendiente.
    """
    if not liquidacion or getattr(liquidacion, 'estado', None) == 'cancelada':
        return []

    from inmobiliaria.models import Reserva
    from inmobiliaria.models.comision import _reserva_ids_desde_liquidacion

    pendientes = []
    vistos = set()

    def _add_reserva(reserva):
        if not reserva or reserva.pk in vistos:
            return
        vistos.add(reserva.pk)
        if getattr(reserva, 'eliminada', False) or getattr(reserva, 'estado', None) == 'cancelada':
            return
        if (getattr(reserva, 'estado_confirmacion_caratula', None) or 'pendiente') != 'confirmada':
            pendientes.append(f'reserva #{reserva.pk}')

    for rid in _reserva_ids_desde_liquidacion(liquidacion):
        _add_reserva(Reserva.objects.filter(pk=rid).first())

    # Fallback: misma lógica que el encabezado de liquidación (por día / divisiones).
    _add_reserva(reserva_desde_liquidacion(liquidacion))

    for op in liquidacion.operaciones_incluidas or []:
        if not isinstance(op, dict):
            continue
        if op.get('tipo') == 'division':
            for parte in op.get('operaciones') or []:
                if not isinstance(parte, dict):
                    continue
                if (parte.get('tipo') or '').strip().lower() != 'reserva':
                    continue
                try:
                    _add_reserva(Reserva.objects.filter(pk=int(parte['id'])).first())
                except (KeyError, TypeError, ValueError):
                    pass

    contrato = None
    if getattr(liquidacion, 'contrato_id', None):
        contrato = liquidacion.contrato
    if contrato is None:
        contrato = contrato_desde_liquidacion(liquidacion)
    if contrato is not None and getattr(contrato, 'estado', None) != 'rescindido':
        if (getattr(contrato, 'estado_confirmacion_caratula', None) or 'pendiente') != 'confirmada':
            pendientes.append(f'contrato #{contrato.pk}')

    return pendientes


def titulo_tipo_liquidacion_cobranzas(info_op):
    key = (info_op or {}).get('tipo_key') or ''
    if key in TITULO_LIQUIDACION_POR_TIPO:
        return TITULO_LIQUIDACION_POR_TIPO[key]
    display = (info_op or {}).get('tipo_display') or 'COBRANZAS'
    return str(display).upper()


def info_operacion_liquidacion(liquidacion):
    """
    Devuelve tipo_key, tipo_display, numero_carpeta y si la operación usa carpeta (invierno / 24 meses).
    """
    reserva = reserva_desde_liquidacion(liquidacion)
    if reserva is not None:
        key = _categoria_reserva(reserva)
        return {
            'tipo_key': key,
            'tipo_display': ETIQUETAS_TIPO_OPERACION.get(key, key),
            'numero_carpeta': None,
            'muestra_carpeta': False,
            'operacion_ref': f'Reserva #{reserva.id}',
            'url_caratula': reverse('inmobiliaria:caratula_reserva', args=[reserva.id]),
        }

    contrato = contrato_desde_liquidacion(liquidacion)
    if contrato is not None:
        key = _categoria_contrato(contrato)
        carpeta = _numero_carpeta_contrato(contrato)
        return {
            'tipo_key': key,
            'tipo_display': ETIQUETAS_TIPO_OPERACION.get(key, key),
            'numero_carpeta': carpeta,
            'muestra_carpeta': key in ('invierno', '24'),
            'operacion_ref': f'Contrato #{contrato.id}',
            'url_caratula': reverse('inmobiliaria:caratula_contrato', args=[contrato.id]),
        }

    return {
        'tipo_key': '',
        'tipo_display': '—',
        'numero_carpeta': None,
        'muestra_carpeta': False,
        'operacion_ref': '—',
        'url_caratula': None,
    }


def enriquecer_info_operacion_liquidaciones(liquidaciones):
    """
    Asigna tipo_operacion_* / carpeta a cada liquidación con pocas queries (batch).
    Evita N+1 de reserva_desde_liquidacion / contrato_desde_liquidacion en listados.
    """
    from inmobiliaria.models import ContratoAlquiler, CuotaMensual, Reserva

    liquidaciones = list(liquidaciones)
    if not liquidaciones:
        return liquidaciones

    reserva_ids = set()
    contrato_ids = set()
    cuota_ids = set()

    for liq in liquidaciones:
        if getattr(liq, 'reserva_id', None):
            reserva_ids.add(int(liq.reserva_id))
        if getattr(liq, 'contrato_id', None):
            contrato_ids.add(int(liq.contrato_id))
        for op in liq.operaciones_incluidas or []:
            if not isinstance(op, dict) or op.get('tipo') == 'division':
                continue
            tipo = (op.get('tipo') or '').strip().lower()
            try:
                pk = int(op['id'])
            except (KeyError, TypeError, ValueError):
                continue
            if tipo == 'reserva':
                reserva_ids.add(pk)
            elif tipo in ('contrato', 'contrato_operacion_principal'):
                contrato_ids.add(pk)
            elif tipo == 'contrato_cuota':
                cuota_ids.add(pk)
            for raw in op.get('cuotas_ids') or op.get('cuota_ids') or []:
                try:
                    cuota_ids.add(int(raw))
                except (TypeError, ValueError):
                    pass

    reservas_map = {
        r.id: r
        for r in Reserva.objects.filter(id__in=reserva_ids).select_related('propiedad')
    } if reserva_ids else {}

    contratos_map = {
        c.id: c
        for c in ContratoAlquiler.objects.filter(id__in=contrato_ids).only(
            'id', 'duracion_meses', 'numero_carpeta', 'precio_segundo_cuatrimestre'
        )
    } if contrato_ids else {}

    cuota_a_contrato = {}
    if cuota_ids:
        for cq in CuotaMensual.objects.filter(id__in=cuota_ids).select_related('contrato'):
            if not cq.contrato_id or not cq.contrato:
                continue
            cuota_a_contrato[cq.id] = cq.contrato
            if cq.contrato_id not in contratos_map:
                contratos_map[cq.contrato_id] = cq.contrato

    for liq in liquidaciones:
        reserva = None
        if getattr(liq, 'reserva_id', None):
            reserva = reservas_map.get(int(liq.reserva_id))
        if reserva is None:
            for op in liq.operaciones_incluidas or []:
                if not isinstance(op, dict) or (op.get('tipo') or '').strip().lower() != 'reserva':
                    continue
                try:
                    reserva = reservas_map.get(int(op['id']))
                except (KeyError, TypeError, ValueError):
                    continue
                if reserva:
                    break

        if reserva is not None:
            key = _categoria_reserva(reserva)
            info = {
                'tipo_key': key,
                'tipo_display': ETIQUETAS_TIPO_OPERACION.get(key, key),
                'numero_carpeta': None,
                'muestra_carpeta': False,
            }
        else:
            contrato = None
            if getattr(liq, 'contrato_id', None):
                contrato = contratos_map.get(int(liq.contrato_id))
            if contrato is None:
                for op in liq.operaciones_incluidas or []:
                    if not isinstance(op, dict) or op.get('tipo') == 'division':
                        continue
                    tipo = (op.get('tipo') or '').strip().lower()
                    try:
                        pk = int(op['id'])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if tipo in ('contrato', 'contrato_operacion_principal'):
                        contrato = contratos_map.get(pk)
                    elif tipo == 'contrato_cuota':
                        contrato = cuota_a_contrato.get(pk)
                    if contrato:
                        break
                    for raw in op.get('cuotas_ids') or op.get('cuota_ids') or []:
                        try:
                            contrato = cuota_a_contrato.get(int(raw))
                        except (TypeError, ValueError):
                            continue
                        if contrato:
                            break
                    if contrato:
                        break

            if contrato is not None:
                key = _categoria_contrato(contrato)
                carpeta = _numero_carpeta_contrato(contrato)
                info = {
                    'tipo_key': key,
                    'tipo_display': ETIQUETAS_TIPO_OPERACION.get(key, key),
                    'numero_carpeta': carpeta,
                    'muestra_carpeta': key in ('invierno', '24'),
                }
            else:
                info = {
                    'tipo_key': '',
                    'tipo_display': '—',
                    'numero_carpeta': None,
                    'muestra_carpeta': False,
                }

        liq.tipo_operacion_display = info['tipo_display']
        liq.tipo_operacion_key = info['tipo_key']
        liq.numero_carpeta_display = info['numero_carpeta'] if info['muestra_carpeta'] else None
        liq.muestra_carpeta = info['muestra_carpeta']

    return liquidaciones
