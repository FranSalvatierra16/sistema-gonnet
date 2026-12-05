"""Listado de liquidaciones pagadas (fecha de pago, forma de pago, n° de caja)."""
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db.models import Prefetch, Q
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from inmobiliaria.busqueda_persona import q_busqueda_persona
from inmobiliaria.busqueda_propiedad import q_busqueda_propiedad
from inmobiliaria.models import LiquidacionPropietario, Propiedad
from inmobiliaria.models.liquidacion import PagoLiquidacion


def _parse_fecha(valor):
    try:
        return datetime.strptime(str(valor or '')[:10], '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def _decimal(valor):
    try:
        return Decimal(str(valor or 0))
    except Exception:
        return Decimal('0')


def _etiqueta_propiedad(prop):
    if not prop:
        return '—'
    dir_txt = (prop.direccion or '').strip()
    piso = (prop.piso or '').strip()
    depto = (prop.departamento or '').strip()
    partes = []
    if dir_txt:
        partes.append(dir_txt)
    if piso or depto:
        partes.append(' '.join(x for x in (piso, depto) if x))
    label = ' '.join(partes) if partes else f'#{prop.id}'
    return f'{label} (#{prop.id})' if dir_txt else label


def _a_date(valor):
    if not valor:
        return None
    if hasattr(valor, 'date') and callable(valor.date):
        try:
            return timezone.localtime(valor).date() if timezone.is_aware(valor) else valor.date()
        except Exception:
            return valor.date()
    if isinstance(valor, date):
        return valor
    return None


def _movimiento_pago(liq):
    """Egreso de caja del pago: FK directo o último PagoLiquidacion con movimiento."""
    mov = getattr(liq, 'movimiento_caja', None)
    if mov and not getattr(mov, 'fecha_eliminacion', None):
        return mov
    pagos = list(getattr(liq, 'pagos', None).all()) if hasattr(liq, 'pagos') else []
    for pago in reversed(pagos):
        mov = getattr(pago, 'movimiento_caja', None)
        if mov and not getattr(mov, 'fecha_eliminacion', None):
            return mov
    return None


def _fecha_pago(liq, mov):
    if mov:
        ft = getattr(mov, 'fecha_transferencia', None)
        if ft:
            return _a_date(ft) or ft
        fd = _a_date(getattr(mov, 'fecha', None))
        if fd:
            return fd
    pagos = list(getattr(liq, 'pagos', None).all()) if hasattr(liq, 'pagos') else []
    if pagos:
        return _a_date(pagos[-1].fecha)
    return _a_date(getattr(liq, 'fecha_procesamiento', None))


def _nro_caja(mov):
    if not mov:
        return None
    caja = getattr(mov, 'caja', None)
    if caja is not None:
        return getattr(caja, 'numero', None) or getattr(mov, 'caja_id', None)
    return getattr(mov, 'caja_id', None)


def _forma_pago(mov):
    if not mov:
        return '—'
    from inmobiliaria.views import _formas_de_pago_desde_movimiento_caja

    texto = (_formas_de_pago_desde_movimiento_caja(mov) or '').strip()
    return texto or '—'


@login_required
def liquidaciones_pagadas(request):
    """
    Liquidaciones en estado pagada.
    Filtros: n° liquidación, apellido propietario, propiedad.
    Columnas: fecha de pago, forma de pago, n° de caja.
    """
    sucursal = getattr(request.user, 'sucursal', None)
    if not sucursal:
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden('Tu usuario no tiene sucursal asignada.')

    hoy = timezone.localdate()
    raw_desde = (request.GET.get('fecha_desde') or '').strip()
    raw_hasta = (request.GET.get('fecha_hasta') or '').strip()
    if not raw_desde and not raw_hasta and not any(
        (request.GET.get(k) or '').strip() for k in ('nro', 'apellido', 'propiedad', 'q')
    ):
        raw_desde = hoy.replace(day=1).isoformat()
        raw_hasta = date(hoy.year, hoy.month, monthrange(hoy.year, hoy.month)[1]).isoformat()

    fecha_desde = _parse_fecha(raw_desde)
    fecha_hasta = _parse_fecha(raw_hasta)
    if fecha_desde and fecha_hasta and fecha_hasta < fecha_desde:
        fecha_desde, fecha_hasta = fecha_hasta, fecha_desde
        raw_desde, raw_hasta = fecha_desde.isoformat(), fecha_hasta.isoformat()

    nro = (request.GET.get('nro') or '').strip()
    apellido = (request.GET.get('apellido') or '').strip()
    propiedad_q = (request.GET.get('propiedad') or '').strip()
    q = (request.GET.get('q') or '').strip()  # búsqueda libre opcional

    qs = (
        LiquidacionPropietario.objects.filter(
            sucursal=sucursal,
            estado='pagada',
        )
        .select_related(
            'propietario',
            'propiedad',
            'movimiento_caja',
            'movimiento_caja__caja',
        )
        .prefetch_related(
            Prefetch(
                'pagos',
                queryset=PagoLiquidacion.objects.select_related(
                    'movimiento_caja',
                    'movimiento_caja__caja',
                )
                .prefetch_related('movimiento_caja__transferencias')
                .order_by('fecha', 'id'),
            ),
            'movimiento_caja__transferencias',
        )
        .order_by('-fecha_procesamiento', '-id')
    )

    if nro:
        digitos = ''.join(c for c in nro if c.isdigit())
        if digitos:
            qs = qs.filter(Q(id=int(digitos)) | Q(movimiento_caja_id=int(digitos)))

    if apellido:
        qs = qs.filter(
            Q(propietario__apellido__icontains=apellido)
            | Q(propietario__nombre__icontains=apellido)
            | q_busqueda_persona(apellido, prefix='propietario__', incluir_id=False)
        )

    if propiedad_q:
        ids_prop = Propiedad.objects.filter(
            sucursal=sucursal,
        ).filter(q_busqueda_propiedad(propiedad_q)).values('id')
        q_prop = Q(propiedad_id__in=ids_prop) | Q(propiedad__direccion__icontains=propiedad_q)
        if propiedad_q.isdigit():
            q_prop |= Q(propiedad_id=int(propiedad_q))
        qs = qs.filter(q_prop)

    if q:
        ids_prop = Propiedad.objects.filter(q_busqueda_propiedad(q)).values('id')
        q_filtro = (
            Q(propiedad_id__in=ids_prop)
            | q_busqueda_persona(q, incluir_id=False, prefix='propietario__')
            | Q(propiedad__direccion__icontains=q)
        )
        if q.isdigit():
            q_filtro |= Q(id=int(q))
        qs = qs.filter(q_filtro)

    # Prefiltro por fecha de procesamiento / movimiento (aprox.); el corte fino va en Python.
    if fecha_desde:
        qs = qs.filter(
            Q(fecha_procesamiento__date__gte=fecha_desde)
            | Q(fecha_procesamiento__isnull=True, fecha_creacion__date__gte=fecha_desde)
            | Q(movimiento_caja__fecha__date__gte=fecha_desde)
            | Q(pagos__fecha__date__gte=fecha_desde)
        ).distinct()
    if fecha_hasta:
        qs = qs.filter(
            Q(fecha_procesamiento__date__lte=fecha_hasta)
            | Q(fecha_procesamiento__isnull=True, fecha_creacion__date__lte=fecha_hasta)
            | Q(movimiento_caja__fecha__date__lte=fecha_hasta)
            | Q(pagos__fecha__date__lte=fecha_hasta)
        ).distinct()

    candidatos = list(qs[:2500])
    filas = []
    for liq in candidatos:
        mov = _movimiento_pago(liq)
        fecha_pago = _fecha_pago(liq, mov)
        if fecha_desde and fecha_pago and fecha_pago < fecha_desde:
            continue
        if fecha_hasta and fecha_pago and fecha_hasta < fecha_pago:
            continue
        if (fecha_desde or fecha_hasta) and not fecha_pago:
            # Sin fecha de pago conocida: no mostrar si hay filtro de fechas.
            continue

        propietario = liq.propietario
        nombre_propietario = (
            f'{propietario.apellido}, {propietario.nombre}'.strip(', ')
            if propietario
            else '—'
        )
        moneda = (liq.moneda or 'ARS').upper()
        nro_caja = _nro_caja(mov)
        filas.append({
            'liquidacion_id': liq.id,
            'n_liq': f'#{liq.id}',
            'propietario': nombre_propietario,
            'propiedad_label': _etiqueta_propiedad(liq.propiedad),
            'fecha_pago': fecha_pago,
            'forma_pago': _forma_pago(mov),
            'nro_caja': nro_caja,
            'moneda': moneda,
            'monto': _decimal(liq.monto_a_pagar),
            'url_detalle': reverse('inmobiliaria:detalle_liquidacion', args=[liq.id]),
            'url_caja': (
                reverse('inmobiliaria:detalle_caja', kwargs={'numero': nro_caja})
                if nro_caja
                else None
            ),
            '_sort': (fecha_pago or date.min, liq.id),
        })

    filas.sort(key=lambda f: f['_sort'], reverse=True)
    for f in filas:
        f.pop('_sort', None)

    paginator = Paginator(filas, 50)
    page_num = request.GET.get('page', 1)
    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages or 1)

    totales = {}
    for f in filas:
        t = totales.setdefault(f['moneda'], {'cantidad': 0, 'monto': Decimal('0')})
        t['cantidad'] += 1
        t['monto'] += f['monto']

    query_params = request.GET.copy()
    query_params.pop('page', None)

    return render(
        request,
        'inmobiliaria/liquidaciones/pagadas.html',
        {
            'filas': page_obj.object_list,
            'page_obj': page_obj,
            'total': paginator.count,
            'totales': sorted(totales.items()),
            'fecha_desde': raw_desde,
            'fecha_hasta': raw_hasta,
            'nro': nro,
            'apellido': apellido,
            'propiedad': propiedad_q,
            'q': q,
            'query_string': query_params.urlencode(),
        },
    )
