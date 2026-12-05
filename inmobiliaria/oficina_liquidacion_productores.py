"""Liquidación mensual de productores: sueldo básico + comisiones."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
import re
import unicodedata

from django.db import transaction
from django.db.models import Max, Q, Sum

from inmobiliaria.decimal_utils import parse_decimal_monto
from inmobiliaria.models import (
    AjusteLiquidacionProductorMes,
    BasicoNoSumaVigencia,
    CategoriaGastoOficina,
    ComisionVendedor,
    CuadroHonorariosColumna,
    CuadroHonorariosTotalGral,
    GastoOficina,
    LiquidacionProductoresCierre,
    SueldoBasicoVigencia,
    Vendedor,
)
from inmobiliaria.oficina_resumen import MESES_ES, _rango_mes

CLAVES_COMISION = (
    'honorarios',
    'por_dia',
    'por_invierno',
    'por_24_meses',
    'por_venta',
    'por_tasacion',
    'otros',
)


def _desglose_vacio():
    d = {k: Decimal('0.00') for k in CLAVES_COMISION}
    d['total'] = Decimal('0.00')
    return d


def _clave_desglose_comision(comision):
    """Misma clasificación que el historial: día / invierno / 24 / venta."""
    cat, _sub = comision.clasificacion_listado()
    if cat in ('por_dia', 'por_invierno', 'por_24_meses', 'por_venta', 'por_tasacion'):
        return cat
    if cat == 'operacion':
        return 'otros'
    return 'honorarios'


def comisiones_desglose_vendedores(sucursal, fecha_desde, fecha_hasta):
    """Totales del mes por vendedor y tipo (honorarios/fichaje, día, invierno, 24, venta)."""
    from inmobiliaria.models.comision import q_comision_operacion_de_sucursal

    qs = (
        ComisionVendedor.objects.filter(
            fecha_operacion__date__gte=fecha_desde,
            fecha_operacion__date__lte=fecha_hasta,
        )
        .filter(q_comision_operacion_de_sucursal(sucursal))
        .visibles_en_historial()
        .select_related(
            'vendedor',
            'reserva',
            'reserva__propiedad',
            'contrato',
        )
    )
    out = defaultdict(_desglose_vacio)
    for c in qs:
        monto = Decimal(str(c.monto_comision or 0)).quantize(Decimal('0.01'))
        row = out[c.vendedor_id]
        clave = _clave_desglose_comision(c)
        row[clave] += monto
        row['total'] += monto
    return out


_RE_OPERACION_VENTA = re.compile(r'Operaci[oó]n venta #(\d+)', re.IGNORECASE)


def comisiones_por_venta_vendedores(sucursal, fecha_desde, fecha_hasta):
    """{venta_id: {vendedor_id: monto}} de comisiones «por venta» del mes."""
    from inmobiliaria.models.comision import q_comision_operacion_de_sucursal

    qs = (
        ComisionVendedor.objects.filter(
            fecha_operacion__date__gte=fecha_desde,
            fecha_operacion__date__lte=fecha_hasta,
            reserva__isnull=True,
            contrato__isnull=True,
        )
        .filter(q_comision_operacion_de_sucursal(sucursal))
        .visibles_en_historial()
    )
    out = defaultdict(lambda: defaultdict(lambda: Decimal('0.00')))
    for c in qs:
        if _clave_desglose_comision(c) != 'por_venta':
            continue
        # Solo observaciones: el concepto trae el nº de propiedad («venta #200245»).
        m = _RE_OPERACION_VENTA.search(c.observaciones or '')
        if not m:
            continue
        monto = Decimal(str(c.monto_comision or 0)).quantize(Decimal('0.01'))
        out[int(m.group(1))][c.vendedor_id] += monto
    return out

# Vigencia “desde siempre” para no pisar meses anteriores al primer aumento.
FECHA_VIGENCIA_INICIAL = date(2000, 1, 1)


def primer_dia_mes(anio, mes):
    return date(int(anio), int(mes), 1)


def total_a_pagar_productor(sueldo_basico, comisiones, no_suma_si_superan):
    """
    Regla de liquidación:
    - Flag OFF → comisiones + básico
    - Flag ON y comisiones >= básico → solo comisiones (no suma el básico)
    - Flag ON y comisiones < básico → solo básico (no suma las comisiones)
    """
    basico = Decimal(str(sueldo_basico or 0)).quantize(Decimal('0.01'))
    comis = Decimal(str(comisiones or 0)).quantize(Decimal('0.01'))
    basico_aplicado = True
    if not no_suma_si_superan:
        total = (comis + basico).quantize(Decimal('0.01'))
    elif comis >= basico:
        total = comis
        basico_aplicado = basico <= 0
    else:
        total = basico
    return total, basico_aplicado


def pago_columna_productor(
    *,
    basico,
    diferencia,
    comisiones_columna,
    comisiones_combinadas,
    no_suma_si_superan,
    es_casa,
):
    """
    - Sin el tilde: comisiones de esta sucursal + básico y diferencia (solo en su sucursal).
    - Con el tilde y las comisiones de las dos oficinas >= básico + diferencia: solo comisiones de acá.
    - Con el tilde y no llegan: cobra básico + diferencia en su sucursal.
      En la otra sucursal se pagan las comisiones de esa planilla.
      Para dejar el total en 0 hay que marcar «No pagar».
    """
    basico = _d(basico)
    diferencia = _d(diferencia)
    columna = _d(comisiones_columna)
    combinadas = _d(comisiones_combinadas)
    piso = (basico + diferencia).quantize(Decimal('0.01'))
    if not no_suma_si_superan:
        extra = piso if es_casa else _d(0)
        return (columna + extra).quantize(Decimal('0.01')), es_casa and piso > 0, True
    if combinadas >= piso:
        return columna, False, True
    if es_casa:
        return piso, True, False
    return columna, False, True


def diferencias_sueldo_mes(vendedor_ids, anio, mes):
    ids = list(vendedor_ids)
    if not ids:
        return {}
    filas = AjusteLiquidacionProductorMes.objects.filter(
        vendedor_id__in=ids, anio=anio, mes=mes,
    ).values_list('vendedor_id', 'diferencia_sueldo')
    return {vid: _d(monto) for vid, monto in filas}


def guardar_diferencias_sueldo_mes(sucursal, anio, mes, post_data):
    """Lee dif_<id> del POST. Vale solo para ese mes. Devuelve cuántos cambiaron."""
    montos = {}
    prefix = 'dif_'
    for key, raw in post_data.items():
        if not str(key).startswith(prefix):
            continue
        try:
            vid = int(str(key)[len(prefix):])
        except (TypeError, ValueError):
            continue
        montos[vid] = parse_decimal_monto(raw).quantize(Decimal('0.01'))
    if not montos:
        return 0
    vendedores = {
        v.id: v
        for v in Vendedor.objects.filter(sucursal=sucursal, is_active=True, id__in=montos.keys())
    }
    actuales = diferencias_sueldo_mes(vendedores.keys(), anio, mes)
    cambiados = 0
    for vid, v in vendedores.items():
        nuevo = montos[vid]
        if actuales.get(vid, _d(0)) == nuevo:
            continue
        AjusteLiquidacionProductorMes.objects.update_or_create(
            vendedor=v,
            anio=anio,
            mes=mes,
            defaults={'diferencia_sueldo': nuevo},
        )
        cambiados += 1
    return cambiados


def productores_no_pagar_mes(vendedor_ids, anio, mes):
    """IDs marcados «No pagar» en ese mes: el detalle queda y el total es 0."""
    ids = list(vendedor_ids)
    if not ids:
        return set()
    return set(
        AjusteLiquidacionProductorMes.objects.filter(
            vendedor_id__in=ids, anio=anio, mes=mes, no_pagar=True,
        ).values_list('vendedor_id', flat=True)
    )


def guardar_no_pagar_mes(sucursal, vendedor_id, activo, anio, mes):
    """Marca o saca «No pagar» solo para ese mes. Devuelve el vendedor o None."""
    try:
        vid = int(vendedor_id)
    except (TypeError, ValueError):
        return None
    otra = _sucursal_par(sucursal)
    sucursales = [sucursal.id]
    if otra:
        sucursales.append(otra.id)
    v = Vendedor.objects.filter(id=vid, sucursal_id__in=sucursales).first()
    if not v:
        return None
    activo = bool(activo)
    ajuste, _creado = AjusteLiquidacionProductorMes.objects.get_or_create(
        vendedor=v,
        anio=anio,
        mes=mes,
        defaults={'diferencia_sueldo': Decimal('0'), 'no_pagar': activo},
    )
    if not _creado and ajuste.no_pagar != activo:
        ajuste.no_pagar = activo
        ajuste.save(update_fields=['no_pagar'])
    return v


def _grupos_misma_persona(sucursal):
    """{vendedor_id: [vendedores de la misma persona en esta sucursal y la par]}."""
    locales = _vendedores_activos_sucursal(sucursal)
    otra = _sucursal_par(sucursal)
    otros = _vendedores_activos_sucursal(otra) if otra else []
    todos = locales + otros
    usado = set()
    por_id = {}
    for v in todos:
        if v.id in usado:
            continue
        grupo = [v]
        usado.add(v.id)
        for o in todos:
            if o.id in usado:
                continue
            if _misma_persona(v, [o]):
                grupo.append(o)
                usado.add(o.id)
        for p in grupo:
            por_id[p.id] = grupo
    return por_id


def _monto_desglose_ids(desglose, ids):
    total = _d(0)
    for vid in ids:
        row = desglose.get(vid) or {}
        total += _d(row.get('total'))
    return total


def _hogar_id(grupo, basicos):
    """Quien cobra el básico: el registro con básico > 0 más alto."""
    positivos = [p for p in grupo if _d(basicos.get(p.id)) > 0]
    if not positivos:
        return None
    positivos.sort(key=lambda p: (_d(basicos.get(p.id)), p.id), reverse=True)
    return positivos[0].id


def sueldos_basicos_vigentes(vendedor_ids, anio, mes, fallbacks):
    """
    Básico de cada vendedor para el mes: última vigencia con
    vigente_desde <= 1° de ese mes. Si no hay, usa el fallback (ficha).
    """
    ids = list(vendedor_ids)
    result = {}
    if not ids:
        return result

    corte = primer_dia_mes(anio, mes)
    filas = (
        SueldoBasicoVigencia.objects
        .filter(vendedor_id__in=ids, vigente_desde__lte=corte)
        .order_by('vendedor_id', '-vigente_desde')
        .values_list('vendedor_id', 'monto')
    )
    vistos = set()
    for vid, monto in filas:
        if vid in vistos:
            continue
        vistos.add(vid)
        result[vid] = Decimal(str(monto or 0)).quantize(Decimal('0.01'))

    for vid in ids:
        if vid not in result:
            result[vid] = Decimal(str(fallbacks.get(vid) or 0)).quantize(Decimal('0.01'))
    return result


def guardar_sueldo_basico_desde_mes(vendedor, anio, mes, monto_nuevo):
    """
    Fija el básico desde el mes indicado en adelante.
    Los meses anteriores no cambian (si no había historial, se siembra el valor viejo).
    """
    monto_nuevo = Decimal(str(monto_nuevo or 0)).quantize(Decimal('0.01'))
    desde = primer_dia_mes(anio, mes)
    fallback = {vendedor.id: getattr(vendedor, 'sueldo_basico', None)}
    monto_actual = sueldos_basicos_vigentes([vendedor.id], anio, mes, fallback)[vendedor.id]
    if monto_actual == monto_nuevo:
        return False

    with transaction.atomic():
        hay_anterior = SueldoBasicoVigencia.objects.filter(
            vendedor=vendedor,
            vigente_desde__lt=desde,
        ).exists()
        if not hay_anterior and desde > FECHA_VIGENCIA_INICIAL:
            SueldoBasicoVigencia.objects.create(
                vendedor=vendedor,
                vigente_desde=FECHA_VIGENCIA_INICIAL,
                monto=monto_actual,
            )

        SueldoBasicoVigencia.objects.update_or_create(
            vendedor=vendedor,
            vigente_desde=desde,
            defaults={'monto': monto_nuevo},
        )
        SueldoBasicoVigencia.objects.filter(
            vendedor=vendedor,
            vigente_desde__gt=desde,
        ).delete()

        vendedor.sueldo_basico = monto_nuevo
        vendedor.save(update_fields=['sueldo_basico'])
    return True


def guardar_sueldos_basicos_mes(sucursal, anio, mes, post_data):
    """Lee basico_<id> del POST y guarda solo los que cambiaron. Devuelve cuántos se actualizaron."""
    montos = {}
    prefix = 'basico_'
    for key, raw in post_data.items():
        if not str(key).startswith(prefix):
            continue
        try:
            vid = int(str(key)[len(prefix):])
        except (TypeError, ValueError):
            continue
        montos[vid] = parse_decimal_monto(raw).quantize(Decimal('0.01'))

    if not montos:
        return 0

    vendedores = list(
        Vendedor.objects.filter(sucursal=sucursal, is_active=True, id__in=montos.keys())
    )
    cambiados = 0
    for v in vendedores:
        if guardar_sueldo_basico_desde_mes(v, anio, mes, montos[v.id]):
            cambiados += 1
    return cambiados


def flags_no_suma_vigentes(vendedores, anio, mes):
    """
    Tilde «no suma el básico» de cada vendedor para el mes: última vigencia con
    vigente_desde <= 1° de ese mes. Si no hay, usa el tilde de la ficha.
    """
    vendedores = list(vendedores)
    result = {}
    if not vendedores:
        return result
    corte = primer_dia_mes(anio, mes)
    filas = (
        BasicoNoSumaVigencia.objects
        .filter(vendedor_id__in=[v.id for v in vendedores], vigente_desde__lte=corte)
        .order_by('vendedor_id', '-vigente_desde')
        .values_list('vendedor_id', 'activo')
    )
    for vid, activo in filas:
        result.setdefault(vid, bool(activo))
    for v in vendedores:
        if v.id not in result:
            result[v.id] = bool(getattr(v, 'basico_no_suma_si_comisiones_superan', False))
    return result


def guardar_flag_no_suma_basico(sucursal, vendedor_id, activo, anio, mes):
    """
    Activa/desactiva 'si las comisiones superan el básico, no sumar el básico'
    desde el mes indicado en adelante. Los meses anteriores no cambian.
    Devuelve el vendedor o None.
    """
    try:
        vid = int(vendedor_id)
    except (TypeError, ValueError):
        return None
    v = Vendedor.objects.filter(sucursal=sucursal, id=vid).first()
    if not v:
        return None
    activo = bool(activo)
    desde = primer_dia_mes(anio, mes)
    actual = flags_no_suma_vigentes([v], anio, mes)[v.id]
    if actual == activo:
        return v

    with transaction.atomic():
        hay_anterior = BasicoNoSumaVigencia.objects.filter(
            vendedor=v,
            vigente_desde__lt=desde,
        ).exists()
        if not hay_anterior and desde > FECHA_VIGENCIA_INICIAL:
            BasicoNoSumaVigencia.objects.create(
                vendedor=v,
                vigente_desde=FECHA_VIGENCIA_INICIAL,
                activo=actual,
            )
        BasicoNoSumaVigencia.objects.update_or_create(
            vendedor=v,
            vigente_desde=desde,
            defaults={'activo': activo},
        )
        BasicoNoSumaVigencia.objects.filter(
            vendedor=v,
            vigente_desde__gt=desde,
        ).delete()

        v.basico_no_suma_si_comisiones_superan = activo
        v.save(update_fields=['basico_no_suma_si_comisiones_superan'])
    return v


def construir_liquidacion_productores(sucursal, anio, mes):
    """
    Filas por vendedor activo de la sucursal para el mes:
    comisiones, básico vigente ese mes, si se sumó el básico, total a pagar.
    """
    fecha_desde, fecha_hasta = _rango_mes(anio, mes)
    desglose_map = comisiones_desglose_vendedores(sucursal, fecha_desde, fecha_hasta)
    otra = _sucursal_par(sucursal)
    desglose_otra = (
        comisiones_desglose_vendedores(otra, fecha_desde, fecha_hasta) if otra else {}
    )
    grupos = _grupos_misma_persona(sucursal)

    vendedores = list(
        Vendedor.objects.filter(sucursal=sucursal, is_active=True)
        .only(
            'id',
            'nombre',
            'apellido',
            'sueldo_basico',
            'basico_no_suma_si_comisiones_superan',
            'sucursal_id',
        )
        .order_by('apellido', 'nombre', 'id')
    )

    ids_grupo = []
    for v in vendedores:
        ids_grupo.extend(p.id for p in grupos.get(v.id, [v]))
    ids_grupo = list(dict.fromkeys(ids_grupo))
    personas = {p.id: p for grupo in grupos.values() for p in grupo}
    fallbacks = {
        pid: getattr(personas.get(pid), 'sueldo_basico', None) for pid in ids_grupo
    }
    for v in vendedores:
        fallbacks.setdefault(v.id, getattr(v, 'sueldo_basico', None))
    basicos = sueldos_basicos_vigentes(ids_grupo or [v.id for v in vendedores], anio, mes, fallbacks)
    flags = flags_no_suma_vigentes(
        [personas[pid] for pid in ids_grupo if pid in personas] or vendedores,
        anio,
        mes,
    )
    diferencias = diferencias_sueldo_mes(ids_grupo or [v.id for v in vendedores], anio, mes)

    filas = []
    tot_desglose = _desglose_vacio()
    total_basicos_aplicados = Decimal('0')
    total_pagar = Decimal('0')

    for v in vendedores:
        desg = desglose_map.get(v.id) or _desglose_vacio()
        comis = desg['total']
        grupo = grupos.get(v.id, [v])
        ids = [p.id for p in grupo]
        hogar = _hogar_id(grupo, basicos) or v.id
        combinadas = (
            _monto_desglose_ids(desglose_map, ids) + _monto_desglose_ids(desglose_otra, ids)
        ).quantize(Decimal('0.01'))
        basico = basicos.get(hogar, Decimal('0.00'))
        diferencia = diferencias.get(hogar, Decimal('0.00'))
        flag = flags.get(hogar, False)
        es_casa = hogar == v.id
        total, basico_aplicado, _comisiones_suman = pago_columna_productor(
            basico=basico,
            diferencia=diferencia,
            comisiones_columna=comis,
            comisiones_combinadas=combinadas,
            no_suma_si_superan=flag,
            es_casa=es_casa,
        )
        basico_en_total = (basico + diferencia) if basico_aplicado else Decimal('0')

        if comis == 0 and basico == 0 and diferencia == 0:
            continue

        nombre = f'{(v.apellido or "").strip()}, {(v.nombre or "").strip()}'.strip(', ') or str(v)
        filas.append({
            'vendedor': v,
            'nombre': nombre,
            'honorarios': desg['honorarios'],
            'por_dia': desg['por_dia'],
            'por_invierno': desg['por_invierno'],
            'por_24_meses': desg['por_24_meses'],
            'por_venta': desg['por_venta'],
            'por_tasacion': desg['por_tasacion'],
            'otros': desg['otros'],
            'comisiones': comis,
            'sueldo_basico': basico,
            'flag_no_suma_si_superan': flag,
            'basico_aplicado': basico_aplicado,
            'basico_en_total': basico_en_total,
            'total': total,
            'nota': (
                'Solo comisiones (superó el básico)'
                if flag and not basico_aplicado
                else (
                    'Solo básico (comisiones no lo superan)'
                    if flag and comis < basico
                    else ('Básico + comisiones' if basico > 0 else 'Solo comisiones')
                )
            ),
        })
        for k in CLAVES_COMISION:
            tot_desglose[k] += desg[k]
        tot_desglose['total'] += comis
        total_basicos_aplicados += basico_en_total
        total_pagar += total

    return {
        'anio': anio,
        'mes': mes,
        'mes_nombre': MESES_ES[mes] if 1 <= mes <= 12 else '',
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'filas': filas,
        'total_honorarios': tot_desglose['honorarios'],
        'total_por_dia': tot_desglose['por_dia'],
        'total_por_invierno': tot_desglose['por_invierno'],
        'total_por_24_meses': tot_desglose['por_24_meses'],
        'total_por_venta': tot_desglose['por_venta'],
        'total_por_tasacion': tot_desglose['por_tasacion'],
        'total_otros': tot_desglose['otros'],
        'total_comisiones': tot_desglose['total'],
        'total_basicos_aplicados': total_basicos_aplicados,
        'total_pagar': total_pagar,
    }


def _d(val):
    return Decimal(str(val or 0)).quantize(Decimal('0.01'))


def _col_label_vendedor(v, *, desambiguar=False):
    nom = (v.nombre or '').strip()
    ap = (v.apellido or '').strip()
    primer_nom = nom.split()[0].upper() if nom else ''
    primer_ap = ap.split()[0].upper() if ap else ''
    if desambiguar and primer_nom and primer_ap:
        return f'{primer_nom} {primer_ap[0]}.'
    if primer_nom:
        return primer_nom
    return primer_ap or f'#{v.id}'


def _etiquetas_columnas_unicas(vendedores):
    """Evita dos columnas «EZEQUIEL»: si chocan, usa nombre + inicial del apellido."""
    labels = {}
    por_label = defaultdict(list)
    for v in vendedores:
        lab = _col_label_vendedor(v)
        por_label[lab].append(v)
    for lab, grupo in por_label.items():
        if len(grupo) == 1:
            labels[grupo[0].id] = lab
            continue
        for v in grupo:
            labels[v.id] = _col_label_vendedor(v, desambiguar=True)
    return labels


def _label_venta(op):
    nombre = (getattr(op, 'propiedad_nombre', None) or '').strip()
    if not nombre:
        prop = getattr(op, 'propiedad', None)
        if prop is not None:
            dueño = getattr(prop, 'propietario', None)
            if dueño:
                nombre = (
                    getattr(dueño, 'apellido', None) or getattr(dueño, 'nombre', None) or ''
                ).strip()
            if not nombre:
                nombre = (getattr(prop, 'direccion', None) or '').strip()
    comprador = (getattr(op, 'comprador_nombre', None) or '').strip()
    if nombre and comprador:
        return f'{nombre} - {comprador}'
    return comprador or nombre or f'Venta #{op.id}'


def _celdas(n, oficina=None, por_id=None, columnas=None):
    vals = [None] * n
    if oficina is not None and _d(oficina) != 0:
        vals[0] = _d(oficina)
    if por_id and columnas:
        for i, col in enumerate(columnas):
            vid = col.get('vid')
            if vid and vid in por_id:
                monto = _d(por_id[vid])
                vals[i] = monto if monto != 0 else None
    return vals


def _montos_desglose(desglose, clave):
    out = {}
    for vid, row in desglose.items():
        monto = _d(row.get(clave))
        if monto != 0:
            out[vid] = monto
    return out


def _sumar_celdas(lista_celdas, n):
    tot = [_d(0) for _ in range(n)]
    for celdas in lista_celdas:
        if not celdas:
            continue
        for i, v in enumerate(celdas):
            if v is not None:
                tot[i] += _d(v)
    return tot


def _vendedores_activos_sucursal(sucursal):
    return list(
        Vendedor.objects.filter(sucursal=sucursal, is_active=True)
        .select_related('sucursal')
        .order_by('apellido', 'nombre', 'id')
    )


def _norm_tokens_nombre(texto):
    t = unicodedata.normalize('NFD', (texto or '').lower())
    t = ''.join(c for c in t if unicodedata.category(c) != 'Mn')
    t = ''.join(c if c.isalnum() else ' ' for c in t)
    return tuple(p for p in t.split() if p)


def _distancia_edicion(a, b):
    """Levenshtein simple (nombres cortos)."""
    a = a or ''
    b = b or ''
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        cur = [i]
        for j, cb in enumerate(b, start=1):
            cur.append(min(
                prev[j] + 1,
                cur[j - 1] + 1,
                prev[j - 1] + (0 if ca == cb else 1),
            ))
        prev = cur
    return prev[-1]


def _nombres_sueldo_compatibles(nombre_a, nombre_b):
    """True si son el mismo nombre (permite typo tipo Kucic/Kucik)."""
    ta = _norm_tokens_nombre(nombre_a)
    tb = _norm_tokens_nombre(nombre_b)
    if not ta or not tb or len(ta) != len(tb):
        return False
    if set(ta) == set(tb):
        return True
    usados = [False] * len(tb)
    for tok_a in ta:
        hallado = False
        for i, tok_b in enumerate(tb):
            if usados[i]:
                continue
            if tok_a == tok_b or _distancia_edicion(tok_a, tok_b) <= 1:
                usados[i] = True
                hallado = True
                break
        if not hallado:
            return False
    return True


def _match_vendedor_por_nombre(nombre_cat, vendedores):
    tokens = set(_norm_tokens_nombre(nombre_cat))
    if not tokens:
        return None
    hits = []
    for v in vendedores:
        vt = set(_norm_tokens_nombre(v.apellido) + _norm_tokens_nombre(v.nombre))
        if vt and (vt == tokens or _nombres_sueldo_compatibles(nombre_cat, f'{v.apellido} {v.nombre}')):
            hits.append(v)
    if len(hits) == 1:
        return hits[0]
    return None


def _montos_sueldos_pagados(sucursal, fecha_desde, fecha_hasta):
    """
    Sueldos efectivamente pagados en el mes (GastoOficina › Sueldos).
    Ignora montos 0 del reparto Colón/Corrientes.
    """
    qs = (
        GastoOficina.objects.filter(
            sucursal=sucursal,
            fecha__gte=fecha_desde,
            fecha__lte=fecha_hasta,
        )
        .filter(
            Q(categoria__parent__nombre__iexact='Sueldos')
            | Q(categoria__nombre__iexact='Sueldos')
        )
        .select_related('categoria', 'vendedor')
    )
    lineas = []
    for g in qs:
        monto = abs(_d(g.monto))
        if monto <= 0:
            continue
        v = g.vendedor
        nombre_v = ''
        if v:
            nombre_v = (
                f'{(v.apellido or "").strip()}, {(v.nombre or "").strip()}'.strip(' ,')
            )
        lineas.append({
            'id': g.id,
            'cid': g.categoria_id,
            'vid': g.vendedor_id,
            'nombre_cat': (g.categoria.nombre or '').strip() if g.categoria_id else '',
            'nombre_vend': nombre_v,
            'monto': monto,
        })
    return lineas


def _monto_sueldo_para_fila(fsg, lineas):
    """Resuelve el sueldo pagado de una fila TOTAL GRAL (sin duplicar)."""
    cid = fsg.get('cid')
    vid = fsg.get('vid')
    nombre = (fsg.get('nombre') or '').strip()
    total = _d(0)
    vistos = set()
    for lin in lineas:
        if lin['id'] in vistos:
            continue
        ok = False
        if cid and lin['cid'] == cid:
            ok = True
        elif vid and lin['vid'] == vid:
            ok = True
        elif nombre and (
            _nombres_sueldo_compatibles(nombre, lin['nombre_cat'])
            or _nombres_sueldo_compatibles(nombre, lin['nombre_vend'])
        ):
            ok = True
        if ok:
            vistos.add(lin['id'])
            total += lin['monto']
    return total


def filas_sueldos(sucursal):
    """
    Todas las filas activas de Categorías › Sueldos (con o sin badge vendedor).
    Couñago Ruben y otras cargadas a mano también entran.
    """
    from inmobiliaria.oficina_gastos import SUBCATEGORIAS_LEGACY_SUELDOS

    hijos = (
        CategoriaGastoOficina.objects.filter(
            sucursal=sucursal,
            parent__isnull=False,
            parent__parent__isnull=True,
            parent__nombre__iexact='Sueldos',
            activa=True,
        )
        .select_related('vendedor')
        .order_by('orden', 'nombre', 'id')
    )
    vendedores_suc = list(
        Vendedor.objects.filter(sucursal=sucursal).only('id', 'nombre', 'apellido')
    )
    filas = []
    vistos_vid = set()
    for hijo in hijos:
        nom = (hijo.nombre or '').strip()
        if not nom or nom.casefold() in SUBCATEGORIAS_LEGACY_SUELDOS:
            continue
        v = hijo.vendedor
        if not v:
            v = _match_vendedor_por_nombre(nom, vendedores_suc)
        if v and v.id in vistos_vid:
            continue
        if v:
            vistos_vid.add(v.id)
            key = f'v-{v.id}'
        else:
            key = f'c-{hijo.id}'
        filas.append({
            'key': key,
            'vid': v.id if v else None,
            'cid': hijo.id,
            'nombre': nom,
            'vendedor': v,
        })
    return filas


def vendedores_en_sueldos(sucursal):
    """Productores de Sueldos que sí tienen usuario vendedor (para columnas)."""
    out = []
    vistos = set()
    for fila in filas_sueldos(sucursal):
        v = fila.get('vendedor')
        if not v or v.id in vistos:
            continue
        vistos.add(v.id)
        out.append(v)
    return out or _vendedores_activos_sucursal(sucursal)


def _vendedores_locales_con_comision_mes(sucursal, anio, mes):
    """Locales activos con comisión visible en el mes (aunque no estén en Sueldos)."""
    if not sucursal or not anio or not mes:
        return []
    fecha_desde, fecha_hasta = _rango_mes(anio, mes)
    desglose = comisiones_desglose_vendedores(sucursal, fecha_desde, fecha_hasta)
    ids = {
        vid for vid, row in desglose.items()
        if _d((row or {}).get('total')) > 0
    }
    if not ids:
        return []
    return list(
        Vendedor.objects.filter(
            pk__in=ids,
            sucursal=sucursal,
            is_active=True,
        )
        .select_related('sucursal')
        .order_by('apellido', 'nombre', 'id')
    )


def _q_columna_vigente(dia):
    return (
        (Q(vigente_desde__isnull=True) | Q(vigente_desde__lte=dia))
        & (Q(oculto_desde__isnull=True) | Q(oculto_desde__gt=dia))
    )


def hay_columnas_elegidas(sucursal):
    """False = todavía no se eligió nunca (se muestran todos los de Sueldos)."""
    return CuadroHonorariosColumna.objects.filter(sucursal=sucursal).exists()


def ids_columnas_vendedores(sucursal, anio, mes):
    """IDs de las columnas vigentes ese mes."""
    return set(
        CuadroHonorariosColumna.objects.filter(sucursal=sucursal)
        .filter(_q_columna_vigente(primer_dia_mes(anio, mes)))
        .values_list('vendedor_id', flat=True)
    )


def _sucursal_par(sucursal):
    """Colón ↔ Corrientes. None si la sucursal no tiene par."""
    from inmobiliaria.oficina_gastos import par_sucursales_reparto_gasto_oficina

    par = par_sucursales_reparto_gasto_oficina(sucursal)
    if not par:
        return None
    return par['corrientes'] if par['local_key'] == 'colon' else par['colon']


def _clave_persona(v):
    """Apellido + primer nombre: identifica al mismo productor con usuario en ambas sucursales."""
    ap = _norm_tokens_nombre(v.apellido)
    nom = _norm_tokens_nombre(v.nombre)
    if not ap or not nom:
        return None
    return (frozenset(ap), nom[0])


def _misma_persona(v, otros):
    clave = _clave_persona(v)
    nombre_v = f'{v.apellido or ""} {v.nombre or ""}'
    for o in otros:
        if clave and clave == _clave_persona(o):
            return True
        if _nombres_sueldo_compatibles(nombre_v, f'{o.apellido or ""} {o.nombre or ""}'):
            return True
    return False


def vendedores_otra_sucursal(sucursal, locales):
    """
    Productores activos de la sucursal par que no están entre los de Sueldos
    de esta (comisionan en operaciones de acá con su usuario de la otra sucursal).
    """
    otra = _sucursal_par(sucursal)
    if not otra:
        return []
    ids_locales = {v.id for v in locales}
    out = []
    for v in _vendedores_activos_sucursal(otra):
        if v.id in ids_locales or _misma_persona(v, locales) or _misma_persona(v, out):
            continue
        if set(_norm_tokens_nombre(v.apellido) + _norm_tokens_nombre(v.nombre)) == {'oficina'}:
            continue
        out.append(v)
    return out


def _vendedores_columnas_disponibles(sucursal, anio=None, mes=None):
    """(locales de Sueldos + con comisión del mes, de la otra sucursal) elegibles como columna."""
    locales = list(vendedores_en_sueldos(sucursal))
    vistos = {v.id for v in locales}
    for v in _vendedores_locales_con_comision_mes(sucursal, anio, mes):
        if v.id in vistos:
            continue
        if set(_norm_tokens_nombre(v.apellido) + _norm_tokens_nombre(v.nombre)) == {'oficina'}:
            continue
        locales.append(v)
        vistos.add(v.id)
    externos = vendedores_otra_sucursal(sucursal, locales)
    return locales, externos


def opciones_columnas_vendedores(sucursal, anio, mes):
    """Lista de vendedores de Sueldos (y de la otra sucursal) con el tilde de la planilla del mes."""
    locales, externos = _vendedores_columnas_disponibles(sucursal, anio, mes)
    hay_filtro = hay_columnas_elegidas(sucursal)
    guardados = ids_columnas_vendedores(sucursal, anio, mes) if hay_filtro else set()
    ids_comision = {v.id for v in _vendedores_locales_con_comision_mes(sucursal, anio, mes)}
    label_map = _etiquetas_columnas_unicas(locales + externos)
    opciones = []
    for v, es_externo in [(v, False) for v in locales] + [(v, True) for v in externos]:
        checked = (
            (v.id in guardados)
            if hay_filtro
            else (not es_externo)
        )
        # Local con comisión del mes: siempre visible aunque no esté en Sueldos / tilde viejo.
        if not es_externo and v.id in ids_comision:
            checked = True
        opciones.append({
            'id': v.id,
            'label': label_map.get(v.id) or _col_label_vendedor(v),
            'nombre': f'{(v.apellido or "").strip()}, {(v.nombre or "").strip()}'.strip(', ') or str(v),
            'checked': checked,
            'externo': es_externo,
            'sucursal_nombre': v.sucursal.nombre if es_externo and v.sucursal_id else '',
        })
    return opciones, hay_filtro


def vendedores_para_columnas(sucursal, anio, mes):
    """Vendedores de la planilla del mes; los de la otra sucursal llevan ``externo=True``."""
    locales, externos = _vendedores_columnas_disponibles(sucursal, anio, mes)
    for v in locales:
        v.externo = False
    for v in externos:
        v.externo = True
    ids_comision = {v.id for v in _vendedores_locales_con_comision_mes(sucursal, anio, mes)}
    if not hay_columnas_elegidas(sucursal):
        return locales
    guardados = ids_columnas_vendedores(sucursal, anio, mes)
    out = []
    vistos = set()
    for v in locales + externos:
        if v.id in vistos:
            continue
        # Locales con comisión del mes entran aunque no estén en el tilde de Sueldos.
        if v.id in guardados or (not v.externo and v.id in ids_comision):
            out.append(v)
            vistos.add(v.id)
    return out


def guardar_columnas_cuadro(sucursal, vendedor_ids, anio, mes):
    """
    Columnas desde el mes indicado en adelante: los que se agregan aparecen
    desde ese mes y los que se quitan dejan de aparecer desde ese mes.
    Los meses anteriores no cambian.
    """
    ids = set()
    for raw in vendedor_ids:
        try:
            ids.add(int(raw))
        except (TypeError, ValueError):
            continue
    locales, externos = _vendedores_columnas_disponibles(sucursal)
    permitidos = {v.id for v in locales + externos}
    validos = {vid for vid in ids if vid in permitidos}
    dia = primer_dia_mes(anio, mes)
    qs = CuadroHonorariosColumna.objects.filter(sucursal=sucursal)
    with transaction.atomic():
        if not qs.exists():
            # Hasta ahora se veían todos los de Sueldos en todos los meses.
            CuadroHonorariosColumna.objects.bulk_create([
                CuadroHonorariosColumna(sucursal=sucursal, vendedor_id=v.id)
                for v in locales
            ])
        qs.filter(vigente_desde__gt=dia).delete()
        vigentes = list(qs.filter(_q_columna_vigente(dia)))
        activos = {c.vendedor_id for c in vigentes}

        for c in vigentes:
            if c.vendedor_id in validos:
                if c.oculto_desde:
                    c.oculto_desde = None
                    c.save(update_fields=['oculto_desde'])
            elif c.vigente_desde == dia:
                c.delete()
            else:
                c.oculto_desde = dia
                c.save(update_fields=['oculto_desde'])

        CuadroHonorariosColumna.objects.bulk_create([
            CuadroHonorariosColumna(sucursal=sucursal, vendedor_id=vid, vigente_desde=dia)
            for vid in validos - activos
        ])
    return len(validos)


def borrar_columnas_cuadro(sucursal):
    """Vuelve a mostrar todos los productores activos."""
    return CuadroHonorariosColumna.objects.filter(sucursal=sucursal).delete()[0]


def _filas_total_gral_mes(sucursal, anio, mes):
    """Selección TOTAL GRAL vigente ese mes (la de vigente_desde más reciente <= mes)."""
    dia = primer_dia_mes(anio, mes)
    qs = CuadroHonorariosTotalGral.objects.filter(sucursal=sucursal).filter(
        Q(vigente_desde__isnull=True) | Q(vigente_desde__lte=dia)
    )
    ultima = qs.aggregate(m=Max('vigente_desde'))['m']
    if ultima:
        return qs.filter(vigente_desde=ultima)
    return qs.filter(vigente_desde__isnull=True)


def ids_total_gral(sucursal, anio, mes):
    """Claves marcadas ese mes: 'v-12' (vendedor) o 'c-34' (categoría de Sueldos)."""
    keys = set()
    for row in _filas_total_gral_mes(sucursal, anio, mes).only(
        'vendedor_id', 'categoria_id'
    ):
        if row.vendedor_id:
            keys.add(f'v-{row.vendedor_id}')
        elif row.categoria_id:
            keys.add(f'c-{row.categoria_id}')
    return keys


def _parse_clave_total_gral(raw):
    texto = str(raw or '').strip()
    if not texto:
        return None
    if texto.isdigit():
        return f'v-{int(texto)}'
    if texto.startswith('v-') or texto.startswith('c-'):
        return texto
    return None


def _reemplazar_total_gral_desde(sucursal, anio, mes, elegidas):
    """Fija la selección desde el mes en adelante; sin elegidas = listado automático."""
    dia = primer_dia_mes(anio, mes)
    with transaction.atomic():
        CuadroHonorariosTotalGral.objects.filter(
            sucursal=sucursal, vigente_desde__gte=dia
        ).delete()
        filas = [
            CuadroHonorariosTotalGral(
                sucursal=sucursal,
                vendedor_id=fila['vid'],
                categoria_id=None if fila['vid'] else fila['cid'],
                vigente_desde=dia,
            )
            for fila in elegidas
        ] or [CuadroHonorariosTotalGral(sucursal=sucursal, vigente_desde=dia)]
        CuadroHonorariosTotalGral.objects.bulk_create(filas)


def guardar_total_gral(sucursal, vendedor_ids, anio, mes):
    """Quién entra en TOTAL GRAL desde el mes indicado en adelante. Los meses anteriores no cambian."""
    filas_por_key = {f['key']: f for f in filas_sueldos(sucursal)}
    elegidas = []
    vistos = set()
    for raw in vendedor_ids:
        key = _parse_clave_total_gral(raw)
        fila = filas_por_key.get(key) if key else None
        if not fila or fila['key'] in vistos:
            continue
        vistos.add(fila['key'])
        elegidas.append(fila)
    _reemplazar_total_gral_desde(sucursal, anio, mes, elegidas)
    return len(elegidas)


def borrar_total_gral(sucursal, anio, mes):
    """Listado automático desde el mes indicado en adelante."""
    _reemplazar_total_gral_desde(sucursal, anio, mes, [])


def construir_cuadro_honorarios(sucursal, anio, mes):
    """
    Planilla tipo Excel HONORARIOS: columnas OFICINA + personas,
    filas ventas / gestión / fondos / invierno / 24 / día / básico.
    """
    from inmobiliaria.models import OperacionVenta
    from inmobiliaria.oficina_resumen import (
        ETIQUETA_24,
        ETIQUETA_ANIO_INVIERNO,
        ETIQUETA_GESTION_COB,
        ETIQUETA_TEMPORARIOS,
        _honorarios_por_etiqueta,
        _monto_honorarios_etiqueta,
    )
    from inmobiliaria.views_ventas import _reparar_honorarios_ars_operacion

    fecha_desde, fecha_hasta = _rango_mes(anio, mes)
    vendedores_sueldos = vendedores_en_sueldos(sucursal)
    vendedores = vendedores_para_columnas(sucursal, anio, mes)
    locales = [v for v in vendedores if not getattr(v, 'externo', False)]
    grupos = _grupos_misma_persona(sucursal)
    ids_grupo = []
    for v in vendedores:
        ids_grupo.extend(p.id for p in grupos.get(v.id, [v]))
    ids_grupo = list(dict.fromkeys(ids_grupo))
    personas = {p.id: p for grupo in grupos.values() for p in grupo}
    fallbacks = {
        pid: getattr(personas.get(pid), 'sueldo_basico', None) for pid in ids_grupo
    }
    for v in locales:
        fallbacks.setdefault(v.id, getattr(v, 'sueldo_basico', None))
    basicos = sueldos_basicos_vigentes(ids_grupo or [v.id for v in locales], anio, mes, fallbacks)
    flags = flags_no_suma_vigentes(
        [personas[pid] for pid in ids_grupo if pid in personas] or locales,
        anio,
        mes,
    )
    diferencias = diferencias_sueldo_mes(ids_grupo or [v.id for v in locales], anio, mes)
    no_pagar_ids = productores_no_pagar_mes([v.id for v in vendedores], anio, mes)
    desglose = comisiones_desglose_vendedores(sucursal, fecha_desde, fecha_hasta)
    otra = _sucursal_par(sucursal)
    desglose_otra = (
        comisiones_desglose_vendedores(otra, fecha_desde, fecha_hasta) if otra else {}
    )
    nombre_otra = (otra.nombre or '').strip() if otra else ''
    label_comisiones_otra = (
        'Comisiones Corrientes'
        if 'corrientes' in nombre_otra.lower()
        else (f'Comisiones {nombre_otra}' if nombre_otra else 'Comisiones otra sucursal')
    )
    hon_map, total_fondo, total_cochera = _honorarios_por_etiqueta(
        sucursal, fecha_desde, fecha_hasta
    )

    label_map = _etiquetas_columnas_unicas(vendedores)
    columnas = [{'key': 'oficina', 'label': 'OFICINA', 'vid': None, 'es_oficina': True, 'basico': None}]
    for v in vendedores:
        externo = getattr(v, 'externo', False)
        columnas.append({
            'key': f'v{v.id}',
            'label': label_map.get(v.id) or _col_label_vendedor(v),
            'vid': v.id,
            'es_oficina': False,
            'vendedor': v,
            # El básico lo cobra en su sucursal: acá solo comisiones.
            'externo': externo,
            'sucursal_nombre': v.sucursal.nombre if externo and v.sucursal_id else '',
            'basico': None if externo else basicos.get(v.id, _d(0)),
            'diferencia': None if externo else diferencias.get(v.id, _d(0)),
            'no_suma_si_superan': False if externo else flags.get(v.id, False),
            'no_pagar': v.id in no_pagar_ids,
        })
    n = len(columnas)

    ventas = list(
        OperacionVenta.objects.filter(
            sucursal=sucursal,
            estado='confirmada',
            fecha_venta__gte=fecha_desde,
            fecha_venta__lte=fecha_hasta,
        )
        .select_related('propiedad', 'propiedad__propietario', 'vendedor')
        .prefetch_related('vendedores')
        .order_by('fecha_venta', 'id')
    )

    filas = []
    filas.append({'tipo': 'seccion', 'label': 'VENTAS', 'celdas': [None] * n})

    por_venta_detalle = comisiones_por_venta_vendedores(sucursal, fecha_desde, fecha_hasta)
    celdas_ventas = []
    for op in ventas:
        # Corregir ARS guardado ~1000× chico (p. ej. 8.835 en vez de 8.835.000).
        _reparar_honorarios_ars_operacion(op, persistir=True)
        celdas = _celdas(
            n,
            oficina=op.honorarios_ars,
            por_id=por_venta_detalle.get(op.id),
            columnas=columnas,
        )
        filas.append({'tipo': 'dato', 'label': _label_venta(op), 'celdas': celdas})
        celdas_ventas.append(celdas)
    tot_ventas = _sumar_celdas(celdas_ventas, n)
    por_venta_prod = _montos_desglose(desglose, 'por_venta')
    for i, col in enumerate(columnas):
        vid = col.get('vid')
        if not vid:
            continue
        monto = por_venta_prod.get(vid)
        tot_ventas[i] = monto if monto is not None else None
    filas.append({'tipo': 'total', 'label': 'Total:', 'celdas': tot_ventas})
    filas.append({'tipo': 'vacio', 'label': '', 'celdas': [None] * n})

    gestion = _monto_honorarios_etiqueta(hon_map, ETIQUETA_GESTION_COB)
    invierno = _monto_honorarios_etiqueta(hon_map, ETIQUETA_ANIO_INVIERNO)
    meses_24 = _monto_honorarios_etiqueta(hon_map, ETIQUETA_24)
    por_dia = _monto_honorarios_etiqueta(hon_map, ETIQUETA_TEMPORARIOS)

    fila_gestion = _celdas(n, oficina=gestion)
    fila_fondo = _celdas(n, oficina=total_fondo)
    fila_cochera = _celdas(n, oficina=total_cochera)
    from inmobiliaria.models import Tasacion

    total_tasaciones = (
        Tasacion.objects.filter(
            sucursal=sucursal,
            estado='confirmada',
            fecha__gte=fecha_desde,
            fecha__lte=fecha_hasta,
        ).aggregate(t=Sum('monto_ars'))['t']
        or 0
    )
    fila_tasacion = _celdas(
        n, oficina=total_tasaciones,
        por_id=_montos_desglose(desglose, 'por_tasacion'),
        columnas=columnas,
    )
    fila_dif_inv = _celdas(n, oficina=0)
    fila_invierno = _celdas(
        n, oficina=invierno,
        por_id=_montos_desglose(desglose, 'por_invierno'),
        columnas=columnas,
    )
    fila_24 = _celdas(
        n, oficina=meses_24,
        por_id=_montos_desglose(desglose, 'por_24_meses'),
        columnas=columnas,
    )
    fila_dia = _celdas(
        n, oficina=por_dia,
        por_id=_montos_desglose(desglose, 'por_dia'),
        columnas=columnas,
    )

    filas.append({'tipo': 'dato', 'label': 'Comision Gestion Cobranza', 'celdas': fila_gestion})
    filas.append({'tipo': 'dato', 'label': 'Fondo Mantenimiento', 'celdas': fila_fondo})
    filas.append({'tipo': 'dato', 'label': 'Fondo Cochera', 'celdas': fila_cochera})
    filas.append({'tipo': 'vacio', 'label': '', 'celdas': [None] * n})
    filas.append({'tipo': 'dato', 'label': 'Tasacion', 'celdas': fila_tasacion})
    filas.append({'tipo': 'vacio', 'label': '', 'celdas': [None] * n})
    filas.append({'tipo': 'seccion', 'label': 'INVIERNO', 'celdas': [None] * n})
    filas.append({'tipo': 'dato', 'label': 'Diferencias Invierno', 'celdas': fila_dif_inv})
    filas.append({'tipo': 'total', 'label': 'Total Invierno:', 'celdas': fila_invierno})
    filas.append({'tipo': 'dato', 'label': '24 MESES', 'celdas': fila_24})
    filas.append({'tipo': 'dato', 'label': 'POR DÍA', 'celdas': fila_dia})
    filas.append({'tipo': 'vacio', 'label': '', 'celdas': [None] * n})

    tot_honorarios = _sumar_celdas(
        [tot_ventas, fila_gestion, fila_fondo, fila_cochera, fila_tasacion,
         fila_dif_inv, fila_invierno, fila_24, fila_dia],
        n,
    )
    filas.append({'tipo': 'total', 'label': 'TOTAL:', 'celdas': tot_honorarios})

    celdas_diferencia = [None] * n
    for i, col in enumerate(columnas):
        if col.get('vid') and not col.get('externo'):
            celdas_diferencia[i] = diferencias.get(col['vid'], _d(0))
    filas.append({
        'tipo': 'diferencia',
        'label': 'Diferencia Sueldo',
        'celdas': celdas_diferencia,
    })

    celdas_basico = [None] * n
    for i, col in enumerate(columnas):
        if col.get('vid') and not col.get('externo'):
            celdas_basico[i] = basicos.get(col['vid'], _d(0))
    filas.append({
        'tipo': 'basico',
        'label': 'Basico',
        'celdas': celdas_basico,
    })

    por_resto = {}
    for v in vendedores:
        d = desglose.get(v.id) or _desglose_vacio()
        resto = _d(d['honorarios']) + _d(d['otros'])
        if resto != 0:
            por_resto[v.id] = resto
    fila_comis = _celdas(n, por_id=por_resto, columnas=columnas)
    filas.append({'tipo': 'dato', 'label': 'Comisiones encargados.', 'celdas': fila_comis})

    celdas_otra = [None] * n
    for i, col in enumerate(columnas):
        vid = col.get('vid')
        if not vid or col.get('externo'):
            continue
        grupo = grupos.get(vid, [col.get('vendedor')])
        ids = [p.id for p in grupo if p]
        monto_otra = _monto_desglose_ids(desglose_otra, ids)
        if monto_otra != 0:
            celdas_otra[i] = monto_otra
    filas.append({
        'tipo': 'dato-nosuma',
        'label': label_comisiones_otra,
        'celdas': celdas_otra,
    })

    # Con el tilde: cobra comisiones o básico+diferencia, el mayor (nunca los dos).
    # Las comisiones de la otra sucursal entran en la comparación, no en el total de acá
    # cuando no llega al básico: la otra oficina no le paga.
    tot_final = _sumar_celdas([tot_honorarios, celdas_basico, fila_comis], n)
    for i, col in enumerate(columnas):
        vend = col.get('vendedor')
        vid = col.get('vid')
        if not vid or not vend:
            continue
        if col.get('no_pagar'):
            tot_final[i] = _d(0)
            continue
        grupo = grupos.get(vid, [vend])
        ids = [p.id for p in grupo if p]
        hogar = _hogar_id(grupo, basicos)
        es_casa = (not col.get('externo')) and (hogar is None or hogar == vid)
        basico_piso = basicos.get(hogar if hogar else vid, _d(0))
        dif_piso = diferencias.get(hogar if hogar else vid, _d(0))
        flag = flags.get(hogar if hogar else vid, False)
        comis_col = _d(tot_honorarios[i]) + _d(fila_comis[i])
        combinadas = (
            _monto_desglose_ids(desglose, ids) + _monto_desglose_ids(desglose_otra, ids)
        ).quantize(Decimal('0.01'))
        total, basico_aplicado, comisiones_suman = pago_columna_productor(
            basico=basico_piso,
            diferencia=dif_piso,
            comisiones_columna=comis_col,
            comisiones_combinadas=combinadas,
            no_suma_si_superan=flag,
            es_casa=es_casa,
        )
        if flag or not col.get('externo'):
            tot_final[i] = total
        if flag and not basico_aplicado and es_casa and _d(basico_piso) > 0:
            col['basico_no_suma'] = True
        if not comisiones_suman and comis_col != 0:
            col['comisiones_no_suman'] = True
        if es_casa and flag and not comisiones_suman and _d(dif_piso) > 0:
            col['diferencia_en_total'] = True
        elif es_casa and not flag and _d(dif_piso) > 0:
            col['diferencia_en_total'] = True
        if not es_casa and not comisiones_suman:
            col['comisiones_no_suman'] = True
            col['sucursal_cobro'] = (
                vend.sucursal.nombre if getattr(vend, 'sucursal', None) else col.get('sucursal_nombre') or ''
            )
    filas.append({'tipo': 'total-final', 'label': 'TOTAL.:', 'celdas': tot_final})

    filas_sg = filas_sueldos(sucursal)
    lineas_sueldo = _montos_sueldos_pagados(sucursal, fecha_desde, fecha_hasta)

    guardados_total = ids_total_gral(sucursal, anio, mes)
    hay_filtro_total = bool(guardados_total)

    # Filas de Sueldos: sueldo pagado (sdo + plus) en Gastos de oficina › Sueldos.
    # Lo que comisionan los productores va aparte, en «Productores».
    productores = []
    total_prod = _d(0)
    for fsg in filas_sg:
        monto = _monto_sueldo_para_fila(fsg, lineas_sueldo)
        if hay_filtro_total:
            checked = fsg['key'] in guardados_total
        else:
            checked = monto != 0
        productores.append({
            'id': fsg['key'],
            'key': fsg['key'],
            'nombre': fsg['nombre'],
            'monto': monto,
            'checked': checked,
        })
        if checked:
            total_prod += monto

    # TOTAL GRAL = suma de la fila TOTAL.: de todas las columnas de productores (sin OFICINA).
    total_gral = sum(
        (_d(tot_final[i]) for i, col in enumerate(columnas) if col.get('vid')),
        _d(0),
    )
    return {
        'anio': anio,
        'mes': mes,
        'mes_nombre': MESES_ES[mes] if 1 <= mes <= 12 else '',
        'titulo_mes': f'{MESES_ES[mes]} DE {anio}' if 1 <= mes <= 12 else f'{anio}',
        'columnas': columnas,
        'n_cols': n + 1,
        'filas': filas,
        'productores': productores,
        'productores_total': total_prod,
        'productores_filtrados': hay_filtro_total,
        'total_gral': total_gral,
        'total_final': total_prod + total_gral,
    }


def _a_json(val):
    """Decimal → {'$d': '...'} para poder restaurarlo tal cual desde JSONField."""
    if isinstance(val, Decimal):
        return {'$d': str(val)}
    if isinstance(val, dict):
        # El objeto Vendedor no se guarda: la planilla usa vid / label.
        return {k: _a_json(v) for k, v in val.items() if k != 'vendedor'}
    if isinstance(val, (list, tuple)):
        return [_a_json(v) for v in val]
    if isinstance(val, date):
        return val.isoformat()
    return val


def _desde_json(val):
    if isinstance(val, dict):
        if set(val.keys()) == {'$d'}:
            return Decimal(val['$d'])
        return {k: _desde_json(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_desde_json(v) for v in val]
    return val


def cierre_liquidacion_productores(sucursal, anio, mes):
    if not sucursal:
        return None
    return (
        LiquidacionProductoresCierre.objects.filter(sucursal=sucursal, anio=anio, mes=mes)
        .select_related('usuario_cierre')
        .first()
    )


def cuadro_desde_cierre(cierre):
    return _desde_json(cierre.cuadro or {})


def _desglose_fila_liquidacion_vendedor(fila):
    """
    Parte el liquidado del mes en comisiones vs básico.
    Así el cierre de oficina no mete el sueldo básico en «COMISIONES VENDEDORES»
    (ej. Funes $100.000 en noviembre = solo básico, sin comisión de ese mes).
    """
    total = _d(fila.get('total'))
    basico = _d(fila.get('basico_en_total'))
    if basico < 0:
        basico = _d(0)
    if basico > total:
        basico = total
    comisiones = (total - basico).quantize(Decimal('0.01'))
    if comisiones < 0:
        comisiones = _d(0)
    return {
        'comisiones': comisiones,
        'basico': basico,
        'total': total.quantize(Decimal('0.01')),
    }


def desglose_totales_vendedores_desde_cierre(cierre):
    """
    {comisiones: {vid: $}, basicos: {vid: $}} para el resumen de cierre.

    Regla de negocio:
    - Si el productor tiene comisiones del mes → en COMISIONES va el total a cobrar
      (comisiones + básico aplicado). Ej. Carla 1.904.288,87.
    - Si solo tiene básico (sin comisión) → el básico va a SUELDOS.
      Ej. Funes 100.000 en noviembre.

    Formato viejo del JSON (vid → monto) se trata todo como comisiones
    para no alterar meses ya cerrados.
    """
    comisiones = {}
    basicos = {}
    for vid_raw, val in (cierre.totales_vendedores or {}).items():
        try:
            vid = int(vid_raw)
        except (TypeError, ValueError):
            continue
        if isinstance(val, dict):
            c = _d(val.get('comisiones'))
            b = _d(val.get('basico') if val.get('basico') is not None else val.get('basico_en_total'))
            t = _d(val.get('total'))
            if c == 0 and b == 0 and t != 0:
                comisiones[vid] = t
                continue
            if c != 0:
                # Mostrar lo a cobrar completo, no solo la parte de comisiones.
                comisiones[vid] = t if t != 0 else c
            elif b != 0:
                basicos[vid] = b
        else:
            monto = _d(val)
            if monto != 0:
                comisiones[vid] = monto
    return {'comisiones': comisiones, 'basicos': basicos}


def totales_vendedores_desde_cierre(cierre):
    """Compat: vid → total liquidado (comisiones + básico)."""
    d = desglose_totales_vendedores_desde_cierre(cierre)
    out = {}
    for vid in set(d['comisiones']) | set(d['basicos']):
        out[vid] = (
            d['comisiones'].get(vid, _d(0)) + d['basicos'].get(vid, _d(0))
        ).quantize(Decimal('0.01'))
    return out


@transaction.atomic
def cerrar_liquidacion_productores(sucursal, anio, mes, usuario=None):
    """Guarda la foto del mes. Si ya estaba cerrada, la deja como está."""
    existente = cierre_liquidacion_productores(sucursal, anio, mes)
    if existente:
        return existente, False
    cuadro = construir_cuadro_honorarios(sucursal, anio, mes)
    liq = construir_liquidacion_productores(sucursal, anio, mes)
    totales = {}
    for fila in liq.get('filas') or ():
        v = fila.get('vendedor')
        if not v:
            continue
        parts = _desglose_fila_liquidacion_vendedor(fila)
        if parts['total'] == 0:
            continue
        totales[str(v.id)] = {
            'comisiones': str(parts['comisiones']),
            'basico': str(parts['basico']),
            'total': str(parts['total']),
        }
    cierre = LiquidacionProductoresCierre.objects.create(
        sucursal=sucursal,
        anio=anio,
        mes=mes,
        cuadro=_a_json(cuadro),
        totales_vendedores=totales,
        usuario_cierre=usuario if getattr(usuario, 'pk', None) else None,
    )
    return cierre, True


def reabrir_liquidacion_productores(sucursal, anio, mes):
    borrados, _ = LiquidacionProductoresCierre.objects.filter(
        sucursal=sucursal, anio=anio, mes=mes
    ).delete()
    return borrados > 0
