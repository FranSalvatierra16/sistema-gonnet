"""
Consulta de carátulas: listado y detalle de operaciones (reservas por día, invierno, 24 meses).
"""
import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from inmobiliaria.models import (
    ComisionVendedor,
    ContratoAlquiler,
    CuotaMensual,
    LiquidacionPropietario,
    MovimientoCaja,
    ObservacionCobroInquilino,
    Recibo,
    Reserva,
)
from inmobiliaria.models.caja import TipoMovimientoCajaEnum

logger = logging.getLogger(__name__)


def _aware_day_start(d):
    """Inicio del día (aware) para filtrar DateTimeField sin usar __date (usa índice)."""
    naive = datetime.combine(d, datetime.min.time())
    if timezone.is_naive(naive):
        return timezone.make_aware(naive)
    return naive


def _aware_day_end_exclusive(d):
    """Inicio del día siguiente (aware), límite exclusivo del filtro."""
    return _aware_day_start(d + timedelta(days=1))


def _operacion_en_periodo_asegurado(propiedad, fecha_inicio, fecha_fin):
    """True si el rango de la operación se solapa con una Disponibilidad marcada asegurado."""
    if not propiedad or not fecha_inicio:
        return False
    from inmobiliaria.models import Disponibilidad

    fi = fecha_inicio
    ff = fecha_fin or fecha_inicio
    if hasattr(fi, 'date') and callable(fi.date):
        fi = fi.date()
    if hasattr(ff, 'date') and callable(ff.date):
        ff = ff.date()
    prop_id = getattr(propiedad, 'pk', None) or getattr(propiedad, 'id', None) or propiedad
    return Disponibilidad.objects.filter(
        propiedad_id=prop_id,
        asegurado=True,
        fecha_inicio__lte=ff,
        fecha_fin__gte=fi,
    ).exists()


def _propiedad_tiene_precio_toma(propiedad):
    """True si la propiedad tiene precio de toma (paquete o diario) cargado."""
    if not propiedad:
        return False
    from django.db.models import Q
    from inmobiliaria.models import Precio

    prop_id = getattr(propiedad, 'pk', None) or getattr(propiedad, 'id', None) or propiedad
    return Precio.objects.filter(propiedad_id=prop_id).filter(
        Q(precio_toma__gt=0) | Q(precio_dia_toma__gt=0)
    ).exists()


def _marca_depto_caratula(propiedad, fecha_inicio, fecha_fin):
    """
    Letra en carátula:
    - T = Tomado (asegurado en el período)
    - A = Autorizado (tiene precio de toma)
    - '' = oficina / resto
    """
    if _operacion_en_periodo_asegurado(propiedad, fecha_inicio, fecha_fin):
        return 'T'
    if _propiedad_tiene_precio_toma(propiedad):
        return 'A'
    return ''


# Evita cargar miles de filas en memoria al listar carátulas sin filtro de texto.
LISTA_CARATULAS_MAX_FILAS = 2000

CARATULA_CARPETA_DEFAULT_KEY = 'caratulas_carpeta_default'
CARATULA_CARPETA_OVERRIDES_KEY = 'caratulas_carpeta_overrides'
CARATULA_COMISIONES_OVERRIDES_KEY = 'caratulas_comisiones_overrides'
CARATULA_MONTOS_CONTRATO_OVERRIDES_KEY = 'caratulas_montos_contrato_overrides'

_CONCEPTO_HONORARIOS_LABELS = {
    '1': 'Alquiler (1er mes)',
    '10': 'Depósito en garantía',
    '15': 'Gastos adicionales',
    '25': 'Honorarios',
    '26': 'Sellados',
    '85': 'Participación locador',
    '1000': 'Alquiler mensual',
    '29': 'Adelanto',
}

LISTA_CARATULAS_QUERY_KEYS = (
    'q',
    'propiedad_id',
    'operacion',
    'fecha_desde',
    'fecha_hasta',
    'tipo',
    'liquidacion',
    'estado_caratula',
    'todo',
    'page',
    'obs',
)


def _params_lista_caratulas_desde_get(get, extra=None):
    """Parámetros GET del listado de carátulas (filtros + paginación)."""
    params = {}
    for key in LISTA_CARATULAS_QUERY_KEYS:
        val = get.get(key, '')
        if isinstance(val, str):
            val = val.strip()
        if val:
            params[key] = val
    if extra:
        for key, val in extra.items():
            if val not in (None, ''):
                params[key] = val
    return params


def _query_string_lista_caratulas(
    q='',
    operacion='',
    fecha_desde='',
    fecha_hasta='',
    tipo_filtro='',
    liquidacion_filtro='',
    estado_caratula_filtro='',
    periodo_completo=False,
    page=None,
    propiedad_id='',
):
    params = {}
    q = (q or '').strip()
    operacion = (operacion or '').strip()
    tipo_filtro = (tipo_filtro or '').strip()
    liquidacion_filtro = (liquidacion_filtro or '').strip()
    estado_caratula_filtro = (estado_caratula_filtro or '').strip()
    fecha_desde = (fecha_desde or '').strip()
    fecha_hasta = (fecha_hasta or '').strip()
    propiedad_id = (propiedad_id or '').strip()
    if q:
        params['q'] = q
    if propiedad_id.isdigit():
        params['propiedad_id'] = propiedad_id
    if operacion:
        params['operacion'] = operacion
    if tipo_filtro:
        params['tipo'] = tipo_filtro
    if liquidacion_filtro:
        params['liquidacion'] = liquidacion_filtro
    if estado_caratula_filtro:
        params['estado_caratula'] = estado_caratula_filtro
    if periodo_completo:
        params['todo'] = '1'
    if fecha_desde:
        params['fecha_desde'] = fecha_desde
    if fecha_hasta:
        params['fecha_hasta'] = fecha_hasta
    if page:
        params['page'] = str(page)
    return urlencode(params)


def _url_lista_caratulas(**kwargs):
    qs = _query_string_lista_caratulas(**kwargs)
    base = reverse('inmobiliaria:lista_caratulas')
    return f'{base}?{qs}' if qs else base


def _url_lista_caratulas_desde_request(request):
    params = _params_lista_caratulas_desde_get(request.GET)
    base = reverse('inmobiliaria:lista_caratulas')
    qs = urlencode(params)
    return f'{base}?{qs}' if qs else base


def _redirect_caratula_con_filtros(view_name, pk, request, extra=None):
    url = reverse(view_name, args=[pk])
    qs = urlencode(_params_lista_caratulas_desde_get(request.GET, extra=extra))
    if qs:
        url = f'{url}?{qs}'
    return redirect(url)


def _normalizar_carpeta(raw):
    val = (raw or '').strip()
    if not val:
        return '0'
    solo_num = re.sub(r'[^0-9]', '', val)
    if not solo_num:
        return '0'
    return solo_num[:8]


def _carpeta_default_actual(request):
    return _normalizar_carpeta(request.session.get(CARATULA_CARPETA_DEFAULT_KEY, '0'))


def _set_carpeta_default(request, carpeta):
    request.session[CARATULA_CARPETA_DEFAULT_KEY] = _normalizar_carpeta(carpeta)
    request.session.modified = True


def _set_carpeta_override(request, kind, op_id, carpeta):
    key = f'{kind}:{op_id}'
    overrides = dict(request.session.get(CARATULA_CARPETA_OVERRIDES_KEY, {}))
    overrides[key] = _normalizar_carpeta(carpeta)
    request.session[CARATULA_CARPETA_OVERRIDES_KEY] = overrides
    request.session.modified = True


def _persistir_carpeta_operacion(kind, op_id, carpeta):
    val = _normalizar_carpeta(carpeta)
    if kind == 'contrato':
        ContratoAlquiler.objects.filter(pk=op_id).update(numero_carpeta=val)
    return val


def _leer_carpeta_db(kind, op_id=None, reserva=None, contrato=None):
    if kind == 'contrato':
        obj = contrato
        if obj is None and op_id:
            obj = ContratoAlquiler.objects.filter(pk=op_id).only('numero_carpeta').first()
        if obj and (getattr(obj, 'numero_carpeta', None) or '').strip():
            val = _normalizar_carpeta(obj.numero_carpeta)
            return val if val != '0' else None
    return None


def _carpeta_guardada_operacion(contrato=None, op_id=None):
    """Nº carpeta persistido en la operación (solo BD). None si no tiene asignado."""
    return _leer_carpeta_db('contrato', op_id, contrato=contrato)


def _carpeta_para_operacion(request, kind, op_id, reserva=None, contrato=None, fallback=None):
    db_val = _leer_carpeta_db(kind, op_id, reserva=reserva, contrato=contrato)
    if db_val:
        return db_val
    key = f'{kind}:{op_id}'
    overrides = dict(request.session.get(CARATULA_CARPETA_OVERRIDES_KEY, {}))
    if key in overrides:
        return _normalizar_carpeta(overrides.get(key))
    if fallback is not None:
        return _normalizar_carpeta(fallback)
    return _carpeta_default_actual(request)



def _nombre_cliente_papel(persona):
    if not persona:
        return '—'
    ap = (getattr(persona, 'apellido', None) or '').strip().upper()
    nom = (getattr(persona, 'nombre', None) or '').strip().upper()
    if ap and nom:
        return f'{ap}, {nom}'
    return (ap or nom or '—')


def _nombre_propietario_papel(propi):
    """Nombre del propietario para impresión (misma legibilidad que dirección / cliente)."""
    if not propi:
        return '—'
    ap = (propi.apellido or '').strip().upper()
    nom = (propi.nombre or '').strip().upper()
    if ap and nom:
        return f'{ap}, {nom}'
    return (ap or nom or '—')


def _nombre_productor_papel(vendedor):
    """Apellido y nombre del vendedor/productor/fichador para carátula."""
    if not vendedor:
        return '—'
    ap = (getattr(vendedor, 'apellido', None) or '').strip().upper()
    nom = (getattr(vendedor, 'nombre', None) or '').strip().upper()
    if ap and nom:
        return f'{ap}, {nom}'
    return ap or nom or '—'


def _nombres_productores_operacion(*, reserva=None, contrato=None) -> str:
    from inmobiliaria.models.comision import iter_productores_contrato, iter_productores_reserva

    if reserva:
        vends = iter_productores_reserva(reserva)
    elif contrato:
        vends = iter_productores_contrato(contrato)
    else:
        return '—'
    if not vends:
        return '—'
    return ' · '.join(_nombre_productor_papel(v) for v in vends)


def _fichador_nombre_caratula(prop, comisiones=None) -> str:
    """Nombre del fichador de la propiedad (todas las operaciones)."""
    from inmobiliaria.models.comision import ROL_COMISION_FICHAJE, vendedor_fichaje_desde_propiedad

    if comisiones:
        for c in comisiones:
            rol = (getattr(c, 'rol_comision', None) or '').strip()
            if rol in (ROL_COMISION_FICHAJE, 'fichaje'):
                vend = getattr(c, 'vendedor', None)
                if vend:
                    return _nombre_productor_papel(vend)
                nombre = (getattr(c, 'vendedor_nombre', None) or '').strip()
                if nombre:
                    return nombre.upper()
            # dicts de líneas de carátula
            if isinstance(c, dict) and c.get('rol') in (ROL_COMISION_FICHAJE, 'fichaje'):
                nombre = (c.get('vendedor_nombre') or '').strip()
                if nombre:
                    return nombre.upper()
                if c.get('vendedor_id'):
                    from inmobiliaria.models.persona import Vendedor

                    vend = Vendedor.objects.filter(pk=c['vendedor_id']).first()
                    if vend:
                        return _nombre_productor_papel(vend)

    vend = vendedor_fichaje_desde_propiedad(prop)
    if vend:
        return _nombre_productor_papel(vend)
    return '—'


def _ctx_productores_operacion(*, reserva=None, contrato=None, puede_editar=False):
    from decimal import Decimal

    from inmobiliaria.models.comision import (
        lista_productores_operacion,
        redistribuir_participaciones_iguales,
    )

    ops = lista_productores_operacion(reserva=reserva, contrato=contrato)
    if len(ops) > 1:
        total = sum(
            (Decimal(str(op.porcentaje_participacion or 0)) for op in ops),
            Decimal('0'),
        )
        # Si nunca se repartió (0/0) o quedó inconsistente, forzar partes iguales.
        if abs(total - Decimal('100')) > Decimal('0.05'):
            redistribuir_participaciones_iguales(reserva=reserva, contrato=contrato)
            ops = lista_productores_operacion(reserva=reserva, contrato=contrato)

    return {
        'productores_operacion': ops,
        'puede_editar_productores_caratula': bool(puede_editar),
    }


def _propiedad_desc_corta(prop):
    if not prop:
        return '—'
    amb = getattr(prop, 'ambientes', None)
    tin = (getattr(prop, 'tipo_inmueble', None) or 'depto').replace('_', ' ').upper()
    amb_txt = f'{amb} AMB. ' if amb else ''
    return f'{amb_txt}{tin} {(prop.direccion or "").strip()[:55]}'.strip().upper()


def _etiqueta_propiedad_lista(prop):
    """Título/nombre de la propiedad + línea secundaria (dirección / ubicación) para listados."""
    if not prop:
        return '—', ''
    tit = (getattr(prop, 'titulo', None) or '').strip()
    direc = (prop.direccion or '').strip()
    ubic = (getattr(prop, 'ubicacion', None) or '').strip()
    if tit:
        sub = ' · '.join([p for p in (direc, ubic) if p])
        return tit, sub
    if direc:
        sub = ubic if ubic and ubic.lower() != direc.lower() else ''
        return direc, sub
    return ubic or '—', ''


def _direccion_piso_depto_papel(prop, *, incluir_ficha=False):
    """Dirección + piso/depto (+ ambientes). La ficha va aparte para no confundir con la calle."""
    if not prop:
        return '—'
    linea1 = [(prop.direccion or '').strip().upper()]
    if incluir_ficha:
        fid = getattr(prop, 'id', None)
        if fid:
            linea1.append(f'({fid})')
    pi = (prop.piso or '').strip()
    dep = (prop.departamento or '').strip()
    if pi or dep:
        linea1.append(f'PISO:{pi or "—"} DPTO.:{dep or "—"}')
    texto = ' '.join(linea1)
    amb = getattr(prop, 'ambientes', None)
    if amb is not None and str(amb).strip() != '':
        texto = f'{texto}\n{amb} AMB.'
    return texto


def _ficha_nro_papel(prop):
    if not prop:
        return ''
    fid = getattr(prop, 'id', None)
    return str(fid) if fid else ''


def _movimientos_reserva_qs(reserva):
    if not reserva.propiedad_id:
        return MovimientoCaja.objects.none()
    return (
        MovimientoCaja.objects.filter(
            propiedad_id=reserva.propiedad_id,
            sucursal_id=reserva.sucursal_id,
            fecha_eliminacion__isnull=True,
        )
        .select_related('recibo')
        .order_by('fecha', 'id')
    )


def _movimientos_contrato_qs(contrato):
    if not contrato.propiedad_id:
        return MovimientoCaja.objects.none()
    return (
        MovimientoCaja.objects.filter(
            propiedad_id=contrato.propiedad_id,
            sucursal_id=contrato.sucursal_id,
        )
        .select_related('recibo')
        .order_by('fecha', 'id')
    )


def _operacion_en_concepto(concepto, operacion_id):
    if not concepto:
        return False
    return bool(
        re.search(rf'Operaci[oó]n\s*#?\s*{operacion_id}\b', concepto, re.IGNORECASE)
    )


def _movimientos_devolucion_deposito_reserva(reserva, limit=30):
    """Egresos de devolución de depósito de esta operación (aunque falte propiedad)."""
    from inmobiliaria.caja_devolucion_deposito import (
        _egreso_es_devolucion_deposito_reserva,
        concepto_devolucion_deposito_catalogo,
    )

    rid = int(reserva.id)
    qs = (
        MovimientoCaja.objects.filter(
            sucursal_id=reserva.sucursal_id,
            tipo=TipoMovimientoCajaEnum.EGRESO,
            fecha_eliminacion__isnull=True,
        )
        .select_related('recibo')
        .order_by('fecha', 'id')
    )
    patrones = (
        f'Devolución depósito operación {rid}',
        f'Devolucion deposito operacion {rid}',
        f'"devolucion_deposito_operacion_id": {rid}',
        f'"devolucion_deposito_operacion_id":{rid}',
    )
    q = Q()
    for p in patrones:
        q |= Q(concepto__icontains=p) | Q(concepto_detalle__icontains=p)
    explicitos = list(qs.filter(q)[:limit])
    if explicitos:
        return explicitos
    if not reserva.propiedad_id:
        return []
    nombre_140 = concepto_devolucion_deposito_catalogo(reserva.sucursal).get('nombre') or ''
    out = []
    for mov in qs.filter(propiedad_id=reserva.propiedad_id).order_by('-fecha', '-id')[:100]:
        if _egreso_es_devolucion_deposito_reserva(mov, reserva, nombre_140):
            out.append(mov)
            if len(out) >= limit:
                break
    return list(reversed(out))


def _concepto_indica_devolucion_deposito(concepto, concepto_detalle='', operacion_id=None):
    """True si el texto es devolución de depósito (egreso legítimo)."""
    conc = (concepto or '')
    conc_l = conc.lower()
    raw = (concepto_detalle or '')
    if 'devoluc' in conc_l and ('dep' in conc_l or 'depósito' in conc_l or 'deposito' in conc_l):
        if operacion_id is None:
            return True
        rid = int(operacion_id)
        if re.search(rf'Operaci[oó]n\s*#?\s*{rid}\b', conc, re.IGNORECASE):
            return True
        if re.search(rf'Devoluci[oó]n dep[oó]sito operaci[oó]n\s*{rid}\b', conc, re.IGNORECASE):
            return True
        if f'"devolucion_deposito_operacion_id": {rid}' in raw or f'"devolucion_deposito_operacion_id":{rid}' in raw:
            return True
        return False
    if operacion_id is not None:
        rid = int(operacion_id)
        if f'"devolucion_deposito_operacion_id": {rid}' in raw or f'"devolucion_deposito_operacion_id":{rid}' in raw:
            return True
    return False


def _reparar_movimientos_cobro_reserva_mal_tipados(reserva, movimientos):
    """
    Si un cobro de la operación (recibo / seña / alquiler) quedó tipado como EGRESO
    por error, lo corrige a INGRESO. No toca devoluciones de depósito.
    """
    rid = int(reserva.id)
    reparados = []
    for mov in movimientos or []:
        if not mov or not getattr(mov, 'id', None):
            continue
        tipo = (getattr(mov, 'tipo', None) or '').strip().upper()
        if tipo != TipoMovimientoCajaEnum.EGRESO:
            continue
        if getattr(mov, 'fecha_eliminacion', None):
            continue
        conc = getattr(mov, 'concepto', None) or ''
        detalle = getattr(mov, 'concepto_detalle', None) or ''
        if _concepto_indica_devolucion_deposito(conc, detalle, rid):
            continue
        tiene_recibo = False
        try:
            rec = getattr(mov, 'recibo', None)
            if rec is not None and int(getattr(rec, 'reserva_id', 0) or 0) == rid:
                tiene_recibo = True
        except Exception:
            tiene_recibo = False
        if not tiene_recibo and not _operacion_en_concepto(conc, rid):
            from inmobiliaria.caja_devolucion_deposito import _movimiento_vinculado_reserva
            if not _movimiento_vinculado_reserva(mov, rid):
                continue
        mov.tipo = TipoMovimientoCajaEnum.INGRESO
        try:
            mov.save(update_fields=['tipo'])
            reparados.append(mov)
            logger.info(
                'caratula: reparado movimiento %s de EG→IN (reserva %s)',
                mov.id,
                rid,
            )
        except Exception:
            logger.exception(
                'caratula: no se pudo reparar tipo de movimiento %s (reserva %s)',
                getattr(mov, 'id', None),
                rid,
            )
    return reparados


def _movimientos_operacion_reserva(reserva, limit=200):
    """Ingresos/egresos vinculados a la operación, incluida la devolución de depósito."""
    from inmobiliaria.caja_devolucion_deposito import _movimiento_vinculado_reserva
    from inmobiliaria.models import Recibo

    rid = int(reserva.id)
    vistos = set()
    movimientos = []

    def _agregar(mov):
        if not mov or getattr(mov, 'fecha_eliminacion', None):
            return
        mid = int(mov.id)
        if mid in vistos:
            return
        vistos.add(mid)
        movimientos.append(mov)

    # 1) Movimientos de los recibos de la reserva (vínculo autoritativo).
    for rec in (
        Recibo.objects.filter(reserva_id=rid)
        .select_related('movimiento_caja', 'movimiento_caja__recibo')
        .order_by('fecha_emision', 'id')
    ):
        _agregar(getattr(rec, 'movimiento_caja', None))

    # 2) Referencia por concepto / detalle a la operación.
    if reserva.propiedad_id:
        qs = _movimientos_reserva_qs(reserva)
        q_ref = (
            Q(concepto__icontains=f'Operación {rid}')
            | Q(concepto__icontains=f'Operacion {rid}')
            | Q(concepto__icontains=f'Operación #{rid}')
            | Q(concepto__icontains=f'Operacion #{rid}')
            | Q(concepto__icontains=f'Reserva {rid}')
            | Q(concepto__icontains=f'Reserva #{rid}')
            | Q(concepto__icontains=f'Devolución depósito operación {rid}')
            | Q(concepto__icontains=f'Devolucion deposito operacion {rid}')
            | Q(concepto_detalle__icontains=f'"devolucion_deposito_operacion_id": {rid}')
            | Q(concepto_detalle__icontains=f'"devolucion_deposito_operacion_id":{rid}')
            | Q(concepto_detalle__icontains=f'"reserva_id": {rid}')
            | Q(concepto_detalle__icontains=f'"reserva_id":{rid}')
            | Q(concepto_detalle__icontains=f'"operacion_id": {rid}')
            | Q(concepto_detalle__icontains=f'"operacion_id":{rid}')
        )
        for mov in qs.filter(q_ref).order_by('fecha', 'id')[:limit]:
            if (
                _operacion_en_concepto(mov.concepto, rid)
                or _movimiento_vinculado_reserva(mov, rid)
            ):
                _agregar(mov)

    for mov in _movimientos_devolucion_deposito_reserva(reserva):
        _agregar(mov)

    _reparar_movimientos_cobro_reserva_mal_tipados(reserva, movimientos)

    movimientos.sort(key=lambda m: (m.fecha or timezone.now(), m.id or 0))
    return movimientos[:limit]


def _numero_recibo_desde_movimiento(m):
    if not m:
        return '—'
    try:
        r = getattr(m, 'recibo', None)
        if r:
            n = (getattr(r, 'numero_recibo', None) or '').strip()
            if n:
                return n
    except Exception:
        pass
    nl = (getattr(m, 'numero_liquidacion', None) or '').strip()
    if nl:
        return nl
    return f'M-{int(m.id):06d}'


def _numero_recibo_desde_recibo(r):
    if not r:
        return '—'
    n = (getattr(r, 'numero_recibo', None) or '').strip()
    if n:
        return n
    mov = getattr(r, 'movimiento_caja', None)
    return _numero_recibo_desde_movimiento(mov) if mov else '—'


def _recibos_legacy_items(movs, recibos):
    """Lista ordenada de recibos únicos con movimiento/recibo asociado."""
    items = []
    vistos = set()
    for r in sorted(recibos, key=lambda x: x.fecha_emision or datetime.min):
        n = _numero_recibo_desde_recibo(r)
        if n and n != '—' and n not in vistos:
            items.append({
                'numero': n,
                'movimiento': getattr(r, 'movimiento_caja', None),
                'recibo': r,
            })
            vistos.add(n)
    for m in sorted(movs, key=lambda x: (x.fecha, x.id)):
        n = _numero_recibo_desde_movimiento(m)
        if n and n != '—' and n not in vistos:
            items.append({
                'numero': n,
                'movimiento': m,
                'recibo': getattr(m, 'recibo', None),
            })
            vistos.add(n)
    return items


def _url_recibo_legacy_item(item, sucursal, *, reserva=None):
    if not item:
        return None
    mov = item.get('movimiento')
    if mov:
        from inmobiliaria.views import _url_recibo_para_movimiento

        return _url_recibo_para_movimiento(mov, sucursal)
    if reserva is not None:
        return reverse('inmobiliaria:ver_recibo', args=[reserva.id])
    return None


def _recibos_legacy_par(movs, recibos, *, sucursal=None, reserva=None):
    """Números y URLs de recibo para el bloque legado de carátula."""
    items = _recibos_legacy_items(movs, recibos)
    loc = items[0]['numero'] if items else '0000-00000000'
    locat = items[1]['numero'] if len(items) > 1 else loc
    url_loc = _url_recibo_legacy_item(items[0], sucursal, reserva=reserva) if items else None
    url_locat = _url_recibo_legacy_item(
        items[1] if len(items) > 1 else items[0],
        sucursal,
        reserva=reserva,
    ) if items else None
    return loc, locat, url_loc, url_locat


def _filas_contabilizacion_desde_movimientos(movs):
    """Filas estilo libro: fecha, recibo, detalle, salidas, entradas (ARS formateados)."""
    filas = []
    for m in movs:
        try:
            mt = Decimal(str(m.monto_total))
        except (ArithmeticError, TypeError, ValueError):
            mt = Decimal('0')
        if mt == 0 and not (m.concepto or '').strip():
            continue
        det = (m.concepto or '').strip()[:100] or 'Movimiento de caja'
        recibo_num = _numero_recibo_desde_movimiento(m)
        is_ingreso = m.tipo == TipoMovimientoCajaEnum.INGRESO
        filas.append(
            {
                'fecha': m.fecha,
                'recibo': recibo_num,
                'detalle': det,
                'salidas': '' if is_ingreso else _formato_importe_us(mt),
                'entradas': _formato_importe_us(mt) if is_ingreso else '',
            }
        )
    return filas


def _filas_contabilizacion_desde_recibos(recibos):
    filas = []
    for r in sorted(recibos, key=lambda x: x.fecha_emision or datetime.min):
        try:
            mt = Decimal(str(r.monto_este_pago or 0))
        except (ArithmeticError, TypeError, ValueError):
            mt = Decimal('0')
        det = 'PAGO RESERVA / OPERACIÓN'
        if r.observaciones:
            det = (r.observaciones or '')[:100]
        filas.append(
            {
                'fecha': r.fecha_emision,
                'recibo': _numero_recibo_desde_recibo(r),
                'detalle': det,
                'salidas': '',
                'entradas': _formato_importe_us(mt),
            }
        )
    return filas


def _contabilizacion_para_reserva(reserva, recibos):
    movs = []
    for mov in _movimientos_reserva_qs(reserva)[:250]:
        if _operacion_en_concepto(mov.concepto, reserva.id):
            movs.append(mov)
    if movs:
        return _filas_contabilizacion_desde_movimientos(movs)
    return _filas_contabilizacion_desde_recibos(recibos)


def _contabilizacion_para_contrato(contrato):
    movs = []
    for mov in _movimientos_contrato_qs(contrato)[:300]:
        if mov.tipo != TipoMovimientoCajaEnum.INGRESO:
            continue
        if mov.concepto and re.search(rf'Contrato\s*#\s*{contrato.id}\b', mov.concepto, re.IGNORECASE):
            movs.append(mov)
    return _filas_contabilizacion_desde_movimientos(movs)


def _puede_ver_caratulas(user):
    nivel = getattr(user, 'nivel', None)
    return bool(getattr(user, 'is_superuser', False) or (nivel is not None and nivel >= 4))


def _puede_imprimir_caratula(user):
    """
    Tras cobrar (recibo → carátula), cualquier vendedor operativo puede imprimir.
    Consultar/editar el módulo de carátulas sigue en nivel 4+ (_puede_ver_caratulas).
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if getattr(user, 'is_superuser', False):
        return True
    try:
        nivel = int(getattr(user, 'nivel', 0) or 0)
    except (TypeError, ValueError):
        nivel = 0
    return nivel >= 1


def _contrato_permite_imprimir_caratula(contrato):
    """Los contratos 24 meses no tienen impresión de carátula (sí invierno / 6 meses)."""
    if not contrato:
        return False
    if hasattr(contrato, 'categoria_tipo_operacion'):
        return contrato.categoria_tipo_operacion() != '24'
    dm = int(getattr(contrato, 'duracion_meses', 0) or 0)
    return dm == 9 or dm == 6 or dm < 9


def _puede_corregir_montos_liquidacion(user):
    """Administrador (nivel 4+) o superusuario: corregir montos del resumen con liquidación ya cargada."""
    from inmobiliaria.models.persona import usuario_es_nivel_administracion
    return usuario_es_nivel_administracion(user)


def _puede_editar_caratula(user):
    """Edición de montos/estado en carátula (administración)."""
    return _puede_ver_caratulas(user)


def _ctx_estado_operacion_caratula(reserva=None, contrato=None, user=None):
    """Estado administrativo pendiente/confirmada de la carátula (no comisiones)."""
    obj = reserva or contrato
    if reserva and (getattr(reserva, 'eliminada', False) or getattr(reserva, 'estado', None) == 'cancelada'):
        quien = getattr(reserva, 'usuario_eliminacion', None)
        if quien is not None:
            ap = (getattr(quien, 'apellido', None) or '').strip()
            no = (getattr(quien, 'nombre', None) or '').strip()
            quien_txt = ', '.join(p for p in (ap, no) if p) or str(quien)
        else:
            quien_txt = ''
        return {
            'estado_operacion_caratula': 'eliminada',
            'operacion_caratula_confirmada': False,
            'operacion_rescindida': False,
            'operacion_eliminada': True,
            'operacion_caratula_label': 'Eliminada',
            'operacion_caratula_badge_class': 'bg-secondary',
            'puede_confirmar_operacion_caratula': False,
            'puede_desconfirmar_operacion_caratula': False,
            'puede_anular_operacion_caratula': False,
            'operacion_eliminacion_fecha': getattr(reserva, 'fecha_eliminacion', None),
            'operacion_eliminacion_usuario': quien_txt,
        }
    if getattr(obj, 'estado', None) == 'rescindido':
        return {
            'estado_operacion_caratula': 'rescindida',
            'operacion_caratula_confirmada': False,
            'operacion_rescindida': True,
            'operacion_eliminada': False,
            'operacion_caratula_label': 'Rescindido',
            'operacion_caratula_badge_class': 'bg-danger',
            'puede_confirmar_operacion_caratula': False,
            'puede_desconfirmar_operacion_caratula': False,
            'puede_anular_operacion_caratula': False,
            'operacion_eliminacion_fecha': None,
            'operacion_eliminacion_usuario': '',
        }
    estado = getattr(obj, 'estado_confirmacion_caratula', None) or 'pendiente'
    confirmada = estado == 'confirmada'
    puede_anular = bool(
        reserva is not None
        and user is not None
        and _puede_anular_operacion_reserva_caratula(reserva, user)
    )
    return {
        'estado_operacion_caratula': estado,
        'operacion_caratula_confirmada': confirmada,
        'operacion_rescindida': False,
        'operacion_eliminada': False,
        'operacion_caratula_label': 'Confirmada' if confirmada else 'Pendiente',
        'operacion_caratula_badge_class': 'bg-success' if confirmada else 'bg-warning text-dark',
        'puede_confirmar_operacion_caratula': bool(
            not confirmada and user is not None and _puede_editar_caratula(user)
        ),
        'puede_desconfirmar_operacion_caratula': bool(
            confirmada and user is not None and _puede_editar_caratula(user)
        ),
        'puede_anular_operacion_caratula': puede_anular,
        'operacion_eliminacion_fecha': None,
        'operacion_eliminacion_usuario': '',
    }


def _puede_anular_operacion_reserva_caratula(reserva, user):
    """Eliminar/anular operación (reserva) desde carátula (administración)."""
    if not reserva or not _puede_editar_caratula(user):
        return False
    if getattr(reserva, 'eliminada', False) or getattr(reserva, 'estado', None) == 'cancelada':
        return False
    return True


def _liquidaciones_vinculadas_reserva(reserva):
    """Liquidaciones activas ligadas a la reserva (FK directo o en operaciones_incluidas)."""
    rid = int(reserva.pk)
    sucursal = getattr(reserva, 'sucursal', None)
    candidatas = list(
        LiquidacionPropietario.objects.filter(reserva_id=rid).exclude(estado='cancelada')
    )
    vistos = {liq.pk for liq in candidatas}
    qs_extra = LiquidacionPropietario.objects.exclude(estado='cancelada').exclude(pk__in=vistos)
    if sucursal is not None:
        qs_extra = qs_extra.filter(sucursal=sucursal)
    for liq in qs_extra.only('id', 'operaciones_incluidas').iterator(chunk_size=200):
        for op in liq.operaciones_incluidas or []:
            if not isinstance(op, dict):
                continue
            if (op.get('tipo') or '').lower() != 'reserva':
                continue
            try:
                if int(op.get('id')) == rid:
                    candidatas.append(liq)
                    vistos.add(liq.pk)
                    break
            except (TypeError, ValueError):
                continue
    return candidatas


def _anular_liquidaciones_reserva_anulacion(reserva, eliminado_por):
    """
    Cancela liquidaciones vinculadas a la reserva (FK directo o en operaciones_incluidas).
    Anula el egreso de caja asociado. La liquidación se conserva (estado cancelada)
    para el historial de honorarios.
    """
    from inmobiliaria.models.liquidacion import eliminar_gastos_pendientes_liquidacion_origen
    from inmobiliaria.views import _eliminar_movimiento_y_anexos

    candidatas = _liquidaciones_vinculadas_reserva(reserva)
    if not candidatas:
        return []

    anuladas = []
    sucursal = getattr(reserva, 'sucursal', None)
    ahora = timezone.now()
    nota_anul = f'\n[Anulación operación reserva #{reserva.pk} — {ahora:%d/%m/%Y %H:%M}]'
    for liquidacion in candidatas:
        mov = liquidacion.movimiento_caja
        liquidacion.movimiento_caja = None
        liquidacion.estado = 'cancelada'
        liquidacion.fecha_procesamiento = ahora
        obs = (liquidacion.observaciones or '').strip()
        liquidacion.observaciones = (obs + nota_anul).strip()
        liquidacion.save(
            update_fields=['movimiento_caja', 'estado', 'fecha_procesamiento', 'observaciones']
        )
        if mov:
            _eliminar_movimiento_y_anexos(mov, eliminado_por=eliminado_por)
        lid = liquidacion.id
        eliminar_gastos_pendientes_liquidacion_origen(lid, sucursal=sucursal)
        anuladas.append(lid)
    return anuladas


def _reparar_liquidaciones_operacion_ya_anulada(reserva, eliminado_por=None):
    """
    Si la operación ya está anulada/eliminada pero quedaron liquidaciones activas
    (caso Op 2283 y similares), las cancela. Idempotente.
    """
    if not reserva:
        return []
    if not (
        getattr(reserva, 'eliminada', False)
        or (getattr(reserva, 'estado', None) or '').strip() == 'cancelada'
    ):
        return []
    return _anular_liquidaciones_reserva_anulacion(reserva, eliminado_por=eliminado_por)


def _procesar_anular_operacion_reserva_caratula(request, reserva):
    from django.contrib import messages

    if not _puede_anular_operacion_reserva_caratula(reserva, request.user):
        messages.error(request, 'No se puede eliminar esta operación.')
        return False
    motivo = (request.POST.get('motivo_anulacion') or '').strip()
    if not motivo:
        messages.error(request, 'Indicá el motivo de la eliminación.')
        return False
    try:
        with transaction.atomic():
            liquidaciones_anuladas = _anular_liquidaciones_reserva_anulacion(
                reserva, eliminado_por=request.user
            )
            reserva.cancelar_reserva()
            reserva.refresh_from_db()
            reserva.eliminada = True
            # Conservar «confirmada» si ya lo estaba: hace falta para el historial
            # de honorarios (ingreso + fila roja de anulación). Las listas de
            # carátulas vigentes ya excluyen eliminadas/canceladas.
            reserva.fecha_eliminacion = timezone.now()
            reserva.usuario_eliminacion = request.user
            reserva.save(
                update_fields=[
                    'eliminada',
                    'fecha_eliminacion',
                    'usuario_eliminacion',
                ]
            )
        from inmobiliaria.historial_inquilino import registrar_evento_historial_inquilino

        registrar_evento_historial_inquilino(
            tipo='operacion_anulada',
            reserva=reserva,
            usuario=request.user,
            detalle=f'Anulada desde carátula. Motivo: {motivo}',
            precio_anterior=reserva.precio_total,
            senia_anterior=reserva.senia,
        )
        logger.info(
            'Reserva %s anulada desde carátula por usuario %s. Motivo: %s. '
            'Liquidaciones canceladas: %s',
            reserva.pk,
            getattr(request.user, 'pk', None),
            motivo,
            liquidaciones_anuladas,
        )
        msg = (
            'Operación eliminada. Las fechas vuelven a estar disponibles. '
            'Las comisiones ya acreditadas siguen en el mes original; '
            'el descuento queda registrado el día de la anulación.'
        )
        if liquidaciones_anuladas:
            nums = ', '.join(f'#{lid}' for lid in liquidaciones_anuladas)
            msg += f' Se cancelaron las liquidaciones vinculadas: {nums}.'
        else:
            msg += ' No había liquidaciones activas vinculadas.'
        messages.success(request, msg)
        return True
    except Exception as exc:
        logger.exception('Error al anular operación %s desde carátula', reserva.pk)
        messages.error(request, f'Error al anular la operación: {exc}')
        return False


ACCIONES_HONORARIOS_CARATULA = (
    'agregar_productor_caratula',
    'quitar_productor_caratula',
    'guardar_participaciones_caratula',
    'save_fechas_comision_caratula',
    'eliminar_fichaje_caratula',
    'restaurar_fichaje_caratula',
    'save_comisiones_caratula',
)

MSG_HONORARIOS_CARATULA_CERRADA = (
    'La carátula está confirmada (cerrada): sus honorarios y comisiones no se modifican. '
    'Para cambiarlos, primero desconfirmá la carátula.'
)


def _caratula_confirmada(obj):
    return (getattr(obj, 'estado_confirmacion_caratula', None) or '') == 'confirmada'


def _bloquear_honorarios_caratula_cerrada(request, obj):
    """True si el POST intenta tocar honorarios/comisiones de una carátula confirmada."""
    from django.contrib import messages

    if request.method != 'POST' or request.POST.get('action') not in ACCIONES_HONORARIOS_CARATULA:
        return False
    if not _caratula_confirmada(obj):
        return False
    messages.error(request, MSG_HONORARIOS_CARATULA_CERRADA)
    return True


def _procesar_confirmar_operacion_caratula(request, reserva=None, contrato=None):
    from django.contrib import messages

    if not _puede_editar_caratula(request.user):
        messages.error(request, 'No tenés permiso para confirmar la operación.')
        return False
    obj = reserva or contrato
    if not obj:
        return False
    if getattr(obj, 'estado_confirmacion_caratula', 'pendiente') == 'confirmada':
        messages.info(request, 'La operación ya estaba confirmada.')
        return True
    obj.estado_confirmacion_caratula = 'confirmada'
    obj.save(update_fields=['estado_confirmacion_caratula'])
    from inmobiliaria.models.comision import acreditar_comisiones_operacion_por_caratula

    acreditar_comisiones_operacion_por_caratula(reserva=reserva, contrato=contrato)
    messages.success(request, 'Carátula marcada como confirmada.')
    return True


def _procesar_desconfirmar_operacion_caratula(request, reserva=None, contrato=None):
    from django.contrib import messages

    if not _puede_editar_caratula(request.user):
        messages.error(request, 'No tenés permiso para desconfirmar la carátula.')
        return False
    obj = reserva or contrato
    if not obj:
        return False
    if (getattr(obj, 'estado_confirmacion_caratula', None) or 'pendiente') != 'confirmada':
        messages.info(request, 'La carátula ya estaba pendiente.')
        return True
    obj.estado_confirmacion_caratula = 'pendiente'
    obj.save(update_fields=['estado_confirmacion_caratula'])
    messages.success(request, 'Carátula desconfirmada (vuelve a pendiente).')
    return True


def _procesar_fichaje_caratula(request, reserva=None, contrato=None):
    """Elimina o restaura la comisión de fichaje de la operación (marca sin_fichaje)."""
    from django.contrib import messages

    if not _puede_editar_caratula(request.user):
        messages.error(request, 'No tenés permiso para modificar el fichaje.')
        return False
    obj = reserva or contrato
    if not obj:
        return False
    eliminar = request.POST.get('action') == 'eliminar_fichaje_caratula'
    obj.sin_fichaje = eliminar
    obj.save(update_fields=['sin_fichaje'])
    from inmobiliaria.models.comision import cancelar_fichaje_operacion

    if eliminar:
        cancelar_fichaje_operacion(reserva=reserva, contrato=contrato)
        messages.success(request, 'Fichaje eliminado de esta operación.')
    else:
        # Contratos: el fichaje se regenera al abrir la carátula (_alinear_comisiones_grabadas...).
        try:
            if reserva is not None:
                from inmobiliaria.models.comision import asegurar_comisiones_reserva

                asegurar_comisiones_reserva(reserva, movimientos_caja=_movimientos_operacion_reserva(reserva))
        except Exception:
            logger.exception(
                'caratula: no se pudo regenerar fichaje reserva=%s contrato=%s',
                getattr(reserva, 'id', None),
                getattr(contrato, 'id', None),
            )
        messages.success(request, 'Fichaje restaurado para esta operación.')
    return True


def _procesar_productores_caratula(request, reserva=None, contrato=None):
    from django.contrib import messages
    from inmobiliaria.models.comision import (
        actualizar_participaciones_operacion,
        agregar_productor_contrato,
        agregar_productor_reserva,
        quitar_productor_contrato,
        quitar_productor_reserva,
        resincronizar_comisiones_productor_contrato,
        resincronizar_comisiones_productor_reserva,
    )

    if not _puede_editar_caratula(request.user):
        messages.error(request, 'No tenés permiso para editar los productores.')
        return False

    action = (request.POST.get('action') or '').strip()
    raw_id = (request.POST.get('productor_id') or '').strip()

    if action == 'guardar_participaciones_caratula':
        participaciones = {}
        for key, val in request.POST.items():
            if not key.startswith('participacion_'):
                continue
            vid = key[len('participacion_') :].strip()
            if not vid:
                continue
            participaciones[vid] = val
        if not participaciones:
            messages.error(request, 'No se recibieron porcentajes de participación.')
            return False
        ok, err = actualizar_participaciones_operacion(
            participaciones, reserva=reserva, contrato=contrato
        )
        if not ok:
            messages.error(request, err or 'No se pudieron guardar las participaciones.')
            return False
        if reserva:
            resincronizar_comisiones_productor_reserva(
                reserva, _movimientos_operacion_reserva(reserva)
            )
            from inmobiliaria.models.comision import (
                alinear_comisiones_marconi_reserva,
                es_reserva_marconi,
            )

            if es_reserva_marconi(reserva):
                n_ok, n_sin = alinear_comisiones_marconi_reserva(reserva)
                if n_sin:
                    messages.warning(
                        request,
                        'Operación Marconi: hay productores sin «Comisión Marconi (%)» '
                        'en su ficha; esas líneas usan el % por día como respaldo. '
                        'Cargá el % Marconi en Productores para el valor definitivo.',
                    )
                elif n_ok:
                    messages.info(
                        request,
                        f'Se alinearon {n_ok} comisión(es) al % Marconi del productor '
                        '(el fichaje se mantiene).',
                    )
        elif contrato:
            movimientos = []
            if contrato.propiedad_id:
                from inmobiliaria.cuotas_imputacion import movimientos_ingreso_contrato

                movimientos = movimientos_ingreso_contrato(contrato)
            from inmobiliaria.views import _liquidacion_operacion_principal_contrato

            liquidacion_hon = _liquidacion_operacion_principal_contrato(contrato)
            override = _comisiones_override_caratula(request, contrato.id)
            honorarios_ctx = _ctx_honorarios_comisiones_caratula_contrato(
                contrato,
                movimientos,
                liquidacion=liquidacion_hon,
                override=override,
            )
            movs_op = sorted(movimientos, key=lambda x: (x.fecha, x.id)) if movimientos else []
            resincronizar_comisiones_productor_contrato(
                contrato,
                honorarios_monto=honorarios_ctx.get('base_comisiones'),
                movimiento_caja=movs_op[0] if movs_op else None,
            )
        messages.success(
            request,
            'Participaciones actualizadas. Se recalcularon las comisiones de los productores.',
        )
        return True

    if action == 'agregar_productor_caratula':
        if not raw_id:
            messages.error(request, 'Ingresá el ID del productor a agregar.')
            return False
        if reserva:
            ok, err = agregar_productor_reserva(
                reserva,
                raw_id,
                movimientos_caja=_movimientos_operacion_reserva(reserva),
            )
        elif contrato:
            movimientos = []
            if contrato.propiedad_id:
                from inmobiliaria.cuotas_imputacion import movimientos_ingreso_contrato

                movimientos = movimientos_ingreso_contrato(contrato)
            from inmobiliaria.views import _liquidacion_operacion_principal_contrato

            liquidacion_hon = _liquidacion_operacion_principal_contrato(contrato)
            override = _comisiones_override_caratula(request, contrato.id)
            honorarios_ctx = _ctx_honorarios_comisiones_caratula_contrato(
                contrato,
                movimientos,
                liquidacion=liquidacion_hon,
                override=override,
            )
            movs_op = sorted(movimientos, key=lambda x: (x.fecha, x.id)) if movimientos else []
            ok, err = agregar_productor_contrato(
                contrato,
                raw_id,
                honorarios_monto=honorarios_ctx.get('base_comisiones'),
                movimiento_caja=movs_op[0] if movs_op else None,
            )
        else:
            return False
        if not ok:
            messages.error(request, err or 'No se pudo agregar el productor.')
            return False
        messages.success(request, 'Productor agregado. Se calcularon sus comisiones.')
        return True

    if action == 'quitar_productor_caratula':
        quitar_id = (request.POST.get('quitar_productor_id') or raw_id or '').strip()
        if not quitar_id:
            messages.error(request, 'Indicá qué productor quitar.')
            return False
        if reserva:
            ok, err = quitar_productor_reserva(
                reserva,
                quitar_id,
                movimientos_caja=_movimientos_operacion_reserva(reserva),
            )
        elif contrato:
            # Pasar base de honorarios no es necesario al quitar: se cancelan
            # las comisiones de productor (el fichaje no se toca).
            ok, err = quitar_productor_contrato(contrato, quitar_id)
        else:
            return False
        if not ok:
            messages.error(request, err or 'No se pudo quitar el productor.')
            return False
        messages.success(
            request,
            'Productor quitado. Se eliminó su comisión de productor; la de fichaje se mantiene.',
        )
        return True

    return False


def _comision_original_id_desde_reversion(comision):
    from inmobiliaria.models.comision import ROL_COMISION_REVERSION

    if comision._rol_comision_normalizado() != ROL_COMISION_REVERSION:
        return None
    obs = (comision.observaciones or '').strip()
    prefix = 'reversion_comision_id='
    if not obs.startswith(prefix):
        return None
    try:
        return int(obs[len(prefix) :])
    except (TypeError, ValueError):
        return None


def _enriquecer_comisiones_fechas_caratula(comisiones, comisiones_por_id=None):
    from inmobiliaria.models.comision import ROL_COMISION_REVERSION

    por_id = dict(comisiones_por_id or {})
    for c in comisiones:
        por_id.setdefault(c.id, c)

    faltantes = []
    for c in comisiones:
        if c._rol_comision_normalizado() != ROL_COMISION_REVERSION:
            continue
        orig_id = _comision_original_id_desde_reversion(c)
        if orig_id and orig_id not in por_id:
            faltantes.append(orig_id)
    if faltantes:
        for orig in ComisionVendedor.objects.filter(pk__in=faltantes).select_related('vendedor'):
            por_id[orig.id] = orig

    for c in comisiones:
        if c._rol_comision_normalizado() == ROL_COMISION_REVERSION:
            orig_id = _comision_original_id_desde_reversion(c)
            orig = por_id.get(orig_id) if orig_id else None
            c.fecha_acreditacion_caratula = orig.fecha_operacion if orig else None
            c.fecha_devolucion_caratula = c.fecha_operacion
            c.id_fecha_acreditacion = None
            c.id_fecha_devolucion = c.id
        else:
            c.fecha_acreditacion_caratula = c.fecha_operacion
            c.fecha_devolucion_caratula = None
            c.id_fecha_acreditacion = c.id
            c.id_fecha_devolucion = None
    return comisiones


def _comisiones_visibles_caratula_reserva(reserva):
    from inmobiliaria.models.comision import ROL_COMISION_REVERSION

    todas = list(
        ComisionVendedor.objects.filter(reserva=reserva)
        .select_related('vendedor')
        .order_by('id')
    )
    visibles = []
    originales_con_reversion = set()
    for c in todas:
        if c._rol_comision_normalizado() == ROL_COMISION_REVERSION:
            orig_id = _comision_original_id_desde_reversion(c)
            if orig_id:
                originales_con_reversion.add(orig_id)
    for c in todas:
        rol = c._rol_comision_normalizado()
        if rol == ROL_COMISION_REVERSION:
            visibles.append(c)
        elif c.estado == 'cancelada' and c.id in originales_con_reversion:
            visibles.append(c)
        elif c.estado != 'cancelada':
            visibles.append(c)

    return _enriquecer_comisiones_fechas_caratula(visibles, {c.id: c for c in todas})


def _actualizar_fecha_operacion_comision_caratula(comision, fecha):
    from datetime import time

    dt = datetime.combine(fecha, time.min)
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    if comision.fecha_operacion != dt:
        comision.fecha_operacion = dt
        comision.save(update_fields=['fecha_operacion'])
        return True
    return False


def _procesar_guardar_fechas_comision_caratula(request, reserva=None, contrato=None, *, silenciar_sin_cambios=False):
    from datetime import datetime

    from django.contrib import messages
    from inmobiliaria.models.comision import (
        ROL_COMISION_FICHAJE,
        ROL_COMISION_REVERSION,
        aplicar_fecha_acreditacion_compartida,
        asegurar_comisiones_contrato,
    )

    if not _puede_editar_caratula(request.user):
        messages.error(request, 'No tenés permiso para editar las fechas de acreditación.')
        return False

    if contrato:
        movimientos = []
        if contrato.propiedad_id:
            from inmobiliaria.cuotas_imputacion import movimientos_ingreso_contrato

            movimientos = movimientos_ingreso_contrato(contrato)
        from inmobiliaria.views import _liquidacion_operacion_principal_contrato

        liquidacion_hon = _liquidacion_operacion_principal_contrato(contrato)
        override = _comisiones_override_caratula(request, contrato.id)
        honorarios_ctx = _ctx_honorarios_comisiones_caratula_contrato(
            contrato,
            movimientos,
            liquidacion=liquidacion_hon,
            override=override,
        )
        honorarios = honorarios_ctx.get('base_comisiones') or Decimal('0')
        if honorarios > Decimal('0.05'):
            movs_op = sorted(movimientos, key=lambda x: (x.fecha, x.id)) if movimientos else []
            asegurar_comisiones_contrato(
                contrato,
                honorarios_monto=honorarios,
                movimiento_caja=movs_op[0] if movs_op else None,
            )

    actualizadas = 0

    # Una sola fecha de acreditación para toda la operación (comisiones + honorarios oficina).
    fecha_acred = None
    raw_shared = (request.POST.get('fecha_acreditacion_operacion') or '').strip()
    if raw_shared:
        try:
            fecha_acred = datetime.strptime(raw_shared, '%Y-%m-%d').date()
        except ValueError:
            messages.error(request, 'Fecha de acreditación inválida.')
            return False
    if fecha_acred is None:
        for key, raw in request.POST.items():
            if not key.startswith('fecha_comision_'):
                continue
            texto = (raw or '').strip()
            if not texto:
                continue
            try:
                fecha_acred = datetime.strptime(texto, '%Y-%m-%d').date()
                break
            except ValueError:
                messages.error(request, 'Fecha de acreditación inválida.')
                return False

    if fecha_acred is not None:
        actualizadas += aplicar_fecha_acreditacion_compartida(
            reserva=reserva,
            contrato=contrato,
            fecha=fecha_acred,
        )

    for key, raw in request.POST.items():
        if not key.startswith('fecha_devolucion_'):
            continue
        try:
            comision_id = int(key.replace('fecha_devolucion_', ''))
        except (TypeError, ValueError):
            continue
        texto = (raw or '').strip()
        if not texto:
            continue
        try:
            fecha = datetime.strptime(texto, '%Y-%m-%d').date()
        except ValueError:
            messages.error(request, f'Fecha inválida para la devolución #{comision_id}.')
            return False

        qs = ComisionVendedor.objects.filter(
            pk=comision_id,
            rol_comision=ROL_COMISION_REVERSION,
        )
        if reserva:
            qs = qs.filter(reserva=reserva)
        elif contrato:
            qs = qs.filter(contrato=contrato)
        else:
            continue

        comision = qs.first()
        if not comision:
            continue

        if _actualizar_fecha_operacion_comision_caratula(comision, fecha):
            actualizadas += 1

    if actualizadas == 0 and contrato and fecha_acred is None:
        raw_prod = (request.POST.get('fecha_comision_productor') or '').strip()
        if raw_prod:
            try:
                fecha = datetime.strptime(raw_prod, '%Y-%m-%d').date()
            except ValueError:
                messages.error(request, 'Fecha inválida para la comisión del productor.')
                return False
            actualizadas += aplicar_fecha_acreditacion_compartida(
                contrato=contrato,
                fecha=fecha,
            )

    if actualizadas:
        messages.success(
            request,
            'Fecha de acreditación actualizada (comisiones, honorarios, cochera y fondo de la operación).',
        )
    elif not silenciar_sin_cambios:
        messages.info(request, 'No hubo cambios en las fechas.')
    return True


def _enriquecer_lineas_comision_fecha_db(lineas, db_map, fecha_default=None):
    """Agrega id y fecha de acreditación desde ComisionVendedor a líneas de preview de carátula."""
    from inmobiliaria.models.comision import ROL_COMISION_FICHAJE, ROLES_COMISION_PRODUCTOR

    for ln in lineas or []:
        rol = ln.get('rol')
        es_fichaje = rol in (ROL_COMISION_FICHAJE, 'fichaje')
        vid = ln.get('vendedor_id')
        db = db_map.get((rol, vid)) if vid else None
        if not db and vid is not None and not es_fichaje:
            for rol_prod in ROLES_COMISION_PRODUCTOR:
                db = db_map.get((rol_prod, vid))
                if db:
                    break
        if not db and not es_fichaje:
            for rol_prod in ROLES_COMISION_PRODUCTOR:
                db = db_map.get((rol_prod, vid))
                if db:
                    break
        if not db and vid is not None and not es_fichaje:
            for (r, v), c in db_map.items():
                if v == vid and r in ROLES_COMISION_PRODUCTOR:
                    db = c
                    break
        if not db and es_fichaje and vid is not None:
            db = db_map.get((ROL_COMISION_FICHAJE, vid)) or db_map.get(('fichaje', vid))
        if db:
            ln['comision_id'] = db.id
            if db.fecha_operacion:
                local = timezone.localtime(db.fecha_operacion)
                ln['fecha_acreditacion_fmt'] = local.strftime('%d/%m/%Y')
                ln['fecha_acreditacion_input'] = local.strftime('%Y-%m-%d')
            elif fecha_default:
                if hasattr(fecha_default, 'date'):
                    fd = fecha_default.date()
                else:
                    fd = fecha_default
                ln['fecha_acreditacion_fmt'] = fd.strftime('%d/%m/%Y')
                ln['fecha_acreditacion_input'] = fd.strftime('%Y-%m-%d')
        elif fecha_default:
            if hasattr(fecha_default, 'date'):
                fd = fecha_default.date()
            else:
                fd = fecha_default
            ln['fecha_acreditacion_fmt'] = fd.strftime('%d/%m/%Y')
            ln['fecha_acreditacion_input'] = fd.strftime('%Y-%m-%d')
        else:
            ln['fecha_acreditacion_fmt'] = '—'
            ln['fecha_acreditacion_input'] = ''


def _base_monto_comisiones_caratula(comision_locador, comision_locatario):
    """Base para % de fichaje y productor en contratos 24 meses / invierno."""
    total = Decimal(str(comision_locador or 0)) + Decimal(str(comision_locatario or 0))
    return total.quantize(Decimal('0.01'))


def _alinear_comisiones_grabadas_a_caratula_contrato(contrato, base_comisiones, movimientos=None):
    """Pisa ComisionVendedor (salvo pagadas) con la base locador+locatario de la carátula."""
    if not contrato or Decimal(str(base_comisiones or 0)) <= Decimal('0.05'):
        return
    try:
        from inmobiliaria.models.comision import asegurar_comisiones_contrato

        movs = sorted(movimientos or [], key=lambda x: (getattr(x, 'fecha', None), x.id))
        asegurar_comisiones_contrato(
            contrato,
            honorarios_monto=Decimal(str(base_comisiones)),
            movimiento_caja=movs[0] if movs else None,
        )
    except Exception:
        logger.exception(
            'caratula: no se pudieron alinear comisiones del contrato %s',
            getattr(contrato, 'pk', None),
        )


def _normalizar_lineas_fichaje_caratula(lineas, contrato):
    """La comisión fichaje es siempre del vendedor que fichó la propiedad."""
    from inmobiliaria.models.comision import ROL_COMISION_FICHAJE

    vend = _vendedor_fichaje_contrato_caratula(contrato)
    if not vend:
        if lineas is not None:
            lineas[:] = [
                ln for ln in lineas
                if ln.get('rol') not in (ROL_COMISION_FICHAJE, 'fichaje')
            ]
        return
    nombre = _nombre_productor_papel(vend)
    for ln in lineas or []:
        if ln.get('rol') in (ROL_COMISION_FICHAJE, 'fichaje'):
            ln['vendedor_nombre'] = nombre
            ln['vendedor_id'] = vend.id


def _mapa_comisiones_db_caratula(*, reserva=None, contrato=None):
    qs = ComisionVendedor.objects.exclude(estado='cancelada')
    if reserva:
        qs = qs.filter(reserva=reserva)
    elif contrato:
        qs = qs.filter(contrato=contrato)
    else:
        return {}
    return {(c.rol_comision, c.vendedor_id): c for c in qs.order_by('id')}


def _liquidacion_tiene_division(liq):
    for op in getattr(liq, 'operaciones_incluidas', None) or []:
        if isinstance(op, dict) and (op.get('tipo') or '').lower() == 'division':
            return True
    return False


def _sincronizar_montos_caratula_a_liquidaciones_reserva(
    reserva,
    *,
    monto_propietario,
    monto_inmobiliaria,
    monto_cochera,
    monto_fondo,
    monto_total,
):
    """
    Actualiza liquidaciones activas de la reserva con los montos del resumen de carátula.
    Así Honorarios (que lee monto_inmobiliaria de la liquidación) queda alineado.

    IMPORTANTE: si el pago al propietario está dividido en varias liquidaciones,
    NO se pisa monto_propietario con el total de carátula (eso duplicaba cada parte).
    """
    from inmobiliaria.liquidacion_operacion import liquidaciones_activas_reserva

    liqs = [
        liq
        for liq in liquidaciones_activas_reserva(reserva)
        if (getattr(liq, 'estado', None) or '') != 'cancelada'
    ]
    if not liqs:
        return

    hay_division = any(_liquidacion_tiene_division(liq) for liq in liqs)
    # Varias liquidaciones o pago dividido: no sobrescribir la parte del propietario.
    if hay_division or len(liqs) > 1:
        from inmobiliaria.liquidacion_operacion import _parte_creada_division

        def _es_parte_1(liq):
            parte = _parte_creada_division(liq)
            if not parte:
                return Decimal(str(getattr(liq, 'monto_inmobiliaria', None) or 0)) > 0
            try:
                return int(parte.get('numero') or 0) == 1
            except (TypeError, ValueError):
                return False

        principal = next((liq for liq in liqs if _es_parte_1(liq)), None)
        if principal is None:
            principal = next(
                (
                    liq
                    for liq in liqs
                    if Decimal(str(getattr(liq, 'monto_inmobiliaria', None) or 0)) > 0
                ),
                liqs[0],
            )
        update_fields = []
        if monto_total is not None:
            principal.monto_total_operacion = monto_total
            update_fields.append('monto_total_operacion')
        if monto_inmobiliaria is not None:
            principal.monto_inmobiliaria = monto_inmobiliaria
            update_fields.append('monto_inmobiliaria')
        if monto_cochera is not None:
            principal.monto_cochera = monto_cochera or Decimal('0')
            update_fields.append('monto_cochera')
        if monto_fondo is not None:
            principal.monto_fondo_mantenimiento = monto_fondo or Decimal('0')
            update_fields.append('monto_fondo_mantenimiento')
        if update_fields:
            principal._recalcular_monto_a_pagar_fields()
            principal.save(update_fields=update_fields + ['monto_gastos', 'monto_a_pagar'])
        return

    liq = liqs[0]
    campos = [
        'monto_total_operacion',
        'monto_propietario',
        'monto_inmobiliaria',
        'monto_cochera',
        'monto_fondo_mantenimiento',
    ]
    liq.monto_total_operacion = monto_total
    if monto_propietario is not None:
        liq.monto_propietario = monto_propietario
    if monto_inmobiliaria is not None:
        liq.monto_inmobiliaria = monto_inmobiliaria
    liq.monto_cochera = monto_cochera or Decimal('0')
    liq.monto_fondo_mantenimiento = monto_fondo or Decimal('0')
    liq._recalcular_monto_a_pagar_fields()
    liq.save(update_fields=campos + ['monto_gastos', 'monto_a_pagar'])


def _guardar_caratula_reserva(request, reserva):
    """Persiste montos, fechas y estado de una reserva desde la carátula."""
    from django.contrib import messages
    from inmobiliaria.decimal_utils import parse_decimal_monto

    if not _puede_editar_caratula(request.user):
        messages.error(request, 'No tenés permiso para editar esta carátula.')
        return False
    if getattr(reserva, 'eliminada', False) or getattr(reserva, 'estado', None) == 'cancelada':
        messages.error(request, 'No se puede editar una operación eliminada.')
        return False

    try:
        fecha_inicio = datetime.strptime(
            (request.POST.get('fecha_inicio') or '').strip(), '%Y-%m-%d'
        ).date()
        fecha_fin = datetime.strptime(
            (request.POST.get('fecha_fin') or '').strip(), '%Y-%m-%d'
        ).date()
    except ValueError:
        messages.error(request, 'Las fechas desde/hasta no son válidas.')
        return False

    if fecha_fin <= fecha_inicio:
        messages.error(request, 'La fecha hasta debe ser posterior a la fecha desde.')
        return False

    def _parse_time(raw, default):
        texto = (raw or '').strip()
        if not texto:
            return default
        for fmt in ('%H:%M:%S', '%H:%M'):
            try:
                return datetime.strptime(texto, fmt).time()
            except ValueError:
                continue
        raise ValueError('Hora inválida')

    try:
        hora_ingreso = _parse_time(request.POST.get('hora_ingreso'), reserva.hora_ingreso)
        hora_egreso = _parse_time(request.POST.get('hora_egreso'), reserva.hora_egreso)
        precio_total = parse_decimal_monto(request.POST.get('precio_total', '0'))
        senia = parse_decimal_monto(request.POST.get('senia', '0'))
        deposito = parse_decimal_monto(request.POST.get('deposito_garantia', '0'))
        comision_locatario = parse_decimal_monto(request.POST.get('comision_locatario', '0'))
    except ValueError as exc:
        messages.error(request, str(exc))
        return False

    if min(precio_total, senia, deposito, comision_locatario) < 0:
        messages.error(request, 'Los montos no pueden ser negativos.')
        return False

    estado = (request.POST.get('estado') or reserva.estado).strip()
    estados_validos = {c[0] for c in Reserva._meta.get_field('estado').choices}
    if estado not in estados_validos:
        messages.error(request, 'Estado de operación inválido.')
        return False

    fechas_cambiaron = (
        reserva.fecha_inicio != fecha_inicio or reserva.fecha_fin != fecha_fin
    )

    precio_anterior = reserva.precio_total
    senia_anterior = reserva.senia
    estado_anterior = reserva.estado
    fecha_inicio_anterior = reserva.fecha_inicio
    fecha_fin_anterior = reserva.fecha_fin

    reserva.fecha_inicio = fecha_inicio
    reserva.fecha_fin = fecha_fin
    reserva.hora_ingreso = hora_ingreso
    reserva.hora_egreso = hora_egreso
    moneda_raw = (request.POST.get('moneda') or getattr(reserva, 'moneda', None) or 'ARS').strip().upper()
    moneda = 'USD' if moneda_raw == 'USD' else 'ARS'

    reserva.precio_total = precio_total.quantize(Decimal('0.01'))
    reserva.senia = senia.quantize(Decimal('0.01'))
    reserva.deposito_garantia = deposito.quantize(Decimal('0.01'))
    reserva.cuota_pendiente = max(
        Decimal('0'), precio_total - senia
    ).quantize(Decimal('0.01'))
    moneda_anterior = (getattr(reserva, 'moneda', None) or 'ARS').strip().upper()
    reserva.moneda = moneda
    reserva.estado = estado

    def _parse_liq_monto_opcional(campo):
        raw = (request.POST.get(campo) or '').strip()
        if not raw:
            return None
        val = parse_decimal_monto(raw)
        if val < 0:
            raise ValueError('Los montos de liquidación no pueden ser negativos.')
        return val.quantize(Decimal('0.01'))

    honorarios_cerrados = _caratula_confirmada(reserva)

    try:
        if 'liq_monto_propietario' in request.POST and not honorarios_cerrados:
            from inmobiliaria.liquidacion_operacion import liquidaciones_activas_reserva

            tiene_liqs = bool(liquidaciones_activas_reserva(reserva))
            if tiene_liqs and not _puede_corregir_montos_liquidacion(request.user):
                messages.error(
                    request,
                    'Solo un administrador puede corregir los montos del resumen '
                    'cuando la operación ya tiene liquidación.',
                )
                return False
            prop_liq = _parse_liq_monto_opcional('liq_monto_propietario')
            inm_liq = _parse_liq_monto_opcional('liq_monto_inmobiliaria')
            coch_liq = _parse_liq_monto_opcional('liq_monto_cochera') or Decimal('0')
            fondo_liq = _parse_liq_monto_opcional('liq_monto_fondo') or Decimal('0')
            coch_inq_liq = _parse_liq_monto_opcional('liq_monto_cochera_inquilino') or Decimal('0')
            suma_liq = (
                (prop_liq or Decimal('0'))
                + (inm_liq or Decimal('0'))
                + coch_liq
                + fondo_liq
            ).quantize(Decimal('0.01'))
            total_op = precio_total.quantize(Decimal('0.01'))
            if abs(suma_liq - total_op) > Decimal('0.05'):
                raise ValueError(
                    f'La suma de propietario + inmobiliaria + cochera + fondo '
                    f'(${suma_liq}) debe ser igual al total de la operación (${total_op}).'
                )
            reserva.liq_monto_propietario = prop_liq
            reserva.liq_monto_inmobiliaria = inm_liq
            reserva.liq_monto_cochera = coch_liq
            reserva.liq_monto_fondo = fondo_liq
            reserva.liq_monto_cochera_inquilino = coch_inq_liq

            # Si ya hay liquidación, sincronizar montos de oficina/propietario
            # (Honorarios lee LiquidacionPropietario.monto_inmobiliaria).
            if tiene_liqs:
                _sincronizar_montos_caratula_a_liquidaciones_reserva(
                    reserva,
                    monto_propietario=prop_liq,
                    monto_inmobiliaria=inm_liq,
                    monto_cochera=coch_liq,
                    monto_fondo=fondo_liq,
                    monto_total=total_op,
                )
    except ValueError as exc:
        messages.error(request, str(exc))
        return False

    reserva.save()

    # Al pasar de U$S a pesos (o al revés), alinear liquidaciones de la operación.
    if moneda_anterior != moneda:
        try:
            from inmobiliaria.models import LiquidacionPropietario

            LiquidacionPropietario.objects.filter(reserva_id=reserva.id).exclude(
                moneda=moneda
            ).update(moneda=moneda)
        except Exception:
            logger.exception(
                'guardar_caratula_reserva: no se pudo sync moneda liquidaciones reserva_id=%s',
                reserva.id,
            )

    from inmobiliaria.historial_inquilino import registrar_cambios_reserva_historial_inquilino

    registrar_cambios_reserva_historial_inquilino(
        reserva=reserva,
        usuario=request.user,
        precio_anterior=precio_anterior,
        senia_anterior=senia_anterior,
        fecha_inicio_anterior=fecha_inicio_anterior,
        fecha_fin_anterior=fecha_fin_anterior,
        estado_anterior=estado_anterior,
        origen='carátula',
    )

    if fechas_cambiaron:
        try:
            reserva.actualizar_historial_disponibilidad()
        except Exception:
            logger.exception(
                'guardar_caratula_reserva: error al actualizar historial reserva_id=%s',
                reserva.id,
            )

    if honorarios_cerrados:
        messages.info(
            request,
            'Carátula confirmada: se guardaron los datos, pero los honorarios y comisiones '
            'no se modificaron. Para cambiarlos, primero desconfirmá la carátula.',
        )
        messages.success(request, 'Carátula actualizada correctamente.')
        return True

    comisiones = list(
        ComisionVendedor.objects.filter(reserva=reserva).exclude(estado='cancelada')
    )
    if comisiones:
        total_actual = sum(Decimal(str(c.monto_comision or 0)) for c in comisiones)
        if len(comisiones) == 1:
            c = comisiones[0]
            c.monto_comision = comision_locatario.quantize(Decimal('0.01'))
            if c.monto_total_operacion and Decimal(str(c.monto_total_operacion)) > 0:
                c.porcentaje_comision = (
                    comision_locatario / Decimal(str(c.monto_total_operacion)) * Decimal('100')
                ).quantize(Decimal('0.01'))
            c.save(update_fields=['monto_comision', 'porcentaje_comision'])
        elif total_actual > 0:
            for c in comisiones:
                share = Decimal(str(c.monto_comision or 0)) / total_actual
                c.monto_comision = (comision_locatario * share).quantize(Decimal('0.01'))
                c.save(update_fields=['monto_comision'])
        elif comision_locatario > 0:
            c = comisiones[0]
            c.monto_comision = comision_locatario.quantize(Decimal('0.01'))
            c.save(update_fields=['monto_comision'])
    elif (
        comision_locatario > 0
        and reserva.vendedor_id
        and not ComisionVendedor.objects.filter(reserva=reserva, eliminada_manual=True).exists()
    ):
        ComisionVendedor.objects.create(
            vendedor=reserva.vendedor,
            reserva=reserva,
            monto_total_operacion=precio_total,
            porcentaje_comision=Decimal('0'),
            monto_comision=comision_locatario.quantize(Decimal('0.01')),
            concepto_operacion=f'Operación {reserva.id}',
        )

    # Guardar montos / Guardar cambios también persisten fechas de acreditación
    # si vinieron en el mismo POST (inputs con form=form-editar-caratula-reserva).
    if any(
        k == 'fecha_acreditacion_operacion'
        or k.startswith('fecha_comision_')
        or k.startswith('fecha_devolucion_')
        for k in request.POST
    ):
        _procesar_guardar_fechas_comision_caratula(
            request, reserva=reserva, silenciar_sin_cambios=True
        )

    messages.success(request, 'Carátula actualizada correctamente.')
    return True


def _guardar_caratula_contrato(request, contrato):
    """Persiste fechas, montos y estado del contrato desde la carátula."""
    from django.contrib import messages
    from inmobiliaria.decimal_utils import parse_decimal_monto

    if not _puede_editar_caratula(request.user):
        messages.error(request, 'No tenés permiso para editar esta carátula.')
        return False

    try:
        fecha_inicio = datetime.strptime(
            (request.POST.get('fecha_inicio') or '').strip(), '%Y-%m-%d'
        ).date()
        fecha_fin = datetime.strptime(
            (request.POST.get('fecha_fin') or '').strip(), '%Y-%m-%d'
        ).date()
    except ValueError:
        messages.error(request, 'Las fechas desde/hasta no son válidas.')
        return False

    if fecha_fin <= fecha_inicio:
        messages.error(request, 'La fecha hasta debe ser posterior a la fecha desde.')
        return False

    try:
        precio_total = parse_decimal_monto(request.POST.get('precio_total', '0'))
        senia = parse_decimal_monto(request.POST.get('senia', '0'))
        deposito = parse_decimal_monto(request.POST.get('deposito_garantia', '0'))
        comision_locatario = parse_decimal_monto(request.POST.get('comision_locatario', '0'))
    except ValueError as exc:
        messages.error(request, str(exc))
        return False

    if min(precio_total, senia, deposito, comision_locatario) < 0:
        messages.error(request, 'Los montos no pueden ser negativos.')
        return False

    estado = (request.POST.get('estado') or contrato.estado).strip()
    estados_validos = {c[0] for c in ContratoAlquiler._meta.get_field('estado').choices}
    if estado not in estados_validos:
        messages.error(request, 'Estado de operación inválido.')
        return False

    estado_anterior = contrato.estado
    if estado == 'rescindido' and estado_anterior != 'rescindido':
        # El combo ESTADO de la carátula no debe rescindir: es fácil guardarlo sin querer.
        messages.error(
            request,
            'No se rescindió el contrato. Para rescindir usá el botón «Rescindir» '
            'en el detalle del contrato (pide motivo). El estado de la carátula no se cambió.',
        )
        estado = estado_anterior
        logger.warning(
            'caratula: se ignoró estado=rescindido al guardar CT %s (usuario %s, estado previa=%s)',
            contrato.id,
            getattr(request.user, 'pk', None),
            estado_anterior,
        )

    meses = int(contrato.duracion_meses or 0)
    if meses <= 0:
        messages.error(request, 'El contrato no tiene duración en meses válida.')
        return False

    fecha_inicio_anterior = contrato.fecha_inicio
    contrato.fecha_inicio = fecha_inicio
    contrato.fecha_fin = fecha_fin
    contrato.deposito_garantia = deposito.quantize(Decimal('0.01'))
    contrato.precio_mensual = (precio_total / Decimal(meses)).quantize(Decimal('0.01'))
    contrato.estado = estado
    contrato.save(update_fields=[
        'fecha_inicio', 'fecha_fin', 'deposito_garantia', 'precio_mensual', 'estado',
    ])

    if estado_anterior == 'rescindido' and estado in ('activo', 'reservado'):
        from inmobiliaria.models.comision import restaurar_comisiones_operacion_recuperada

        restaurar_comisiones_operacion_recuperada(contrato=contrato)

    # Finalizado: el contrato ya no ocupa la ficha; queda disponible para volver a ofrecer.
    if (
        estado == 'finalizado'
        and estado_anterior != 'finalizado'
        and contrato.propiedad_id
    ):
        from inmobiliaria.models.propiedad import (
            liberar_info_invierno_si_sin_contrato_vigente,
            liberar_info_meses_si_sin_contrato_vigente,
        )

        if meses == 9 or contrato.es_contrato_invierno():
            if liberar_info_invierno_si_sin_contrato_vigente(
                contrato.propiedad, excluir_contrato_id=contrato.id
            ):
                messages.info(
                    request,
                    'El contrato quedó finalizado: la propiedad se liberó en invierno '
                    'y ya se puede volver a ofrecer.',
                )
        elif liberar_info_meses_si_sin_contrato_vigente(
            contrato.propiedad, excluir_contrato_id=contrato.id
        ):
            messages.info(
                request,
                'El contrato quedó finalizado: la propiedad se liberó en 24 meses '
                'y ya se puede volver a ofrecer.',
            )

    if fecha_inicio != fecha_inicio_anterior:
        from inmobiliaria.views import _alinear_vencimientos_cuotas_contrato

        _alinear_vencimientos_cuotas_contrato(contrato)

    _set_montos_override_contrato_caratula(request, contrato.id, senia=senia)

    if _caratula_confirmada(contrato):
        messages.info(
            request,
            'Carátula confirmada: se guardaron los datos, pero los honorarios y comisiones '
            'no se modificaron. Para cambiarlos, primero desconfirmá la carátula.',
        )
        messages.success(request, 'Carátula de contrato actualizada.')
        return True

    liq = _liquidacion_contrato(contrato)
    com_loc = parse_decimal_monto(request.POST.get('comision_locador', '0'))
    if com_loc <= 0 and liq and liq.comision_locador:
        com_loc = liq.comision_locador
    if com_loc < 0:
        com_loc = Decimal('0')
    # Solo tocar liquidación pendiente: no reescribir una ya cerrada/pagada.
    if liq and (liq.estado or '') == 'pendiente':
        liq.comision_locador = com_loc.quantize(Decimal('0.01'))
        liq.comision_locatario = comision_locatario.quantize(Decimal('0.01'))
        liq.save(update_fields=['comision_locador', 'comision_locatario'])
        _clear_comisiones_caratula_contrato(contrato)
        overrides = dict(request.session.get(CARATULA_COMISIONES_OVERRIDES_KEY, {}))
        overrides.pop(str(contrato.id), None)
        request.session[CARATULA_COMISIONES_OVERRIDES_KEY] = overrides
        request.session.modified = True
        from inmobiliaria.models.comision import asegurar_comisiones_contrato

        movimientos = []
        if contrato.propiedad_id:
            from inmobiliaria.cuotas_imputacion import movimientos_ingreso_contrato

            movimientos = movimientos_ingreso_contrato(contrato)
        movs_op = sorted(movimientos, key=lambda x: (x.fecha, x.id)) if movimientos else []
        base_comisiones = _base_monto_comisiones_caratula(com_loc, comision_locatario)
        asegurar_comisiones_contrato(
            contrato,
            honorarios_monto=base_comisiones,
            movimiento_caja=movs_op[0] if movs_op else None,
        )
    elif liq and (liq.estado or '') != 'pendiente':
        # Liquidación cerrada: no pisar la liquidación, sí alinear historial (salvo pagadas).
        _set_comisiones_override_caratula(request, contrato.id, com_loc, comision_locatario)
        movimientos = []
        if contrato.propiedad_id:
            from inmobiliaria.cuotas_imputacion import movimientos_ingreso_contrato

            movimientos = movimientos_ingreso_contrato(contrato)
        _alinear_comisiones_grabadas_a_caratula_contrato(
            contrato,
            _base_monto_comisiones_caratula(com_loc, comision_locatario),
            movimientos,
        )
    elif comision_locatario > 0 or com_loc > 0:
        _set_comisiones_override_caratula(request, contrato.id, com_loc, comision_locatario)

    messages.success(request, 'Carátula de contrato actualizada.')
    return True


def _nivel_usuario_caratulas(user):
    if getattr(user, 'is_superuser', False):
        return 5
    try:
        return int(getattr(user, 'nivel', 0) or 0)
    except (TypeError, ValueError):
        return 0


def _volver_imprimir_caratula(request, *, reserva_id=None, contrato_id=None):
    """URL y etiqueta del botón Volver en vista de impresión de carátula."""
    from inmobiliaria.views import _validar_url_volver_recibo, _url_volver_desde_imprimir_caratula

    explicit = _validar_url_volver_recibo((request.GET.get('next') or '').strip(), request)
    if explicit:
        return explicit, 'Volver'
    if _nivel_usuario_caratulas(request.user) >= 4:
        if reserva_id:
            return reverse('inmobiliaria:caratula_reserva', args=[reserva_id]), 'Volver a la carátula'
        if contrato_id:
            return reverse('inmobiliaria:caratula_contrato', args=[contrato_id]), 'Volver a la carátula'
    return reverse('inmobiliaria:dashboard'), 'Volver al menú'


def _resumen_liquidacion_caratula(*, reserva=None, contrato=None, liquidacion=None, sucursal=None):
    """
    Cuadro estilo «crear liquidación»: total operación, propietario (depto), oficina, cochera, gastos, neto.
    Si hay liquidación guardada usa esos montos; si no, sugiere según la operación pendiente.
    """
    # Contratos sin liquidación: no correr el pipeline pesado de gastos pendientes
    # (N+1 de movimientos por reserva/cuota). El resumen de cuotas ya cubre el estado.
    if contrato is not None and liquidacion is None and reserva is None:
        return {'tiene_datos': False}

    if liquidacion:
        gastos_qs = liquidacion.gastos.filter(aceptado=True).order_by('fecha_gasto', 'id')
        gastos_filas = [
            {'descripcion': (g.descripcion or 'Gasto').strip(), 'monto': g.monto}
            for g in gastos_qs
        ]
        monto_prop = Decimal(str(liquidacion.monto_propietario or 0))
        monto_coch = Decimal(str(liquidacion.monto_cochera or 0))
        filas_pago = []
        if monto_prop > 0:
            filas_pago.append({'concepto': 'Monto al propietario (depto)', 'monto': monto_prop})
        monto_fondo = Decimal(str(liquidacion.monto_fondo_mantenimiento or 0))
        monto_gastos = Decimal(str(liquidacion.monto_gastos or 0))
        # Cochera y fondo son ingreso de oficina: no se descuentan del propietario.
        monto_a_pagar = (monto_prop - monto_gastos).quantize(Decimal('0.01'))
        return {
            'tiene_datos': True,
            'desde_liquidacion': True,
            'liquidacion_id': liquidacion.id,
            'estado_liquidacion': liquidacion.get_estado_display(),
            'liquidacion_pendiente': liquidacion.estado == 'pendiente',
            'moneda': getattr(liquidacion, 'moneda', 'ARS') or 'ARS',
            'monto_total': liquidacion.monto_total_operacion,
            'monto_propietario': liquidacion.monto_propietario,
            'monto_inmobiliaria': liquidacion.monto_inmobiliaria,
            'monto_cochera': monto_coch,
            'monto_cochera_inquilino': Decimal('0'),
            'monto_fondo': monto_fondo,
            'monto_gastos': monto_gastos,
            'monto_a_pagar': monto_a_pagar,
            'subtotal_propietario': monto_prop,
            'total_descontado': monto_gastos,
            'ingresos_oficina': (monto_coch + monto_fondo).quantize(Decimal('0.01')),
            'filas_pago': filas_pago,
            'gastos_filas': gastos_filas,
        }

    if not sucursal:
        return {'tiene_datos': False}

    from inmobiliaria.views import _operaciones_gastos_pendientes_data

    propiedad = None
    if reserva is not None:
        propiedad = reserva.propiedad
    elif contrato is not None:
        propiedad = contrato.propiedad

    if not propiedad:
        return {'tiene_datos': False}

    # Reservas por día: siempre calcular toma×días / 70-30 (no depender del listado de pendientes).
    if reserva is not None and reserva.precio_total:
        from inmobiliaria.neto_propietario_movimiento import reparto_liquidacion_reserva_por_dia

        total, prop, inm, _hay_toma = reparto_liquidacion_reserva_por_dia(reserva)
        total, prop, inm, coch, fondo = reserva.montos_liquidacion_efectivos(total, prop, inm)
        coch_inq = Decimal(str(getattr(reserva, 'liq_monto_cochera_inquilino', None) or 0)).quantize(
            Decimal('0.01')
        )
        return {
            'tiene_datos': True,
            'desde_liquidacion': False,
            'liquidacion_id': None,
            'estado_liquidacion': None,
            'moneda': (getattr(reserva, 'moneda', None) or 'ARS'),
            'monto_total': total,
            'monto_propietario': prop,
            'monto_inmobiliaria': inm,
            'monto_cochera': coch,
            'monto_cochera_inquilino': coch_inq,
            'monto_fondo': fondo,
            'monto_gastos': Decimal('0'),
            'monto_a_pagar': prop.quantize(Decimal('0.01')),
            'subtotal_propietario': prop,
            'total_descontado': Decimal('0'),
            'ingresos_oficina': (coch + fondo + coch_inq).quantize(Decimal('0.01')),
            'filas_pago': [
                {
                    'concepto': f'Reserva #{reserva.id}',
                    'monto': prop,
                }
            ],
            'gastos_filas': [],
        }

    data = _operaciones_gastos_pendientes_data(propiedad, sucursal)
    op_match = None
    for op in data.get('operaciones') or []:
        if contrato is not None:
            if op.get('tipo') == 'contrato_cuota':
                try:
                    if (
                        int(op.get('contrato_id') or 0) == contrato.id
                        and op.get('incluible') is not False
                    ):
                        op_match = op
                        break
                except (TypeError, ValueError):
                    continue
            elif op.get('tipo') == 'contrato':
                try:
                    if int(op.get('id')) == contrato.id:
                        op_match = op
                        break
                except (TypeError, ValueError):
                    continue

    if not op_match:
        return {'tiene_datos': False}

    total = Decimal(str(op_match.get('monto_total') or 0))
    prop = Decimal(str(op_match.get('monto_propietario') or 0))
    inm = Decimal(str(op_match.get('monto_inmobiliaria') or 0))
    if inm <= 0 and total > prop:
        inm = (total - prop).quantize(Decimal('0.01'))

    coch = Decimal('0')
    fondo = Decimal('0')

    return {
        'tiene_datos': True,
        'desde_liquidacion': False,
        'liquidacion_id': None,
        'estado_liquidacion': None,
        'moneda': (op_match.get('moneda') or getattr(contrato, 'moneda', 'ARS') or 'ARS'),
        'monto_total': total,
        'monto_propietario': prop,
        'monto_inmobiliaria': inm,
        'monto_cochera': coch,
        'monto_cochera_inquilino': Decimal('0'),
        'monto_fondo': fondo,
        'monto_gastos': Decimal('0'),
        'monto_a_pagar': prop.quantize(Decimal('0.01')),
        'subtotal_propietario': prop,
        'total_descontado': Decimal('0'),
        'ingresos_oficina': (coch + fondo).quantize(Decimal('0.01')),
        'filas_pago': [
            {
                'concepto': (op_match.get('descripcion') or 'Operación').strip(),
                'monto': prop,
            }
        ],
        'gastos_filas': [],
    }


def _ctx_liquidacion_operacion(
    *,
    reserva=None,
    contrato=None,
    cuotas_enriquecidas=None,
    movimientos=None,
    estado_op_princ=None,
):
    """Enlace a crear o ver liquidación del propietario para esta operación."""
    ctx = {
        'liquidacion_operacion': None,
        'url_liquidacion_operacion': None,
        'url_liquidacion_pendiente': None,
        'etiqueta_liquidacion_operacion': 'Liquidar operación',
        'etiqueta_liquidacion_pendiente': None,
        'resumen_liquidacion': {'tiene_datos': False},
    }
    if reserva is not None:
        from inmobiliaria.liquidacion_operacion import saldo_liquidacion_reserva

        saldo = saldo_liquidacion_reserva(reserva)
        liqs = saldo['liquidaciones']
        ultima = liqs[-1] if liqs else None
        if ultima:
            ctx['liquidacion_operacion'] = ultima
            ctx['url_liquidacion_operacion'] = reverse(
                'inmobiliaria:detalle_liquidacion', args=[ultima.id]
            )
            if saldo['completa']:
                ctx['etiqueta_liquidacion_operacion'] = f'Ver liquidación #{ultima.id}'
            else:
                ctx['url_liquidacion_operacion'] = reverse(
                    'inmobiliaria:crear_liquidacion_reserva', args=[reserva.id]
                )
                ctx['etiqueta_liquidacion_operacion'] = 'Liquidar parte pendiente'
                ctx['url_liquidacion_pendiente'] = reverse(
                    'inmobiliaria:detalle_liquidacion', args=[ultima.id]
                )
                ctx['etiqueta_liquidacion_pendiente'] = f'Ver última liq. #{ultima.id}'
        else:
            ctx['url_liquidacion_operacion'] = reverse(
                'inmobiliaria:crear_liquidacion_reserva', args=[reserva.id]
            )
        resumen = _resumen_liquidacion_caratula(
            reserva=reserva,
            liquidacion=ultima,
            sucursal=reserva.sucursal,
        )
        # Siempre enriquecer con estado de liquidaciones parciales
        if resumen.get('tiene_datos'):
            resumen['liquidaciones_parciales'] = [
                {
                    'id': liq.id,
                    'estado': liq.get_estado_display(),
                    'monto_propietario': liq.monto_propietario,
                    'monto_a_pagar': liq.monto_a_pagar,
                    'url': reverse('inmobiliaria:detalle_liquidacion', args=[liq.id]),
                }
                for liq in liqs
            ]
            resumen['monto_propietario_liquidado'] = saldo['liquidado']
            resumen['monto_propietario_pendiente'] = saldo['pendiente']
            resumen['monto_propietario_corresponde'] = saldo['corresponde']
            resumen['liquidacion_completa'] = saldo['completa']
            resumen['tiene_liquidaciones'] = saldo['tiene_liquidaciones']
            if saldo['tiene_liquidaciones']:
                resumen['desde_liquidacion'] = True
                resumen['liquidacion_id'] = ultima.id if ultima else None
                from inmobiliaria.liquidacion_operacion import montos_reparto_reserva_para_caratula

                total, prop, inm, coch, fondo = montos_reparto_reserva_para_caratula(reserva)
                coch_inq = Decimal(str(getattr(reserva, 'liq_monto_cochera_inquilino', None) or 0)).quantize(
                    Decimal('0.01')
                )
                resumen['monto_total'] = total
                resumen['monto_propietario'] = prop
                resumen['monto_inmobiliaria'] = inm
                resumen['monto_cochera'] = coch
                resumen['monto_cochera_inquilino'] = coch_inq
                resumen['monto_fondo'] = fondo
                resumen['ingresos_oficina'] = (coch + fondo + coch_inq).quantize(Decimal('0.01'))
                resumen['monto_propietario_corresponde'] = saldo['corresponde']
                resumen['subtotal_propietario'] = saldo['corresponde']

                if not saldo['completa']:
                    resumen['estado_liquidacion'] = (
                        f'Parcial — pendiente {saldo["pendiente"]}'
                    )
                    resumen['liquidacion_pendiente'] = True
                    filas_pago = [
                        {
                            'concepto': f'Liquidación #{liq.id}',
                            'monto': Decimal(str(liq.monto_propietario or 0)),
                        }
                        for liq in liqs
                        if Decimal(str(liq.monto_propietario or 0)) > 0
                    ]
                    if saldo['pendiente'] > 0:
                        filas_pago.append(
                            {
                                'concepto': f'Reserva #{reserva.id} (pendiente)',
                                'monto': saldo['pendiente'],
                            }
                        )
                    resumen['filas_pago'] = filas_pago
                    resumen['monto_a_pagar'] = saldo['pendiente']
                else:
                    resumen['liquidacion_pendiente'] = False
                    resumen['monto_a_pagar'] = Decimal('0.00')
                    # Mantener filas de lo liquidado (desde_liquidacion en _resumen)
                    if not resumen.get('filas_pago'):
                        resumen['filas_pago'] = [
                            {
                                'concepto': f'Liquidación #{liq.id}',
                                'monto': Decimal(str(liq.monto_propietario or 0)),
                            }
                            for liq in liqs
                            if Decimal(str(liq.monto_propietario or 0)) > 0
                        ]
        elif not resumen.get('tiene_datos'):
            # Sin liquidación usable: sugerido por operación.
            resumen = _resumen_liquidacion_caratula(
                reserva=reserva,
                liquidacion=None,
                sucursal=reserva.sucursal,
            )
        ctx['resumen_liquidacion'] = resumen
    elif contrato is not None:
        liq_pendiente = (
            LiquidacionPropietario.objects.filter(contrato=contrato, estado='pendiente')
            .order_by('-id')
            .first()
        )
        resumen_ctr = _resumen_liquidacion_contrato_caratula(
            contrato,
            contrato.sucursal,
            cuotas_list=cuotas_enriquecidas,
            movimientos=movimientos,
        )
        proxima = resumen_ctr.get('proxima_cuota_liquidar')
        if estado_op_princ is None:
            estado_op_princ = _estado_liquidacion_operacion_principal_caratula(
                contrato, contrato.sucursal
            )

        if liq_pendiente:
            ctx['liquidacion_operacion'] = liq_pendiente
            ctx['url_liquidacion_pendiente'] = reverse(
                'inmobiliaria:detalle_liquidacion', args=[liq_pendiente.id]
            )
            ctx['etiqueta_liquidacion_pendiente'] = (
                f'Ver liquidación pendiente #{liq_pendiente.id}'
            )

        if estado_op_princ.get('liq_estado') == 'pendiente' and estado_op_princ.get('url_liquidar'):
            ctx['url_liquidacion_operacion'] = estado_op_princ['url_liquidar']
            ctx['etiqueta_liquidacion_operacion'] = 'Liquidar operación principal'
        elif proxima and proxima.url_liquidar:
            ctx['url_liquidacion_operacion'] = proxima.url_liquidar
            if proxima.es_anticipada_liquidable:
                ctx['etiqueta_liquidacion_operacion'] = (
                    f'Liquidar cuota {proxima.numero_cuota}/{contrato.duracion_meses} (anticipada)'
                )
            else:
                ctx['etiqueta_liquidacion_operacion'] = (
                    f'Liquidar cuota {proxima.numero_cuota}/{contrato.duracion_meses}'
                )
        elif liq_pendiente:
            ctx['url_liquidacion_operacion'] = ctx['url_liquidacion_pendiente']
            ctx['etiqueta_liquidacion_operacion'] = ctx['etiqueta_liquidacion_pendiente']
        else:
            ultima = (
                LiquidacionPropietario.objects.filter(contrato=contrato)
                .exclude(estado='cancelada')
                .order_by('-id')
                .first()
            )
            if ultima and resumen_ctr.get('completo'):
                ctx['liquidacion_operacion'] = ultima
                ctx['url_liquidacion_operacion'] = reverse(
                    'inmobiliaria:detalle_liquidacion', args=[ultima.id]
                )
                ctx['etiqueta_liquidacion_operacion'] = f'Ver liquidación #{ultima.id}'
            elif ultima:
                ctx['liquidacion_operacion'] = ultima
                ctx['url_liquidacion_operacion'] = reverse(
                    'inmobiliaria:crear_liquidacion_contrato', args=[contrato.id]
                )
                ctx['etiqueta_liquidacion_operacion'] = (
                    f'Ver liq. #{ultima.id} · {resumen_ctr["cuotas_liquidadas"]}/'
                    f'{resumen_ctr["total_cuotas"]} meses liquidados'
                )
            else:
                ctx['url_liquidacion_operacion'] = reverse(
                    'inmobiliaria:crear_liquidacion_contrato', args=[contrato.id]
                )
                prox = resumen_ctr.get('proxima_cuota_liquidar')
                if prox:
                    ctx['etiqueta_liquidacion_operacion'] = (
                        f'Liquidar cuota {prox.numero_cuota}/{contrato.duracion_meses}'
                    )
                else:
                    ctx['etiqueta_liquidacion_operacion'] = 'Nueva liquidación'
        ctx['resumen_liquidacion_contrato'] = resumen_ctr
        ctx['resumen_liquidacion'] = _resumen_liquidacion_caratula(
            contrato=contrato,
            liquidacion=ctx['liquidacion_operacion'],
            sucursal=contrato.sucursal,
        )
    return ctx


def _caratula_nombre_cliente(cliente):
    if not cliente:
        return '—'
    ap = (getattr(cliente, 'apellido', None) or '').strip()
    nom = (getattr(cliente, 'nombre', None) or '').strip()
    s = f'{ap}, {nom}'.strip(', ').strip()
    return s if s else '—'


def _tipo_reserva(propiedad):
    if not propiedad:
        return 'Alquiler por día'
    if getattr(propiedad, 'tipo_cliente', None) == 'ESTUDIANTE':
        return 'Estudiante'
    return 'Alquiler por día'


def _formato_miles_ar(val):
    try:
        if val is None:
            return '0'
        n = int(Decimal(str(val)))
        return f'{n:,}'.replace(',', '.')
    except (ValueError, TypeError, ArithmeticError):
        return '0'


def _formato_ficha_legacy(pk):
    if pk is None or pk == '':
        return '—'
    s = str(pk).strip().replace('.', '').replace(',', '')
    if s.isdigit():
        return _formato_miles_ar(int(s))
    return str(pk)


def _formato_importe_us(val):
    """Miles con coma y dos decimales (ej. 320,000.00 como en sistema viejo)."""
    try:
        d = Decimal(str(val or 0)).quantize(Decimal('0.01'))
    except Exception:
        return '0.00'
    neg = d < 0
    d = abs(d)
    whole, frac = f'{d:.2f}'.split('.')
    whole_fmt = f'{int(whole):,}'
    out = f'{whole_fmt}.{frac}'
    return ('-' if neg else '') + out


def _caratula_rotulo_prop_cli(prop, persona_cli):
    letra = '—'
    if prop and getattr(prop, 'propietario', None):
        ap = (prop.propietario.apellido or '').strip()
        if ap:
            letra = ap[0].upper()
    ap_cli = '—'
    if persona_cli:
        x = (persona_cli.apellido or '').strip().upper()
        if x:
            ap_cli = x
    if letra == '—' and ap_cli == '—':
        return '—'
    return f'{letra} - {ap_cli}'


def _tipo_movimiento_codigo_reserva(prop):
    if prop and getattr(prop, 'tipo_cliente', None) == 'ESTUDIANTE':
        return 'invierno'
    return 'alquiler'


def _tipo_movimiento_codigo_contrato(contrato):
    if hasattr(contrato, 'codigo_tipo_movimiento_caratula'):
        return contrato.codigo_tipo_movimiento_caratula()
    dm = contrato.duracion_meses or 0
    if dm == 9:
        return 'invierno'
    if dm >= 9:
        return 'meses_24'
    if dm == 6:
        return 'meses_6'
    return 'otros'


def _tipo_label_contrato_caratula(contrato):
    if hasattr(contrato, 'etiqueta_tipo_operacion_caratula'):
        return contrato.etiqueta_tipo_operacion_caratula()
    dm = int(contrato.duracion_meses or 0)
    if dm == 9:
        return 'Invierno (9 meses)'
    if dm >= 9:
        return '24 meses'
    return f'Contrato {dm} meses'


def _liquidaciones_propiedad_contrato(contrato):
    """Liquidaciones de la propiedad (cache en el contrato para reutilizar en la misma request)."""
    if not contrato or not contrato.propiedad_id:
        return []
    cached = getattr(contrato, '_cache_liqs_propiedad', None)
    if cached is not None:
        return cached
    liqs = list(
        LiquidacionPropietario.objects.filter(propiedad_id=contrato.propiedad_id)
        .exclude(estado='cancelada')
        .order_by('id')
        .only(
            'id',
            'estado',
            'operaciones_incluidas',
            'propiedad_id',
            'contrato_id',
            'reserva_id',
            'fecha_creacion',
            'fecha_procesamiento',
            'comision_locador',
            'comision_locatario',
        )
    )
    contrato._cache_liqs_propiedad = liqs
    return liqs


def _mapa_liquidacion_por_cuota_contrato(contrato):
    """cuota_id → última liquidación que la incluyó."""
    out = {}
    if not contrato or not contrato.propiedad_id:
        return out
    cached = getattr(contrato, '_cache_mapa_liq_cuota', None)
    if cached is not None:
        return cached
    if 'cuotas' in getattr(contrato, '_prefetched_objects_cache', {}):
        cuota_ids = {int(c.id) for c in contrato.cuotas.all()}
    else:
        cuota_ids = set(contrato.cuotas.values_list('id', flat=True))
    for liq in _liquidaciones_propiedad_contrato(contrato):
        for op in liq.operaciones_incluidas or []:
            if not isinstance(op, dict):
                continue
            tlo = (op.get('tipo') or '').lower()
            ids_cuota = []
            if tlo == 'contrato_cuota':
                try:
                    ids_cuota.append(int(op['id']))
                except (TypeError, ValueError, KeyError):
                    pass
            for raw in op.get('cuotas_ids') or op.get('cuota_ids') or []:
                try:
                    ids_cuota.append(int(raw))
                except (TypeError, ValueError):
                    pass
            for cid in ids_cuota:
                if cid in cuota_ids:
                    out[cid] = liq
    contrato._cache_mapa_liq_cuota = out
    return out


def _cuotas_liquidables_contrato(contrato, sucursal, movimientos=None):
    """
    Cuotas que corresponden a liquidar del contrato.
    Incluye cobradas no liquidadas y cuotas anticipadas del plan (cualquier duración).
    """
    from inmobiliaria.views import (
        _cuotas_excluidas_por_liquidaciones_contrato,
        _cuotas_liquidables_para_contrato,
    )

    if not contrato or not contrato.propiedad_id:
        return set()
    cache_key = '_cache_cuotas_liquidables_ids'
    if movimientos is not None and getattr(contrato, cache_key, None) is not None:
        return getattr(contrato, cache_key)
    cuotas_excluidas = _cuotas_excluidas_por_liquidaciones_contrato(contrato.propiedad)
    out = set()
    for cuota, _monto, _parcial, _anticipada in _cuotas_liquidables_para_contrato(
        contrato, cuotas_excluidas, sucursal, movimientos=movimientos
    ):
        out.add(cuota.id)
    if movimientos is not None:
        setattr(contrato, cache_key, out)
    return out


def _cuotas_pendientes_liquidar_contrato(contrato, sucursal):
    """IDs de cuotas incluibles en crear liquidación (aún no liquidadas)."""
    return _cuotas_liquidables_contrato(contrato, sucursal)


def _contrato_al_dia_liquidacion_cobros(contrato):
    """True si todas las cuotas ya cobradas están liquidadas por el total (no solo a cuenta)."""
    from inmobiliaria.views import _cuotas_excluidas_por_liquidaciones_contrato

    if not contrato or not contrato.propiedad_id:
        return False
    excl = _cuotas_excluidas_por_liquidaciones_contrato(contrato.propiedad)
    # Usar prefetch en memoria (evitar .filter() que dispara N+1).
    if 'cuotas' in getattr(contrato, '_prefetched_objects_cache', {}):
        cobradas = [
            c
            for c in contrato.cuotas.all()
            if (c.estado or '') in ('pagada', 'pagada_con_mora')
        ]
    else:
        cobradas = list(contrato.cuotas.filter(estado__in=['pagada', 'pagada_con_mora']))
    if not cobradas:
        return False
    return all(c.id in excl for c in cobradas)


def _ultima_liquidacion_contrato_id(contrato):
    mapa = _mapa_liquidacion_por_cuota_contrato(contrato)
    if not mapa:
        return None
    return max(liq.id for liq in mapa.values())


def _enriquecer_cuotas_liquidacion(cuotas_list, contrato, sucursal, movimientos=None):
    from inmobiliaria.cuotas_imputacion import (
        cuota_ids_mismo_recibo,
        mapa_cuota_ids_por_movimiento,
        mapa_movimientos_recibo_por_cuota_id,
    )
    from inmobiliaria.views import (
        _cuotas_excluidas_por_liquidaciones_contrato,
        _importe_cobrado_cuota_para_liquidacion,
        _mapa_importe_cobrado_cuotas_en_movimientos_caja,
        _movimiento_cobro_liquidable_para_cuota,
    )
    from decimal import Decimal

    # Asegura cache de montos liquidados (parcial vs completa).
    excluidas_completas = _cuotas_excluidas_por_liquidaciones_contrato(contrato.propiedad)
    liquidados = getattr(contrato.propiedad, '_cache_montos_liq_cuota_0', None) or {}

    mapa_liq = _mapa_liquidacion_por_cuota_contrato(contrato)
    liquidables = _cuotas_liquidables_contrato(contrato, sucursal, movimientos=movimientos)
    movs = list(movimientos or [])
    if movs and not any(getattr(c, 'recibos_cobro', None) for c in cuotas_list):
        recibos_map = mapa_movimientos_recibo_por_cuota_id(cuotas_list, movs)
        for c in cuotas_list:
            c.recibos_cobro = recibos_map.get(int(c.id), [])

    # Cobrado en caja por cuota (una sola pasada) → saldo mensual a cobrar.
    ids_impagas = [
        int(c.id) for c in cuotas_list if (c.estado or '') in ('pendiente', 'vencida')
    ]
    mapa_cobrado_caja = {}
    if ids_impagas:
        mapa_cobrado_caja = _mapa_importe_cobrado_cuotas_en_movimientos_caja(
            contrato, ids_impagas, sucursal, movimientos=movs
        )

    cuotas_by_id = {int(c.id): c for c in cuotas_list}
    grupos_liquidar: dict[tuple, int] = {}
    # Un solo mapa de recibo→cuotas (antes se reconstruía por cada cuota liquidable)
    mapa_mov = mapa_cuota_ids_por_movimiento(cuotas_list, movs) if movs else {}
    tol = Decimal('0.05')

    for c in cuotas_list:
        tot_cuota = Decimal(str(c.monto_total or 0)).quantize(Decimal('0.01'))
        if (c.estado or '') in ('pagada', 'pagada_con_mora'):
            c.cobrado_mensual = tot_cuota
            c.saldo_mensual = Decimal('0.00')
        else:
            cred = Decimal(str(getattr(c, 'credito_aplicado', None) or 0))
            caja = Decimal(str(mapa_cobrado_caja.get(int(c.id), 0) or 0))
            cobrado = max(cred, caja)
            if cobrado > tot_cuota:
                cobrado = tot_cuota
            c.cobrado_mensual = cobrado.quantize(Decimal('0.01'))
            c.saldo_mensual = max(Decimal('0.00'), (tot_cuota - cobrado).quantize(Decimal('0.01')))

        liq = mapa_liq.get(c.id)
        slot = liquidados.get(int(c.id)) or {}
        ya_liq = Decimal(str(slot.get('monto') or 0))
        completa = int(c.id) in excluidas_completas
        # Reabrir solo si hay saldo cobrado sin liquidar (pago a cuenta / 2º recibo).
        # No tocar liquidaciones viejas marcadas completas sin monto (ya_liq=0, pagada).
        if completa:
            cobrado = _importe_cobrado_cuota_para_liquidacion(c, sucursal, movimientos=movs)
            saldo_cobrado = cobrado - ya_liq
            if saldo_cobrado > tol and (
                ya_liq > tol or c.estado in ('pendiente', 'vencida')
            ):
                completa = False
                liquidables = set(liquidables) | {int(c.id)}
        c.liq_parcial = bool((liq or ya_liq > tol) and ya_liq > tol and not completa)

        if liq and completa:
            c.liq_estado = 'liquidada'
            c.liquidacion_id = liq.id
            c.liquidacion_estado = liq.get_estado_display()
            c.liquidacion_url = reverse('inmobiliaria:detalle_liquidacion', args=[liq.id])
            c.url_liquidar = None
            c.url_liquidar_mes = None
            c.liquidacion_bloqueo_id = None
            c.es_anticipada_liquidable = False
            c.mostrar_btn_liquidar = False
            c.liq_es_grupo_recibo = False
            c.liq_grupo_recibo_etiqueta = ''
            c.liq_grupo_meses = ''
        elif c.id in liquidables or (liq and not completa) or (ya_liq > tol and not completa):
            # Pendiente (o saldo a cuenta): liquidar desde el recibo de cobranza.
            c.es_anticipada_liquidable = c.estado in ('pendiente', 'vencida') and not getattr(
                c, 'recibos_cobro', None
            ) and ya_liq <= tol
            grupo_ids = cuota_ids_mismo_recibo(
                c,
                cuotas_list,
                movs,
                solo_ids=liquidables or {int(c.id)},
                mapa_mov=mapa_mov,
            )
            if c.es_anticipada_liquidable:
                grupo_ids = [int(c.id)]
            if not grupo_ids:
                grupo_ids = [int(c.id)]
            c.liq_cuotas_grupo_ids = grupo_ids
            c.liq_es_grupo_recibo = len(grupo_ids) > 1
            if c.liq_es_grupo_recibo:
                nums = [int(cuotas_by_id[cid].numero_cuota) for cid in grupo_ids if cid in cuotas_by_id]
                c.liq_grupo_meses = '–'.join(str(n) for n in sorted(nums))
                c.liq_grupo_recibo_etiqueta = f"Meses {c.liq_grupo_meses} (mismo recibo)"
            else:
                c.liq_grupo_meses = ''
                c.liq_grupo_recibo_etiqueta = ''
            grupo_key = tuple(sorted(grupo_ids))
            if grupo_key not in grupos_liquidar:
                grupos_liquidar[grupo_key] = min(
                    grupo_ids,
                    key=lambda cid: int(getattr(cuotas_by_id.get(cid), 'numero_cuota', cid) or cid),
                )
            c.liq_estado = 'pendiente'
            c.liquidacion_id = liq.id if liq else None
            c.liquidacion_estado = liq.get_estado_display() if liq else ''
            c.liquidacion_url = (
                reverse('inmobiliaria:detalle_liquidacion', args=[liq.id]) if liq else None
            )
            c.liquidacion_bloqueo_id = None
            # Siempre ofrecer liquidar SOLO este mes (monto de la cuota).
            c.url_liquidar_mes = (
                reverse('inmobiliaria:crear_liquidacion_contrato', args=[contrato.id])
                + f'?cuotas={int(c.id)}'
            )
            mid = _movimiento_cobro_liquidable_para_cuota(c, sucursal, movimientos=movs)
            if mid:
                c.url_liquidar = (
                    reverse('inmobiliaria:crear_liquidacion_contrato', args=[contrato.id])
                    + f'?movimiento={mid}'
                )
                c.liq_desde_recibo = True
            else:
                qs_cuotas = ','.join(str(x) for x in sorted(grupo_ids))
                c.url_liquidar = (
                    reverse('inmobiliaria:crear_liquidacion_contrato', args=[contrato.id])
                    + f'?cuotas={qs_cuotas}'
                )
                c.liq_desde_recibo = False
            c.mostrar_btn_liquidar = int(c.id) == grupos_liquidar[grupo_key]
        else:
            c.liq_estado = 'espera'
            c.liquidacion_id = None
            c.liquidacion_estado = ''
            c.liquidacion_url = None
            c.url_liquidar = None
            c.url_liquidar_mes = None
            c.liquidacion_bloqueo_id = None
            c.es_anticipada_liquidable = False
            c.mostrar_btn_liquidar = False
            c.liq_es_grupo_recibo = False
            c.liq_grupo_recibo_etiqueta = ''
            c.liq_grupo_meses = ''
            c.liq_desde_recibo = False
        c.es_operacion_principal = False


def _estado_liquidacion_operacion_principal_caratula(contrato, sucursal):
    """Estado de liquidación de honorarios / operación principal (no es una cuota mensual)."""
    from inmobiliaria.views import (
        _fila_operacion_principal_liquidacion,
        _liquidacion_operacion_principal_contrato,
    )

    ctx = {
        'liq_estado': 'espera',
        'liquidacion_id': None,
        'liquidacion_estado': '',
        'liquidacion_url': None,
        'url_liquidar': None,
        'liquidacion_bloqueo_id': None,
    }
    if not contrato or not contrato.propiedad_id:
        return ctx

    liq = _liquidacion_operacion_principal_contrato(contrato)
    if liq:
        ctx.update(
            {
                'liq_estado': 'liquidada',
                'liquidacion_id': liq.id,
                'liquidacion_estado': liq.get_estado_display(),
                'liquidacion_url': reverse('inmobiliaria:detalle_liquidacion', args=[liq.id]),
            }
        )
        return ctx

    if not _fila_operacion_principal_liquidacion(contrato, contrato.propiedad):
        return ctx

    ctx.update(
        {
            'liq_estado': 'pendiente',
            'url_liquidar': (
                reverse('inmobiliaria:crear_liquidacion_contrato', args=[contrato.id])
                + '?principal=1'
            ),
        }
    )
    return ctx


def _resumen_liquidacion_contrato_caratula(contrato, sucursal, cuotas_list=None, movimientos=None):
    """Conteo de cuotas liquidadas vs pendientes de liquidar."""
    if cuotas_list is not None and cuotas_list and hasattr(cuotas_list[0], 'liq_estado'):
        cuotas = list(cuotas_list)
    else:
        cuotas = list(cuotas_list) if cuotas_list is not None else list(
            contrato.cuotas.all().order_by('numero_cuota')
        )
        _enriquecer_cuotas_liquidacion(cuotas, contrato, sucursal, movimientos=movimientos)
    liquidadas = sum(1 for c in cuotas if getattr(c, 'liq_estado', None) == 'liquidada')
    pendientes = sum(1 for c in cuotas if getattr(c, 'liq_estado', None) == 'pendiente')
    proxima = next((c for c in cuotas if getattr(c, 'mostrar_btn_liquidar', False)), None)
    if proxima is None:
        proxima = next((c for c in cuotas if getattr(c, 'liq_estado', None) == 'pendiente'), None)
    return {
        'total_cuotas': len(cuotas),
        'cuotas_liquidadas': liquidadas,
        'cuotas_pendientes_liquidar': pendientes,
        'proxima_cuota_liquidar': proxima,
        'completo': pendientes == 0 and liquidadas > 0,
    }


def _liquidacion_contrato(contrato):
    if not contrato:
        return None
    return (
        LiquidacionPropietario.objects.filter(contrato=contrato)
        .exclude(estado='cancelada')
        .order_by('-id')
        .first()
    )


def _comisiones_override_caratula(request, contrato_id):
    try:
        contrato = ContratoAlquiler.objects.only(
            'caratula_comision_locador', 'caratula_comision_locatario'
        ).get(pk=contrato_id)
    except ContratoAlquiler.DoesNotExist:
        contrato = None
    if contrato is not None:
        out = {}
        if contrato.caratula_comision_locador is not None:
            out['comision_locador'] = contrato.caratula_comision_locador
        if contrato.caratula_comision_locatario is not None:
            out['comision_locatario'] = contrato.caratula_comision_locatario
        if out:
            return out

    overrides = dict(request.session.get(CARATULA_COMISIONES_OVERRIDES_KEY, {}))
    raw = overrides.get(str(contrato_id)) or {}
    out = {}
    for key in ('comision_locador', 'comision_locatario'):
        if raw.get(key) is not None:
            try:
                out[key] = Decimal(str(raw[key])).quantize(Decimal('0.01'))
            except (ArithmeticError, TypeError, ValueError):
                pass
    return out or None


def _persist_comisiones_caratula_contrato(contrato, comision_locador, comision_locatario):
    contrato.caratula_comision_locador = comision_locador.quantize(Decimal('0.01'))
    contrato.caratula_comision_locatario = comision_locatario.quantize(Decimal('0.01'))
    contrato.save(update_fields=['caratula_comision_locador', 'caratula_comision_locatario'])


def _clear_comisiones_caratula_contrato(contrato):
    if (
        contrato.caratula_comision_locador is None
        and contrato.caratula_comision_locatario is None
    ):
        return
    contrato.caratula_comision_locador = None
    contrato.caratula_comision_locatario = None
    contrato.save(update_fields=['caratula_comision_locador', 'caratula_comision_locatario'])


def _set_comisiones_override_caratula(request, contrato_id, comision_locador, comision_locatario):
    contrato = ContratoAlquiler.objects.filter(pk=contrato_id).first()
    if contrato:
        _persist_comisiones_caratula_contrato(contrato, comision_locador, comision_locatario)
    overrides = dict(request.session.get(CARATULA_COMISIONES_OVERRIDES_KEY, {}))
    overrides[str(contrato_id)] = {
        'comision_locador': str(comision_locador.quantize(Decimal('0.01'))),
        'comision_locatario': str(comision_locatario.quantize(Decimal('0.01'))),
    }
    request.session[CARATULA_COMISIONES_OVERRIDES_KEY] = overrides
    request.session.modified = True


def _montos_override_contrato_caratula(request, contrato_id):
    overrides = dict(request.session.get(CARATULA_MONTOS_CONTRATO_OVERRIDES_KEY, {}))
    raw = overrides.get(str(contrato_id)) or {}
    out = {}
    for key in ('senia', 'refuerzo'):
        if raw.get(key) is not None:
            try:
                out[key] = Decimal(str(raw[key])).quantize(Decimal('0.01'))
            except (ArithmeticError, TypeError, ValueError):
                pass
    return out or None


def _set_montos_override_contrato_caratula(request, contrato_id, senia=None, refuerzo=None):
    overrides = dict(request.session.get(CARATULA_MONTOS_CONTRATO_OVERRIDES_KEY, {}))
    data = dict(overrides.get(str(contrato_id)) or {})
    if senia is not None:
        data['senia'] = str(senia.quantize(Decimal('0.01')))
    if refuerzo is not None:
        data['refuerzo'] = str(refuerzo.quantize(Decimal('0.01')))
    overrides[str(contrato_id)] = data
    request.session[CARATULA_MONTOS_CONTRATO_OVERRIDES_KEY] = overrides
    request.session.modified = True


def _senia_inferida_contrato_caratula(movimientos):
    """Monto de seña/reserva inicial inferido de movimientos de ingreso."""
    for mov in movimientos or []:
        concepto = (mov.concepto or '').lower()
        if 'reserva' not in concepto and 'seña' not in concepto and 'sena' not in concepto:
            continue
        try:
            mt = Decimal(str(mov.monto_total or 0))
        except (ArithmeticError, TypeError, ValueError):
            mt = Decimal('0')
        if mt > 0:
            return mt.quantize(Decimal('0.01'))
    return Decimal('0')


def _comisiones_cobradas_contrato(contrato, movimientos=None, liquidacion=None, override=None):
    """Participación (85) y honorarios (25) de la operación principal del contrato."""
    from inmobiliaria.views import (
        _comisiones_sugeridas_primera_cuota_contrato,
        _honorarios_operacion_principal_cobrados_contrato,
        _participacion_operacion_principal_cobrada_contrato,
    )

    movs = list(movimientos or [])
    locador = _participacion_operacion_principal_cobrada_contrato(
        contrato, movs if movs else None
    )
    locatario = _honorarios_operacion_principal_cobrados_contrato(
        contrato, movs if movs else None
    )

    if liquidacion is None:
        liquidacion = _liquidacion_contrato(contrato)
    if liquidacion:
        liq_loc = Decimal(str(getattr(liquidacion, 'comision_locador', None) or 0))
        liq_locat = Decimal(str(getattr(liquidacion, 'comision_locatario', None) or 0))
        if liq_loc > Decimal('0.05'):
            locador = liq_loc.quantize(Decimal('0.01'))
        if liq_locat > Decimal('0.05'):
            if (
                locatario > Decimal('0.05')
                and abs(liq_locat - (locatario * 2)) <= Decimal('0.02')
            ):
                locatario = locatario.quantize(Decimal('0.01'))
            else:
                locatario = liq_locat.quantize(Decimal('0.01'))
    else:
        car_loc = getattr(contrato, 'caratula_comision_locador', None)
        car_locat = getattr(contrato, 'caratula_comision_locatario', None)
        if car_loc is not None:
            locador = Decimal(str(car_loc)).quantize(Decimal('0.01'))
        if car_locat is not None:
            locatario = Decimal(str(car_locat)).quantize(Decimal('0.01'))
        if override:
            if override.get('comision_locador') is not None:
                locador = Decimal(str(override['comision_locador'])).quantize(Decimal('0.01'))
            if override.get('comision_locatario') is not None:
                locatario = Decimal(str(override['comision_locatario'])).quantize(Decimal('0.01'))

    if getattr(contrato, 'operacion_principal', False):
        sugeridas = _comisiones_sugeridas_primera_cuota_contrato(contrato)
        if locador <= Decimal('0.05'):
            locador = Decimal(str(sugeridas.get('comision_locador') or 0)).quantize(Decimal('0.01'))
        if locatario <= Decimal('0.05'):
            locatario = Decimal(str(sugeridas.get('comision_locatario') or 0)).quantize(Decimal('0.01'))

    return locador, locatario


def _filas_honorarios_caratula_contrato(contrato, movimientos=None):
    """Líneas de conceptos cobrados en la operación principal (primer ingreso del contrato)."""
    from inmobiliaria.decimal_utils import parse_decimal_monto
    from inmobiliaria.views import _movimiento_json_conceptos_parsed

    movs_op = sorted(
        [
            m
            for m in (movimientos or [])
            if m.tipo == TipoMovimientoCajaEnum.INGRESO
        ],
        key=lambda x: (x.fecha or datetime.min, x.id),
    )
    if not movs_op and contrato.propiedad_id:
        movs_op = sorted(
            [
                m
                for m in _movimientos_contrato_qs(contrato)[:300]
                if m.tipo == TipoMovimientoCajaEnum.INGRESO
                and m.concepto
                and re.search(rf'Contrato\s*#\s*{contrato.id}\b', m.concepto, re.IGNORECASE)
            ],
            key=lambda x: (x.fecha or datetime.min, x.id),
        )
    if not movs_op:
        return []

    mov = movs_op[0]
    _, conceptos = _movimiento_json_conceptos_parsed(mov)
    recibo = _numero_recibo_desde_movimiento(mov)
    fecha = mov.fecha
    filas = []

    if conceptos:
        for c in conceptos:
            cid = str(c.get('id', c.get('codigo', ''))).strip()
            nombre = (c.get('nombre') or _CONCEPTO_HONORARIOS_LABELS.get(cid) or f'Concepto {cid}').strip()
            imp = parse_decimal_monto(c.get('importe', 0))
            if imp <= Decimal('0.05'):
                continue
            filas.append(
                {
                    'recibo': recibo,
                    'fecha': fecha,
                    'codigo': cid,
                    'concepto': nombre,
                    'importe': imp.quantize(Decimal('0.01')),
                }
            )
    else:
        part = Decimal('0')
        hon = Decimal('0')
        from inmobiliaria.views import (
            _honorarios_cobrados_en_movimiento_contrato,
            _participacion_cobrada_en_movimiento_contrato,
        )

        part = _participacion_cobrada_en_movimiento_contrato(mov)
        hon = _honorarios_cobrados_en_movimiento_contrato(mov)
        if part > Decimal('0.05'):
            filas.append(
                {
                    'recibo': recibo,
                    'fecha': fecha,
                    'codigo': '85',
                    'concepto': _CONCEPTO_HONORARIOS_LABELS['85'],
                    'importe': part,
                }
            )
        if hon > Decimal('0.05'):
            filas.append(
                {
                    'recibo': recibo,
                    'fecha': fecha,
                    'codigo': '25',
                    'concepto': _CONCEPTO_HONORARIOS_LABELS['25'],
                    'importe': hon,
                }
            )

    return filas


def _vendedor_fichaje_contrato_caratula(contrato):
    """Vendedor que fichó la propiedad (comisión fichaje, distinta del productor)."""
    from inmobiliaria.models.comision import vendedor_fichaje_desde_propiedad

    prop = getattr(contrato, 'propiedad', None) if contrato else None
    return vendedor_fichaje_desde_propiedad(
        prop, sucursal=getattr(contrato, 'sucursal', None) if contrato else None
    )


def _label_fichaje_contrato(tipo_fichaje, categoria=None):
    tf = (tipo_fichaje or 'primer').strip().lower()
    base = 'SEGUNDO FICHAJE' if tf == 'segundo' else 'PRIMER FICHAJE'
    cat = (categoria or '').strip().lower()
    if cat in ('invierno', '9'):
        return f'COMIS. VENDEDOR ({base} INVERNO)'
    if cat in ('24', 'largo', 'meses_24', '24_meses', '6', 'meses_6'):
        return f'COMIS. VENDEDOR ({base} 24 MESES)'
    return f'COMIS. VENDEDOR ({base})'


def _categoria_fichaje_contrato(contrato):
    if not contrato:
        return 'dia'
    if hasattr(contrato, 'categoria_tipo_operacion'):
        cat = contrato.categoria_tipo_operacion()
    else:
        dm = int(contrato.duracion_meses or 0)
        cat = 'invierno' if dm == 9 else ('24' if dm >= 9 else 'otro')
    cat = (cat or 'dia').strip().lower()
    if cat in ('6', 'meses_6'):
        return '24'
    return cat


def _pct_fichaje_desde_db_contrato(contrato, vend_fichaje=None):
    from inmobiliaria.models.comision import ROL_COMISION_FICHAJE

    qs = (
        ComisionVendedor.objects.filter(
            contrato=contrato,
            rol_comision=ROL_COMISION_FICHAJE,
        )
        .exclude(estado='cancelada')
        .select_related('vendedor')
        .order_by('-id')
    )
    if vend_fichaje:
        com = qs.filter(vendedor=vend_fichaje).first()
        if com and com.porcentaje_comision and com.porcentaje_comision > 0:
            return com.porcentaje_comision, com.vendedor
    com = qs.first()
    if com and com.porcentaje_comision and com.porcentaje_comision > 0:
        return com.porcentaje_comision, com.vendedor
    return None, None


def _resolver_fichaje_contrato_caratula(contrato):
    """% fichaje, vendedor fichador y metadatos para carátula de contrato."""
    from inmobiliaria.models.persona import Vendedor

    prop = getattr(contrato, 'propiedad', None) if contrato else None
    tipo_fichaje = getattr(prop, 'tipo_fichaje', None) or 'primer'
    cat = _categoria_fichaje_contrato(contrato)
    vend_fichaje = _vendedor_fichaje_contrato_caratula(contrato)

    pct = None
    vend = vend_fichaje
    # Sin fichador en la ficha no se usa una comisión vieja: si no, sigue
    # figurando alguien (ej. Gerónimo) aunque el campo esté vacío.
    if not vend_fichaje:
        return {
            'pct': None,
            'vend': None,
            'tipo_fichaje': tipo_fichaje,
            'cat': cat,
        }
    if vend_fichaje:
        vend_fresh = (
            Vendedor.objects.filter(pk=vend_fichaje.pk).first() if vend_fichaje.pk else vend_fichaje
        )
        if vend_fresh:
            vend = vend_fresh
            pct = vend_fresh.porcentaje_fichaje_efectivo(tipo_fichaje, cat)

    if pct is None or pct <= 0:
        pct_db, vend_db = _pct_fichaje_desde_db_contrato(contrato, vend_fichaje)
        if pct_db and pct_db > 0:
            pct = pct_db
            if not vend and vend_db:
                vend = vend_db

    return {
        'pct': pct,
        'vend': vend,
        'tipo_fichaje': tipo_fichaje,
        'cat': cat,
    }


def _linea_fichaje_contrato_caratula(contrato, base_monto):
    from inmobiliaria.models.comision import ROL_COMISION_FICHAJE

    if not contrato or base_monto <= Decimal('0.05'):
        return None

    info = _resolver_fichaje_contrato_caratula(contrato)
    pct = info.get('pct')
    vend = info.get('vend')
    if not vend or pct is None or pct <= 0:
        return None

    monto = (base_monto * Decimal(str(pct)) / Decimal('100')).quantize(Decimal('0.01'))
    return {
        'label': _label_fichaje_contrato(info['tipo_fichaje'], info['cat']),
        'monto': monto,
        'monto_fmt': _formato_importe_us(monto),
        'porcentaje': pct,
        'rol': ROL_COMISION_FICHAJE,
        'vendedor_nombre': _nombre_productor_papel(vend),
        'vendedor_id': vend.id,
    }


def _pct_productor_contrato_caratula(contrato):
    """Porcentajes del vendedor para calcular comisión del productor sobre honorarios."""
    from inmobiliaria.models.comision import (
        iter_productores_contrato,
        pct_comision_24_meses_vendedor,
        pct_comision_invierno_vendedor,
        propiedad_es_oficina,
    )

    productores = iter_productores_contrato(contrato)
    if not contrato or not productores:
        return {}

    vend = productores[0]
    prop = contrato.propiedad
    fichaje_info = _resolver_fichaje_contrato_caratula(contrato)
    tipo_fichaje = fichaje_info['tipo_fichaje']
    cat = fichaje_info['cat']
    pct_fichaje = fichaje_info['pct']
    vend_fichaje = fichaje_info['vend']
    dm = int(contrato.duracion_meses or 0)
    if cat == 'invierno':
        pct_tipo = pct_comision_invierno_vendedor(vend, prop)
        label_tipo = 'Invierno (prop. oficina)' if propiedad_es_oficina(prop) else 'Invierno'
    elif cat == '24':
        pct_tipo = pct_comision_24_meses_vendedor(vend, prop)
        label_tipo = '24 meses (prop. oficina)' if propiedad_es_oficina(prop) else (
            '24 meses' if dm == 24 else 'Largo plazo'
        )
    else:
        pct_tipo = None
        label_tipo = ''

    productores_pct = []
    for v in productores:
        if cat == 'invierno':
            p = pct_comision_invierno_vendedor(v, prop)
        elif cat == '24':
            p = pct_comision_24_meses_vendedor(v, prop)
        else:
            p = None
        if p is not None and p > 0:
            productores_pct.append(
                {
                    'vendedor_id': v.id,
                    'nombre': _nombre_productor_papel(v),
                    'pct': float(p),
                    'label_tipo': label_tipo,
                }
            )

    fecha_entrada = getattr(contrato, 'fecha_entrada_departamento', None) or contrato.fecha_inicio

    return {
        'tipo_fichaje': tipo_fichaje,
        'pct_fichaje': float(pct_fichaje) if pct_fichaje is not None else None,
        'fichador': _nombre_productor_papel(vend_fichaje),
        'pct_tipo': float(pct_tipo) if pct_tipo is not None else None,
        'label_tipo': label_tipo,
        'categoria': cat,
        'productor': _nombres_productores_operacion(contrato=contrato),
        'productores_pct': productores_pct,
        'fecha_entrada': fecha_entrada.isoformat() if fecha_entrada else None,
        'fecha_entrada_display': fecha_entrada.strftime('%d/%m/%Y') if fecha_entrada else '—',
    }


def _ctx_honorarios_comisiones_caratula_contrato(
    contrato, movimientos=None, liquidacion=None, override=None, puede_editar_fechas=False
):
    from inmobiliaria.decimal_utils import format_monto_argentino
    from inmobiliaria.views import _liquidacion_operacion_principal_contrato

    if liquidacion is None:
        liquidacion = _liquidacion_operacion_principal_contrato(contrato)

    comision_locador, comision_locatario = _comisiones_cobradas_contrato(
        contrato, movimientos, liquidacion=liquidacion, override=override
    )
    base_comisiones = _base_monto_comisiones_caratula(comision_locador, comision_locatario)
    _alinear_comisiones_grabadas_a_caratula_contrato(
        contrato, base_comisiones, movimientos
    )
    sin_fichaje = bool(getattr(contrato, 'sin_fichaje', False))
    comisiones_vendedor = _comisiones_vendedor_contrato_caratula(contrato, base_comisiones)
    _normalizar_lineas_fichaje_caratula(comisiones_vendedor, contrato)
    if sin_fichaje:
        comisiones_vendedor = [cv for cv in comisiones_vendedor if cv.get('rol') != 'fichaje']
    comisiones_fichaje = [cv for cv in comisiones_vendedor if cv.get('rol') == 'fichaje']
    if not comisiones_fichaje and not sin_fichaje:
        linea_fichaje = _linea_fichaje_contrato_caratula(contrato, base_comisiones)
        if linea_fichaje:
            comisiones_vendedor.insert(0, linea_fichaje)
            comisiones_fichaje = [linea_fichaje]
    comisiones_vendedor = _sin_lineas_eliminadas_manual_contrato(comisiones_vendedor, contrato)
    comisiones_fichaje = [cv for cv in comisiones_vendedor if cv.get('rol') == 'fichaje']
    comisiones_productor = [cv for cv in comisiones_vendedor if cv.get('rol') != 'fichaje']
    fecha_def = getattr(contrato, 'fecha_entrada_departamento', None) or contrato.fecha_inicio
    db_map = _mapa_comisiones_db_caratula(contrato=contrato)
    _enriquecer_lineas_comision_fecha_db(
        comisiones_fichaje,
        db_map,
        fecha_default=fecha_def,
    )
    _enriquecer_lineas_comision_fecha_db(
        comisiones_productor,
        db_map,
        fecha_default=fecha_def,
    )
    comision_fichaje_total = sum(
        (Decimal(str(cv.get('monto') or 0)) for cv in comisiones_fichaje),
        Decimal('0'),
    ).quantize(Decimal('0.01'))
    comision_productor_total = sum(
        (
            Decimal(str(cv.get('monto') or 0))
            for cv in comisiones_vendedor
            if cv.get('rol') != 'fichaje'
        ),
        Decimal('0'),
    ).quantize(Decimal('0.01'))

    pct = _pct_productor_contrato_caratula(contrato)
    fecha_def = getattr(contrato, 'fecha_entrada_departamento', None) or contrato.fecha_inicio
    pct['fecha_entrada_input'] = fecha_def.strftime('%Y-%m-%d') if fecha_def else ''
    pct['productor_lineas'] = [
        {
            'comision_id': cv.get('comision_id'),
            'fecha_input': cv.get('fecha_acreditacion_input', ''),
            'label': cv.get('label', ''),
            'pct': float(cv.get('porcentaje') or 0),
        }
        for cv in comisiones_productor
    ]
    pct['puede_editar_fechas'] = bool(puede_editar_fechas)
    fichador_nombre = pct.get('fichador') or ''
    if comisiones_fichaje and comisiones_fichaje[0].get('vendedor_nombre'):
        fichador_nombre = comisiones_fichaje[0].get('vendedor_nombre')
    elif not fichador_nombre:
        vend_fichaje = _vendedor_fichaje_contrato_caratula(contrato)
        if vend_fichaje:
            fichador_nombre = _nombre_productor_papel(vend_fichaje)
    if not (fichador_nombre or '').strip():
        fichador_nombre = _fichador_nombre_caratula(
            getattr(contrato, 'propiedad', None), comisiones_fichaje
        )
    if pct.get('pct_fichaje') is None and comisiones_fichaje:
        pct['pct_fichaje'] = float(comisiones_fichaje[0].get('porcentaje') or 0)
    if sin_fichaje:
        pct['pct_fichaje'] = None
    pct['sin_fichaje'] = sin_fichaje

    from inmobiliaria.models.comision import fecha_acreditacion_compartida_operacion

    fecha_acred = fecha_acreditacion_compartida_operacion(contrato=contrato) or fecha_def

    import json as _json

    return {
        'filas_honorarios': _filas_honorarios_caratula_contrato(contrato, movimientos),
        'comision_locador': comision_locador,
        'comision_locatario': comision_locatario,
        'base_comisiones': base_comisiones,
        'base_comisiones_fmt': format_monto_argentino(base_comisiones),
        'comision_locador_fmt': format_monto_argentino(comision_locador),
        'comision_locatario_fmt': format_monto_argentino(comision_locatario),
        'comisiones_total': (comision_locador + comision_locatario).quantize(Decimal('0.01')),
        'comisiones_total_fmt': format_monto_argentino(comision_locador + comision_locatario),
        'comisiones_vendedor': comisiones_vendedor,
        'comisiones_fichaje': comisiones_fichaje,
        'comisiones_productor': comisiones_productor,
        'comision_fichaje_total': comision_fichaje_total,
        'comision_fichaje_total_fmt': format_monto_argentino(comision_fichaje_total),
        'comision_productor_total': comision_productor_total,
        'comision_productor_total_fmt': format_monto_argentino(comision_productor_total),
        'fichador_nombre': fichador_nombre,
        'sin_fichaje': sin_fichaje,
        'pct_productor': pct,
        'pct_productor_json': _json.dumps(pct),
        'liquidacion_id': getattr(liquidacion, 'id', None),
        'puede_guardar_comisiones': liquidacion is not None,
        'fecha_acreditacion_operacion': (
            fecha_acred.strftime('%Y-%m-%d') if fecha_acred else ''
        ),
        'fecha_acreditacion_operacion_fmt': (
            fecha_acred.strftime('%d/%m/%Y') if fecha_acred else ''
        ),
    }


def _sin_lineas_eliminadas_manual_contrato(lineas, contrato):
    """Quita las líneas calculadas cuya comisión se eliminó a mano en el detalle de comisiones."""
    if not lineas or not contrato:
        return lineas
    eliminadas = set(
        ComisionVendedor.objects.filter(contrato=contrato, eliminada_manual=True).values_list(
            'rol_comision', 'vendedor_id'
        )
    )
    if not eliminadas:
        return lineas
    return [ln for ln in lineas if (ln.get('rol'), ln.get('vendedor_id')) not in eliminadas]


def _comisiones_vendedor_contrato_caratula(contrato, base_monto):
    """
    Líneas de comisión sobre comisión locador + locatario: fichaje al vendedor que fichó
    la propiedad (puede ser distinto del productor); invierno / 24 meses al productor.
    Con varios productores, cada uno cobra sobre su % de participación de la base.
    """
    from inmobiliaria.models.comision import (
        ROL_COMISION_OP_24,
        ROL_COMISION_OP_INVIERNO,
        base_comision_con_participacion,
        iter_productores_contrato,
        mapa_participacion_productores,
        pct_comision_24_meses_vendedor,
        pct_comision_invierno_vendedor,
        propiedad_es_oficina,
    )

    if not contrato or base_monto <= Decimal('0.05'):
        return []

    prop = contrato.propiedad
    lineas = []
    cat = _categoria_fichaje_contrato(contrato)

    linea_fichaje = _linea_fichaje_contrato_caratula(contrato, base_monto)
    if linea_fichaje:
        lineas.append(linea_fichaje)

    productores = iter_productores_contrato(contrato)
    if not productores:
        # Sin productor asignado: si igual hay comisión de productor en BD, mostrarla
        lineas.extend(_lineas_comision_productor_desde_db_contrato(contrato, base_monto))
        return lineas

    if cat == 'invierno':
        rol_productor = ROL_COMISION_OP_INVIERNO
        label_base = 'COMIS. VENDEDOR (INVIERNO — PROP. OFICINA)' if propiedad_es_oficina(prop) else 'COMIS. VENDEDOR (INVIERNO)'
    elif cat == '24':
        rol_productor = ROL_COMISION_OP_24
        dm = int(contrato.duracion_meses or 0)
        if propiedad_es_oficina(prop):
            label_base = 'COMIS. VENDEDOR (24 MESES — PROP. OFICINA)' if dm == 24 else 'COMIS. VENDEDOR (LARGO PLAZO — PROP. OFICINA)'
        else:
            label_base = 'COMIS. VENDEDOR (24 MESES)' if dm == 24 else 'COMIS. VENDEDOR (LARGO PLAZO)'
    else:
        return lineas

    part_map = mapa_participacion_productores(contrato=contrato)
    for vend in productores:
        if cat == 'invierno':
            pct = pct_comision_invierno_vendedor(vend, prop)
        else:
            pct = pct_comision_24_meses_vendedor(vend, prop)
        if pct is not None and pct > 0:
            part = part_map.get(vend.id, Decimal('100'))
            base_parte = base_comision_con_participacion(base_monto, part)
            monto = (base_parte * Decimal(str(pct)) / Decimal('100')).quantize(Decimal('0.01'))
            n = len(productores)
            label = label_base
            if n > 1:
                label = f'{label_base} ({part}% op.)'
            lineas.append(
                {
                    'label': label,
                    'monto': monto,
                    'monto_fmt': _formato_importe_us(monto),
                    'porcentaje': pct,
                    'participacion': part,
                    'rol': rol_productor,
                    'vendedor_nombre': _nombre_productor_papel(vend),
                    'vendedor_id': vend.id,
                }
            )
    if not any(ln.get('rol') != 'fichaje' for ln in lineas):
        lineas.extend(_lineas_comision_productor_desde_db_contrato(contrato, base_monto))
    return lineas


def _lineas_comision_productor_desde_db_contrato(contrato, base_monto):
    """Líneas de productor desde ComisionVendedor cuando no se pueden recalcular."""
    from inmobiliaria.models.comision import ROLES_COMISION_PRODUCTOR

    qs = (
        ComisionVendedor.objects.filter(
            contrato=contrato,
            rol_comision__in=ROLES_COMISION_PRODUCTOR,
        )
        .exclude(estado='cancelada')
        .select_related('vendedor')
        .order_by('id')
    )
    lineas = []
    for c in qs:
        monto = Decimal(str(c.monto_comision or 0))
        if monto <= 0 and c.estado not in ('confirmada', 'pagada'):
            continue
        lineas.append(
            {
                'label': (c.concepto_operacion or 'COMIS. VENDEDOR').strip() or 'COMIS. VENDEDOR',
                'monto': monto,
                'monto_fmt': _formato_importe_us(monto),
                'porcentaje': c.porcentaje_comision,
                'participacion': Decimal('100'),
                'rol': c.rol_comision,
                'vendedor_nombre': _nombre_productor_papel(c.vendedor) if c.vendedor_id else '',
                'vendedor_id': c.vendedor_id,
                'comision_id': c.id,
            }
        )
    return lineas


def _dni_formato_legado(dni):
    if not dni:
        return '0'
    digits = ''.join(c for c in str(dni) if c.isdigit())
    if len(digits) >= 7:
        return _formato_miles_ar(int(digits))
    return str(dni).strip() or '0'


def _domicilio_una_linea(persona):
    if not persona:
        return '—'
    parts = [
        (getattr(persona, 'domicilio', None) or '').strip(),
        (getattr(persona, 'localidad', None) or '').strip(),
        (getattr(persona, 'provincia', None) or '').strip(),
    ]
    s = ', '.join(p for p in parts if p)
    return s if s else '—'


def _propietario_legado(propi):
    """Formato legado: línea 1 = id | apellido nombre; línea 2 = domicilio | CP | localidad."""
    if not propi:
        return {
            'id_fmt': '0',
            'rotulo': '—',
            'ubic': '—',
            'linea1': '—',
            'linea2': '—',
            'nombre_display': '—',
        }
    id_fmt = _formato_miles_ar(propi.id)
    ap = (propi.apellido or '').strip().upper()
    nom = (propi.nombre or '').strip().upper()
    nombre = f'{ap} {nom}'.strip() or '—'
    linea1 = f'{id_fmt} | {nombre}'
    nombre_display = _nombre_propietario_papel(propi)
    dom = (propi.domicilio or '').strip().upper()
    cp = (getattr(propi, 'codigo_postal', None) or '').strip()
    loc = (propi.localidad or '').strip().upper()
    prov = (propi.provincia or '').strip().upper()
    partes = [p for p in (dom, cp, loc or prov) if p]
    linea2 = ' | '.join(partes) if partes else '—'
    rotulo = (ap[:1] if ap else '—')
    return {
        'id_fmt': id_fmt,
        'rotulo': rotulo,
        'ubic': linea2,
        'linea1': linea1,
        'linea2': linea2,
        'nombre_display': nombre_display,
    }


def _turista_legado(cli):
    if not cli:
        return {'dni': '0', 'nombre': '—', 'dom': '—', 'linea1': '—'}
    ap = (cli.apellido or '').strip().upper()
    nom = (cli.nombre or '').strip().upper()
    nombre_fmt = f'{ap} {nom}'.strip() or '—'
    dni_fmt = _dni_formato_legado(cli.dni)
    return {
        'dni': dni_fmt,
        'nombre': nombre_fmt,
        'dom': _domicilio_una_linea(cli).upper(),
        'linea1': f'{dni_fmt} | {nombre_fmt}',
    }


def _origen_operacion_sucursal(sucursal):
    if not sucursal:
        return '1 OFICINA'
    sid = getattr(sucursal, 'id', '') or '1'
    nom = (getattr(sucursal, 'nombre', None) or 'OFICINA').strip().upper()
    return f'{sid} | {nom}'[:48]


def _prop_piso_depto_campos(prop):
    """Piso y depto por separado para formato legado con | entre columnas."""
    if not prop:
        return ('—', '—')
    pi = (prop.piso or '').strip().upper() or '—'
    dep = (prop.departamento or '').strip().upper() or '—'
    return (pi, dep)


def _build_legacy_reserva(
    reserva,
    recibos,
    comisiones,
    saldo_reserva,
    tipo_operacion_str,
    movimientos=None,
):
    prop = reserva.propiedad
    cli = reserva.cliente
    propi = getattr(prop, 'propietario', None) if prop else None
    vend = reserva.vendedor

    recibo_loc, recibo_locat, url_recibo_loc, url_recibo_locat = _recibos_legacy_par(
        movimientos or [],
        recibos,
        sucursal=reserva.sucursal,
        reserva=reserva,
    )

    comision_total = sum(Decimal(str(c.monto_comision or 0)) for c in comisiones)
    from inmobiliaria.models.comision import ROL_COMISION_FICHAJE

    comision_fichaje_total = sum(
        Decimal(str(c.monto_comision or 0))
        for c in comisiones
        if getattr(c, 'rol_comision', None) == ROL_COMISION_FICHAJE
        or (hasattr(c, '_rol_comision_normalizado') and c._rol_comision_normalizado() == ROL_COMISION_FICHAJE)
    )
    comision_productor_total = comision_total - comision_fichaje_total

    pi_disp, dep_disp = _prop_piso_depto_campos(prop)
    piso_dto = '—'
    if prop:
        pi = (prop.piso or '').strip()
        dep = (prop.departamento or '').strip()
        piso_dto = f'{pi}{dep}' if pi and dep else (pi or dep or '—')

    llave_cod = '0'
    if prop:
        raw = (getattr(prop, 'llave', None) or '').strip()
        llave_cod = raw if raw else '0'

    from inmobiliaria.models.comision import iter_productores_reserva

    productores = iter_productores_reserva(reserva)
    if productores:
        productor = ' · '.join(_nombre_productor_papel(v) for v in productores)
        terceros = ' · '.join(_formato_miles_ar(v.id) for v in productores)
    else:
        productor = '—'
        terceros = '0'

    fichador_nombre = '' if getattr(reserva, 'sin_fichaje', False) else _fichador_nombre_caratula(prop, comisiones)

    # Locación mensual es solo para contratos (invierno / 24 meses).
    # En reservas por día no aplica: antes se mostraba precio÷días y confundía.

    tr = _turista_legado(cli)

    return {
        'numero_original': '0',
        'numero_operacion': _formato_miles_ar(reserva.id),
        'fecha_registro': _instante_operacion_reserva(reserva),
        'fecha_registro_con_hora': True,
        'tipo_mov': _tipo_movimiento_codigo_reserva(prop),
        'ficha_prop': _formato_ficha_legacy(prop.id) if prop else '—',
        'dir_prop': (prop.direccion or '—').upper() if prop else '—',
        'piso_depto': piso_dto,
        'prop_piso': pi_disp,
        'prop_depto': dep_disp,
        'codigo_llave': llave_cod,
        'propietario': _propietario_legado(propi),
        'turista': tr,
        'garante_id': tr['dni'],
        'garante_linea': tr['linea1'],
        'garantes_lineas': [],
        'caratula_rotulo': _caratula_rotulo_prop_cli(prop, cli),
        'importe_locacion': _formato_importe_us(reserva.precio_total),
        'senia': _formato_importe_us(reserva.senia),
        'refuerzo': '0.00',
        'fecha_refuerzo': '',
        'deposito': _formato_importe_us(reserva.deposito_garantia),
        'saldo': _formato_importe_us(saldo_reserva),
        'comision_locador': _formato_importe_us(0),
        'comision_locatario': _formato_importe_us(comision_total),
        'comisiones_total': _formato_importe_us(comision_total),
        'moneda': getattr(reserva, 'moneda', None) or 'ARS',
        'simbolo_moneda': 'U$S' if (getattr(reserva, 'moneda', None) or 'ARS') == 'USD' else '$',
        'comisiones_vendedor': [],
        'comision_productor_total': _formato_importe_us(comision_productor_total),
        'comision_fichaje_total': _formato_importe_us(comision_fichaje_total),
        'fichador_nombre': fichador_nombre,
        'recibo_locador': recibo_loc,
        'recibo_locatario': recibo_locat,
        'url_recibo_locador': url_recibo_loc,
        'url_recibo_locatario': url_recibo_locat,
        'productor': productor,
        'terceros': terceros,
        'origen_operacion': _origen_operacion_sucursal(reserva.sucursal),
        'estado_txt': reserva.get_estado_display(),
        'locacion_mensual': '—',
        'muestra_locacion_mensual': False,
        'carpeta': '—',
        'tipo_operacion_str': tipo_operacion_str,
        'marca_depto': _marca_depto_caratula(
            prop, reserva.fecha_inicio, reserva.fecha_fin
        ),
    }


def _ctx_completar_pago_reserva(reserva):
    saldo = Decimal(str(reserva.cuota_pendiente or 0))
    if saldo <= 0:
        saldo = (Decimal(str(reserva.precio_total or 0)) - Decimal(str(reserva.senia or 0)))
    puede = saldo > Decimal('0.005')
    return {
        'saldo_pendiente_pago': saldo,
        'puede_completar_pago': puede,
        'url_completar_pago': (
            reverse('inmobiliaria:finalizar_reserva_nueva', args=[reserva.id]) if puede else None
        ),
        'etiqueta_completar_pago': (
            'Completar pago' if (reserva.senia or 0) > 0 else 'Finalizar reserva'
        ),
    }


def _build_legacy_contrato(
    contrato,
    cuotas,
    tipo_label,
    carpeta_override=None,
    movimientos=None,
    liquidacion=None,
    override=None,
    montos_override=None,
):
    prop = contrato.propiedad
    inq = contrato.inquilino
    propi = getattr(prop, 'propietario', None) if prop else None
    vend = contrato.vendedor

    garantes = list(contrato.garantes.all())
    tr_inq = _turista_legado(inq)
    garantes_lineas = []
    if garantes:
        for g in garantes:
            garantes_lineas.append(_turista_legado(g)['linea1'])
        garante_id = _dni_formato_legado(garantes[0].dni)
        garante_linea = ' · '.join(garantes_lineas)
    elif contrato.garante_dni:
        garante_id = _dni_formato_legado(contrato.garante_dni)
        ap_g = (contrato.garante_apellido or '').strip().upper()
        nom_g = (contrato.garante_nombre or '').strip().upper()
        nom_g_fmt = f'{ap_g} {nom_g}'.strip() or '—'
        garante_linea = f'{garante_id} | {nom_g_fmt}'
        garantes_lineas = [garante_linea]
    else:
        garante_id = ''
        garante_linea = '—'
        garantes_lineas = []

    total_contrato = (contrato.precio_mensual or Decimal(0)) * Decimal(contrato.duracion_meses or 0)
    saldo_cuotas = sum(
        Decimal(str(c.monto_total or 0)) for c in cuotas if getattr(c, 'estado', '') == 'pendiente'
    )

    pi_disp, dep_disp = _prop_piso_depto_campos(prop)
    piso_dto = '—'
    if prop:
        pi = (prop.piso or '').strip()
        dep = (prop.departamento or '').strip()
        piso_dto = f'{pi}{dep}' if pi and dep else (pi or dep or '—')

    llave_cod = '0'
    if prop:
        raw = (getattr(prop, 'llave', None) or '').strip()
        llave_cod = raw if raw else '0'

    from inmobiliaria.decimal_utils import format_monto_argentino
    from inmobiliaria.models.comision import iter_productores_contrato

    productores = iter_productores_contrato(contrato)
    if productores:
        productor = ' · '.join(_nombre_productor_papel(v) for v in productores)
        terceros = ' · '.join(_formato_miles_ar(v.id) for v in productores)
    else:
        productor = '—'
        terceros = '0'

    meses_contrato = int(contrato.duracion_meses or 0)
    recibo_loc, recibo_locat, url_recibo_loc, url_recibo_locat = _recibos_legacy_par(
        movimientos or [],
        [],
        sucursal=contrato.sucursal,
    )

    comision_locador, comision_locatario = _comisiones_cobradas_contrato(
        contrato, movimientos, liquidacion=liquidacion, override=override
    )
    base_comisiones = _base_monto_comisiones_caratula(comision_locador, comision_locatario)
    _alinear_comisiones_grabadas_a_caratula_contrato(
        contrato, base_comisiones, movimientos
    )
    comisiones_vendedor = _comisiones_vendedor_contrato_caratula(contrato, base_comisiones)
    _normalizar_lineas_fichaje_caratula(comisiones_vendedor, contrato)
    sin_fichaje = bool(getattr(contrato, 'sin_fichaje', False))
    if sin_fichaje:
        comisiones_vendedor = [cv for cv in comisiones_vendedor if cv.get('rol') != 'fichaje']
    comisiones_vendedor = _sin_lineas_eliminadas_manual_contrato(comisiones_vendedor, contrato)
    comisiones_fichaje = [cv for cv in comisiones_vendedor if cv.get('rol') == 'fichaje']
    comisiones_total = base_comisiones
    comision_fichaje_total = sum(
        (Decimal(str(cv.get('monto') or 0)) for cv in comisiones_fichaje),
        Decimal('0'),
    ).quantize(Decimal('0.01'))
    comision_productor_total = sum(
        (
            Decimal(str(cv.get('monto') or 0))
            for cv in comisiones_vendedor
            if cv.get('rol') != 'fichaje'
        ),
        Decimal('0'),
    ).quantize(Decimal('0.01'))
    fichador_nombre = ''
    vend_fichaje = _vendedor_fichaje_contrato_caratula(contrato)
    if vend_fichaje:
        fichador_nombre = _nombre_productor_papel(vend_fichaje)
    elif comisiones_fichaje:
        fichador_nombre = comisiones_fichaje[0].get('vendedor_nombre', '')
    if not (fichador_nombre or '').strip():
        fichador_nombre = _fichador_nombre_caratula(prop, comisiones_fichaje)
    if sin_fichaje:
        fichador_nombre = ''

    senia_val = Decimal('0')
    if montos_override and montos_override.get('senia') is not None:
        senia_val = montos_override['senia']
    else:
        senia_val = _senia_inferida_contrato_caratula(movimientos)

    return {
        'numero_original': '0',
        'numero_operacion': _formato_miles_ar(contrato.id),
        # Misma fecha de operación que el listado (con hora de alta si existe).
        'fecha_registro': _instante_operacion_contrato(contrato),
        'fecha_registro_con_hora': bool(getattr(contrato, 'fecha_creacion', None)),
        'tipo_mov': _tipo_movimiento_codigo_contrato(contrato),
        'ficha_prop': _formato_ficha_legacy(prop.id) if prop else '—',
        'dir_prop': (prop.direccion or '—').upper() if prop else '—',
        'piso_depto': piso_dto,
        'prop_piso': pi_disp,
        'prop_depto': dep_disp,
        'codigo_llave': llave_cod,
        'propietario': _propietario_legado(propi),
        'turista': tr_inq,
        'garante_id': garante_id,
        'garante_linea': garante_linea,
        'garantes_lineas': garantes_lineas,
        'caratula_rotulo': _caratula_rotulo_prop_cli(prop, inq),
        'importe_locacion': _formato_importe_us(total_contrato),
        'senia': _formato_importe_us(senia_val),
        'refuerzo': '0.00',
        'fecha_refuerzo': '',
        'deposito': _formato_importe_us(contrato.deposito_garantia),
        'saldo': _formato_importe_us(saldo_cuotas),
        'comision_locador': _formato_importe_us(comision_locador),
        'comision_locatario': _formato_importe_us(comision_locatario),
        'comisiones_total': _formato_importe_us(comisiones_total),
        'comisiones_vendedor': comisiones_vendedor,
        'comision_productor_total': _formato_importe_us(comision_productor_total),
        'comision_fichaje_total': _formato_importe_us(comision_fichaje_total),
        'fichador_nombre': fichador_nombre,
        'recibo_locador': recibo_loc,
        'recibo_locatario': recibo_locat,
        'url_recibo_locador': url_recibo_loc,
        'url_recibo_locatario': url_recibo_locat,
        'productor': productor,
        'terceros': terceros,
        'origen_operacion': _origen_operacion_sucursal(contrato.sucursal),
        'estado_txt': contrato.get_estado_display(),
        'locacion_mensual': format_monto_argentino(contrato.precio_mensual),
        'muestra_locacion_mensual': True,
        'carpeta': _normalizar_carpeta(carpeta_override) if carpeta_override else '—',
        'tipo_operacion_str': tipo_label,
        'marca_depto': _marca_depto_caratula(
            prop, contrato.fecha_inicio, contrato.fecha_fin
        ),
    }


def _tokens_busqueda_caratulas(q):
    """Palabras para buscar persona (soporta 'Apellido, Nombre' o varias palabras)."""
    if not (q or '').strip():
        return []
    tokens = []
    for part in re.split(r'[,;]+', q):
        for t in part.split():
            t = t.strip()
            if len(t) >= 2:
                tokens.append(t)
    if not tokens:
        t = q.strip()
        if t:
            tokens = [t]
    return tokens


def _q_busqueda_persona_caratulas(prefix, tokens):
    """Búsqueda por nombre/apellido; con varias palabras, cada una debe coincidir en algún campo."""
    if not tokens:
        return Q()
    combined = Q()
    for tok in tokens:
        one = (
            Q(**{f'{prefix}__nombre__icontains': tok})
            | Q(**{f'{prefix}__apellido__icontains': tok})
        )
        combined &= one
    return combined


def _q_busqueda_texto_caratulas(q, tokens):
    """Dirección, título, propietario, inquilino/cliente."""
    q_obj = (
        Q(propiedad__direccion__icontains=q)
        | Q(propiedad__ubicacion__icontains=q)
        | Q(propiedad__titulo__icontains=q)
        | Q(propiedad__propietario__nombre__icontains=q)
        | Q(propiedad__propietario__apellido__icontains=q)
        | Q(propiedad__propietario__dni__icontains=q)
        | Q(propiedad__propietario__cuit__icontains=q)
        | Q(propiedad__propietario__email__icontains=q)
    )
    if tokens:
        q_obj |= _q_busqueda_persona_caratulas('propiedad__propietario', tokens)
    if q.isdigit():
        try:
            q_obj |= Q(propiedad__id=int(q))
        except (TypeError, ValueError):
            pass
    return q_obj


def _fecha_local_de_dt(valor):
    if not valor:
        return None
    try:
        if hasattr(valor, 'hour'):
            if timezone.is_naive(valor):
                valor = timezone.make_aware(valor, timezone.get_current_timezone())
            return timezone.localtime(valor).date()
        if hasattr(valor, 'year'):
            return valor
        if hasattr(valor, 'date'):
            return valor.date()
    except Exception:
        return None
    return None


def _mapa_primer_cobro_reservas(reserva_ids, sucursal=None):
    """
    Primer ingreso de caja por reserva (día real de la operación / recibo).
    Devuelve {reserva_id: datetime aware}.
    """
    import re as _re_op

    from inmobiliaria.models.caja import MovimientoCaja, TipoMovimientoCajaEnum

    if not reserva_ids:
        return {}
    ids = {int(x) for x in reserva_ids if x}
    if not ids:
        return {}

    # 1) Recibos vinculados a la reserva
    out = {}
    from inmobiliaria.models import Recibo

    for rid, fmov in (
        Recibo.objects.filter(
            reserva_id__in=ids,
            movimiento_caja__isnull=False,
            movimiento_caja__fecha_eliminacion__isnull=True,
        )
        .values_list('reserva_id', 'movimiento_caja__fecha')
        .order_by('reserva_id', 'movimiento_caja__fecha', 'movimiento_caja__id')
    ):
        rid = int(rid)
        if rid in out or not fmov:
            continue
        if timezone.is_naive(fmov):
            fmov = timezone.make_aware(fmov, timezone.get_current_timezone())
        out[rid] = fmov

    faltan = ids - set(out)
    if not faltan:
        return out

    # 2) Movimientos cuyo concepto menciona Operación N
    qs = MovimientoCaja.objects.filter(
        tipo=TipoMovimientoCajaEnum.INGRESO,
        fecha_eliminacion__isnull=True,
    ).filter(
        Q(concepto__icontains='Operación') | Q(concepto__icontains='Operacion')
    )
    if sucursal is not None:
        qs = qs.filter(sucursal=sucursal)
    qs = qs.order_by('fecha', 'id').only('id', 'fecha', 'concepto')
    for mov in qs.iterator(chunk_size=500):
        m = _re_op.search(r'Operaci[oó]n\s*#?\s*(\d+)', mov.concepto or '', _re_op.I)
        if not m:
            continue
        rid = int(m.group(1))
        if rid not in faltan or rid in out:
            continue
        fmov = mov.fecha
        if not fmov:
            continue
        if timezone.is_naive(fmov):
            fmov = timezone.make_aware(fmov, timezone.get_current_timezone())
        out[rid] = fmov
        if len(out) >= len(ids):
            break
    return out


def _fecha_operacion_reserva(reserva, primer_cobro_dt=None):
    """
    Fecha op. en carátulas: día del cobro/recibo si existe; si no, alta de la reserva.
    """
    if primer_cobro_dt is not None:
        d = _fecha_local_de_dt(primer_cobro_dt)
        if d:
            return d
    cached = getattr(reserva, '_fecha_primer_cobro', None)
    if cached is not None:
        d = _fecha_local_de_dt(cached)
        if d:
            return d
    fc = getattr(reserva, 'fecha_creacion', None)
    if fc:
        try:
            return timezone.localtime(fc).date()
        except Exception:
            return fc.date() if hasattr(fc, 'date') else reserva.fecha_inicio
    return reserva.fecha_inicio


def _instante_operacion_reserva(reserva, primer_cobro_dt=None):
    """Momento real de la operación (cobro) o alta de la reserva."""
    cobro = primer_cobro_dt if primer_cobro_dt is not None else getattr(
        reserva, '_fecha_primer_cobro', None
    )
    if cobro is not None:
        if timezone.is_naive(cobro):
            return timezone.make_aware(cobro, timezone.get_current_timezone())
        try:
            return timezone.localtime(cobro)
        except Exception:
            return cobro
    fc = getattr(reserva, 'fecha_creacion', None)
    if fc:
        try:
            return timezone.localtime(fc)
        except Exception:
            pass
        if timezone.is_aware(fc):
            return fc
        return timezone.make_aware(fc, timezone.get_current_timezone())
    fi = getattr(reserva, 'fecha_inicio', None)
    if fi:
        return timezone.make_aware(
            datetime.combine(fi, datetime.min.time()),
            timezone.get_current_timezone(),
        )
    return timezone.localtime(timezone.now())


def _mapa_primer_cobro_contratos(contrato_ids, sucursal=None):
    """
    Primer ingreso de caja por contrato (día real del recibo / cobranza).
    Devuelve {contrato_id: datetime aware}.
    """
    import re as _re_ct

    from inmobiliaria.models.caja import MovimientoCaja, TipoMovimientoCajaEnum

    if not contrato_ids:
        return {}
    ids = {int(x) for x in contrato_ids if x}
    if not ids:
        return {}

    out = {}
    qs = MovimientoCaja.objects.filter(
        tipo=TipoMovimientoCajaEnum.INGRESO,
        fecha_eliminacion__isnull=True,
    ).filter(
        Q(concepto__icontains='Contrato #') | Q(concepto__icontains='Contrato#')
    )
    if sucursal is not None:
        qs = qs.filter(sucursal=sucursal)
    qs = qs.order_by('fecha', 'id').only('id', 'fecha', 'concepto')
    for mov in qs.iterator(chunk_size=500):
        m = _re_ct.search(r'Contrato\s*#\s*(\d+)\b', mov.concepto or '', _re_ct.I)
        if not m:
            continue
        cid = int(m.group(1))
        if cid not in ids or cid in out:
            continue
        fmov = mov.fecha
        if not fmov:
            continue
        if timezone.is_naive(fmov):
            fmov = timezone.make_aware(fmov, timezone.get_current_timezone())
        out[cid] = fmov
        if len(out) >= len(ids):
            break
    return out


def _fecha_operacion_contrato(contrato, primer_cobro_dt=None):
    """
    Fecha op. en carátulas/registro: día del primer cobro si existe;
    si no, fecha_operacion cargada o alta del contrato.
    """
    if primer_cobro_dt is not None:
        d = _fecha_local_de_dt(primer_cobro_dt)
        if d:
            return d
    cached = getattr(contrato, '_fecha_primer_cobro', None)
    if cached is not None:
        d = _fecha_local_de_dt(cached)
        if d:
            return d
    fo = getattr(contrato, 'fecha_operacion', None)
    if fo:
        return fo
    fc = getattr(contrato, 'fecha_creacion', None)
    if fc:
        try:
            return timezone.localtime(fc).date()
        except Exception:
            return fc.date() if hasattr(fc, 'date') else None
    return None


def _instante_operacion_contrato(contrato, primer_cobro_dt=None):
    """Momento real de la operación (cobro) o alta / fecha_operacion del contrato."""
    cobro = primer_cobro_dt if primer_cobro_dt is not None else getattr(
        contrato, '_fecha_primer_cobro', None
    )
    if cobro is not None:
        if timezone.is_naive(cobro):
            return timezone.make_aware(cobro, timezone.get_current_timezone())
        try:
            return timezone.localtime(cobro)
        except Exception:
            return cobro
    fc = getattr(contrato, 'fecha_creacion', None)
    if fc:
        try:
            return timezone.localtime(fc)
        except Exception:
            pass
        if timezone.is_aware(fc):
            return fc
        return timezone.make_aware(fc, timezone.get_current_timezone())
    fo = getattr(contrato, 'fecha_operacion', None)
    if fo:
        return timezone.make_aware(
            datetime.combine(fo, datetime.min.time()),
            timezone.get_current_timezone(),
        )
    return timezone.localtime(timezone.now())


@login_required
def lista_caratulas(request):
    """Tabla tipo consultorio: tipo, número, fecha, carátula, dirección, piso/depto, ficha."""
    if not _puede_ver_caratulas(request.user):
        return HttpResponseForbidden()
    if request.method == 'POST' and request.POST.get('action') == 'set_carpeta_default':
        _set_carpeta_default(request, request.POST.get('carpeta_default'))
        redirect_to = request.POST.get('redirect_to', '').strip() or reverse('inmobiliaria:lista_caratulas')
        return redirect(redirect_to)
    sucursal = getattr(request.user, 'sucursal', None)
    q = request.GET.get('q', '').strip()
    propiedad_id = (request.GET.get('propiedad_id') or '').strip()
    operacion = request.GET.get('operacion', '').strip()
    tipo_filtro = request.GET.get('tipo', '').strip()
    liquidacion_filtro = request.GET.get('liquidacion', '').strip()
    estado_caratula_filtro = request.GET.get('estado_caratula', '').strip()
    today = timezone.localdate().isoformat()
    raw_desde = request.GET.get('fecha_desde', '').strip()
    raw_hasta = request.GET.get('fecha_hasta', '').strip()
    periodo_completo = request.GET.get('todo') == '1'

    hay_busqueda_previa = bool(q) or bool(operacion) or bool(propiedad_id)
    if periodo_completo or hay_busqueda_previa:
        # Buscar, N° operación o una propiedad: no limitar por Desde/Hasta.
        fecha_desde = ''
        fecha_hasta = ''
    elif raw_desde == '' and raw_hasta == '' and not hay_busqueda_previa:
        fecha_desde = fecha_hasta = today
    elif raw_desde == '' and raw_hasta == '':
        # Búsqueda sin fechas: no volver a imponer «hoy» ni borrar un rango que no mandaron.
        fecha_desde = ''
        fecha_hasta = ''
    else:
        fecha_desde = raw_desde
        fecha_hasta = raw_hasta

    if not sucursal:
        paginator_empty = Paginator([], 40)
        lista_filtros_qs = _query_string_lista_caratulas(
            q=q,
            operacion=operacion,
            fecha_desde=fecha_desde if not periodo_completo else '',
            fecha_hasta=fecha_hasta if not periodo_completo else '',
            tipo_filtro=tipo_filtro,
            liquidacion_filtro=liquidacion_filtro,
            estado_caratula_filtro=estado_caratula_filtro,
            periodo_completo=periodo_completo,
        )
        return render(
            request,
            'inmobiliaria/caratulas/lista.html',
            {
                'error': 'Tu usuario no tiene sucursal asignada.',
                'filas': paginator_empty.page(1),
                'q': q,
                'operacion': operacion,
                'fecha_desde': fecha_desde if not periodo_completo else '',
                'fecha_hasta': fecha_hasta if not periodo_completo else '',
                'tipo_filtro': tipo_filtro,
                'liquidacion_filtro': liquidacion_filtro,
                'estado_caratula_filtro': estado_caratula_filtro,
                'periodo_completo': periodo_completo,
                'hoy': today,
                'carpeta_default': _carpeta_default_actual(request),
                'lista_filtros_qs': lista_filtros_qs,
                'puede_imprimir_caratula': _puede_imprimir_caratula(request.user),
            },
        )

    from inmobiliaria.caja_devolucion_deposito import (
        queryset_contratos_con_operacion,
        queryset_reservas_caratulas,
    )

    operacion_num = None
    if operacion:
        solo_num = re.sub(r'[^0-9]', '', operacion)
        if solo_num:
            try:
                operacion_num = int(solo_num.lstrip('0') or '0')
            except (TypeError, ValueError):
                operacion_num = None

    reservas_base = (
        Reserva.objects.filter(sucursal=sucursal)
        .select_related('cliente', 'propiedad', 'propiedad__propietario', 'vendedor')
        .order_by('-fecha_creacion', '-id')
    )
    # Por N° de operación se muestra la reserva aunque no tenga recibo
    # (pagada sin cobro vinculado, en espera o eliminada).
    if operacion:
        reservas = reservas_base
    else:
        reservas = queryset_reservas_caratulas(reservas_base)
        if q.isdigit():
            try:
                reservas = (reservas | reservas_base.filter(pk=int(q))).distinct()
            except (TypeError, ValueError):
                pass

    if tipo_filtro == 'invierno':
        reservas = reservas.none()
    elif tipo_filtro == '24meses':
        reservas = reservas.none()
    elif tipo_filtro == 'estudiante':
        reservas = reservas.filter(propiedad__tipo_cliente='ESTUDIANTE')
    elif tipo_filtro == 'dia':
        reservas = reservas.exclude(propiedad__tipo_cliente='ESTUDIANTE')

    if operacion:
        reservas = reservas.filter(id=operacion_num) if operacion_num is not None else reservas.none()

    hay_busqueda = bool(q) or bool(operacion) or bool(propiedad_id)
    # El botón Todo, Buscar y N° operación ignoran Desde/Hasta.
    # Sin búsqueda y sin fechas, el listado queda en hoy.
    omitir_filtro_fechas = periodo_completo or (hay_busqueda and not fecha_desde and not fecha_hasta)

    if propiedad_id.isdigit():
        reservas = reservas.filter(propiedad_id=int(propiedad_id))
    elif q:
        tokens = _tokens_busqueda_caratulas(q)
        q_res = _q_busqueda_texto_caratulas(q, tokens)
        q_res |= _q_busqueda_persona_caratulas('cliente', tokens)
        if q.isdigit():
            try:
                q_res |= Q(id=int(q))
            except (TypeError, ValueError):
                pass
        reservas = reservas.filter(q_res)

    dr_desde = None
    dr_hasta = None
    if not omitir_filtro_fechas:
        if fecha_desde:
            try:
                dr_desde = datetime.strptime(fecha_desde, '%Y-%m-%d').date()
            except ValueError:
                pass
        if fecha_hasta:
            try:
                dr_hasta = datetime.strptime(fecha_hasta, '%Y-%m-%d').date()
            except ValueError:
                pass
        if dr_desde and dr_hasta and dr_hasta < dr_desde:
            dr_desde, dr_hasta = dr_hasta, dr_desde
        if dr_desde or dr_hasta:
            # Incluir por alta O por día real del cobro (recibo), no solo fecha de reserva.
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
            from inmobiliaria.models import Recibo

            qs_rec = Recibo.objects.filter(
                reserva_id__isnull=False,
                movimiento_caja__isnull=False,
                movimiento_caja__fecha_eliminacion__isnull=True,
            )
            if sucursal is not None:
                qs_rec = qs_rec.filter(movimiento_caja__sucursal=sucursal)
            if dr_desde:
                qs_rec = qs_rec.filter(
                    movimiento_caja__fecha__gte=_aware_day_start(dr_desde)
                )
            if dr_hasta:
                qs_rec = qs_rec.filter(
                    movimiento_caja__fecha__lt=_aware_day_end_exclusive(dr_hasta)
                )
            ids_cobro.update(
                int(x) for x in qs_rec.values_list('reserva_id', flat=True) if x
            )

            q_fecha = Q(pk__in=ids_cobro) if ids_cobro else Q(pk__in=[])
            if dr_desde and dr_hasta:
                q_fecha |= Q(
                    fecha_creacion__gte=_aware_day_start(dr_desde),
                    fecha_creacion__lt=_aware_day_end_exclusive(dr_hasta),
                )
            elif dr_desde:
                q_fecha |= Q(fecha_creacion__gte=_aware_day_start(dr_desde))
            elif dr_hasta:
                q_fecha |= Q(fecha_creacion__lt=_aware_day_end_exclusive(dr_hasta))
            reservas = reservas.filter(q_fecha)

    if estado_caratula_filtro == 'confirmada':
        reservas = reservas.filter(estado_confirmacion_caratula='confirmada')
    elif estado_caratula_filtro == 'pendiente':
        reservas = reservas.exclude(estado_confirmacion_caratula='confirmada')

    contratos = queryset_contratos_con_operacion(
        ContratoAlquiler.objects.filter(sucursal=sucursal).select_related(
            'propiedad', 'propiedad__propietario', 'inquilino', 'vendedor'
        )
    )
    if tipo_filtro == 'invierno':
        contratos = contratos.filter(
            Q(duracion_meses=9) | Q(precio_segundo_cuatrimestre__gt=0)
        )
    elif tipo_filtro == '24meses':
        contratos = (
            contratos.exclude(duracion_meses=9)
            .exclude(precio_segundo_cuatrimestre__gt=0)
            .filter(duracion_meses__gte=9)
        )
    elif tipo_filtro in ('dia', 'estudiante'):
        contratos = contratos.none()

    if operacion:
        contratos = contratos.filter(id=operacion_num) if operacion_num is not None else contratos.none()

    contratos = contratos.order_by('-fecha_creacion', '-id')

    if propiedad_id.isdigit():
        contratos = contratos.filter(propiedad_id=int(propiedad_id))
    elif q:
        tokens = _tokens_busqueda_caratulas(q)
        q_ctr = _q_busqueda_texto_caratulas(q, tokens)
        q_ctr |= _q_busqueda_persona_caratulas('inquilino', tokens)
        if q.isdigit():
            try:
                q_ctr |= Q(id=int(q))
            except (TypeError, ValueError):
                pass
        contratos = contratos.filter(q_ctr)
    # Fechas de contrato: no filtrar solo por fecha_operacion (puede diferir del cobro).
    # Se amplia en SQL por fecha_operacion/creación y se afina en Python con primer cobro.
    if not omitir_filtro_fechas and (dr_desde or dr_hasta):
        q_ctr_fecha = Q()
        if dr_desde and dr_hasta:
            q_ctr_fecha |= Q(fecha_operacion__gte=dr_desde, fecha_operacion__lte=dr_hasta)
            q_ctr_fecha |= Q(
                fecha_creacion__date__gte=dr_desde,
                fecha_creacion__date__lte=dr_hasta,
            )
        elif dr_desde:
            q_ctr_fecha |= Q(fecha_operacion__gte=dr_desde) | Q(
                fecha_creacion__date__gte=dr_desde
            )
        elif dr_hasta:
            q_ctr_fecha |= Q(fecha_operacion__lte=dr_hasta) | Q(
                fecha_creacion__date__lte=dr_hasta
            )
        contratos = contratos.filter(q_ctr_fecha)

    if estado_caratula_filtro == 'confirmada':
        contratos = contratos.filter(estado_confirmacion_caratula='confirmada')
    elif estado_caratula_filtro == 'pendiente':
        contratos = contratos.exclude(estado_confirmacion_caratula='confirmada')

    if periodo_completo and not hay_busqueda:
        reservas = reservas[:LISTA_CARATULAS_MAX_FILAS]
        contratos = contratos[:LISTA_CARATULAS_MAX_FILAS]

    contratos = contratos.prefetch_related('cuotas')

    # Materializar una sola vez (evita re-evaluar queryset en loops).
    reservas_list = list(reservas)
    contratos_list = list(contratos)

    reserva_ids = [r.id for r in reservas_list]
    cobros_por_reserva = _mapa_primer_cobro_reservas(reserva_ids, sucursal=sucursal)
    for r in reservas_list:
        r._fecha_primer_cobro = cobros_por_reserva.get(int(r.id))

    cobros_por_contrato = _mapa_primer_cobro_contratos(
        [c.id for c in contratos_list], sucursal=sucursal
    )
    for c in contratos_list:
        c._fecha_primer_cobro = cobros_por_contrato.get(int(c.id))

    # Si filtramos por fechas, quedarnos con las cuya Fecha op. real cae en el rango
    # (cobro o alta), no solo las que matchearon el OR amplio de la query.
    if not omitir_filtro_fechas and (dr_desde or dr_hasta):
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
        reserva_ids = [r.id for r in reservas_list]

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

    liq_por_reserva = {}
    if reserva_ids:
        for row in (
            LiquidacionPropietario.objects.filter(reserva_id__in=reserva_ids)
            .exclude(estado='cancelada')
            .order_by('-id')
            .values('reserva_id', 'id', 'estado')
        ):
            if row['reserva_id'] not in liq_por_reserva:
                liq_por_reserva[row['reserva_id']] = {
                    'id': row['id'],
                    'estado': row['estado'],
                }

    # Batch de liquidaciones por propiedad (evita 1 query por contrato).
    prop_ids_contratos = {c.propiedad_id for c in contratos_list if c.propiedad_id}
    liqs_por_propiedad = {pid: [] for pid in prop_ids_contratos}
    if prop_ids_contratos:
        for liq in (
            LiquidacionPropietario.objects.filter(propiedad_id__in=prop_ids_contratos)
            .exclude(estado='cancelada')
            .order_by('id')
            .only(
                'id',
                'estado',
                'operaciones_incluidas',
                'propiedad_id',
                'contrato_id',
                'reserva_id',
                'fecha_creacion',
                'fecha_procesamiento',
                'comision_locador',
                'comision_locatario',
            )
        ):
            liqs_por_propiedad.setdefault(liq.propiedad_id, []).append(liq)
    for c in contratos_list:
        c._cache_liqs_propiedad = liqs_por_propiedad.get(c.propiedad_id, [])

    filas = []

    for r in reservas_list:
        tipo = _tipo_reserva(r.propiedad)
        p = r.propiedad
        piso_dto = ''
        if p:
            pi = (p.piso or '').strip() or '—'
            dep = (p.departamento or '').strip() or '—'
            piso_dto = f'{pi} / {dep}'
        plinea, psub = _etiqueta_propiedad_lista(p)
        liq_info = liq_por_reserva.get(r.id) or {}
        liquidacion_id = liq_info.get('id')
        liquidacion_estado = liq_info.get('estado')
        tiene_liquidacion = liquidacion_id is not None
        if liquidacion_filtro == 'pendiente' and tiene_liquidacion:
            continue
        if liquidacion_filtro == 'liquidada' and not tiene_liquidacion:
            continue
        estado_codigo = 'eliminada' if r.eliminada else (r.estado or '').strip().lower()
        if r.eliminada:
            estado_txt = 'Eliminada'
        elif estado_codigo == 'pagada':
            # «Pagada» de la reserva = cobro de la operación, no pago al propietario.
            estado_txt = 'Cobrada'
        else:
            estado_txt = (
                r.get_estado_display() if hasattr(r, 'get_estado_display') else r.estado
            )
        filas.append(
            {
                'kind': 'reserva',
                'pk': r.id,
                'tipo': tipo,
                'tipo_display': f'Reserva · {tipo}',
                'numero': r.id,
                'numero_display': f'OP {r.id}',
                'fecha': _fecha_operacion_reserva(r, getattr(r, '_fecha_primer_cobro', None)),
                'fecha_operacion': _fecha_operacion_reserva(
                    r, getattr(r, '_fecha_primer_cobro', None)
                ),
                'fecha_desde': getattr(r, 'fecha_inicio', None),
                'fecha_hasta': getattr(r, 'fecha_fin', None),
                'sort_instante': _instante_operacion_reserva(
                    r, getattr(r, '_fecha_primer_cobro', None)
                ),
                'caratula': _caratula_nombre_cliente(r.cliente),
                'propietario_nombre': _nombre_propietario_papel(getattr(p, 'propietario', None) if p else None),
                'propiedad_linea': plinea,
                'propiedad_sub': psub,
                'direccion': p.direccion if p else '—',
                'piso_dto': piso_dto,
                'ficha': p.id if p else '—',
                'importe_locacion': r.precio_total or Decimal('0'),
                'moneda': getattr(r, 'moneda', None) or 'ARS',
                'estado': estado_txt,
                'estado_codigo': estado_codigo,
                'eliminada': bool(r.eliminada),
                'carpeta': '—',
                'tiene_liquidacion': tiene_liquidacion,
                'liquidacion_id': liquidacion_id,
                'liquidacion_estado': liquidacion_estado,
                'liquidacion_pagada': liquidacion_estado == 'pagada',
                'estado_operacion_caratula': getattr(r, 'estado_confirmacion_caratula', 'pendiente') or 'pendiente',
            }
        )

    for c in contratos_list:
        carpeta_hist = _carpeta_guardada_operacion(contrato=c)
        tipo_c = _tipo_label_contrato_caratula(c)
        p = c.propiedad
        piso_dto = ''
        if p:
            pi = (p.piso or '').strip() or '—'
            dep = (p.departamento or '').strip() or '—'
            piso_dto = f'{pi} / {dep}'
        clinea, csub = _etiqueta_propiedad_lista(p)
        liquidacion_id = _ultima_liquidacion_contrato_id(c)
        liquidacion_estado = None
        if liquidacion_id:
            for liq in getattr(c, '_cache_liqs_propiedad', None) or []:
                if getattr(liq, 'id', None) == liquidacion_id:
                    liquidacion_estado = getattr(liq, 'estado', None)
                    break
        tiene_liquidacion = _contrato_al_dia_liquidacion_cobros(c)
        if liquidacion_filtro == 'pendiente' and tiene_liquidacion:
            continue
        if liquidacion_filtro == 'liquidada' and not tiene_liquidacion:
            continue
        filas.append(
            {
                'kind': 'contrato',
                'pk': c.id,
                'tipo': tipo_c,
                'tipo_display': f'Contrato · {tipo_c}',
                'numero': c.id,
                'numero_display': f'CT {c.id}',
                'fecha': _fecha_operacion_contrato(c, getattr(c, '_fecha_primer_cobro', None)),
                'fecha_operacion': _fecha_operacion_contrato(c, getattr(c, '_fecha_primer_cobro', None)),
                'fecha_desde': getattr(c, 'fecha_inicio', None),
                'fecha_hasta': getattr(c, 'fecha_fin', None),
                'sort_instante': _instante_operacion_contrato(
                    c, getattr(c, '_fecha_primer_cobro', None)
                ),
                'caratula': _caratula_nombre_cliente(c.inquilino),
                'propietario_nombre': _nombre_propietario_papel(getattr(p, 'propietario', None) if p else None),
                'propiedad_linea': clinea,
                'propiedad_sub': csub,
                'direccion': p.direccion if p else '—',
                'puede_imprimir_caratula': _contrato_permite_imprimir_caratula(c),
                'piso_dto': piso_dto,
                'ficha': p.id if p else '—',
                # En contratos (24 meses / invierno) se muestra la locación mensual, no el total.
                'importe_locacion': c.precio_mensual or Decimal('0'),
                'moneda': getattr(c, 'moneda', None) or 'ARS',
                'estado': c.get_estado_display() if hasattr(c, 'get_estado_display') else c.estado,
                'estado_codigo': (c.estado or '').strip().lower(),
                'carpeta': carpeta_hist or '—',
                'tiene_liquidacion': tiene_liquidacion,
                'liquidacion_id': liquidacion_id,
                'liquidacion_estado': liquidacion_estado,
                'liquidacion_pagada': liquidacion_estado == 'pagada',
                'estado_operacion_caratula': getattr(c, 'estado_confirmacion_caratula', 'pendiente') or 'pendiente',
            }
        )
    filas.sort(
        key=lambda x: (
            x.get('sort_instante') or timezone.localtime(timezone.now()),
            x.get('numero') or 0,
        ),
        reverse=True,
    )

    total_filas = len(filas)

    paginator = Paginator(filas, 40)
    page = request.GET.get('page', 1)
    try:
        page_obj = paginator.page(page)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages or 1)

    mostrar_fechas = not omitir_filtro_fechas
    lista_filtros_qs = _query_string_lista_caratulas(
        q=q,
        operacion=operacion,
        fecha_desde=fecha_desde if mostrar_fechas else '',
        fecha_hasta=fecha_hasta if mostrar_fechas else '',
        tipo_filtro=tipo_filtro,
        liquidacion_filtro=liquidacion_filtro,
        estado_caratula_filtro=estado_caratula_filtro,
        periodo_completo=periodo_completo,
        propiedad_id=propiedad_id,
    )
    lista_ver_qs = _query_string_lista_caratulas(
        q=q,
        operacion=operacion,
        fecha_desde=fecha_desde if mostrar_fechas else '',
        fecha_hasta=fecha_hasta if mostrar_fechas else '',
        tipo_filtro=tipo_filtro,
        liquidacion_filtro=liquidacion_filtro,
        estado_caratula_filtro=estado_caratula_filtro,
        periodo_completo=periodo_completo,
        page=page_obj.number if page_obj.number > 1 else None,
        propiedad_id=propiedad_id,
    )

    return render(
        request,
        'inmobiliaria/caratulas/lista.html',
        {
            'filas': page_obj,
            'q': q,
            'propiedad_id': propiedad_id if propiedad_id.isdigit() else '',
            'operacion': operacion,
            'fecha_desde': fecha_desde if mostrar_fechas else '',
            'fecha_hasta': fecha_hasta if mostrar_fechas else '',
            'tipo_filtro': tipo_filtro,
            'liquidacion_filtro': liquidacion_filtro,
            'estado_caratula_filtro': estado_caratula_filtro,
            'periodo_completo': periodo_completo,
            'hoy': today,
            'busqueda_activa': hay_busqueda,
            'omitir_filtro_fechas': omitir_filtro_fechas,
            'carpeta_default': _carpeta_default_actual(request),
            'total_filas': total_filas,
            'lista_filtros_qs': lista_filtros_qs,
            'lista_ver_qs': lista_ver_qs,
            'puede_imprimir_caratula': _puede_imprimir_caratula(request.user),
        },
    )


@login_required
def caratula_reserva(request, reserva_id):
    if not _puede_ver_caratulas(request.user):
        return HttpResponseForbidden()
    reserva = get_object_or_404(
        Reserva.objects.select_related(
            'cliente',
            'propiedad',
            'propiedad__propietario',
            'propiedad__fichado_por',
            'vendedor',
            'sucursal',
            'usuario_eliminacion',
        )
        .prefetch_related(
            Prefetch(
                'recibos',
                queryset=Recibo.objects.select_related('movimiento_caja').order_by('-fecha_emision'),
            ),
            Prefetch(
                'comisiones_vendedor',
                queryset=ComisionVendedor.objects.select_related('vendedor').exclude(estado='cancelada'),
            ),
        ),
        pk=reserva_id,
    )
    if reserva.sucursal_id != getattr(request.user, 'sucursal_id', None) and not getattr(
        request.user, 'is_superuser', False
    ):
        return HttpResponseForbidden()

    if request.method == 'POST' and request.POST.get('action') == 'confirmar_operacion_caratula':
        _procesar_confirmar_operacion_caratula(request, reserva=reserva)
        return _redirect_caratula_con_filtros('inmobiliaria:caratula_reserva', reserva_id, request)

    if request.method == 'POST' and request.POST.get('action') == 'desconfirmar_operacion_caratula':
        _procesar_desconfirmar_operacion_caratula(request, reserva=reserva)
        return _redirect_caratula_con_filtros('inmobiliaria:caratula_reserva', reserva_id, request)

    if request.method == 'POST' and request.POST.get('action') == 'anular_operacion_caratula':
        if _procesar_anular_operacion_reserva_caratula(request, reserva):
            return redirect(_url_lista_caratulas_desde_request(request))
        reserva.refresh_from_db()

    # Reparación: operación ya anulada con liquidaciones que quedaron activas (ej. Op 2283).
    if request.method == 'GET' and (
        getattr(reserva, 'eliminada', False)
        or (getattr(reserva, 'estado', None) or '').strip() == 'cancelada'
    ):
        try:
            liqs_reparadas = _reparar_liquidaciones_operacion_ya_anulada(
                reserva, eliminado_por=request.user
            )
            if liqs_reparadas:
                from django.contrib import messages

                nums = ', '.join(f'#{lid}' for lid in liqs_reparadas)
                messages.warning(
                    request,
                    f'La operación está anulada y quedaban liquidaciones activas: '
                    f'se cancelaron {nums}.',
                )
        except Exception:
            logger.exception(
                'No se pudieron reparar liquidaciones de reserva anulada %s',
                reserva.pk,
            )

    if _bloquear_honorarios_caratula_cerrada(request, reserva):
        return _redirect_caratula_con_filtros('inmobiliaria:caratula_reserva', reserva_id, request)

    if request.method == 'POST' and request.POST.get('action') in (
        'agregar_productor_caratula',
        'quitar_productor_caratula',
        'guardar_participaciones_caratula',
    ):
        if _procesar_productores_caratula(request, reserva=reserva):
            return _redirect_caratula_con_filtros('inmobiliaria:caratula_reserva', reserva_id, request)
        reserva.refresh_from_db()

    if request.method == 'POST' and request.POST.get('action') == 'save_fechas_comision_caratula':
        if _procesar_guardar_fechas_comision_caratula(request, reserva=reserva):
            return _redirect_caratula_con_filtros('inmobiliaria:caratula_reserva', reserva_id, request)

    if request.method == 'POST' and request.POST.get('action') in (
        'eliminar_fichaje_caratula',
        'restaurar_fichaje_caratula',
    ):
        _procesar_fichaje_caratula(request, reserva=reserva)
        return _redirect_caratula_con_filtros('inmobiliaria:caratula_reserva', reserva_id, request)

    if request.method == 'POST' and request.POST.get('action') == 'save_caratula_reserva':
        if _guardar_caratula_reserva(request, reserva):
            return _redirect_caratula_con_filtros('inmobiliaria:caratula_reserva', reserva_id, request)
        reserva.refresh_from_db()

    movimientos = _movimientos_operacion_reserva(reserva)
    recibos = list(reserva.recibos.all())

    from inmobiliaria.caja_devolucion_deposito import sincronizar_senia_reserva_desde_movimientos

    try:
        sincronizar_senia_reserva_desde_movimientos(reserva)
        reserva.refresh_from_db()
    except Exception:
        logger.exception(
            'caratula: no se pudo sincronizar seña reserva_id=%s',
            getattr(reserva, 'id', None),
        )

    # Generar/actualizar comisiones aunque no haya movimientos vinculados en caja
    # (p. ej. operación marcada pagada sin cobro con "Operación {id}" en el concepto).
    from inmobiliaria.models.comision import (
        alinear_comisiones_marconi_reserva,
        asegurar_comisiones_reserva,
        es_reserva_marconi,
    )

    asegurar_comisiones_reserva(reserva, movimientos_caja=movimientos)
    # Carátula confirmada congela asegurar_*; Marconi igual debe alinear % del productor.
    if es_reserva_marconi(reserva):
        alinear_comisiones_marconi_reserva(reserva)
    comisiones = _comisiones_visibles_caratula_reserva(reserva)

    from inmobiliaria.models.comision import (
        fecha_acreditacion_compartida_operacion,
        mapa_participacion_productores,
    )
    from inmobiliaria.caja_devolucion_deposito import ya_devolvio_deposito_reserva

    part_map = mapa_participacion_productores(reserva=reserva)
    for c in comisiones:
        c.participacion_operacion_caratula = part_map.get(getattr(c, 'vendedor_id', None))

    # El total de la carátula es lo cobrado (ingresos); la devolución de depósito es egreso aparte.
    total_mov = sum(
        (
            Decimal(str(m.monto_efectivo or 0))
            + Decimal(str(m.monto_cheque or 0))
            + Decimal(str(m.monto_tarjeta or 0))
            + Decimal(str(m.monto_deposito or 0))
        )
        for m in movimientos
        if (getattr(m, 'tipo', None) or '').strip().upper() != TipoMovimientoCajaEnum.EGRESO
    )
    deposito_ya_devuelto = ya_devolvio_deposito_reserva(reserva)

    saldo_reserva = (reserva.precio_total or Decimal('0')) - (reserva.senia or Decimal('0'))
    tipo_op = _tipo_reserva(reserva.propiedad)
    comision_total = sum(Decimal(str(c.monto_comision or 0)) for c in comisiones)
    from inmobiliaria.decimal_utils import format_monto_argentino

    ctx = {
        'reserva': reserva,
        'propiedad': reserva.propiedad,
        'tipo_operacion': tipo_op,
        'movimientos': movimientos,
        'recibos': recibos,
        'comisiones': comisiones,
        'sin_fichaje': bool(getattr(reserva, 'sin_fichaje', False)),
        'tiene_fichaje': any(
            getattr(c, 'rol_comision', None) == 'fichaje' and getattr(c, 'estado', None) != 'cancelada'
            for c in comisiones
        ),
        'fecha_acreditacion_operacion': fecha_acreditacion_compartida_operacion(reserva=reserva),
        'total_movimientos': total_mov,
        'deposito_ya_devuelto': deposito_ya_devuelto,
        'saldo_reserva': saldo_reserva,
        'puede_editar_caratula': _puede_editar_caratula(request.user),
        'puede_imprimir_caratula': _puede_imprimir_caratula(request.user),
        'reserva_estado_choices': Reserva._meta.get_field('estado').choices,
        'edit_montos': {
            'precio_total': format_monto_argentino(reserva.precio_total),
            'senia': format_monto_argentino(reserva.senia),
            'deposito': format_monto_argentino(reserva.deposito_garantia),
            'comision_locatario': format_monto_argentino(comision_total),
        },
        'caratula_legacy': _build_legacy_reserva(
            reserva,
            recibos,
            comisiones,
            saldo_reserva,
            tipo_op,
            movimientos=movimientos,
        ),
        **_ctx_liquidacion_operacion(reserva=reserva),
        **_ctx_completar_pago_reserva(reserva),
        'volver_lista_url': _url_lista_caratulas_desde_request(request),
        **_ctx_estado_operacion_caratula(reserva=reserva, user=request.user),
        **_ctx_productores_operacion(
            reserva=reserva,
            puede_editar=_puede_editar_caratula(request.user),
        ),
    }
    rl = ctx['resumen_liquidacion']
    ctx['edit_montos_liquidacion'] = {
        'monto_propietario': format_monto_argentino(rl.get('monto_propietario') or 0),
        'monto_inmobiliaria': format_monto_argentino(rl.get('monto_inmobiliaria') or 0),
        'monto_cochera': format_monto_argentino(rl.get('monto_cochera') or 0),
        'monto_cochera_inquilino': format_monto_argentino(
            getattr(reserva, 'liq_monto_cochera_inquilino', None)
            if getattr(reserva, 'liq_monto_cochera_inquilino', None) is not None
            else (rl.get('monto_cochera_inquilino') or 0)
        ),
        'monto_fondo': format_monto_argentino(rl.get('monto_fondo') or 0),
    }
    es_admin = _puede_corregir_montos_liquidacion(request.user)
    ctx['puede_editar_liquidacion_resumen'] = bool(
        ctx['puede_editar_caratula']
        and rl.get('tiene_datos')
        and (not rl.get('desde_liquidacion') or es_admin)
    )
    ctx['edicion_montos_solo_caratula'] = bool(
        es_admin and rl.get('desde_liquidacion') and ctx['puede_editar_liquidacion_resumen']
    )
    ctx['form_caratula_reserva_id'] = 'form-editar-caratula-reserva'
    return render(request, 'inmobiliaria/caratulas/detalle_reserva.html', ctx)


def _procesar_add_observacion_cobro(request, contrato):
    from django.contrib import messages
    from inmobiliaria.catalogo_conceptos_caja import q_conceptos_caja_visibles
    from inmobiliaria.decimal_utils import parse_decimal_monto
    from inmobiliaria.models.caja import Concepto
    from inmobiliaria.views import _nombre_concepto_caja

    concepto_raw = (request.POST.get('concepto_caja_id') or request.POST.get('concepto_buscar') or '').strip()
    # Si viene «10 — EDEA» desde el input visible, quedarse con el ID.
    if '—' in concepto_raw or ' - ' in concepto_raw:
        cabeza = concepto_raw.split('—', 1)[0].split(' - ', 1)[0].strip()
        if cabeza:
            concepto_raw = cabeza
    detalle = (request.POST.get('detalle') or '').strip()[:400]
    moneda = (request.POST.get('moneda') or 'ARS').strip().upper()
    if moneda not in ('ARS', 'USD'):
        moneda = 'ARS'
    monto = parse_decimal_monto(request.POST.get('monto', '0'))
    if not concepto_raw:
        messages.error(request, 'Indicá el ID o el nombre del concepto de caja.')
        return False
    if monto is None or monto <= 0:
        messages.error(request, 'El monto debe ser mayor a cero.')
        return False

    fecha = timezone.localdate()
    fecha_raw = (request.POST.get('fecha') or '').strip()
    if fecha_raw:
        for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y'):
            try:
                fecha = datetime.strptime(fecha_raw, fmt).date()
                break
            except ValueError:
                continue
        else:
            messages.error(request, 'Fecha inválida. Usá el formato del calendario.')
            return False

    cuota = None
    try:
        cuota_id = int(request.POST.get('cuota_id') or 0)
    except (TypeError, ValueError):
        cuota_id = 0
    if cuota_id:
        cuota = CuotaMensual.objects.filter(id=cuota_id, contrato_id=contrato.id).first()
        if not cuota:
            messages.error(request, 'Cuota inválida para esta observación.')
            return False
    # cuota opcional: las observaciones se acumulan a nivel contrato

    sucursal = request.user.sucursal
    base_qs = Concepto.objects.filter(q_conceptos_caja_visibles(sucursal))
    concepto = base_qs.filter(id__iexact=concepto_raw).first()
    if not concepto:
        concepto = base_qs.filter(nombre__iexact=concepto_raw).first()
    if not concepto:
        matches = list(base_qs.filter(nombre__icontains=concepto_raw).order_by('nombre', 'id')[:5])
        if len(matches) == 1:
            concepto = matches[0]
        elif len(matches) > 1:
            messages.error(
                request,
                'Hay varios conceptos con ese nombre. Elegí uno de la lista (ID o nombre exacto).',
            )
            return False
    if not concepto:
        messages.error(request, f'No se encontró el concepto «{concepto_raw}» en el catálogo.')
        return False

    concepto_id = str(concepto.id).strip()
    nombre = _nombre_concepto_caja(concepto_id, sucursal) or f'{concepto.id} - {concepto.nombre}'

    ObservacionCobroInquilino.objects.create(
        contrato=contrato,
        cuota=cuota,
        sucursal=sucursal,
        concepto_caja_id=concepto_id,
        concepto_nombre=nombre[:200],
        monto=monto.quantize(Decimal('0.01')),
        moneda=moneda,
        detalle=detalle,
        fecha=fecha,
        estado=ObservacionCobroInquilino.ESTADO_PENDIENTE,
        creado_por=request.user,
    )
    mes_txt = f' (mes {cuota.numero_cuota})' if cuota else ''
    messages.success(
        request,
        f'Observación agregada{mes_txt}. Se acumula en el listado hasta cobrarla al inquilino.',
    )
    return True


def _procesar_delete_observacion_cobro(request, contrato):
    from django.contrib import messages

    try:
        obs_id = int(request.POST.get('observacion_id') or 0)
    except (TypeError, ValueError):
        obs_id = 0
    if not obs_id:
        messages.error(request, 'Observación inválida.')
        return False
    deleted, _ = ObservacionCobroInquilino.objects.filter(
        id=obs_id,
        contrato_id=contrato.id,
        estado=ObservacionCobroInquilino.ESTADO_PENDIENTE,
    ).delete()
    if deleted:
        messages.success(request, 'Observación eliminada.')
    else:
        messages.warning(request, 'No se pudo eliminar (ya cobrada o inexistente).')
    return bool(deleted)


def _url_cobrar_observaciones_contrato(contrato, cuotas_list):
    """Primera cuota útil para abrir cobro de servicios (donde aparecen las observaciones)."""
    if not cuotas_list:
        return ''
    elegida = None
    for c in cuotas_list:
        estado = getattr(c, 'estado', None)
        if estado in ('pendiente', 'vencida') or getattr(c, 'tiene_adelanto_abonado', False):
            elegida = c
            break
    if elegida is None:
        for c in cuotas_list:
            if getattr(c, 'estado', None) in ('pagada', 'pagada_con_mora'):
                elegida = c
                break
    if elegida is None:
        elegida = cuotas_list[0]
    return reverse('inmobiliaria:crear_pago_cuota_operacion', args=[elegida.id]) + '?solo_servicios=1'


def _texto_parece_devolucion_deposito(texto: str) -> bool:
    """True si el texto parece una devolución de depósito (no va en Observaciones)."""
    t = (texto or '').lower()
    if 'devoluc' not in t:
        return False
    return any(x in t for x in ('deposit', 'depósit', 'garant', 'ddg'))


def _adjuntar_observaciones_a_cuotas(contrato, cuotas_list):
    """
    Lista única de impuestos/gastos a cobrar al inquilino (pendientes + cobrados):
    - ObservacionCobroInquilino (cargadas a mano en el modal)
    - Egresos de caja a cargo del inquilino (pendientes y ya cobrados en recibo)
    No incluye devolución de depósito.
    """
    from django.urls import reverse
    from inmobiliaria.views import (
        _egresos_caja_cobrados_inquilino,
        _egresos_caja_pendientes_inquilino,
    )

    items = []
    pendientes_count = 0
    qs = (
        ObservacionCobroInquilino.objects.filter(
            contrato_id=contrato.id,
            estado__in=(
                ObservacionCobroInquilino.ESTADO_PENDIENTE,
                ObservacionCobroInquilino.ESTADO_COBRADO,
            ),
        )
        .select_related('cuota', 'movimiento_cobro')
        .prefetch_related('pagos__movimiento', 'pagos__cuota')
        .order_by('creado_en', 'id')
    )
    for o in qs:
        nombre_obs = (o.concepto_nombre or o.concepto_caja_id or '')[:120]
        detalle_obs = o.detalle or ''
        if _texto_parece_devolucion_deposito(f'{nombre_obs} {detalle_obs}'):
            continue
        cobrada = o.estado == ObservacionCobroInquilino.ESTADO_COBRADO
        if not cobrada:
            pendientes_count += 1
        monto = Decimal(str(o.monto or 0)).quantize(Decimal('0.01'))
        monto_cobrado = Decimal(str(o.monto_cobrado or 0)).quantize(Decimal('0.01'))
        saldo = o.saldo_pendiente

        cobros = []
        for p in o.pagos.all():
            mov = p.movimiento
            cuota_p = p.cuota
            fecha_p = p.fecha
            try:
                if fecha_p and timezone.is_aware(fecha_p):
                    fecha_txt = timezone.localtime(fecha_p).strftime('%d/%m/%Y')
                elif fecha_p:
                    fecha_txt = fecha_p.strftime('%d/%m/%Y')
                else:
                    fecha_txt = '—'
            except Exception:
                fecha_txt = '—'
            recibo = '—'
            url_recibo = ''
            if mov is not None:
                recibo = (
                    getattr(mov, 'comprobante_listado', None)
                    or getattr(mov, 'numero_liquidacion', None)
                    or f'Mov #{mov.id}'
                )
                try:
                    url_recibo = reverse('inmobiliaria:ver_recibo_movimiento', args=[mov.id])
                except Exception:
                    url_recibo = ''
            cuota_txt = '—'
            if cuota_p is not None:
                cuota_txt = f'Cuota {cuota_p.numero_cuota}'
                if getattr(cuota_p, 'fecha_vencimiento', None):
                    cuota_txt += f' ({cuota_p.fecha_vencimiento.strftime("%m/%Y")})'
            cobros.append({
                'fecha': fecha_txt,
                'recibo': str(recibo),
                'url_recibo': url_recibo,
                'cuota': cuota_txt,
                'monto': float(Decimal(str(p.monto or 0))),
            })

        # Legacy: sin historial de pagos, usar último movimiento_cobro / cobrado_en.
        if not cobros and (o.movimiento_cobro_id or o.cobrado_en or monto_cobrado > 0):
            mov = o.movimiento_cobro
            fecha_txt = '—'
            if o.cobrado_en:
                try:
                    fecha_txt = timezone.localtime(o.cobrado_en).strftime('%d/%m/%Y')
                except Exception:
                    fecha_txt = str(o.cobrado_en)[:10]
            elif mov and getattr(mov, 'fecha', None):
                try:
                    fecha_txt = timezone.localtime(mov.fecha).strftime('%d/%m/%Y')
                except Exception:
                    fecha_txt = mov.fecha.strftime('%d/%m/%Y') if hasattr(mov.fecha, 'strftime') else '—'
            recibo = '—'
            url_recibo = ''
            if mov is not None:
                recibo = (
                    getattr(mov, 'comprobante_listado', None)
                    or getattr(mov, 'numero_liquidacion', None)
                    or f'Mov #{mov.id}'
                )
                try:
                    url_recibo = reverse('inmobiliaria:ver_recibo_movimiento', args=[mov.id])
                except Exception:
                    url_recibo = ''
            cuota_txt = '—'
            if o.cuota_id and o.cuota:
                cuota_txt = f'Cuota {o.cuota.numero_cuota}'
                if getattr(o.cuota, 'fecha_vencimiento', None):
                    cuota_txt += f' ({o.cuota.fecha_vencimiento.strftime("%m/%Y")})'
            cobros.append({
                'fecha': fecha_txt,
                'recibo': str(recibo),
                'url_recibo': url_recibo,
                'cuota': cuota_txt,
                'monto': float(monto_cobrado),
            })

        cuota_gasto = '—'
        if o.cuota_id and o.cuota:
            cuota_gasto = f'Cuota {o.cuota.numero_cuota}'
            if getattr(o.cuota, 'fecha_vencimiento', None):
                cuota_gasto += f' ({o.cuota.fecha_vencimiento.strftime("%m/%Y")})'

        items.append({
            'id': o.id,
            'origen': 'observacion',
            'nombre': nombre_obs,
            'detalle': detalle_obs,
            'monto': float(monto),
            'monto_cobrado': float(monto_cobrado),
            'saldo': float(saldo),
            'es_parcial': bool(o.es_parcial),
            'moneda': o.moneda or 'ARS',
            'estado': o.estado,
            'cobrada': cobrada,
            'fecha': (
                (o.fecha or (o.creado_en.date() if o.creado_en else None)).strftime('%d/%m/%Y')
                if (o.fecha or o.creado_en)
                else '—'
            ),
            'cuota_gasto': cuota_gasto,
            'cobros': cobros,
        })

    # Egresos de caja a cargo del inquilino (misma fuente que «Ir a cobrar»).
    prop = getattr(contrato, 'propiedad', None)
    suc = getattr(contrato, 'sucursal', None)
    if prop and suc:
        try:
            for g in _egresos_caja_pendientes_inquilino(prop, suc):
                pendientes_count += 1
                monto = float(g.get('monto') or 0)
                items.append({
                    'id': f"egreso_{g.get('movimiento_id')}",
                    'origen': 'egreso_caja',
                    'movimiento_id': g.get('movimiento_id'),
                    'nombre': (g.get('nombre') or 'Egreso caja')[:120],
                    'detalle': g.get('detalle') or '',
                    'monto': monto,
                    'monto_cobrado': 0.0,
                    'saldo': monto,
                    'es_parcial': False,
                    'moneda': g.get('moneda') or 'ARS',
                    'estado': 'pendiente',
                    'cobrada': False,
                    'fecha': g.get('fecha_display') or '—',
                    'cuota_gasto': '—',
                    'cobros': [],
                })
        except Exception:
            logger.exception(
                '_adjuntar_observaciones: egresos pendientes contrato=%s',
                getattr(contrato, 'id', None),
            )
        try:
            for g in _egresos_caja_cobrados_inquilino(prop, suc):
                monto = float(g.get('monto') or 0)
                cobros = []
                if g.get('recibo') or g.get('url_recibo') or g.get('fecha_cobro'):
                    cobros.append({
                        'fecha': g.get('fecha_cobro') or g.get('fecha_display') or '—',
                        'recibo': g.get('recibo') or '—',
                        'url_recibo': g.get('url_recibo') or '',
                        'cuota': '—',
                        'monto': monto,
                    })
                items.append({
                    'id': f"egreso_{g.get('movimiento_id')}",
                    'origen': 'egreso_caja',
                    'movimiento_id': g.get('movimiento_id'),
                    'nombre': (g.get('nombre') or 'Egreso caja')[:120],
                    'detalle': g.get('detalle') or '',
                    'monto': monto,
                    'monto_cobrado': monto,
                    'saldo': 0.0,
                    'es_parcial': False,
                    'moneda': g.get('moneda') or 'ARS',
                    'estado': 'cobrado',
                    'cobrada': True,
                    'fecha': g.get('fecha_display') or '—',
                    'cuota_gasto': '—',
                    'cobros': cobros,
                })
        except Exception:
            logger.exception(
                '_adjuntar_observaciones: egresos cobrados contrato=%s',
                getattr(contrato, 'id', None),
            )

    for c in cuotas_list or []:
        c.observaciones_pendientes = []
        c.obs_pendientes_count = 0
    return pendientes_count, items


@login_required
def caratula_contrato(request, contrato_id):
    if not _puede_ver_caratulas(request.user):
        return HttpResponseForbidden()

    contrato = get_object_or_404(
        ContratoAlquiler.objects.select_related(
            'propiedad', 'propiedad__propietario', 'propiedad__fichado_por', 'inquilino', 'vendedor', 'sucursal'
        ).prefetch_related(
            Prefetch(
                'cuotas',
                queryset=CuotaMensual.objects.select_related('movimiento').order_by('fecha_vencimiento'),
            ),
            'garantes',
        ),
        pk=contrato_id,
    )
    if contrato.sucursal_id != getattr(request.user, 'sucursal_id', None) and not getattr(
        request.user, 'is_superuser', False
    ):
        return HttpResponseForbidden()

    if contrato.finalizar_si_vencido():
        contrato.refresh_from_db()

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'confirmar_operacion_caratula':
            _procesar_confirmar_operacion_caratula(request, contrato=contrato)
            return _redirect_caratula_con_filtros('inmobiliaria:caratula_contrato', contrato_id, request)
        if action == 'desconfirmar_operacion_caratula':
            _procesar_desconfirmar_operacion_caratula(request, contrato=contrato)
            return _redirect_caratula_con_filtros('inmobiliaria:caratula_contrato', contrato_id, request)
        if _bloquear_honorarios_caratula_cerrada(request, contrato):
            return _redirect_caratula_con_filtros('inmobiliaria:caratula_contrato', contrato_id, request)
        if action in (
            'agregar_productor_caratula',
            'quitar_productor_caratula',
            'guardar_participaciones_caratula',
        ):
            if _procesar_productores_caratula(request, contrato=contrato):
                return _redirect_caratula_con_filtros('inmobiliaria:caratula_contrato', contrato_id, request)
            contrato.refresh_from_db()
        if action == 'save_fechas_comision_caratula':
            if _procesar_guardar_fechas_comision_caratula(request, contrato=contrato):
                return _redirect_caratula_con_filtros('inmobiliaria:caratula_contrato', contrato_id, request)
        if action in ('eliminar_fichaje_caratula', 'restaurar_fichaje_caratula'):
            _procesar_fichaje_caratula(request, contrato=contrato)
            return _redirect_caratula_con_filtros('inmobiliaria:caratula_contrato', contrato_id, request)
        if action == 'save_caratula_contrato':
            if _guardar_caratula_contrato(request, contrato):
                return _redirect_caratula_con_filtros('inmobiliaria:caratula_contrato', contrato_id, request)
            contrato.refresh_from_db()
        if action == 'set_carpeta_contrato':
            _persistir_carpeta_operacion('contrato', contrato_id, request.POST.get('carpeta'))
            return _redirect_caratula_con_filtros('inmobiliaria:caratula_contrato', contrato_id, request)
        if action == 'add_observacion_cobro':
            _procesar_add_observacion_cobro(request, contrato)
            return _redirect_caratula_con_filtros(
                'inmobiliaria:caratula_contrato', contrato_id, request, extra={'obs': '1'}
            )
        if action == 'delete_observacion_cobro':
            _procesar_delete_observacion_cobro(request, contrato)
            return _redirect_caratula_con_filtros(
                'inmobiliaria:caratula_contrato', contrato_id, request, extra={'obs': '1'}
            )
        if action == 'save_comisiones_caratula':
            from django.contrib import messages
            from inmobiliaria.decimal_utils import parse_decimal_monto

            com_loc = parse_decimal_monto(request.POST.get('comision_locador', '0'))
            com_locat = parse_decimal_monto(request.POST.get('comision_locatario', '0'))
            if com_loc < 0:
                com_loc = Decimal('0')
            if com_locat < 0:
                com_locat = Decimal('0')
            liq = _liquidacion_contrato(contrato)
            if liq:
                liq.comision_locador = com_loc.quantize(Decimal('0.01'))
                liq.comision_locatario = com_locat.quantize(Decimal('0.01'))
                liq.save(update_fields=['comision_locador', 'comision_locatario'])
                _clear_comisiones_caratula_contrato(contrato)
                overrides = dict(request.session.get(CARATULA_COMISIONES_OVERRIDES_KEY, {}))
                overrides.pop(str(contrato_id), None)
                request.session[CARATULA_COMISIONES_OVERRIDES_KEY] = overrides
                request.session.modified = True
                from inmobiliaria.models.comision import asegurar_comisiones_contrato

                movs_op = sorted(
                    [
                        m
                        for m in _movimientos_contrato_qs(contrato)[:50]
                        if m.tipo == TipoMovimientoCajaEnum.INGRESO
                        and m.concepto
                        and re.search(
                            rf'Contrato\s*#\s*{contrato.id}\b', m.concepto, re.IGNORECASE
                        )
                    ],
                    key=lambda x: (x.fecha, x.id),
                )
                asegurar_comisiones_contrato(
                    contrato,
                    honorarios_monto=_base_monto_comisiones_caratula(com_loc, com_locat),
                    movimiento_caja=movs_op[0] if movs_op else None,
                )
                messages.success(request, 'Comisiones guardadas en la liquidación.')
            else:
                _set_comisiones_override_caratula(request, contrato_id, com_loc, com_locat)
                messages.success(request, 'Comisiones guardadas para esta carátula.')
            return _redirect_caratula_con_filtros('inmobiliaria:caratula_contrato', contrato_id, request)

    movimientos = []
    if contrato.propiedad_id:
        from inmobiliaria.cuotas_imputacion import movimientos_ingreso_contrato

        movimientos = movimientos_ingreso_contrato(contrato)

    total_mov = sum(
        Decimal(str(m.monto_efectivo or 0))
        + Decimal(str(m.monto_cheque or 0))
        + Decimal(str(m.monto_tarjeta or 0))
        + Decimal(str(m.monto_deposito or 0))
        for m in movimientos
    )

    cuotas_list = list(contrato.cuotas.all()) if hasattr(contrato, 'cuotas') else []
    if cuotas_list:
        from inmobiliaria.cuotas_imputacion import mapa_movimientos_recibo_por_cuota_id

        recibos_por_cuota = mapa_movimientos_recibo_por_cuota_id(cuotas_list, movimientos)
        for c in cuotas_list:
            c.recibos_cobro = recibos_por_cuota.get(int(c.id), [])

    _enriquecer_cuotas_liquidacion(cuotas_list, contrato, contrato.sucursal, movimientos=movimientos)
    obs_pendientes_count, observaciones_contrato = _adjuntar_observaciones_a_cuotas(
        contrato, cuotas_list
    )

    tipo_label = _tipo_label_contrato_caratula(contrato)
    carpeta_guardada = _carpeta_guardada_operacion(contrato=contrato)
    carpeta_actual = carpeta_guardada if carpeta_guardada is not None else _carpeta_default_actual(request)
    from inmobiliaria.views import _liquidacion_operacion_principal_contrato

    liquidacion_hon = _liquidacion_operacion_principal_contrato(contrato)
    override = _comisiones_override_caratula(request, contrato.id)
    honorarios_ctx = _ctx_honorarios_comisiones_caratula_contrato(
        contrato,
        movimientos,
        liquidacion=liquidacion_hon,
        override=override,
        puede_editar_fechas=_puede_editar_caratula(request.user),
    )
    estado_op_princ = _estado_liquidacion_operacion_principal_caratula(contrato, contrato.sucursal)
    honorarios_ctx.update(estado_op_princ)

    # No escribir comisiones en GET: se aseguran al guardar / agregar productor.

    montos_override = _montos_override_contrato_caratula(request, contrato.id)
    caratula_legacy = _build_legacy_contrato(
        contrato,
        cuotas_list,
        tipo_label,
        carpeta_override=carpeta_guardada,
        movimientos=movimientos,
        liquidacion=liquidacion_hon,
        override=override,
        montos_override=montos_override,
    )

    from inmobiliaria.decimal_utils import format_monto_argentino

    total_contrato = (contrato.precio_mensual or Decimal('0')) * Decimal(contrato.duracion_meses or 0)
    senia_display = (
        montos_override.get('senia')
        if montos_override and montos_override.get('senia') is not None
        else _senia_inferida_contrato_caratula(movimientos)
    )

    ctx = {
        'contrato': contrato,
        'propiedad': contrato.propiedad,
        'tipo_label': tipo_label,
        'movimientos': movimientos,
        'total_movimientos': total_mov,
        'cuotas': cuotas_list,
        'honorarios_ctx': honorarios_ctx,
        'comisiones_vendedor': honorarios_ctx.get('comisiones_vendedor') or [],
        'caratula_legacy': caratula_legacy,
        'carpeta_actual': carpeta_actual,
        'carpeta_default': _carpeta_default_actual(request),
        'puede_editar_caratula': _puede_editar_caratula(request.user),
        'puede_imprimir_caratula': (
            _puede_imprimir_caratula(request.user)
            and _contrato_permite_imprimir_caratula(contrato)
        ),
        'edit_montos': {
            'precio_total': format_monto_argentino(total_contrato),
            'senia': format_monto_argentino(senia_display),
            'deposito': format_monto_argentino(contrato.deposito_garantia),
            'comision_locatario': format_monto_argentino(
                honorarios_ctx.get('comision_locatario') or 0
            ),
        },
        'reserva': contrato,
        'reserva_estado_choices': ContratoAlquiler._meta.get_field('estado').choices,
        'form_caratula_contrato_id': 'form-editar-caratula-contrato',
        **_ctx_liquidacion_operacion(
            contrato=contrato,
            cuotas_enriquecidas=cuotas_list,
            movimientos=movimientos,
            estado_op_princ=estado_op_princ,
        ),
        'volver_lista_url': _url_lista_caratulas_desde_request(request),
        **_ctx_estado_operacion_caratula(contrato=contrato, user=request.user),
        **_ctx_productores_operacion(
            contrato=contrato,
            puede_editar=_puede_editar_caratula(request.user),
        ),
        'observaciones_contrato': observaciones_contrato,
        'obs_pendientes_count': obs_pendientes_count,
        'url_cobrar_observaciones': _url_cobrar_observaciones_contrato(contrato, cuotas_list),
        'today': timezone.localdate(),
    }
    return render(request, 'inmobiliaria/caratulas/detalle_contrato.html', ctx)


@login_required
def imprimir_caratula_reserva(request, reserva_id):
    """Vista sólo impresión: formato papel (vendedores operativos tras el recibo)."""
    if not _puede_imprimir_caratula(request.user):
        return HttpResponseForbidden('No tenés permiso para imprimir carátulas.')
    reserva = get_object_or_404(
        Reserva.objects.select_related(
            'cliente', 'propiedad', 'propiedad__propietario', 'propiedad__fichado_por', 'vendedor', 'sucursal'
        ).prefetch_related(
            Prefetch('recibos', queryset=Recibo.objects.order_by('fecha_emision')),
            Prefetch(
                'comisiones_vendedor',
                queryset=ComisionVendedor.objects.select_related('vendedor').exclude(estado='cancelada'),
            ),
        ),
        pk=reserva_id,
    )
    if reserva.sucursal_id != getattr(request.user, 'sucursal_id', None) and not getattr(
        request.user, 'is_superuser', False
    ):
        return HttpResponseForbidden()

    recibos = list(reserva.recibos.all())
    comisiones = list(reserva.comisiones_vendedor.all())
    saldo_reserva = (reserva.precio_total or Decimal('0')) - (reserva.senia or Decimal('0'))
    tipo_op = _tipo_reserva(reserva.propiedad)
    movs_legacy = []
    for mov in _movimientos_reserva_qs(reserva)[:250]:
        if _operacion_en_concepto(mov.concepto, reserva.id):
            movs_legacy.append(mov)
    cl = _build_legacy_reserva(
        reserva,
        recibos,
        comisiones,
        saldo_reserva,
        tipo_op,
        movimientos=movs_legacy,
    )
    filas_contab = _contabilizacion_para_reserva(reserva, recibos)
    suc = reserva.sucursal
    ciudad_ref = 'MAR DEL PLATA'
    if suc:
        ciudad_ref = (getattr(suc, 'localidad', None) or getattr(suc, 'nombre', None) or ciudad_ref).strip().upper()

    fdoc = _instante_operacion_reserva(reserva)
    fdoc_con_hora = bool(getattr(reserva, 'fecha_creacion', None))

    volver_url, volver_label = _volver_imprimir_caratula(request, reserva_id=reserva_id)

    ctx = {
        'es_reserva': True,
        'volver_url': volver_url,
        'volver_label': volver_label,
        'rubro_title': 'ALQUILERES',
        'numero_display': f"Nº OP {_formato_miles_ar(reserva.id)}",
        'llave': cl['codigo_llave'],
        'fecha_documento': fdoc,
        'fecha_documento_con_hora': fdoc_con_hora,
        'tipo_operacion': tipo_op,
        'propiedad_desc': _propiedad_desc_corta(reserva.propiedad),
        'ciudad_ref': ciudad_ref,
        'propietario_nombre': _nombre_propietario_papel(
            getattr(reserva.propiedad, 'propietario', None) if reserva.propiedad else None
        ),
        'cliente_nombre': _nombre_cliente_papel(reserva.cliente),
        'cl': cl,
        'marca_depto': cl.get('marca_depto') or '',
        'fecha_desde': reserva.fecha_inicio,
        'fecha_hasta': reserva.fecha_fin,
        'hora_desde': reserva.hora_ingreso,
        'hora_hasta': reserva.hora_egreso,
        'filas_contab': filas_contab,
        'direccion_ficha': _direccion_piso_depto_papel(reserva.propiedad),
        'ficha_nro': _ficha_nro_papel(reserva.propiedad),
        'deposito_fmt': cl['deposito'],
        'operacion_id': reserva.id,
        'productor_nombre': _nombres_productores_operacion(reserva=reserva),
        'fichador_nombre': ''
        if getattr(reserva, 'sin_fichaje', False)
        else (cl.get('fichador_nombre') or _fichador_nombre_caratula(reserva.propiedad, comisiones)),
    }
    return render(request, 'inmobiliaria/caratulas/imprimir_caratula_papel.html', ctx)


@login_required
def imprimir_caratula_contrato(request, contrato_id):
    if not _puede_imprimir_caratula(request.user):
        return HttpResponseForbidden('No tenés permiso para imprimir carátulas.')
    contrato = get_object_or_404(
        ContratoAlquiler.objects.select_related(
            'propiedad', 'propiedad__propietario', 'propiedad__fichado_por', 'inquilino', 'vendedor', 'sucursal'
        ).prefetch_related(
            Prefetch('cuotas', queryset=CuotaMensual.objects.order_by('fecha_vencimiento')),
            'garantes',
        ),
        pk=contrato_id,
    )
    if not _contrato_permite_imprimir_caratula(contrato):
        return HttpResponseForbidden(
            'Los contratos de 24 meses no tienen impresión de carátula.'
        )
    if contrato.sucursal_id != getattr(request.user, 'sucursal_id', None) and not getattr(
        request.user, 'is_superuser', False
    ):
        return HttpResponseForbidden()

    cuotas = list(contrato.cuotas.all()) if hasattr(contrato, 'cuotas') else []
    tipo_label = _tipo_label_contrato_caratula(contrato)
    movs_legacy = []
    for mov in _movimientos_contrato_qs(contrato)[:300]:
        if mov.tipo != TipoMovimientoCajaEnum.INGRESO:
            continue
        if mov.concepto and re.search(rf'Contrato\s*#\s*{contrato.id}\b', mov.concepto, re.IGNORECASE):
            movs_legacy.append(mov)
    cl = _build_legacy_contrato(
        contrato,
        cuotas,
        tipo_label,
        carpeta_override=_carpeta_guardada_operacion(contrato=contrato),
        movimientos=movs_legacy,
    )
    filas_contab = _contabilizacion_para_contrato(contrato)
    suc = contrato.sucursal
    ciudad_ref = 'MAR DEL PLATA'
    if suc:
        ciudad_ref = (getattr(suc, 'localidad', None) or getattr(suc, 'nombre', None) or ciudad_ref).strip().upper()

    fdoc = _instante_operacion_contrato(contrato)
    fdoc_con_hora = bool(getattr(contrato, 'fecha_creacion', None))

    volver_url, volver_label = _volver_imprimir_caratula(request, contrato_id=contrato_id)

    ctx = {
        'es_reserva': False,
        'volver_url': volver_url,
        'volver_label': volver_label,
        'rubro_title': 'CONTRATO DE LOCACIÓN',
        'numero_display': f"Nº CT {_formato_miles_ar(contrato.id)}",
        'llave': cl['codigo_llave'],
        'fecha_documento': fdoc,
        'fecha_documento_con_hora': fdoc_con_hora,
        'tipo_operacion': tipo_label,
        'propiedad_desc': _propiedad_desc_corta(contrato.propiedad),
        'ciudad_ref': ciudad_ref,
        'propietario_nombre': _nombre_propietario_papel(
            getattr(contrato.propiedad, 'propietario', None) if contrato.propiedad else None
        ),
        'cliente_nombre': _nombre_cliente_papel(contrato.inquilino),
        'cl': cl,
        'marca_depto': cl.get('marca_depto') or '',
        'fecha_desde': contrato.fecha_inicio,
        'fecha_hasta': contrato.fecha_fin,
        'hora_desde': None,
        'hora_hasta': None,
        'filas_contab': filas_contab,
        'direccion_ficha': _direccion_piso_depto_papel(contrato.propiedad),
        'ficha_nro': _ficha_nro_papel(contrato.propiedad),
        'deposito_fmt': cl['deposito'],
        'operacion_id': contrato.id,
        'productor_nombre': _nombres_productores_operacion(contrato=contrato),
        'fichador_nombre': ''
        if getattr(contrato, 'sin_fichaje', False)
        else (cl.get('fichador_nombre') or _fichador_nombre_caratula(contrato.propiedad)),
    }
    return render(request, 'inmobiliaria/caratulas/imprimir_caratula_papel.html', ctx)
