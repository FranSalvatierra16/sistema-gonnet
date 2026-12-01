"""Pantallas de administración: resumen y listado de operaciones."""
from collections import defaultdict
from datetime import datetime

from django.contrib.auth.decorators import login_required
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Q
from django.http import HttpResponseForbidden
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from inmobiliaria.models import ContratoAlquiler, Reserva

ETIQUETAS_TIPO = {
    'dia': 'Por día',
    'estudiante': 'Estudiante',
    'invierno': 'Invierno (9 meses)',
    '24': '24 meses',
    '6': '6 meses',
    'otro': 'Otro contrato',
}

CONTEO_ORDEN = ('dia', 'estudiante', 'invierno', '24', '6', 'otro')


def _puede_administracion_operaciones(user):
    nivel = getattr(user, 'nivel', None)
    return bool(getattr(user, 'is_superuser', False) or (nivel is not None and nivel >= 4))


def _parse_fecha(s):
    if not s:
        return None
    try:
        return datetime.strptime(s.strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


def _categoria_reserva(reserva):
    """Tipo operativo de una reserva (siempre alquiler por día o estudiante; no contrato 9/24 meses)."""
    prop = reserva.propiedad
    if prop and getattr(prop, 'tipo_cliente', None) == 'ESTUDIANTE':
        return 'estudiante'
    return 'dia'


def _categoria_contrato(contrato):
    """
    Misma regla que carátulas y liquidaciones: invierno/estudiante, 6 meses, o alquiler largo
    (menú 24 meses aunque el plan sea 30, 36, etc.).
    """
    if hasattr(contrato, 'categoria_tipo_operacion'):
        return contrato.categoria_tipo_operacion()
    meses = int(contrato.duracion_meses or 0)
    if meses == 9:
        return 'invierno'
    if meses == 6:
        return '6'
    if meses >= 9:
        return '24'
    return 'otro'


def _etiqueta_tipo_contrato(contrato, categoria):
    if hasattr(contrato, 'etiqueta_tipo_operacion_caratula'):
        return contrato.etiqueta_tipo_operacion_caratula()
    return ETIQUETAS_TIPO.get(categoria, categoria)


def _coincide_tipo_filtro(categoria, tipo_filtro):
    if not tipo_filtro:
        return True
    if tipo_filtro == '24meses':
        return categoria == '24'
    if tipo_filtro == '6meses':
        return categoria == '6'
    return categoria == tipo_filtro


def _nombre_persona(persona):
    if not persona:
        return '—'
    ap = (getattr(persona, 'apellido', None) or '').strip()
    nom = (getattr(persona, 'nombre', None) or '').strip()
    if ap and nom:
        return f'{ap}, {nom}'
    return ap or nom or '—'


def _etiqueta_propiedad(prop):
    if not prop:
        return '—'
    dir_ = (getattr(prop, 'direccion', None) or '').strip() or '—'
    piso = (getattr(prop, 'piso', None) or '').strip()
    depto = (getattr(prop, 'departamento', None) or '').strip()
    partes = []
    if piso:
        partes.append(f'Piso {piso}')
    if depto:
        partes.append(f'Dpto {depto}')
    if partes:
        return f'{dir_} — {" · ".join(partes)}'
    return dir_


def _estado_display_reserva(reserva):
    """Estado visible en listados (solo lectura; sync al cobrar o en comando de reparación)."""
    from decimal import Decimal

    from inmobiliaria.caja_devolucion_deposito import etiqueta_estado_reserva

    return etiqueta_estado_reserva(reserva, Decimal(str(reserva.senia or 0)))


@login_required
def administracion_listado_operaciones(request):
    """
    Listado de todas las operaciones de la sucursal con filtro por fechas y tipo.
    El rango Desde/Hasta filtra por Fecha op. (día del cobro), igual que Carátulas;
    no por la estadía de entrada/salida.
    """
    if not _puede_administracion_operaciones(request.user):
        return HttpResponseForbidden()

    sucursal = getattr(request.user, 'sucursal', None)
    tipo_filtro = (request.GET.get('tipo') or '').strip()
    q = (request.GET.get('q') or '').strip()
    periodo_completo = request.GET.get('todo') == '1'

    today = timezone.localdate()
    raw_desde = (request.GET.get('fecha_desde') or '').strip()
    raw_hasta = (request.GET.get('fecha_hasta') or '').strip()

    if periodo_completo:
        fecha_desde_s = raw_desde
        fecha_hasta_s = raw_hasta
    elif not raw_desde and not raw_hasta:
        fecha_desde_s = today.replace(day=1).isoformat()
        fecha_hasta_s = today.isoformat()
    else:
        fecha_desde_s = raw_desde
        fecha_hasta_s = raw_hasta

    dr_desde = _parse_fecha(fecha_desde_s)
    dr_hasta = _parse_fecha(fecha_hasta_s)
    if dr_desde and dr_hasta and dr_hasta < dr_desde:
        dr_desde, dr_hasta = dr_hasta, dr_desde
        fecha_desde_s, fecha_hasta_s = dr_desde.isoformat(), dr_hasta.isoformat()

    contexto_vacio = {
        'q': q,
        'tipo_filtro': tipo_filtro,
        'fecha_desde': fecha_desde_s if not periodo_completo else '',
        'fecha_hasta': fecha_hasta_s if not periodo_completo else '',
        'periodo_completo': periodo_completo,
        'modo_imprimir': request.GET.get('imprimir') == '1',
        'operaciones': Paginator([], 50).page(1),
        'total_operaciones': 0,
        'conteos_tipo': [],
        'conteos_tipo_dict': {},
        'error': None,
    }

    if not sucursal:
        contexto_vacio['error'] = 'Tu usuario no tiene sucursal asignada.'
        return render(request, 'inmobiliaria/administracion/listado_operaciones.html', contexto_vacio)

    from inmobiliaria.caja_devolucion_deposito import (
        queryset_contratos_con_operacion,
        queryset_reservas_con_operacion,
    )
    from inmobiliaria.models import MovimientoCaja, Recibo
    from inmobiliaria.models.caja import TipoMovimientoCajaEnum
    from inmobiliaria.views_caratulas import (
        _aware_day_end_exclusive,
        _aware_day_start,
        _fecha_operacion_reserva,
        _fecha_operacion_contrato,
        _instante_operacion_contrato,
        _instante_operacion_reserva,
        _mapa_primer_cobro_contratos,
        _mapa_primer_cobro_reservas,
    )

    reservas_qs = queryset_reservas_con_operacion(
        Reserva.objects.filter(sucursal=sucursal, eliminada=False)
        .exclude(estado='cancelada')
        .select_related('propiedad', 'propiedad__propietario', 'cliente', 'vendedor')
        .order_by('-fecha_creacion', '-id')
    )
    contratos_qs = queryset_contratos_con_operacion(
        ContratoAlquiler.objects.filter(sucursal=sucursal)
        .exclude(estado='rescindido')
        .select_related('propiedad', 'propiedad__propietario', 'inquilino', 'vendedor')
        .order_by('-fecha_creacion', '-id')
    )

    if not periodo_completo and (dr_desde or dr_hasta):
        # Misma regla que Carátulas: Fecha op. = día del cobro (o alta si no hay cobro).
        ids_cobro = set()
        qs_mov = MovimientoCaja.objects.filter(
            tipo=TipoMovimientoCajaEnum.INGRESO,
            fecha_eliminacion__isnull=True,
            sucursal=sucursal,
        ).filter(
            Q(concepto__icontains='Operación') | Q(concepto__icontains='Operacion')
        )
        if dr_desde:
            qs_mov = qs_mov.filter(fecha__gte=_aware_day_start(dr_desde))
        if dr_hasta:
            qs_mov = qs_mov.filter(fecha__lt=_aware_day_end_exclusive(dr_hasta))
        import re as _re_filtro_op
        for concepto in qs_mov.values_list('concepto', flat=True).iterator(chunk_size=500):
            m = _re_filtro_op.search(
                r'Operaci[oó]n\s*#?\s*(\d+)', concepto or '', _re_filtro_op.I
            )
            if m:
                ids_cobro.add(int(m.group(1)))

        qs_rec = Recibo.objects.filter(
            reserva_id__isnull=False,
            movimiento_caja__isnull=False,
            movimiento_caja__fecha_eliminacion__isnull=True,
            movimiento_caja__sucursal=sucursal,
        )
        if dr_desde:
            qs_rec = qs_rec.filter(movimiento_caja__fecha__gte=_aware_day_start(dr_desde))
        if dr_hasta:
            qs_rec = qs_rec.filter(
                movimiento_caja__fecha__lt=_aware_day_end_exclusive(dr_hasta)
            )
        ids_cobro.update(int(x) for x in qs_rec.values_list('reserva_id', flat=True) if x)

        q_fecha = Q(pk__in=ids_cobro) if ids_cobro else Q(pk__in=[])
        if dr_desde and dr_hasta:
            q_fecha |= Q(
                fecha_creacion__gte=_aware_day_start(dr_desde),
                fecha_creacion__lt=_aware_day_end_exclusive(dr_hasta),
            )
            # Ampliar contratos: fecha_operacion o creación; se afina por cobro abajo.
            contratos_qs = contratos_qs.filter(
                Q(fecha_operacion__gte=dr_desde, fecha_operacion__lte=dr_hasta)
                | Q(
                    fecha_creacion__gte=_aware_day_start(dr_desde),
                    fecha_creacion__lt=_aware_day_end_exclusive(dr_hasta),
                )
            )
        elif dr_desde:
            q_fecha |= Q(fecha_creacion__gte=_aware_day_start(dr_desde))
            contratos_qs = contratos_qs.filter(
                Q(fecha_operacion__gte=dr_desde)
                | Q(fecha_creacion__gte=_aware_day_start(dr_desde))
            )
        elif dr_hasta:
            q_fecha |= Q(fecha_creacion__lt=_aware_day_end_exclusive(dr_hasta))
            contratos_qs = contratos_qs.filter(
                Q(fecha_operacion__lte=dr_hasta)
                | Q(fecha_creacion__lt=_aware_day_end_exclusive(dr_hasta))
            )
        reservas_qs = reservas_qs.filter(q_fecha)

    if q:
        q_res = (
            Q(propiedad__direccion__icontains=q)
            | Q(propiedad__ubicacion__icontains=q)
            | Q(propiedad__titulo__icontains=q)
            | Q(cliente__nombre__icontains=q)
            | Q(cliente__apellido__icontains=q)
            | Q(vendedor__nombre__icontains=q)
            | Q(vendedor__apellido__icontains=q)
        )
        q_ctr = (
            Q(propiedad__direccion__icontains=q)
            | Q(propiedad__ubicacion__icontains=q)
            | Q(propiedad__titulo__icontains=q)
            | Q(inquilino__nombre__icontains=q)
            | Q(inquilino__apellido__icontains=q)
            | Q(vendedor__nombre__icontains=q)
            | Q(vendedor__apellido__icontains=q)
        )
        if q.isdigit():
            try:
                num = int(q)
                q_res |= Q(id=num) | Q(propiedad_id=num)
                q_ctr |= Q(id=num) | Q(propiedad_id=num)
            except (TypeError, ValueError):
                pass
        reservas_qs = reservas_qs.filter(q_res)
        contratos_qs = contratos_qs.filter(q_ctr)

    reservas_list = list(reservas_qs)
    cobros_por_reserva = _mapa_primer_cobro_reservas(
        [r.id for r in reservas_list], sucursal=sucursal
    )
    for r in reservas_list:
        r._fecha_primer_cobro = cobros_por_reserva.get(int(r.id))

    contratos_list = list(contratos_qs)
    cobros_por_contrato = _mapa_primer_cobro_contratos(
        [c.id for c in contratos_list], sucursal=sucursal
    )
    for c in contratos_list:
        c._fecha_primer_cobro = cobros_por_contrato.get(int(c.id))

    # Quedarse solo con las cuya Fecha op. real cae en el rango (igual que Carátulas).
    if not periodo_completo and (dr_desde or dr_hasta):
        filtradas = []
        for r in reservas_list:
            fop = _fecha_operacion_reserva(r, r._fecha_primer_cobro)
            if not fop:
                continue
            if dr_desde and fop < dr_desde:
                continue
            if dr_hasta and fop > dr_hasta:
                continue
            filtradas.append(r)
        reservas_list = filtradas

        filtradas_c = []
        for c in contratos_list:
            fop = _fecha_operacion_contrato(c, c._fecha_primer_cobro)
            if not fop:
                continue
            if dr_desde and fop < dr_desde:
                continue
            if dr_hasta and fop > dr_hasta:
                continue
            filtradas_c.append(c)
        contratos_list = filtradas_c

    filas = []
    conteos = defaultdict(int)

    for reserva in reservas_list:
        cat = _categoria_reserva(reserva)
        conteos[cat] += 1
        if not _coincide_tipo_filtro(cat, tipo_filtro):
            continue
        prop = reserva.propiedad
        instante = _instante_operacion_reserva(reserva, reserva._fecha_primer_cobro)
        filas.append({
            'kind': 'reserva',
            'pk': reserva.id,
            'numero': reserva.id,
            'tipo': ETIQUETAS_TIPO.get(cat, cat),
            'tipo_key': cat,
            'fecha_registro': instante,
            'fecha_inicio': reserva.fecha_inicio,
            'fecha_fin': reserva.fecha_fin,
            'cliente': _nombre_persona(reserva.cliente),
            'propiedad': _etiqueta_propiedad(prop),
            'propiedad_id': prop.id if prop else None,
            'vendedor': _nombre_persona(reserva.vendedor),
            'estado': _estado_display_reserva(reserva),
            'url_detalle': reverse('inmobiliaria:caratula_reserva', args=[reserva.id]),
            'sort': instante,
        })

    for contrato in contratos_list:
        cat = _categoria_contrato(contrato)
        conteos[cat] += 1
        if not _coincide_tipo_filtro(cat, tipo_filtro):
            continue
        prop = contrato.propiedad
        instante = _instante_operacion_contrato(
            contrato, getattr(contrato, '_fecha_primer_cobro', None)
        )
        filas.append({
            'kind': 'contrato',
            'pk': contrato.id,
            'numero': contrato.id,
            'tipo': _etiqueta_tipo_contrato(contrato, cat),
            'tipo_key': cat,
            'fecha_registro': instante,
            'fecha_inicio': contrato.fecha_inicio,
            'fecha_fin': contrato.fecha_fin,
            'cliente': _nombre_persona(contrato.inquilino),
            'propiedad': _etiqueta_propiedad(prop),
            'propiedad_id': prop.id if prop else None,
            'vendedor': _nombre_persona(contrato.vendedor),
            'estado': contrato.get_estado_display() if hasattr(contrato, 'get_estado_display') else contrato.estado,
            'url_detalle': reverse('inmobiliaria:caratula_contrato', args=[contrato.id]),
            'sort': instante,
        })

    total_sin_filtro_tipo = sum(conteos.values())
    total_filtrado = len(filas)
    filas.sort(key=lambda x: x['sort'] or x['fecha_registro'], reverse=True)

    conteos_tipo = [
        {
            'key': key,
            'label': ETIQUETAS_TIPO.get(key, key),
            'cantidad': conteos.get(key, 0),
        }
        for key in CONTEO_ORDEN
        if conteos.get(key, 0) > 0
    ]

    # imprimir=1: todas las filas del filtro (sin paginar) para el listado completo.
    modo_imprimir = request.GET.get('imprimir') == '1'
    per_page = max(len(filas), 1) if modo_imprimir else 50
    paginator = Paginator(filas, per_page)
    page_num = request.GET.get('page', 1)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages or 1)

    return render(
        request,
        'inmobiliaria/administracion/listado_operaciones.html',
        {
            'q': q,
            'tipo_filtro': tipo_filtro,
            'fecha_desde': fecha_desde_s if not periodo_completo else '',
            'fecha_hasta': fecha_hasta_s if not periodo_completo else '',
            'periodo_completo': periodo_completo,
            'modo_imprimir': modo_imprimir,
            'operaciones': page_obj,
            'total_operaciones': total_filtrado if tipo_filtro else total_sin_filtro_tipo,
            'total_periodo': total_sin_filtro_tipo,
            'conteos_tipo': conteos_tipo,
            'conteos_tipo_dict': dict(conteos),
            'error': None,
        },
    )
