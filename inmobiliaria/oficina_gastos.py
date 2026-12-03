"""Helpers compartidos para gastos de oficina (panel y movimientos de caja)."""
import calendar
import logging
import unicodedata
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from inmobiliaria.models import CategoriaGastoOficina, GastoOficina, Vendedor
from inmobiliaria.models.caja import TipoMovimientoCajaEnum

logger = logging.getLogger(__name__)

# Raíces cuyas subcategorías se sincronizan con los vendedores activos de la sucursal.
RAICES_SUBCATEGORIAS_VENDEDOR = ('Sueldos', 'Vales', 'Comisiones vendedores')

# Estructura del resumen de cierre mensual (modelo PDF).
ESTRUCTURA_CIERRE_OFICINA = [
    ('Sueldos', '__vendedores__'),
    (
        'Gastos generales',
        [
            '492-5353', '494-1212', '495-9696', '495-9697', '495-9846', '495-9484',
            'Abogado', 'Alarma Nikro', 'Antonio', 'ARBA', 'Bancos', 'Cocheras oficina',
            'Col. Mart. Matrícula', 'Combustible', 'Compra capital', 'Corporativos',
            'Dispenser agua', 'EDEA', 'Expensas oficina', 'Galpón (V. Montes)',
            'Imp. municipal', 'Internet', 'Librería - Fotocopias - Correo',
            'Local Moreno (luz-serv-imp)', 'Oficina (mantenimiento)',
            'Oficina Bs. As. (alq-exp-etc)', 'OSSE', 'Posnet', 'Quinta',
            'Seguro deptos', 'Sistema (David)', 'Veraz', 'Viáticos (colectivo - taxi)',
        ],
    ),
    (
        'Autos',
        ['Amarok', 'BMW', 'Casilla', 'Ford F 100', 'Mercedes Benz', 'Vitara'],
    ),
    (
        'Publicidad',
        [
            'Hosting', 'Facebook', 'Llaveros Gonnet Propiedades', 'La Plaza Inmobiliaria',
            'Dominio gonnet.com.ar', 'Revista de Todo SA', 'Mar del Plata.com', 'Kloster',
        ],
    ),
    (
        'Mantenimiento deptos',
        [
            'Roturas, faltantes y reposiciones',
            'Art. limpieza',
            'Limpieza deptos (Marta)',
            'Limpieza deptos (2)',
            'Limpieza deptos (3)',
        ],
    ),
    ('Comisiones vendedores', '__vendedores__'),
    ('Vales', '__vendedores__'),
    (
        'Gastos contables e impuestos',
        [
            'Honorarios contador', 'Pago 931', 'Pago IIBB', 'Pago I.V.A.', 'Ganancias', 'SEC',
            'Seguro La Estrella', 'FAECYS', 'INACAP', 'Jubilación martilleros', 'I.A.M.',
            'TISH - PYP',
        ],
    ),
    (
        'Ingresos',
        [
            'Comisión por ventas', 'Tasación', '24 meses', 'Com. alq. temporarios',
            'Com. alq. año e invierno', 'Gastos bancarios', 'Honorarios gestión cob.',
            'Honorarios Marbella',
        ],
    ),
    # Bloques del PDF a la derecha (después del saldo de oficina).
    (
        'Recaudación fondos',
        [
            'Ingreso boletas desc. dep. gtia',
            'Fondo mantenimiento',
            'Fondos cochera',
        ],
    ),
    (
        'Cierre dptos. tomados',
        [],  # raíz hoja: se carga un monto o se toma del reporte de asegurados
    ),
    (
        'Fondo Oscar',
        [
            'Alquileres propios por día',
            'Alquileres propios temp. inv',
            'Alquileres propios 24 meses',
            'Imp. inm. complementario edificado',
            'Imp. inm. complem. baldío',
            'Gtos. lotes',
            'Lotes',
        ],
    ),
    (
        'Gastos Oscar',
        [
            'Bienes personales',
            'Farmacia',
            'Comedor infantil',
            'Tarj. Mastercard',
            'Tarj. American',
            'Tarj. Visa Galicia',
            'OSDE',
        ],
    ),
]

# Compatibilidad con instalaciones que aún no tienen la estructura de cierre.
CATEGORIAS_INICIALES = ESTRUCTURA_CIERRE_OFICINA

# Raíces del PDF que no van en egresos/ingresos de oficina (bloques ②–⑥).
RAICES_EXTENSION_CIERRE = frozenset({
    'recaudacion fondos',
    'cierre dptos. tomados',
    'cierre dptos tomados',
    'fondo oscar',
    'gastos oscar',
})

# Signo en el total Fondo Oscar (+ alquileres/lotes, − impuestos/gtos).
FONDO_OSCAR_SIGNOS = {
    'alquileres propios por dia': 1,
    'alquileres propios temp. inv': 1,
    'alquileres propios 24 meses': 1,
    'imp. inm. complementario edificado': -1,
    'imp. inm. complem. baldio': -1,
    'gtos. lotes': -1,
    'lotes': 1,
}


def _fecha_dia_carga_movimiento(movimiento):
    """Día en que se cargó el movimiento en la caja, no la fecha de transferencia."""
    f = getattr(movimiento, 'fecha', None) if movimiento else None
    if not f:
        return None
    if getattr(f, 'tzinfo', None) is not None:
        f = timezone.localtime(f)
    return f.date() if hasattr(f, 'date') else f


def _categoria_es_gastos_bancarios(categoria):
    if not categoria or _norm_nombre_cat(getattr(categoria, 'nombre', '')) != 'gastos bancarios':
        return False
    parent = getattr(categoria, 'parent', None)
    return bool(parent and _norm_nombre_cat(parent.nombre) == 'ingresos')


def _norm_nombre_cat(nombre):
    t = (nombre or '').strip().lower()
    t = ''.join(
        c for c in unicodedata.normalize('NFD', t) if unicodedata.category(c) != 'Mn'
    )
    return t


# Conceptos del catálogo de caja que también son gastos de oficina (cierre).
# id de Concepto → (raíz oficina, subcategoría).
MAPA_CONCEPTOS_CAJA_A_OFICINA = {
    '130': ('Gastos generales', 'Veraz'),
    # Concepto 22 de caja (gastos bancarios) → Ingresos › Gastos bancarios (ingresos − egresos).
    '22': ('Ingresos', 'Gastos bancarios'),
    # Concepto 54 de caja (ingresos brutos) → Pago IIBB, sumado a la carga manual de oficina.
    '54': ('Gastos contables e impuestos', 'Pago IIBB'),
    # Concepto 19: Comisión Gestión Cobranzas → Honorarios gestión cob.
    '19': ('Ingresos', 'Honorarios gestión cob.'),
    # Concepto 24: ingresos y egresos de caja → Recaudación fondos.
    '24': ('Recaudación fondos', 'Ingreso boletas desc. dep. gtia'),
    # Concepto 11: cobros/pagos de roturas → resta (ingreso) o suma (egreso)
    # al gasto de oficina Mantenimiento deptos › Roturas, faltantes y reposiciones.
    '11': ('Mantenimiento deptos', 'Roturas, faltantes y reposiciones'),
}

# Por nombre normalizado del concepto (por si el id difiere entre ambientes).
MAPA_NOMBRE_CONCEPTO_A_OFICINA = {
    'veraz': ('Gastos generales', 'Veraz'),
    'gastos bancarios': ('Ingresos', 'Gastos bancarios'),
    'ingresos brutos': ('Gastos contables e impuestos', 'Pago IIBB'),
    'comision gestion cobranzas': ('Ingresos', 'Honorarios gestión cob.'),
    'comision gestion cobranza': ('Ingresos', 'Honorarios gestión cob.'),
    'gestion cobranzas': ('Ingresos', 'Honorarios gestión cob.'),
    'gestion cobranza': ('Ingresos', 'Honorarios gestión cob.'),
    'honorarios gestion cob.': ('Ingresos', 'Honorarios gestión cob.'),
    'ingreso boletas desc. dep. gtia': (
        'Recaudación fondos',
        'Ingreso boletas desc. dep. gtia',
    ),
    'boletas desc. dep. gtia': (
        'Recaudación fondos',
        'Ingreso boletas desc. dep. gtia',
    ),
    'boletas desc dep gtia': (
        'Recaudación fondos',
        'Ingreso boletas desc. dep. gtia',
    ),
    'roturas, faltantes y reposiciones': (
        'Mantenimiento deptos',
        'Roturas, faltantes y reposiciones',
    ),
    'roturas faltantes y reposiciones': (
        'Mantenimiento deptos',
        'Roturas, faltantes y reposiciones',
    ),
    'roturas faltantes reposiciones': (
        'Mantenimiento deptos',
        'Roturas, faltantes y reposiciones',
    ),
    # Concepto 11 (nombre de catálogo).
    'limpieza de departamentos': (
        'Mantenimiento deptos',
        'Roturas, faltantes y reposiciones',
    ),
    'limpieza de departamento': (
        'Mantenimiento deptos',
        'Roturas, faltantes y reposiciones',
    ),
}

# Conceptos donde solo lo cargado en caja SIN marcar «gasto de oficina» va a la ruta
# del mapa (54 → Pago IIBB, 22 → Ingresos › Gastos bancarios). Si el movimiento se
# marcó como gasto de oficina, queda en la categoría elegida. La carga manual en la
# subcategoría destino tampoco se guarda en caja con el id del concepto.
CONCEPTOS_CAJA_SIN_VINCULO_INVERSO = frozenset({'22', '54'})

# En el neto de caja, el 54 siempre es gasto (abs), sea ingreso o egreso.
# El 22 (Gastos bancarios) neta por tipo: egreso +, ingreso −. Un traspaso a
# cuenta propia cargado como salida y como entrada se anula; quedan comisiones e impuestos.
CONCEPTOS_CAJA_SIEMPRE_GASTO = frozenset({'54'})

# Carga manual del cierre: valor absoluto. Pago IIBB suma en egresos; Gastos
# bancarios queda positivo y el bloque Ingresos lo descuenta.
CONCEPTOS_MANUAL_SIEMPRE_GASTO = frozenset({'22', '54'})

# Solo estos pueden aparecer en medio del texto (ej. "RETIRO VERAZ COLON").
# El resto (gastos bancarios, boletas…) es match exacto/prefijo: si no, cobros
# grandes que mencionan la línea suman el total del movimiento al cierre.
NOMBRES_CONCEPTO_PERMITE_CONTIENE = frozenset({'veraz'})


def _ruta_por_nombre_en_texto(texto):
    """
    Resuelve ruta oficina por nombre de concepto.
    Exacto o prefijo de catálogo; contains solo para NOMBRES_CONCEPTO_PERMITE_CONTIENE.
    """
    raw = _norm_nombre_cat(texto)
    if not raw:
        return None
    if raw in MAPA_NOMBRE_CONCEPTO_A_OFICINA:
        return MAPA_NOMBRE_CONCEPTO_A_OFICINA[raw]
    for clave, ruta in MAPA_NOMBRE_CONCEPTO_A_OFICINA.items():
        if not clave:
            continue
        if (
            raw.startswith(clave + ' ')
            or raw.startswith(clave + '—')
            or raw.startswith(clave + ' -')
            or raw.startswith(clave + '-')
        ):
            return ruta
        if clave in NOMBRES_CONCEPTO_PERMITE_CONTIENE and clave in raw:
            return ruta
    return None


def ruta_oficina_para_concepto_caja(concepto_id=None, concepto_nombre=None):
    """Devuelve (raiz, sub) si el concepto de caja está mapeado a oficina."""
    cid = str(concepto_id or '').strip()
    nom = (concepto_nombre or '').strip()
    # concepto_catalogo_id a veces devuelve el nombre ("veraz") si no hay "130 — …"
    if cid and not cid.isdigit():
        nom = nom or cid
        cid = ''
    if cid in MAPA_CONCEPTOS_CAJA_A_OFICINA:
        return MAPA_CONCEPTOS_CAJA_A_OFICINA[cid]
    return _ruta_por_nombre_en_texto(nom)


def _concepto_campo_es_id_catalogo_oficina(concepto_texto):
    """True si el campo concepto es el id de catálogo (ej. '130' o '130 — veraz')."""
    import re

    raw = (concepto_texto or '').strip()
    if not raw:
        return None
    primera = raw.split('\n', 1)[0].strip()
    for cid in MAPA_CONCEPTOS_CAJA_A_OFICINA:
        if not str(cid).isdigit():
            continue
        if primera == cid:
            return MAPA_CONCEPTOS_CAJA_A_OFICINA[cid]
        if re.match(rf'^{re.escape(cid)}\s*[—\-]', primera):
            return MAPA_CONCEPTOS_CAJA_A_OFICINA[cid]
    return None


def concepto_caja_mapeado_a_oficina(concepto_texto=None, concepto_id=None, concepto_nombre=None):
    """True si el movimiento/concepto debe ir a oficina (Veraz, etc.)."""
    if ruta_oficina_para_concepto_caja(concepto_id, concepto_nombre):
        return True
    if _concepto_campo_es_id_catalogo_oficina(concepto_texto):
        return True
    return _ruta_por_nombre_en_texto(concepto_texto) is not None


def _textos_movimiento_para_mapa_oficina(movimiento):
    """
    Textos donde puede aparecer el concepto mapeado (ej. veraz).
    En cobros de contrato suele estar en concepto_detalle (JSON), no en concepto.
    """
    partes = []
    if not movimiento:
        return partes
    for attr in ('concepto', 'concepto_detalle'):
        val = getattr(movimiento, attr, None)
        if val:
            partes.append(str(val))
    try:
        nom = (getattr(movimiento, 'nombre_concepto_catalogo', None) or '').strip()
        if nom:
            partes.append(nom)
    except Exception:
        pass
    try:
        det = (getattr(movimiento, 'listado_detalle_l1', None) or '').strip()
        if det and det != '—':
            partes.append(det)
    except Exception:
        pass
    return partes


def _ruta_oficina_para_linea_concepto(linea):
    """(raiz, sub) de una línea de cobro por id de catálogo o nombre exacto."""
    if not isinstance(linea, dict):
        return None
    lid = str(linea.get('id') or linea.get('codigo') or '').strip()
    if lid and lid in MAPA_CONCEPTOS_CAJA_A_OFICINA:
        return MAPA_CONCEPTOS_CAJA_A_OFICINA[lid]
    nom = _norm_nombre_cat(linea.get('nombre') or '')
    if nom and nom in MAPA_NOMBRE_CONCEPTO_A_OFICINA:
        return MAPA_NOMBRE_CONCEPTO_A_OFICINA[nom]
    return None


def _importe_lineas_ruta_oficina(movimiento, ruta):
    """
    Importe de las líneas del cobro que van a la ruta de oficina.
    None si el movimiento no tiene líneas (se usa el total del movimiento).
    """
    lineas = _parse_lineas_concepto_movimiento(movimiento)
    if not lineas:
        return None
    total = Decimal('0')
    for linea in lineas:
        if _ruta_oficina_para_linea_concepto(linea) != ruta:
            continue
        total += abs(_importe_decimal_linea(linea.get('importe') or linea.get('monto') or 0))
    return total.quantize(Decimal('0.01'))


def _descripcion_lineas_ruta_oficina(movimiento, ruta):
    """
    Nombre(s) de las líneas del cobro que mapean a la ruta de oficina.
    En un recibo multi-concepto (ej. EDEA + concepto 11) no usar el primer
    detalle del movimiento: eso ponía «EDEA» cuando el gasto era «Limpieza…».
    """
    lineas = _parse_lineas_concepto_movimiento(movimiento)
    if not lineas:
        return ''
    nombres = []
    for linea in lineas:
        if not isinstance(linea, dict):
            continue
        if _ruta_oficina_para_linea_concepto(linea) != ruta:
            continue
        nom = (
            str(linea.get('nombre') or linea.get('concepto') or linea.get('descripcion') or '')
            .strip()
        )
        if not nom:
            lid = str(linea.get('id') or linea.get('codigo') or '').strip()
            if lid and lid.isdigit():
                try:
                    from inmobiliaria.models import Concepto

                    c = Concepto.objects.filter(pk=lid).only('nombre').first()
                    nom = (c.nombre if c else '') or ''
                    nom = nom.strip()
                except Exception:
                    nom = ''
            if not nom and lid:
                nom = f'Concepto {lid}'
        if nom and nom not in nombres:
            nombres.append(nom)
    return '; '.join(nombres)


def _ruta_oficina_desde_movimiento_caja(movimiento, concepto_id=None, concepto_nombre=None):
    """Resuelve (raiz, sub) para un movimiento de caja (concepto + detalle)."""
    cid = str(concepto_id or '').strip() or None
    nom = (concepto_nombre or '').strip() or None
    if movimiento and not cid and not nom:
        # Cobro multi-concepto: solo por la línea (nunca por texto de observaciones).
        lineas = _parse_lineas_concepto_movimiento(movimiento)
        if lineas:
            for linea in lineas:
                ruta = _ruta_oficina_para_linea_concepto(linea)
                if ruta:
                    return ruta
            return None
    if movimiento and not cid:
        try:
            cid = movimiento.concepto_catalogo_id()
        except Exception:
            cid = None
    if movimiento and not nom:
        try:
            nom = (movimiento.nombre_concepto_catalogo or '').strip() or None
        except Exception:
            nom = None
    ruta = ruta_oficina_para_concepto_caja(cid, nom)
    if ruta:
        return ruta

    concepto = (getattr(movimiento, 'concepto', None) or '') if movimiento else ''
    ruta = _concepto_campo_es_id_catalogo_oficina(concepto)
    if ruta:
        return ruta
    # Nombre en el campo concepto (ej. "veraz", "130 — veraz — …")
    ruta = ruta_oficina_para_concepto_caja(None, concepto)
    if ruta:
        return ruta

    # Detalle / JSON / listado: SOLO nombres que permiten contains (veraz).
    for texto in _textos_movimiento_para_mapa_oficina(movimiento):
        ruta = _ruta_por_nombre_en_texto(texto)
        if ruta:
            return ruta
    return None


def concepto_caja_id_para_categoria_oficina(categoria):
    """Id de catálogo de caja vinculado a esta subcategoría de oficina (si hay mapa)."""
    if not categoria:
        return None
    raiz = categoria.parent
    if not raiz:
        return None
    clave_ruta = (_norm_nombre_cat(raiz.nombre), _norm_nombre_cat(categoria.nombre))
    for cid, (r, s) in MAPA_CONCEPTOS_CAJA_A_OFICINA.items():
        if (_norm_nombre_cat(r), _norm_nombre_cat(s)) == clave_ruta:
            if cid in CONCEPTOS_CAJA_SIN_VINCULO_INVERSO:
                return None
            return cid
    for nom, (r, s) in MAPA_NOMBRE_CONCEPTO_A_OFICINA.items():
        if (_norm_nombre_cat(r), _norm_nombre_cat(s)) == clave_ruta:
            # Buscar id por mapa inverso de ids
            for cid, (rr, ss) in MAPA_CONCEPTOS_CAJA_A_OFICINA.items():
                if _norm_nombre_cat(ss) == nom and cid not in CONCEPTOS_CAJA_SIN_VINCULO_INVERSO:
                    return cid
            return None
    return None


def resolver_categoria_oficina_por_ruta(sucursal, raiz_nombre, sub_nombre):
    """Busca (o crea vía estructura) la subcategoría oficina por nombres."""
    if not sucursal or not raiz_nombre or not sub_nombre:
        return None
    # Savepoint: un IntegrityError del sync no debe romper la transacción del llamador
    # (ej. guardar movimiento de caja dentro de atomic()).
    try:
        with transaction.atomic():
            asegurar_estructura_cierre_oficina(sucursal)
    except Exception:
        logger.exception(
            'resolver_categoria_oficina_por_ruta: falló asegurar estructura (sucursal_id=%s)',
            getattr(sucursal, 'pk', None),
        )
    raiz = (
        CategoriaGastoOficina.objects.filter(
            sucursal=sucursal,
            parent__isnull=True,
            activa=True,
        )
        .filter(nombre__iexact=raiz_nombre.strip())
        .first()
    )
    if not raiz:
        # Match normalizado
        for c in CategoriaGastoOficina.objects.filter(
            sucursal=sucursal, parent__isnull=True, activa=True
        ):
            if _norm_nombre_cat(c.nombre) == _norm_nombre_cat(raiz_nombre):
                raiz = c
                break
    if not raiz:
        return None
    hijo = (
        CategoriaGastoOficina.objects.filter(
            sucursal=sucursal,
            parent=raiz,
            activa=True,
        )
        .filter(nombre__iexact=sub_nombre.strip())
        .first()
    )
    if hijo:
        return hijo
    for c in CategoriaGastoOficina.objects.filter(
        sucursal=sucursal, parent=raiz, activa=True
    ):
        if _norm_nombre_cat(c.nombre) == _norm_nombre_cat(sub_nombre):
            return c
    # Crear la hoja si falta (estructura ya debería haberla dejado)
    try:
        orden = (
            CategoriaGastoOficina.objects.filter(sucursal=sucursal, parent=raiz)
            .count()
        )
        with transaction.atomic():
            return CategoriaGastoOficina.objects.create(
                sucursal=sucursal,
                parent=raiz,
                nombre=sub_nombre.strip(),
                activa=True,
                orden=orden,
            )
    except Exception:
        return None


def resolver_categoria_oficina_desde_concepto(sucursal, concepto_id=None, concepto_nombre=None):
    ruta = ruta_oficina_para_concepto_caja(concepto_id, concepto_nombre)
    if not ruta:
        return None
    return resolver_categoria_oficina_por_ruta(sucursal, ruta[0], ruta[1])


def texto_concepto_caja_para_gasto_oficina(categoria, descripcion=''):
    """
    Texto de MovimientoCaja.concepto cuando el gasto de oficina está
    vinculado a un concepto del catálogo (ej. 130 — veraz).
    """
    cid = concepto_caja_id_para_categoria_oficina(categoria)
    desc = (descripcion or '').strip()
    if cid:
        from inmobiliaria.models import Concepto

        c = Concepto.objects.filter(pk=cid).only('nombre').first()
        nombre = (c.nombre if c else '') or (categoria.nombre if categoria else '')
        prefijo = f'{cid} — {nombre}'.strip(' —')
        if desc:
            return f'{prefijo} — {desc}'[:500]
        return prefijo[:500]
    ruta = categoria.nombre_ruta() if categoria else 'Gasto oficina'
    if desc:
        return f'Gasto oficina — {ruta} — {desc}'[:500]
    return f'Gasto oficina — {ruta}'[:500]


def vincular_movimiento_concepto_a_gasto_oficina(
    movimiento,
    *,
    concepto_id=None,
    concepto_nombre=None,
    descripcion='',
    usuario=None,
    porcentaje_colon=None,
    porcentaje_corrientes=None,
):
    """
    Si el concepto de caja está mapeado a oficina y el movimiento aún no tiene
    GastoOficina, lo crea bajo la subcategoría correspondiente (ej. Veraz).
    Si ya tiene gasto pero en otra categoría, lo reubica a la ruta mapeada.
    """
    if not movimiento or not getattr(movimiento, 'sucursal_id', None):
        return None

    ruta = _ruta_oficina_desde_movimiento_caja(
        movimiento, concepto_id=concepto_id, concepto_nombre=concepto_nombre
    )
    if not ruta:
        return None

    categoria = resolver_categoria_oficina_por_ruta(
        movimiento.sucursal, ruta[0], ruta[1]
    )
    if not categoria:
        return None

    def _descripcion_gasto_desde_movimiento():
        desc = (descripcion or '').strip()
        if desc:
            return desc
        # Preferir el nombre de la línea mapeada (concepto 11 → Limpieza…),
        # no el primer detalle del recibo (a menudo EDEA u otro cobro).
        desc = _descripcion_lineas_ruta_oficina(movimiento, ruta)
        if desc:
            return desc
        raw = (movimiento.concepto or '').strip()
        if ' — ' in raw:
            partes = [p.strip() for p in raw.split(' — ') if p.strip()]
            if len(partes) >= 3:
                desc = ' — '.join(partes[2:])
            elif len(partes) == 2 and not str(partes[0]).isdigit():
                desc = partes[1]
        if not desc:
            try:
                # Solo si el movimiento es de un único concepto mapeado.
                lineas = _parse_lineas_concepto_movimiento(movimiento)
                if not lineas or len(lineas) == 1:
                    det = (movimiento.listado_detalle_l1 or '').strip()
                    if det and det != '—':
                        desc = det
            except Exception:
                pass
        if not desc:
            try:
                nom = (movimiento.nombre_concepto_catalogo or '').strip()
                if nom:
                    desc = nom
            except Exception:
                pass
        if not desc:
            desc = categoria.nombre
        return desc

    existente = (
        GastoOficina.objects.filter(movimiento_caja=movimiento)
        .select_related('categoria', 'categoria__parent')
        .first()
    )
    if existente:
        # No reubicar categorías ajenas (evita arrastrar otros gastos a Veraz).
        # Solo alinear fecha/descripción si ya está en la categoría correcta del mapa.
        if existente.categoria_id == categoria.id:
            updates = []
            if _categoria_es_gastos_bancarios(categoria):
                dia = _fecha_dia_carga_movimiento(movimiento)
            else:
                dia = getattr(movimiento, 'fecha_transferencia', None) or _fecha_dia_carga_movimiento(movimiento)
            if dia and existente.fecha != dia:
                existente.fecha = dia
                updates.append('fecha')
            obs = (existente.observaciones or '')
            if 'Vinculado automáticamente' in obs:
                desc_ok = (_descripcion_gasto_desde_movimiento() or '').strip()[:255]
                if desc_ok and (existente.descripcion or '').strip() != desc_ok:
                    existente.descripcion = desc_ok
                    updates.append('descripcion')
            if updates:
                existente.save(update_fields=updates)
        return existente

    desc = _descripcion_gasto_desde_movimiento()

    monto_base = _importe_lineas_ruta_oficina(movimiento, ruta)
    if monto_base is not None and monto_base <= Decimal('0'):
        return None

    gasto = registrar_gasto_oficina_desde_movimiento(
        movimiento,
        categoria,
        desc,
        observaciones='Vinculado automáticamente desde concepto de caja.',
        usuario=usuario,
        porcentaje_colon=porcentaje_colon,
        porcentaje_corrientes=porcentaje_corrientes,
        monto_base=monto_base,
        signo_por_tipo_movimiento=True,
    )
    # Gastos bancarios se imputan al día de carga. El resto, a la fecha bancaria.
    if gasto and not _categoria_es_gastos_bancarios(categoria):
        ft = getattr(movimiento, 'fecha_transferencia', None)
        if ft and gasto.fecha != ft:
            gasto.fecha = ft
            gasto.save(update_fields=['fecha'])
    return gasto


def _reubicar_gastos_bancarios_mal_categorizados(sucursal, fecha_desde, fecha_hasta):
    """
    Auto-vinculados del concepto 22 que quedaron en mapeos viejos
    (Gastos generales › Bancos, Gastos contables e impuestos › Pago IIBB) → ruta actual del 22.
    """
    from django.db.models import Q

    if not sucursal or not fecha_desde or not fecha_hasta:
        return 0
    raiz_22, sub_22 = MAPA_CONCEPTOS_CAJA_A_OFICINA['22']
    cat_destino = resolver_categoria_oficina_por_ruta(sucursal, raiz_22, sub_22)
    if not cat_destino:
        return 0
    cat_origen_ids = list(
        CategoriaGastoOficina.objects.filter(sucursal=sucursal)
        .filter(
            Q(parent__nombre__iexact='Gastos generales', nombre__iexact='Bancos')
            | Q(parent__nombre__iexact='Gastos contables e impuestos', nombre__iexact='Pago IIBB')
            | Q(parent__nombre__iexact='Ingresos', nombre__iexact='Gastos bancarios')
        )
        .exclude(id=cat_destino.id)
        .values_list('id', flat=True)
    )
    if not cat_origen_ids:
        return 0
    qs = GastoOficina.objects.filter(
        sucursal=sucursal,
        categoria_id__in=cat_origen_ids,
        fecha__gte=fecha_desde,
        fecha__lte=fecha_hasta,
        movimiento_caja__isnull=False,
    ).select_related('movimiento_caja')
    movidos = 0
    for gasto in qs.iterator(chunk_size=100):
        obs = (gasto.observaciones or '')
        if 'Vinculado automáticamente' not in obs:
            continue
        if gasto.categoria_id == cat_destino.id:
            continue
        # Pago IIBB también recibe el 54: solo mover lo que vino del 22.
        if not _movimiento_es_concepto_id_estricto(gasto.movimiento_caja, '22'):
            continue
        gasto.categoria = cat_destino
        gasto.save(update_fields=['categoria'])
        movidos += 1
    return movidos


def _limpiar_gastos_mapeados_incorrectos(sucursal, fecha_desde, fecha_hasta):
    """
    Resetea categorías del mapa (ej. Veraz): borra todo GastoOficina del período
    ligado a movimiento (o auto-vinculado) y deja que el sync los recree bien.
    """
    if not sucursal or not fecha_desde or not fecha_hasta:
        return 0
    from django.db.models import Q
    from django.db.models.functions import Coalesce, TruncDate

    borrados = 0
    rutas = set(MAPA_CONCEPTOS_CAJA_A_OFICINA.values()) | set(
        MAPA_NOMBRE_CONCEPTO_A_OFICINA.values()
    )
    for raiz_n, sub_n in rutas:
        cat = resolver_categoria_oficina_por_ruta(sucursal, raiz_n, sub_n)
        if not cat:
            continue
        # Por fecha del gasto O fecha del movimiento (los mal imputados pueden tener fecha rara).
        qs = (
            GastoOficina.objects.filter(sucursal=sucursal, categoria=cat)
            .filter(
                Q(fecha__gte=fecha_desde, fecha__lte=fecha_hasta)
                | Q(
                    movimiento_caja__isnull=False,
                    movimiento_caja__fecha__date__gte=fecha_desde,
                    movimiento_caja__fecha__date__lte=fecha_hasta,
                )
                | Q(
                    movimiento_caja__isnull=False,
                    movimiento_caja__fecha_transferencia__gte=fecha_desde,
                    movimiento_caja__fecha_transferencia__lte=fecha_hasta,
                )
            )
            .select_related('movimiento_caja')
        )
        ids_borrar = []
        for gasto in qs.iterator(chunk_size=100):
            mov = gasto.movimiento_caja
            obs = (gasto.observaciones or '')
            # Carga manual (con o sin movimiento) se conserva; solo se resetean los auto.
            if 'Vinculado automáticamente' not in obs:
                continue
            if not mov:
                ids_borrar.append(gasto.id)
                continue
            ruta_ok = _ruta_oficina_desde_movimiento_caja(mov)
            if (
                ruta_ok
                and _norm_nombre_cat(ruta_ok[0]) == _norm_nombre_cat(raiz_n)
                and _norm_nombre_cat(ruta_ok[1]) == _norm_nombre_cat(sub_n)
            ):
                monto_g = Decimal(str(gasto.monto or 0))
                es_ingreso_mov = (
                    (mov.tipo or '').strip().upper() == TipoMovimientoCajaEnum.INGRESO
                )
                signo_ok = (
                    abs(monto_g) < Decimal('0.005')
                    or (monto_g < 0) == es_ingreso_mov
                )
                esperado = _importe_lineas_ruta_oficina(mov, ruta_ok)
                if esperado is None:
                    if signo_ok:
                        continue
                else:
                    guardado = abs(Decimal(str(
                        gasto.monto_total if gasto.monto_total is not None else gasto.monto
                    ) or 0))
                    if signo_ok and abs(guardado - esperado) < Decimal('0.01'):
                        continue
            ids_borrar.append(gasto.id)
        if ids_borrar:
            # Incluir pares de reparto Colón/Corrientes.
            ids_borrar = list(
                set(ids_borrar)
                | set(
                    GastoOficina.objects.filter(
                        gasto_relacionado_id__in=ids_borrar
                    ).values_list('id', flat=True)
                )
            )
            n, _ = GastoOficina.objects.filter(id__in=ids_borrar).delete()
            borrados += n
    return borrados


def _parse_lineas_concepto_movimiento(movimiento):
    """Lista de dicts {id, nombre, importe} desde concepto_detalle / |CONCEPTOS:."""
    import json
    import re

    conceptos_data = []
    json_str = getattr(movimiento, 'concepto_detalle', None) or ''
    if str(json_str).strip():
        try:
            parsed = json.loads(json_str)
            if isinstance(parsed, dict) and 'conceptos' in parsed:
                conceptos_data = parsed.get('conceptos', []) or []
            elif isinstance(parsed, list):
                conceptos_data = parsed
        except (json.JSONDecodeError, ValueError, TypeError):
            conceptos_data = []
    if not conceptos_data:
        raw = (getattr(movimiento, 'concepto', None) or '').strip()
        if '|CONCEPTOS:' in raw:
            trozo = raw.split('|CONCEPTOS:', 1)[1]
            for item in [x for x in trozo.split('|') if x.strip()]:
                parts = item.split(':')
                if len(parts) >= 3:
                    conceptos_data.append({
                        'id': parts[0].strip(),
                        'nombre': parts[1].strip(),
                        'importe': parts[2].strip(),
                    })
        elif raw.startswith('['):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    conceptos_data = parsed
            except (json.JSONDecodeError, ValueError, TypeError):
                pass
        else:
            m_json = re.search(
                r'(?:Contrato|Operaci[oó]n)\s*#?\s*\d+\s*-\s*(\[.*)$',
                raw,
                re.I | re.S,
            )
            if m_json:
                try:
                    embebido = json.loads(m_json.group(1).rstrip('.'))
                    if isinstance(embebido, list):
                        conceptos_data = embebido
                except (json.JSONDecodeError, ValueError, TypeError):
                    pass
    return conceptos_data if isinstance(conceptos_data, list) else []


def _importe_decimal_linea(raw):
    from inmobiliaria.decimal_utils import parse_decimal_monto

    try:
        return Decimal(str(parse_decimal_monto(raw) or 0))
    except Exception:
        try:
            t = str(raw or '0').strip().replace('$', '').replace(' ', '')
            if ',' in t and '.' in t:
                t = t.replace('.', '').replace(',', '.')
            elif ',' in t:
                t = t.replace(',', '.')
            return Decimal(t or '0')
        except Exception:
            return Decimal('0')


def _importe_solo_lineas_concepto_id(movimiento, concepto_id):
    """Suma importes de líneas cuyo id es exactamente concepto_id. Sin fallback al total."""
    cid = str(concepto_id or '').strip()
    if not cid:
        return Decimal('0')
    total = Decimal('0')
    for linea in _parse_lineas_concepto_movimiento(movimiento):
        if not isinstance(linea, dict):
            continue
        lid = str(linea.get('id') or linea.get('codigo') or '').strip()
        if lid != cid:
            continue
        total += abs(_importe_decimal_linea(linea.get('importe') or linea.get('monto') or 0))
    return total.quantize(Decimal('0.01'))


def gasto_oficina_es_concepto_22(gasto):
    """True si el gasto salió de un movimiento de caja cargado con el concepto 22."""
    mov = getattr(gasto, 'movimiento_caja', None)
    if mov is None and getattr(gasto, 'gasto_relacionado_id', None):
        rel = getattr(gasto, 'gasto_relacionado', None)
        mov = getattr(rel, 'movimiento_caja', None) if rel else None
    if not mov:
        return False
    return _movimiento_es_concepto_id_estricto(mov, '22')


def _movimiento_es_concepto_id_estricto(movimiento, concepto_id):
    """
    True si el movimiento corresponde al id de catálogo.
    - Con líneas JSON: solo si alguna línea tiene ese id.
    - Sin líneas: campo concepto = '22' / '22 — …', o nombre exacto del mapa
      (ej. «Gastos bancarios» solo, como el egreso de $85.000).
    Nunca: substring del nombre dentro de un cobro multi-concepto.
    """
    import re

    cid = str(concepto_id or '').strip()
    if not cid or not cid.isdigit():
        return False

    lineas = _parse_lineas_concepto_movimiento(movimiento)
    if lineas:
        for linea in lineas:
            if not isinstance(linea, dict):
                continue
            lid = str(linea.get('id') or linea.get('codigo') or '').strip()
            if lid == cid:
                return True
        return False

    try:
        if str(movimiento.concepto_catalogo_id() or '').strip() == cid:
            return True
    except Exception:
        pass
    raw = (getattr(movimiento, 'concepto', None) or '').strip()
    primera = raw.split('\n', 1)[0].strip().split('|CONCEPTOS:', 1)[0].strip()
    if primera == cid:
        return True
    if re.match(rf'^{re.escape(cid)}\s*[—\-–]', primera):
        return True
    ruta_cid = MAPA_CONCEPTOS_CAJA_A_OFICINA.get(cid)
    if ruta_cid:
        nom = _norm_nombre_cat(primera)
        for clave, ruta in MAPA_NOMBRE_CONCEPTO_A_OFICINA.items():
            if ruta == ruta_cid and nom == clave:
                return True
    return False


def _q_movimientos_por_concepto_id_estricto(concepto_id):
    """Filtro SQL candidato (se revalida en Python)."""
    from django.db.models import Q

    cid = str(concepto_id or '').strip()
    return (
        Q(concepto__iexact=cid)
        | Q(concepto__startswith=f'{cid} —')
        | Q(concepto__startswith=f'{cid} -')
        | Q(concepto__startswith=f'{cid} –')
        | Q(concepto__contains=f'|CONCEPTOS:{cid}:')
        | Q(concepto_detalle__contains=f'"id": "{cid}"')
        | Q(concepto_detalle__contains=f'"id":"{cid}"')
        | Q(concepto_detalle__contains=f'"id": {cid}')
        | Q(concepto_detalle__contains=f"'id': '{cid}'")
    )


def _q_movimientos_concepto_mapeado_oficina():
    """Candidatos por id de catálogo o nombre exacto (sin contains)."""
    from django.db.models import Q

    q = Q()
    for cid in MAPA_CONCEPTOS_CAJA_A_OFICINA:
        q |= _q_movimientos_por_concepto_id_estricto(cid)
    for nom in MAPA_NOMBRE_CONCEPTO_A_OFICINA:
        q |= Q(concepto__iexact=nom)
        q |= Q(concepto__istartswith=f'{nom} —')
        q |= Q(concepto__istartswith=f'{nom} -')
    for nom in NOMBRES_CONCEPTO_PERMITE_CONTIENE:
        q |= Q(concepto__icontains=nom)
    return q


def movimiento_cuenta_en_neto_caja_mapeada(movimiento):
    """True si el movimiento ya entra en _neto_gastos_oficina_desde_caja_mapeada."""
    if not movimiento:
        return False
    for cid in MAPA_CONCEPTOS_CAJA_A_OFICINA:
        # Se llama con movimientos que tienen gasto de oficina manual: en estos
        # conceptos el neto los excluye.
        if cid in CONCEPTOS_CAJA_SIN_VINCULO_INVERSO:
            continue
        if _movimiento_es_concepto_id_estricto(movimiento, cid):
            return True
    return (
        'veraz' in _norm_nombre_cat(getattr(movimiento, 'concepto', None) or '')
        and not _parse_lineas_concepto_movimiento(movimiento)
    )


def _neto_gastos_oficina_desde_caja_mapeada(sucursal, fecha_desde, fecha_hasta):
    """
    Neto por categoría mapeada.
    Regla dura: solo id de catálogo (11/19/22/24/54/130) + importe de esa línea.
    Si el movimiento es solo ese concepto (sin líneas), usa el total del movimiento.
    Nunca usa el total de un cobro multi-concepto ni el nombre «Gastos bancarios».
    Egreso +, ingreso −, salvo CONCEPTOS_CAJA_SIEMPRE_GASTO (54), que siempre suma.
    El 11 (roturas) resta en Mantenimiento deptos cuando es ingreso.
    """
    from django.db.models import Q
    from django.db.models.functions import Coalesce, TruncDate

    from inmobiliaria.models.caja import MovimientoCaja

    if not sucursal or not fecha_desde or not fecha_hasta:
        return {}

    netos = {}
    for cid, (raiz, sub) in MAPA_CONCEPTOS_CAJA_A_OFICINA.items():
        cat = resolver_categoria_oficina_por_ruta(sucursal, raiz, sub)
        if not cat:
            continue
        q_cid = _q_movimientos_por_concepto_id_estricto(cid)
        if cid == '130':
            q_cid = q_cid | Q(concepto__icontains='veraz')

        qs = MovimientoCaja.objects.filter(
            sucursal=sucursal,
            fecha_eliminacion__isnull=True,
        )
        if cid == '22':
            # Gastos bancarios: el mes es el día en que se cargó, no la transferencia.
            qs = qs.filter(
                q_cid,
                fecha__date__gte=fecha_desde,
                fecha__date__lte=fecha_hasta,
            )
        else:
            qs = qs.annotate(
                fecha_cierre=Coalesce('fecha_transferencia', TruncDate('fecha'))
            ).filter(
                q_cid,
                fecha_cierre__gte=fecha_desde,
                fecha_cierre__lte=fecha_hasta,
            )
        qs = qs.distinct()

        movs_marcados_oficina = set()
        if cid in CONCEPTOS_CAJA_SIN_VINCULO_INVERSO:
            movs_marcados_oficina = set(
                GastoOficina.objects.filter(movimiento_caja_id__in=qs.values('id'))
                .exclude(observaciones__icontains='Vinculado automáticamente')
                .values_list('movimiento_caja_id', flat=True)
            )

        acum = Decimal('0')
        for mov in qs.iterator(chunk_size=200):
            if mov.id in movs_marcados_oficina:
                continue
            es_veraz_texto = False
            if cid == '130':
                raw = _norm_nombre_cat(mov.concepto or '')
                es_veraz_texto = (
                    'veraz' in raw
                    and not _movimiento_es_concepto_id_estricto(mov, '130')
                )
            if not es_veraz_texto and not _movimiento_es_concepto_id_estricto(mov, cid):
                continue

            lineas = _parse_lineas_concepto_movimiento(mov)
            tiene_lineas = bool(lineas)
            imp_linea = _importe_solo_lineas_concepto_id(mov, cid)

            if tiene_lineas:
                # Multi-concepto: SOLO la línea del id (nunca el total del recibo).
                total = imp_linea
            elif es_veraz_texto or _movimiento_es_concepto_id_estricto(mov, cid):
                total = (
                    Decimal(str(mov.monto_efectivo or 0))
                    + Decimal(str(mov.monto_cheque or 0))
                    + Decimal(str(mov.monto_tarjeta or 0))
                    + Decimal(str(mov.monto_deposito or 0))
                )
            else:
                continue

            if total == 0:
                continue
            if cid in CONCEPTOS_CAJA_SIEMPRE_GASTO:
                total = abs(total)
            elif (mov.tipo or '').strip().upper() == TipoMovimientoCajaEnum.INGRESO:
                total = -abs(total)
            else:
                total = abs(total)
            acum = (acum + total).quantize(Decimal('0.01'))
        netos[cat.id] = acum
    return netos


def realinear_fecha_gastos_bancarios_al_dia_de_carga(sucursal, fecha_desde, fecha_hasta):
    """Pasa Ingresos › Gastos bancarios al día de carga del movimiento."""
    from django.db.models import Q

    if not sucursal or not fecha_desde or not fecha_hasta:
        return 0
    cat = resolver_categoria_oficina_por_ruta(sucursal, 'Ingresos', 'Gastos bancarios')
    if not cat:
        return 0
    qs = (
        GastoOficina.objects.filter(sucursal=sucursal, categoria=cat)
        .filter(
            Q(fecha__gte=fecha_desde, fecha__lte=fecha_hasta)
            | Q(
                movimiento_caja__fecha__date__gte=fecha_desde,
                movimiento_caja__fecha__date__lte=fecha_hasta,
            )
            | Q(
                gasto_relacionado__movimiento_caja__fecha__date__gte=fecha_desde,
                gasto_relacionado__movimiento_caja__fecha__date__lte=fecha_hasta,
            )
        )
        .select_related('movimiento_caja', 'gasto_relacionado__movimiento_caja')
    )
    # list(), no iterator(): guardar con el cursor abierto en Postgres corta el update.
    n = 0
    for g in list(qs):
        mov = g.movimiento_caja
        if mov is None and getattr(g, 'gasto_relacionado_id', None):
            mov = getattr(g.gasto_relacionado, 'movimiento_caja', None)
        dia = _fecha_dia_carga_movimiento(mov)
        if not dia or g.fecha == dia:
            continue
        g.fecha = dia
        g.save(update_fields=['fecha'])
        n += 1
    return n


def _realinear_descripciones_gastos_auto_vinculados(sucursal, fecha_desde, fecha_hasta):
    """
    Corrige descripciones de gastos auto-vinculados que tomaron el primer
    concepto del recibo (ej. EDEA) en lugar del concepto mapeado (ej. 11 Limpieza).
    """
    if not sucursal or not fecha_desde or not fecha_hasta:
        return 0
    qs = (
        GastoOficina.objects.filter(
            sucursal=sucursal,
            fecha__gte=fecha_desde,
            fecha__lte=fecha_hasta,
            movimiento_caja__isnull=False,
            observaciones__icontains='Vinculado automáticamente',
        )
        .select_related('movimiento_caja', 'categoria', 'categoria__parent')
    )
    n = 0
    for g in list(qs):
        mov = g.movimiento_caja
        if not mov:
            continue
        ruta = _ruta_oficina_desde_movimiento_caja(mov)
        if not ruta:
            continue
        cat = resolver_categoria_oficina_por_ruta(sucursal, ruta[0], ruta[1])
        if not cat or g.categoria_id != cat.id:
            continue
        desc = (_descripcion_lineas_ruta_oficina(mov, ruta) or '').strip()[:255]
        if not desc or (g.descripcion or '').strip() == desc:
            continue
        g.descripcion = desc
        g.save(update_fields=['descripcion'])
        n += 1
    return n


def sincronizar_gastos_oficina_desde_conceptos_caja(sucursal, fecha_desde, fecha_hasta):
    """
    Backfill: movimientos de caja del período con conceptos mapeados (ej. veraz/130)
    → crea GastoOficina para el cierre.
    Solo por id de catálogo estricto (22/130/24); veraz también por texto.
    """
    from django.db.models.functions import Coalesce, TruncDate

    from inmobiliaria.models.caja import MovimientoCaja

    if not sucursal or not fecha_desde or not fecha_hasta:
        return 0
    if not MAPA_CONCEPTOS_CAJA_A_OFICINA and not MAPA_NOMBRE_CONCEPTO_A_OFICINA:
        return 0

    try:
        realinear_fecha_gastos_bancarios_al_dia_de_carga(sucursal, fecha_desde, fecha_hasta)
    except Exception:
        logger.exception(
            'sincronizar: falló pasar gastos bancarios al día de carga (sucursal_id=%s)',
            getattr(sucursal, 'pk', None),
        )
    try:
        _reubicar_gastos_bancarios_mal_categorizados(sucursal, fecha_desde, fecha_hasta)
    except Exception:
        pass
    try:
        _limpiar_gastos_mapeados_incorrectos(sucursal, fecha_desde, fecha_hasta)
    except Exception:
        pass
    try:
        _realinear_descripciones_gastos_auto_vinculados(sucursal, fecha_desde, fecha_hasta)
    except Exception:
        logger.exception(
            'sincronizar: falló realinear descripciones auto-vinculadas (sucursal_id=%s)',
            getattr(sucursal, 'pk', None),
        )

    q_concepto = _q_movimientos_concepto_mapeado_oficina()

    ya_vinculados = GastoOficina.objects.filter(
        movimiento_caja__isnull=False,
        movimiento_caja__sucursal=sucursal,
    ).values_list('movimiento_caja_id', flat=True)

    qs = (
        MovimientoCaja.objects.filter(
            sucursal=sucursal,
            fecha_eliminacion__isnull=True,
        )
        .annotate(
            fecha_cierre=Coalesce('fecha_transferencia', TruncDate('fecha')),
        )
        .filter(
            q_concepto,
            fecha_cierre__gte=fecha_desde,
            fecha_cierre__lte=fecha_hasta,
        )
        .exclude(id__in=ya_vinculados)
        .distinct()
    )
    creados = 0
    for mov in qs.iterator(chunk_size=200):
        ruta = None
        for cid, ruta_m in MAPA_CONCEPTOS_CAJA_A_OFICINA.items():
            if _movimiento_es_concepto_id_estricto(mov, cid):
                ruta = ruta_m
                break
        if not ruta and not _parse_lineas_concepto_movimiento(mov):
            raw = _norm_nombre_cat(mov.concepto or '')
            if 'veraz' in raw:
                ruta = MAPA_CONCEPTOS_CAJA_A_OFICINA.get('130') or MAPA_NOMBRE_CONCEPTO_A_OFICINA.get(
                    'veraz'
                )
        if not ruta:
            continue
        g = vincular_movimiento_concepto_a_gasto_oficina(mov)
        if g:
            creados += 1
    return creados


def nombre_raiz_es_extension_cierre(nombre):
    return _norm_nombre_cat(nombre) in RAICES_EXTENSION_CIERRE


def signo_fondo_oscar(nombre_sub):
    return FONDO_OSCAR_SIGNOS.get(_norm_nombre_cat(nombre_sub), 1)


def categoria_gasto_es_ingreso_extension(categoria):
    """
    Categorías de extensión que en caja se cargan como ingreso
    (Recaudación fondos, Cierre dptos., ítems + de Fondo Oscar).
    """
    if not categoria:
        return False
    raiz = categoria_gasto_raiz(categoria)
    if not raiz:
        return False
    nombre_raiz = _norm_nombre_cat(raiz.nombre)
    if nombre_raiz in ('recaudacion fondos', 'cierre dptos. tomados', 'cierre dptos tomados'):
        return True
    if nombre_raiz == 'fondo oscar':
        hoja = categoria if categoria.parent_id else None
        if not hoja:
            return False
        return signo_fondo_oscar(hoja.nombre) > 0
    return False

# Seed anterior (pre-PDF): raíces y subcategorías a desactivar.
RAICES_LEGACY_OFICINA = frozenset({
    'servicios',
    'inmueble oficina',
    'gastos contables',
})
SUBCATEGORIAS_LEGACY_SUELDOS = frozenset({
    'administración',
    'administracion',
    'productores',
    'cargas sociales',
})
SUBCATEGORIAS_LEGACY_VALES = frozenset({'productores'})

# Subcategorías de Gastos Oscar que ya no se muestran.
SUBCATEGORIAS_LEGACY_GASTOS_OSCAR = frozenset({
    'varios (quiniela-vrios, tarj. ext)',
})



def _normalizar_nombre_sucursal(nombre):
    t = (nombre or '').strip().lower()
    t = ''.join(
        c for c in unicodedata.normalize('NFD', t) if unicodedata.category(c) != 'Mn'
    )
    return t


def get_sucursal_referencia_categorias_oficina():
    """Sucursal maestra de categorías de gasto de oficina (Corrientes)."""
    from inmobiliaria.models.sucursal import Sucursal

    return Sucursal.objects.filter(nombre__icontains='corrientes').order_by('pk').first()


def sucursal_espeja_categorias_oficina_desde_referencia(sucursal):
    """True si esta sucursal debe copiar el árbol de categorías desde Corrientes (ej. Colón)."""
    if not sucursal:
        return False
    ref = get_sucursal_referencia_categorias_oficina()
    if not ref or sucursal.pk == ref.pk:
        return False
    return 'colon' in _normalizar_nombre_sucursal(sucursal.nombre)


def _es_sucursal_corrientes(sucursal):
    return bool(sucursal and 'corrientes' in _normalizar_nombre_sucursal(sucursal.nombre))


def _es_sucursal_colon(sucursal):
    return bool(sucursal and 'colon' in _normalizar_nombre_sucursal(sucursal.nombre))


def sucursales_espejo_categorias_oficina(sucursal):
    """
    Sucursales que deben compartir el mismo árbol de categorías (Corrientes ↔ Colón).
    """
    if not sucursal:
        return []
    from inmobiliaria.models.sucursal import Sucursal

    if not (_es_sucursal_corrientes(sucursal) or _es_sucursal_colon(sucursal)):
        return []

    pares = []
    for s in Sucursal.objects.exclude(pk=sucursal.pk).order_by('pk'):
        if _es_sucursal_corrientes(sucursal) and _es_sucursal_colon(s):
            pares.append(s)
        elif _es_sucursal_colon(sucursal) and _es_sucursal_corrientes(s):
            pares.append(s)
    return pares


def par_sucursales_reparto_gasto_oficina(sucursal):
    """
    Si la sucursal es Colón o Corrientes, retorna
    {'colon': Sucursal, 'corrientes': Sucursal, 'local_key': 'colon'|'corrientes'}.
    Si no aplica, None.
    """
    if not sucursal:
        return None
    from inmobiliaria.models.sucursal import Sucursal

    if _es_sucursal_colon(sucursal):
        otra = Sucursal.objects.filter(nombre__icontains='corrientes').order_by('pk').first()
        if not otra:
            return None
        return {'colon': sucursal, 'corrientes': otra, 'local_key': 'colon'}
    if _es_sucursal_corrientes(sucursal):
        otra = Sucursal.objects.filter(nombre__icontains='colon').order_by('pk').first()
        if not otra:
            return None
        return {'colon': otra, 'corrientes': sucursal, 'local_key': 'corrientes'}
    return None


def defaults_porcentajes_reparto_gasto_oficina(sucursal):
    """Sucursal logueada 100%, la otra 0%."""
    par = par_sucursales_reparto_gasto_oficina(sucursal)
    if not par:
        return None
    if par['local_key'] == 'colon':
        return {'colon': Decimal('100'), 'corrientes': Decimal('0')}
    return {'colon': Decimal('0'), 'corrientes': Decimal('100')}


def parse_porcentaje_reparto(raw):
    """Parsea un % desde POST. Retorna Decimal o None si vacío/inválido."""
    s = (raw or '').strip().replace(',', '.')
    if not s:
        return None
    try:
        return Decimal(s)
    except (InvalidOperation, TypeError, ValueError):
        return None


def validar_porcentajes_reparto_gasto_oficina(pct_colon_raw, pct_corrientes_raw, sucursal):
    """
    Valida el reparto Colón/Corrientes.
    Retorna (pct_colon, pct_corrientes, error_msg).
    Si la sucursal no es del par, retorna (None, None, None) sin error.
    """
    par = par_sucursales_reparto_gasto_oficina(sucursal)
    if not par:
        return None, None, None

    defaults = defaults_porcentajes_reparto_gasto_oficina(sucursal)
    pct_colon = parse_porcentaje_reparto(pct_colon_raw)
    pct_corrientes = parse_porcentaje_reparto(pct_corrientes_raw)
    if pct_colon is None:
        pct_colon = defaults['colon']
    if pct_corrientes is None:
        pct_corrientes = defaults['corrientes']

    if pct_colon < 0 or pct_corrientes < 0:
        return None, None, 'Los porcentajes de reparto no pueden ser negativos.'
    if pct_colon > 100 or pct_corrientes > 100:
        return None, None, 'Los porcentajes de reparto no pueden superar 100.'

    suma = pct_colon + pct_corrientes
    if abs(suma - Decimal('100')) > Decimal('0.05'):
        return None, None, 'Los porcentajes Colón + Corrientes tienen que sumar 100%.'

    # Ajuste fino para que sumen exactamente 100
    pct_colon = pct_colon.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    pct_corrientes = (Decimal('100') - pct_colon).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return pct_colon, pct_corrientes, None


def _monto_por_porcentaje(total, porcentaje, es_resto=False, total_ya_asignado=None):
    """Calcula el monto de una parte. Si es_resto, usa total - ya_asignado para cuadrar."""
    total = Decimal(str(total or 0))
    if es_resto and total_ya_asignado is not None:
        return (total - Decimal(str(total_ya_asignado))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    pct = Decimal(str(porcentaje or 0))
    return (total * pct / Decimal('100')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _norm_nombre_categoria(nombre):
    """Normaliza nombre para comparar categorías entre sucursales."""
    import re
    import unicodedata

    s = (nombre or '').strip().casefold()
    s = ''.join(
        c for c in unicodedata.normalize('NFD', s)
        if unicodedata.category(c) != 'Mn'
    )
    s = re.sub(r'\s+', ' ', s)
    # Variantes frecuentes del seed / edits a mano
    s = s.replace('contables o impuestos', 'contables e impuestos')
    return s


def _buscar_raiz_espejo(sucursal_destino, parent_nombre):
    """Encuentra la raíz equivalente aunque el nombre no sea idéntico."""
    if not sucursal_destino or not (parent_nombre or '').strip():
        return None
    exacta = CategoriaGastoOficina.objects.filter(
        sucursal=sucursal_destino,
        parent__isnull=True,
        nombre__iexact=parent_nombre.strip(),
    ).first()
    if exacta:
        return exacta
    target = _norm_nombre_categoria(parent_nombre)
    for raiz in CategoriaGastoOficina.objects.filter(
        sucursal=sucursal_destino, parent__isnull=True
    ):
        if _norm_nombre_categoria(raiz.nombre) == target:
            return raiz
    return None


def _encontrar_categoria_espejo(cat, sucursal_destino, nombre_buscar=None):
    """Misma categoría en otra sucursal (por nombre de raíz / hijo)."""
    if not cat or not sucursal_destino:
        return None
    nombre = (nombre_buscar if nombre_buscar is not None else cat.nombre or '').strip()
    if not nombre:
        return None

    if cat.parent_id:
        parent_nombre = (cat.parent.nombre or '').strip()
        parent_d = _buscar_raiz_espejo(sucursal_destino, parent_nombre)
        if not parent_d:
            return None
        if cat.vendedor_id:
            vend_d = _resolver_vendedor_espejo(sucursal_destino, cat.vendedor)
            if not vend_d:
                return None
            return CategoriaGastoOficina.objects.filter(
                sucursal=sucursal_destino,
                parent=parent_d,
                vendedor=vend_d,
            ).first()
        hijo = CategoriaGastoOficina.objects.filter(
            sucursal=sucursal_destino,
            parent=parent_d,
            nombre__iexact=nombre,
            vendedor__isnull=True,
        ).first()
        if hijo:
            return hijo
        target = _norm_nombre_categoria(nombre)
        for h in CategoriaGastoOficina.objects.filter(
            sucursal=sucursal_destino,
            parent=parent_d,
            vendedor__isnull=True,
        ):
            if _norm_nombre_categoria(h.nombre) == target:
                return h
        return None

    return _buscar_raiz_espejo(sucursal_destino, nombre)


def _asegurar_categoria_espejo(cat, sucursal_destino):
    """
    Busca o crea la categoría espejo en la otra sucursal (Colón ↔ Corrientes).
    Sin esto el reparto 25/75 queda solo en observaciones y no crea el gasto pareja.
    """
    if not cat or not sucursal_destino:
        return None
    encontrada = _encontrar_categoria_espejo(cat, sucursal_destino)
    if encontrada and not getattr(encontrada, 'eliminada', False):
        if not encontrada.activa:
            encontrada.activa = True
            encontrada.save(update_fields=['activa'])
        return encontrada

    # Subcategorías ligadas a productor: no crear a ciegas.
    if getattr(cat, 'vendedor_id', None):
        return encontrada

    if cat.parent_id:
        parent_d = _asegurar_parent_espejo(cat, sucursal_destino)
        if not parent_d or getattr(parent_d, 'eliminada', False):
            return None
        hijo_d, _created = _get_or_create_hijo(
            sucursal_destino,
            parent_d,
            (cat.nombre or '').strip(),
            cat.orden,
        )
        upd = []
        if getattr(hijo_d, 'eliminada', False):
            hijo_d.eliminada = False
            upd.append('eliminada')
        if not hijo_d.activa:
            hijo_d.activa = True
            upd.append('activa')
        if upd:
            hijo_d.save(update_fields=upd)
        return hijo_d

    raiz_d, _created = _get_or_create_raiz(
        sucursal_destino,
        (cat.nombre or '').strip(),
        cat.orden,
    )
    upd = []
    if getattr(raiz_d, 'eliminada', False):
        raiz_d.eliminada = False
        upd.append('eliminada')
    if not raiz_d.activa:
        raiz_d.activa = True
        upd.append('activa')
    if upd:
        raiz_d.save(update_fields=upd)
    return raiz_d


def _limpiar_notas_reparto_observaciones(texto):
    """Quita líneas auto de reparto/aviso/origen para no duplicarlas al reeditar."""
    if not texto:
        return ''
    out = []
    for line in str(texto).splitlines():
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if low.startswith('reparto:'):
            continue
        if low.startswith('aviso: no se pudo crear el gasto'):
            continue
        if low.startswith('origen: movimiento de caja'):
            continue
        out.append(line.rstrip())
    return '\n'.join(out).strip()


def _asegurar_parent_espejo(cat, sucursal_destino):
    """Crea la raíz espejo si hace falta (para subcategorías nuevas)."""
    if not cat.parent_id:
        return None
    parent = cat.parent
    parent_nombre = (parent.nombre or '').strip()
    existente = _buscar_raiz_espejo(sucursal_destino, parent_nombre)
    if existente:
        if existente.activa != parent.activa and not getattr(existente, 'eliminada', False):
            existente.activa = parent.activa
            existente.save(update_fields=['activa'])
        return existente
    parent_d, _ = _get_or_create_raiz(
        sucursal_destino,
        parent_nombre,
        parent.orden,
    )
    if parent_d.activa != parent.activa and not getattr(parent_d, 'eliminada', False):
        parent_d.activa = parent.activa
        parent_d.save(update_fields=['activa'])
    return parent_d


def propagar_categoria_oficina_a_espejos(
    cat,
    *,
    accion='upsert',
    nombre_anterior=None,
    cascade_hijos=False,
):
    """
    Replica alta / renombre / activación / baja de una categoría en Colón ↔ Corrientes.
    Las subcategorías ligadas a vendedor se omiten (se sincronizan por productor).
    """
    if not cat or getattr(cat, 'vendedor_id', None):
        return 0

    espejos = sucursales_espejo_categorias_oficina(cat.sucursal)
    if not espejos:
        return 0

    afectados = 0
    for destino in espejos:
        if accion == 'upsert':
            if cat.parent_id:
                parent_d = _asegurar_parent_espejo(cat, destino)
                if not parent_d or getattr(parent_d, 'eliminada', False):
                    continue
                hijo_d, created = _get_or_create_hijo(
                    destino,
                    parent_d,
                    (cat.nombre or '').strip(),
                    cat.orden,
                )
                upd = []
                if getattr(hijo_d, 'eliminada', False):
                    hijo_d.eliminada = False
                    upd.append('eliminada')
                if hijo_d.activa != cat.activa:
                    hijo_d.activa = cat.activa
                    upd.append('activa')
                if hijo_d.orden != cat.orden:
                    hijo_d.orden = cat.orden
                    upd.append('orden')
                if upd:
                    hijo_d.save(update_fields=upd)
                if created or upd:
                    afectados += 1
            else:
                raiz_d, created = _get_or_create_raiz(
                    destino,
                    (cat.nombre or '').strip(),
                    cat.orden,
                )
                upd = []
                if getattr(raiz_d, 'eliminada', False):
                    raiz_d.eliminada = False
                    upd.append('eliminada')
                if raiz_d.activa != cat.activa:
                    raiz_d.activa = cat.activa
                    upd.append('activa')
                if raiz_d.orden != cat.orden:
                    raiz_d.orden = cat.orden
                    upd.append('orden')
                if upd:
                    raiz_d.save(update_fields=upd)
                if created or upd:
                    afectados += 1

        elif accion == 'rename':
            espejo = _encontrar_categoria_espejo(
                cat, destino, nombre_buscar=nombre_anterior or cat.nombre
            )
            if not espejo:
                # Si no existía, crearla con el nombre nuevo.
                propagar_categoria_oficina_a_espejos(cat, accion='upsert')
                afectados += 1
                continue
            nuevo = (cat.nombre or '').strip()
            if nuevo and espejo.nombre != nuevo:
                espejo.nombre = nuevo
                espejo.save(update_fields=['nombre'])
                afectados += 1

        elif accion == 'toggle':
            espejo = _encontrar_categoria_espejo(cat, destino)
            if not espejo:
                propagar_categoria_oficina_a_espejos(cat, accion='upsert')
                afectados += 1
                continue
            if espejo.activa != cat.activa:
                espejo.activa = cat.activa
                espejo.save(update_fields=['activa'])
                afectados += 1
            if cascade_hijos and espejo.parent_id is None:
                CategoriaGastoOficina.objects.filter(
                    sucursal=destino, parent=espejo
                ).update(activa=cat.activa)

        elif accion == 'delete':
            espejo = _encontrar_categoria_espejo(
                cat, destino, nombre_buscar=nombre_anterior or cat.nombre
            )
            if not espejo:
                continue
            ids = [espejo.id]
            if espejo.parent_id is None:
                ids.extend(
                    list(
                        CategoriaGastoOficina.objects.filter(
                            sucursal=destino, parent=espejo
                        ).values_list('id', flat=True)
                    )
                )
            n = CategoriaGastoOficina.objects.filter(id__in=ids).update(
                eliminada=True, activa=False
            )
            if n:
                afectados += 1

    return afectados


def _resolver_vendedor_espejo(sucursal_destino, vendedor_origen):
    """Empareja productor de Corrientes con el de la sucursal destino (apellido + nombre)."""
    if not vendedor_origen or not sucursal_destino:
        return None
    ap = (vendedor_origen.apellido or '').strip()
    nom = (vendedor_origen.nombre or '').strip()
    qs = Vendedor.objects.filter(sucursal=sucursal_destino, is_active=True)
    if ap:
        qs = qs.filter(apellido__iexact=ap)
    if nom:
        qs = qs.filter(nombre__iexact=nom)
    return qs.first()


def sincronizar_categorias_gasto_oficina_desde_referencia(sucursal_destino, sucursal_origen=None):
    """
    Copia categorías y subcategorías activas/inactivas de Corrientes a la sucursal destino.
    Las subcategorías por vendedor se vinculan al productor homónimo en destino, si existe.
    """
    sucursal_origen = sucursal_origen or get_sucursal_referencia_categorias_oficina()
    if not sucursal_origen or not sucursal_destino or sucursal_origen.pk == sucursal_destino.pk:
        return {'creadas': 0, 'actualizadas': 0, 'omitido': True}

    creadas = 0
    actualizadas = 0
    raices_origen = list(
        CategoriaGastoOficina.objects.filter(
            sucursal=sucursal_origen, parent__isnull=True, eliminada=False
        )
        .prefetch_related('subcategorias__vendedor')
        .order_by('orden', 'nombre')
    )
    nombres_raiz_espejo = set()

    for raiz_o in raices_origen:
        nombre_raiz = (raiz_o.nombre or '').strip()
        if not nombre_raiz:
            continue
        nombres_raiz_espejo.add(nombre_raiz.lower())
        raiz_d, created = _get_or_create_raiz(sucursal_destino, nombre_raiz, raiz_o.orden)
        if getattr(raiz_d, 'eliminada', False):
            # Borrada a mano en destino: no resucitar ni tocar hijos.
            continue
        if created:
            creadas += 1
        upd_raiz = []
        if raiz_d.activa != raiz_o.activa:
            raiz_d.activa = raiz_o.activa
            upd_raiz.append('activa')
        if raiz_d.orden != raiz_o.orden:
            raiz_d.orden = raiz_o.orden
            upd_raiz.append('orden')
        if upd_raiz:
            raiz_d.save(update_fields=upd_raiz)
            if not created:
                actualizadas += 1

        hijos_vistos = set()
        for hijo_o in raiz_o.subcategorias.filter(eliminada=False).order_by('orden', 'nombre'):
            vendedor_d = None
            if hijo_o.vendedor_id:
                vendedor_d = _resolver_vendedor_espejo(sucursal_destino, hijo_o.vendedor)
            nombre_hijo = (hijo_o.nombre or '').strip()
            hijo_d, created_h = _get_or_create_hijo(
                sucursal_destino,
                raiz_d,
                nombre_hijo,
                hijo_o.orden,
                vendedor=vendedor_d,
            )
            if getattr(hijo_d, 'eliminada', False) and not hijo_o.vendedor_id:
                continue
            hijos_vistos.add((hijo_d.vendedor_id or 0, nombre_hijo.lower()))
            if created_h:
                creadas += 1
            upd_h = []
            if hijo_d.activa != hijo_o.activa:
                hijo_d.activa = hijo_o.activa
                upd_h.append('activa')
            if hijo_d.orden != hijo_o.orden:
                hijo_d.orden = hijo_o.orden
                upd_h.append('orden')
            if nombre_hijo and hijo_d.nombre != nombre_hijo:
                hijo_d.nombre = nombre_hijo
                upd_h.append('nombre')
            if upd_h:
                try:
                    with transaction.atomic():
                        hijo_d.save(update_fields=upd_h)
                except IntegrityError:
                    # Nombre ya usado por otra subcategoría del mismo padre.
                    upd_h = [f for f in upd_h if f != 'nombre']
                    hijo_d.refresh_from_db(fields=['nombre'])
                    if upd_h:
                        with transaction.atomic():
                            hijo_d.save(update_fields=upd_h)
                if not created_h:
                    actualizadas += 1

        for hijo_d in CategoriaGastoOficina.objects.filter(
            sucursal=sucursal_destino, parent=raiz_d, eliminada=False
        ):
            key = (hijo_d.vendedor_id or 0, (hijo_d.nombre or '').strip().lower())
            if key not in hijos_vistos and hijo_d.activa:
                hijo_d.activa = False
                hijo_d.save(update_fields=['activa'])
                actualizadas += 1

    for raiz_d in CategoriaGastoOficina.objects.filter(
        sucursal=sucursal_destino, parent__isnull=True, eliminada=False
    ):
        if (raiz_d.nombre or '').strip().lower() not in nombres_raiz_espejo and raiz_d.activa:
            raiz_d.activa = False
            raiz_d.save(update_fields=['activa'])
            CategoriaGastoOficina.objects.filter(
                sucursal=sucursal_destino, parent=raiz_d, eliminada=False
            ).update(activa=False)
            actualizadas += 1

    return {'creadas': creadas, 'actualizadas': actualizadas, 'omitido': False}


def _nombres_raices_cierre():
    return {(item[0] or '').strip().lower() for item in ESTRUCTURA_CIERRE_OFICINA}


def siguiente_orden_categoria(sucursal, parent=None):
    """Siguiente orden para agregar al final del listado (raíz o subcategorías del mismo padre)."""
    from django.db.models import Max

    agg = CategoriaGastoOficina.objects.filter(
        sucursal=sucursal,
        parent=parent,
    ).aggregate(m=Max('orden'))
    max_ord = agg['m']
    return 0 if max_ord is None else max_ord + 1


def reubicar_raices_personalizadas_al_final(sucursal):
    """
    Raíces creadas manualmente (fuera del árbol de cierre) quedan al final,
    en orden de creación.
    """
    raices_cierre = _nombres_raices_cierre()
    raices = list(
        CategoriaGastoOficina.objects.filter(sucursal=sucursal, parent__isnull=True)
    )
    oficiales = [
        r
        for r in raices
        if (r.nombre or '').strip().lower() in raices_cierre
        or (r.nombre or '').strip().lower() in RAICES_LEGACY_OFICINA
    ]
    personalizadas = sorted(
        [r for r in raices if r not in oficiales],
        key=lambda x: x.id,
    )
    if not personalizadas:
        return False

    max_orden = max((r.orden for r in oficiales), default=-1)
    next_orden = max_orden + 1
    changed = False
    for raiz in personalizadas:
        if raiz.orden != next_orden:
            raiz.orden = next_orden
            raiz.save(update_fields=['orden'])
            changed = True
        next_orden += 1
    return changed


def _map_hijos_estaticos_cierre():
    out = {}
    for nombre_raiz, hijos in ESTRUCTURA_CIERRE_OFICINA:
        if hijos == '__vendedores__':
            continue
        out[(nombre_raiz or '').strip().lower()] = {
            (h or '').strip().lower() for h in hijos
        }
    return out


def desactivar_categorias_legacy_oficina(sucursal):
    """Desactiva categorías del seed viejo (raíces legacy y subcategorías obsoletas de Sueldos/Vales)."""
    raices_cierre = _nombres_raices_cierre()
    raices_vendedor = {(n or '').strip().lower() for n in RAICES_SUBCATEGORIAS_VENDEDOR}

    for raiz in CategoriaGastoOficina.objects.filter(sucursal=sucursal, parent__isnull=True):
        nombre_raiz = (raiz.nombre or '').strip()
        nombre_l = nombre_raiz.lower()

        if nombre_l in RAICES_LEGACY_OFICINA:
            if raiz.activa:
                raiz.activa = False
                raiz.save(update_fields=['activa'])
            CategoriaGastoOficina.objects.filter(sucursal=sucursal, parent=raiz).update(activa=False)
            continue

        if nombre_l not in raices_cierre:
            continue

        for hijo in CategoriaGastoOficina.objects.filter(sucursal=sucursal, parent=raiz):
            nombre_hijo = (hijo.nombre or '').strip()
            nombre_h_l = nombre_hijo.lower()

            if nombre_l in raices_vendedor:
                # Solo desactivar legacy sin vendedor; respetar activa/inactiva manual en filas de vendedor.
                if hijo.vendedor_id:
                    continue
                if nombre_l == 'sueldos' and nombre_h_l in SUBCATEGORIAS_LEGACY_SUELDOS:
                    if hijo.activa:
                        hijo.activa = False
                        hijo.save(update_fields=['activa'])
                elif nombre_l == 'vales' and nombre_h_l in SUBCATEGORIAS_LEGACY_VALES:
                    if hijo.activa:
                        hijo.activa = False
                        hijo.save(update_fields=['activa'])
                continue

            if nombre_l == 'gastos oscar' and nombre_h_l in SUBCATEGORIAS_LEGACY_GASTOS_OSCAR:
                if not hijo.eliminada or hijo.activa:
                    hijo.eliminada = True
                    hijo.activa = False
                    hijo.save(update_fields=['eliminada', 'activa'])
                continue

def _nombre_vendedor_categoria(vendedor, nombres_usados=None):
    """
    Nombre visible de la subcategoría por vendedor.
    Si hay homónimos en la misma raíz, agrega #id para respetar el unique
    (sucursal, parent, nombre) y no tirar IntegrityError al sincronizar.
    """
    fn = getattr(vendedor, 'nombre_completo_vendedor', None)
    if callable(fn):
        base = (fn() or '').strip()
    else:
        base = str(vendedor).strip()
    if not base:
        base = f'Vendedor #{getattr(vendedor, "id", "")}'.strip()
    nombre = base[:120]
    if nombres_usados is None:
        return nombre
    key = nombre.casefold()
    if key in nombres_usados:
        sufijo = f' #{getattr(vendedor, "id", "")}'
        nombre = (base[: max(0, 120 - len(sufijo))] + sufijo)[:120]
        key = nombre.casefold()
    nombres_usados.add(key)
    return nombre


def _get_or_create_raiz(sucursal, nombre, orden):
    raiz = CategoriaGastoOficina.objects.filter(
        sucursal=sucursal,
        parent__isnull=True,
        nombre__iexact=nombre,
    ).first()
    if raiz:
        # Si el usuario la borró, no la “resucitar” con el seed.
        if getattr(raiz, 'eliminada', False):
            return raiz, False
        # No pisar ``orden``: el usuario puede reordenar categorías a mano.
        return raiz, False
    try:
        with transaction.atomic():
            return CategoriaGastoOficina.objects.create(
                sucursal=sucursal,
                nombre=nombre,
                orden=orden,
            ), True
    except IntegrityError:
        existente = CategoriaGastoOficina.objects.filter(
            sucursal=sucursal,
            parent__isnull=True,
            nombre__iexact=nombre,
        ).first()
        if existente:
            return existente, False
        raise


def _get_or_create_hijo(sucursal, parent, nombre, orden, vendedor=None):
    qs = CategoriaGastoOficina.objects.filter(
        sucursal=sucursal,
        parent=parent,
    )
    if vendedor_id := getattr(vendedor, 'id', None):
        cat = qs.filter(vendedor_id=vendedor_id).first()
    else:
        cat = qs.filter(nombre__iexact=nombre, vendedor__isnull=True).first()
    if cat:
        # Borrada a mano: no reactivar ni recrear desde el seed.
        if getattr(cat, 'eliminada', False) and not vendedor_id:
            return cat, False
        updates = []
        nombre_final = nombre
        if cat.nombre != nombre:
            # Si el nombre ya lo usa otra subcategoría, uniquificar con #id.
            conflicto = qs.filter(nombre__iexact=nombre).exclude(pk=cat.pk).exists()
            if conflicto and vendedor_id:
                sufijo = f' #{vendedor_id}'
                nombre_final = (nombre[: max(0, 120 - len(sufijo))] + sufijo)[:120]
            if cat.nombre != nombre_final:
                cat.nombre = nombre_final
                updates.append('nombre')
        # Solo sincronizar orden automático en filas de vendedor (listado alfabético).
        # Las demás respetan el orden manual del usuario.
        if vendedor_id and cat.orden != orden:
            cat.orden = orden
            updates.append('orden')
        if vendedor_id and cat.vendedor_id != vendedor_id:
            cat.vendedor_id = vendedor_id
            updates.append('vendedor')
        if updates:
            try:
                with transaction.atomic():
                    cat.save(update_fields=updates)
            except IntegrityError:
                if vendedor_id and 'nombre' in updates:
                    sufijo = f' #{vendedor_id}'
                    cat.nombre = (nombre[: max(0, 120 - len(sufijo))] + sufijo)[:120]
                    try:
                        with transaction.atomic():
                            cat.save(update_fields=updates)
                    except IntegrityError:
                        pass
                else:
                    pass
        return cat, False
    try:
        with transaction.atomic():
            return CategoriaGastoOficina.objects.create(
                sucursal=sucursal,
                parent=parent,
                nombre=nombre,
                orden=orden,
                vendedor=vendedor,
            ), True
    except IntegrityError:
        if vendedor_id:
            existente = qs.filter(vendedor_id=vendedor_id).first()
            if existente:
                return existente, False
            # Nombre tomado por otra fila: reintentar con #id.
            sufijo = f' #{vendedor_id}'
            nombre_alt = (nombre[: max(0, 120 - len(sufijo))] + sufijo)[:120]
            try:
                with transaction.atomic():
                    return CategoriaGastoOficina.objects.create(
                        sucursal=sucursal,
                        parent=parent,
                        nombre=nombre_alt,
                        orden=orden,
                        vendedor=vendedor,
                    ), True
            except IntegrityError:
                existente = qs.filter(vendedor_id=vendedor_id).first()
                if existente:
                    return existente, False
                existente = qs.filter(nombre__iexact=nombre_alt).first()
                if existente:
                    return existente, False
                raise
        existente = qs.filter(nombre__iexact=nombre, vendedor__isnull=True).first()
        if existente:
            return existente, False
        existente = qs.filter(nombre__iexact=nombre).first()
        if existente:
            return existente, False
        raise


def _sync_subcategorias_vendedores(sucursal, raiz):
    vendedores = list(
        Vendedor.objects.filter(sucursal=sucursal, is_active=True).order_by('apellido', 'nombre', 'id')
    )
    vendedor_ids = {v.id for v in vendedores}
    nombres_usados = set()
    for i, vendedor in enumerate(vendedores):
        _get_or_create_hijo(
            sucursal,
            raiz,
            _nombre_vendedor_categoria(vendedor, nombres_usados),
            i,
            vendedor=vendedor,
        )
    # Desactivar subcategorías de vendedores que ya no están activos.
    obsoletas = CategoriaGastoOficina.objects.filter(
        sucursal=sucursal,
        parent=raiz,
        vendedor__isnull=False,
    ).exclude(vendedor_id__in=vendedor_ids)
    if obsoletas.exists():
        obsoletas.update(activa=False)
    # Solo desactivar subcategorías legacy genéricas (Productores, Administración…), no las creadas a mano.
    nombre_raiz_l = (raiz.nombre or '').strip().lower()
    legacy_nombres = set()
    if nombre_raiz_l == 'sueldos':
        legacy_nombres = SUBCATEGORIAS_LEGACY_SUELDOS
    elif nombre_raiz_l == 'vales':
        legacy_nombres = SUBCATEGORIAS_LEGACY_VALES
    if legacy_nombres:
        for hijo in CategoriaGastoOficina.objects.filter(
            sucursal=sucursal,
            parent=raiz,
            vendedor__isnull=True,
            activa=True,
        ):
            if (hijo.nombre or '').strip().lower() in legacy_nombres:
                hijo.activa = False
                hijo.save(update_fields=['activa'])


def asegurar_estructura_cierre_oficina(sucursal):
    """
    Asegura el árbol de categorías del resumen de cierre (modelo PDF).
    Sincroniza vendedores bajo Sueldos, Vales y Comisiones vendedores.
    Colón usa el árbol ya cargado en Corrientes.
    """
    if not sucursal:
        return False

    if sucursal_espeja_categorias_oficina_desde_referencia(sucursal):
        sincronizar_categorias_gasto_oficina_desde_referencia(sucursal)
        return False

    creadas_alguna = False
    for orden, item in enumerate(ESTRUCTURA_CIERRE_OFICINA):
        nombre_raiz, hijos = item
        raiz, creada = _get_or_create_raiz(sucursal, nombre_raiz, orden)
        creadas_alguna = creadas_alguna or creada
        if hijos == '__vendedores__':
            _sync_subcategorias_vendedores(sucursal, raiz)
            continue
        for i, hijo in enumerate(hijos):
            _, creada_h = _get_or_create_hijo(sucursal, raiz, hijo, i)
            creadas_alguna = creadas_alguna or creada_h
    desactivar_categorias_legacy_oficina(sucursal)
    return creadas_alguna


def asegurar_categorias_base(sucursal):
    if sucursal_espeja_categorias_oficina_desde_referencia(sucursal):
        sincronizar_categorias_gasto_oficina_desde_referencia(sucursal)
        return False
    vacia = not CategoriaGastoOficina.objects.filter(sucursal=sucursal).exists()
    asegurar_estructura_cierre_oficina(sucursal)
    return vacia


def asegurar_categoria_vales(sucursal):
    """Mantiene compatibilidad: asegura raíz Vales y subcategorías por vendedor."""
    asegurar_estructura_cierre_oficina(sucursal)
    return CategoriaGastoOficina.objects.filter(
        sucursal=sucursal,
        parent__isnull=True,
        nombre__iexact='Vales',
    ).first()


def categoria_gasto_raiz(categoria):
    cat = categoria
    while cat and cat.parent_id:
        cat = cat.parent
    return cat


def categoria_gasto_es_vale(categoria):
    raiz = categoria_gasto_raiz(categoria)
    return bool(raiz and (raiz.nombre or '').strip().lower() == 'vales')


def categoria_gasto_es_sueldo(categoria):
    raiz = categoria_gasto_raiz(categoria)
    return bool(raiz and (raiz.nombre or '').strip().lower() == 'sueldos')


def _fecha_mes_anterior_ultimo_dia(fecha_pago):
    """Último día del mes anterior a la fecha de pago."""
    if not fecha_pago:
        return None
    if fecha_pago.month == 1:
        return date(fecha_pago.year - 1, 12, 31)
    ultimo = calendar.monthrange(fecha_pago.year, fecha_pago.month - 1)[1]
    return date(fecha_pago.year, fecha_pago.month - 1, ultimo)


def fecha_imputacion_sueldo(fecha_pago):
    """
    El sueldo que se paga en un mes corresponde siempre al mes anterior.
    Ej.: pago el 6/09 → se imputa a agosto.
    """
    return _fecha_mes_anterior_ultimo_dia(fecha_pago)


def _fecha_pago_gasto_sueldo(gasto):
    """
    Fecha de pago según el movimiento de caja (propio o del gasto pareja del reparto).
    Sin movimiento devuelve None: gasto.fecha ya es la imputación y reusarla
    correría el sueldo un mes para atrás en cada pasada.
    """
    mov = getattr(gasto, 'movimiento_caja', None)
    if mov is None and getattr(gasto, 'gasto_relacionado_id', None):
        rel = getattr(gasto, 'gasto_relacionado', None)
        mov = getattr(rel, 'movimiento_caja', None) if rel is not None else None
    if mov is not None:
        ft = getattr(mov, 'fecha_transferencia', None)
        if ft:
            return ft
        fa = getattr(mov, 'fecha', None)
        if fa:
            if hasattr(fa, 'tzinfo') and fa.tzinfo is not None:
                return timezone.localtime(fa).date()
            if hasattr(fa, 'date'):
                return fa.date()
            return fa
    return None


def alinear_fecha_sueldo_mes_anterior(gasto):
    """Si es sueldo, deja fecha = último día del mes anterior al pago."""
    if not gasto or not categoria_gasto_es_sueldo(getattr(gasto, 'categoria', None)):
        return gasto
    imp = fecha_imputacion_sueldo(_fecha_pago_gasto_sueldo(gasto))
    if imp and gasto.fecha != imp:
        gasto.fecha = imp
        gasto.save(update_fields=['fecha'])
    return gasto


def reimputar_gastos_sueldo_mes_anterior(sucursal, fecha_desde=None, fecha_hasta=None):
    """
    Ajusta sueldos ya cargados: el mes de imputación es el anterior al pago.
    Así un pago del 6/09 entra en el cierre de agosto.
    """
    if not sucursal:
        return 0
    from django.db.models import Q

    qs = (
        GastoOficina.objects.filter(sucursal=sucursal)
        .filter(
            Q(categoria__nombre__iexact='Sueldos')
            | Q(categoria__parent__nombre__iexact='Sueldos')
        )
        .select_related(
            'categoria', 'categoria__parent', 'movimiento_caja',
            'gasto_relacionado', 'gasto_relacionado__movimiento_caja',
        )
    )
    if fecha_desde and fecha_hasta:
        # Incluye pagos del mes siguiente (aún con fecha vieja en el mes de pago).
        # Los espejos del reparto se buscan por el movimiento del gasto pareja.
        y, m = fecha_hasta.year, fecha_hasta.month
        if m == 12:
            sig_hasta = date(y + 1, 12, 31)
        else:
            sig_hasta = date(y, m + 1, calendar.monthrange(y, m + 1)[1])
        qs = qs.filter(
            Q(fecha__gte=fecha_desde, fecha__lte=sig_hasta)
            | Q(
                movimiento_caja__fecha_transferencia__gte=fecha_desde,
                movimiento_caja__fecha_transferencia__lte=sig_hasta,
            )
            | Q(
                movimiento_caja__fecha__date__gte=fecha_desde,
                movimiento_caja__fecha__date__lte=sig_hasta,
            )
            | Q(
                gasto_relacionado__movimiento_caja__fecha_transferencia__gte=fecha_desde,
                gasto_relacionado__movimiento_caja__fecha_transferencia__lte=sig_hasta,
            )
            | Q(
                gasto_relacionado__movimiento_caja__fecha__date__gte=fecha_desde,
                gasto_relacionado__movimiento_caja__fecha__date__lte=sig_hasta,
            )
        )
    n = 0
    for gasto in qs.iterator(chunk_size=200):
        antes = gasto.fecha
        alinear_fecha_sueldo_mes_anterior(gasto)
        if gasto.fecha != antes:
            n += 1
    return n


def categoria_gasto_es_ingreso(categoria):
    raiz = categoria_gasto_raiz(categoria)
    if raiz and (raiz.nombre or '').strip().lower() == 'ingresos':
        return True
    return categoria_gasto_es_ingreso_extension(categoria)


def _raiz_es_vendedores(categoria):
    raiz = categoria_gasto_raiz(categoria)
    if not raiz:
        return False
    return (raiz.nombre or '').strip() in RAICES_SUBCATEGORIAS_VENDEDOR


def categorias_opciones(sucursal):
    """Lista plana para selects: solo hojas (subcategorías) o raíces sin hijos."""
    raices = (
        CategoriaGastoOficina.objects.filter(
            sucursal=sucursal, activa=True, parent__isnull=True, eliminada=False
        )
        .prefetch_related('subcategorias')
        .order_by('orden', 'nombre')
    )
    opciones = []
    for raiz in raices:
        hijos = [
            s
            for s in raiz.subcategorias.all()
            if s.activa and not getattr(s, 'eliminada', False)
        ]
        if hijos:
            for hijo in sorted(hijos, key=lambda x: (x.orden, x.nombre)):
                opciones.append({'id': hijo.id, 'label': hijo.nombre_ruta()})
        else:
            opciones.append({'id': raiz.id, 'label': raiz.nombre})
    return opciones


def categoria_gasto_requiere_productor(categoria):
    """Legacy: Sueldos › Productores / Vales sin vendedor vinculado."""
    if not categoria:
        return False
    if getattr(categoria, 'vendedor_id', None):
        return False
    if categoria_gasto_es_vale(categoria):
        return True
    if not categoria.parent_id:
        return False
    parent = categoria.parent
    return (
        (parent.nombre or '').strip().lower() == 'sueldos'
        and (categoria.nombre or '').strip().lower() == 'productores'
    )


def categorias_opciones_con_flags(sucursal):
    opciones = categorias_opciones(sucursal)
    ids = [op['id'] for op in opciones]
    cats = {
        c.id: c
        for c in CategoriaGastoOficina.objects.filter(id__in=ids).select_related('parent', 'vendedor')
    }
    for op in opciones:
        cat = cats.get(op['id'])
        op['requiere_productor'] = categoria_gasto_requiere_productor(cat)
        op['es_vale'] = categoria_gasto_es_vale(cat)
        op['es_ingreso'] = categoria_gasto_es_ingreso(cat)
        op['vendedor_id'] = getattr(cat, 'vendedor_id', None)
        if cat and cat.parent_id:
            op['raiz_nombre'] = (cat.parent.nombre or '').strip()
            op['subnombre'] = (cat.nombre or '').strip()
        elif cat:
            op['raiz_nombre'] = (cat.nombre or '').strip()
            op['subnombre'] = (cat.nombre or '').strip()
        else:
            partes = (op.get('label') or '').split(' › ', 1)
            op['raiz_nombre'] = partes[0].strip()
            op['subnombre'] = partes[1].strip() if len(partes) > 1 else partes[0].strip()
        op['busqueda'] = f"{op['raiz_nombre']} {op['subnombre']}".casefold()
    return opciones


def categorias_opciones_grupos(sucursal, opciones=None):
    """Agrupa subcategorías por categoría raíz (para filtro + autocomplete)."""
    if opciones is None:
        opciones = categorias_opciones_con_flags(sucursal)
    orden = []
    mapa = {}
    for op in opciones:
        raiz = op.get('raiz_nombre') or 'Otros'
        if raiz not in mapa:
            mapa[raiz] = []
            orden.append(raiz)
        mapa[raiz].append(op)
    return [{'raiz': raiz, 'opciones': mapa[raiz]} for raiz in orden]


def asegurar_categorias_oficina_si_faltan(sucursal):
    """
    Solo sincroniza la estructura si la sucursal no tiene categorías todavía.
    Evita get_or_create + sync de vendedores en cada GET de nuevo movimiento.
    """
    if not sucursal:
        return False
    if CategoriaGastoOficina.objects.filter(sucursal=sucursal).exists():
        return False
    return asegurar_categorias_base(sucursal)


def vendedor_desde_categoria(categoria):
    if categoria and getattr(categoria, 'vendedor_id', None):
        return categoria.vendedor
    return None


def _fmt_pct_reparto(pct):
    """Formato legible de porcentaje (80 o 80.5)."""
    if pct is None:
        return ''
    s = f'{Decimal(str(pct)):.2f}'.rstrip('0').rstrip('.')
    return s


def registrar_gasto_oficina_desde_movimiento(
    movimiento,
    categoria,
    descripcion,
    observaciones='',
    vendedor=None,
    usuario=None,
    porcentaje_colon=None,
    porcentaje_corrientes=None,
    monto_base=None,
    signo_por_tipo_movimiento=False,
    reciclable=False,
):
    """
    Crea el GastoOficina del movimiento. Si hay reparto Colón/Corrientes,
    crea también el gasto en la otra sucursal con su % (sin movimiento de caja allí).
    El egreso de caja queda 100% en la sucursal donde se cargó.
    ``monto_base``: importe de la línea del concepto en cobros multi-concepto.
    ``signo_por_tipo_movimiento``: egreso +, ingreso − aunque la categoría sea de Ingresos
    (conceptos mapeados: el cierre usa el neto de caja con ese signo).
    """
    if monto_base is not None:
        total = abs(Decimal(str(monto_base)))
    else:
        total = (
            Decimal(str(movimiento.monto_efectivo or 0))
            + Decimal(str(movimiento.monto_cheque or 0))
            + Decimal(str(movimiento.monto_tarjeta or 0))
            + Decimal(str(movimiento.monto_deposito or 0))
        )
    # Solo USD: el gasto de oficina usa el monto en dólares como base del reparto.
    if monto_base is None and abs(total) < Decimal('0.005'):
        m_dol = Decimal(str(getattr(movimiento, 'monto_dolares', None) or 0))
        if abs(m_dol) > Decimal('0.005'):
            total = m_dol
    if movimiento.tipo == TipoMovimientoCajaEnum.INGRESO:
        total = -total
    elif signo_por_tipo_movimiento:
        total = abs(total)
    elif categoria_gasto_es_ingreso(categoria):
        total = -abs(total)
    fecha = _fecha_dia_carga_movimiento(movimiento) or timezone.localdate()
    if not _categoria_es_gastos_bancarios(categoria):
        ft = getattr(movimiento, 'fecha_transferencia', None)
        if ft:
            fecha = ft
    if categoria_gasto_es_sueldo(categoria):
        fecha = fecha_imputacion_sueldo(fecha) or fecha

    if not vendedor:
        vendedor = vendedor_desde_categoria(categoria)

    descripcion = (descripcion or categoria.nombre_ruta())[:255]
    observaciones = _limpiar_notas_reparto_observaciones(observaciones or '')
    sucursal_local = movimiento.sucursal
    par = par_sucursales_reparto_gasto_oficina(sucursal_local)

    # Sin par o sin porcentajes: comportamiento histórico (100% local).
    if not par or porcentaje_colon is None or porcentaje_corrientes is None:
        return GastoOficina.objects.create(
            sucursal=sucursal_local,
            categoria=categoria,
            fecha=fecha,
            monto=total,
            descripcion=descripcion,
            observaciones=observaciones,
            movimiento_caja=movimiento,
            vendedor=vendedor,
            usuario_creacion=usuario,
            porcentaje=Decimal('100') if par else None,
            monto_total=total if par else None,
            reciclable=bool(reciclable),
        )

    pct_colon = Decimal(str(porcentaje_colon))
    pct_corrientes = Decimal(str(porcentaje_corrientes))
    local_key = par['local_key']
    pct_local = pct_colon if local_key == 'colon' else pct_corrientes
    pct_otra = pct_corrientes if local_key == 'colon' else pct_colon
    sucursal_otra = par['corrientes'] if local_key == 'colon' else par['colon']

    monto_local = _monto_por_porcentaje(total, pct_local)
    monto_otra = _monto_por_porcentaje(total, pct_otra, es_resto=True, total_ya_asignado=monto_local)

    nota_reparto = (
        f'Reparto: Colón {_fmt_pct_reparto(pct_colon)}% / '
        f'Corrientes {_fmt_pct_reparto(pct_corrientes)}%'
        f' (total ${abs(total):.2f}).'
    )
    obs_local = f'{observaciones}\n{nota_reparto}'.strip() if observaciones else nota_reparto

    gasto_local = GastoOficina.objects.create(
        sucursal=sucursal_local,
        categoria=categoria,
        fecha=fecha,
        monto=monto_local,
        descripcion=descripcion,
        observaciones=obs_local,
        movimiento_caja=movimiento,
        vendedor=vendedor,
        usuario_creacion=usuario,
        porcentaje=pct_local,
        monto_total=total,
        reciclable=bool(reciclable),
    )

    if abs(monto_otra) < Decimal('0.005'):
        return gasto_local

    cat_otra = _asegurar_categoria_espejo(categoria, sucursal_otra)
    if not cat_otra:
        # Sin categoría espejo no se puede imputar a la otra sucursal.
        gasto_local.observaciones = (
            f'{obs_local}\n'
            f'AVISO: no se pudo crear el gasto en {sucursal_otra.nombre} '
            f'(falta categoría espejo).'
        ).strip()
        gasto_local.save(update_fields=['observaciones', 'fecha_modificacion'])
        return gasto_local

    vendedor_otra = None
    if vendedor:
        vendedor_otra = _resolver_vendedor_espejo(sucursal_otra, vendedor)

    obs_otra = (
        f'{observaciones}\n{nota_reparto}\n'
        f'Origen: movimiento de caja #{movimiento.id} en {sucursal_local.nombre}.'
    ).strip()

    gasto_otra = GastoOficina.objects.create(
        sucursal=sucursal_otra,
        categoria=cat_otra,
        fecha=fecha,
        monto=monto_otra,
        descripcion=descripcion,
        observaciones=obs_otra,
        movimiento_caja=None,
        vendedor=vendedor_otra,
        usuario_creacion=usuario,
        porcentaje=pct_otra,
        monto_total=total,
        gasto_relacionado=gasto_local,
        reciclable=bool(reciclable),
    )
    gasto_local.gasto_relacionado = gasto_otra
    gasto_local.save(update_fields=['gasto_relacionado', 'fecha_modificacion'])
    return gasto_local


def reparar_pares_reparto_faltantes(sucursal, fecha_desde=None, fecha_hasta=None):
    """
    Crea en ``sucursal`` los GastoOficina pareja que faltan cuando el egreso
    se cargó en la otra (Colón↔Corrientes) con % < 100 y no se generó el espejo.
    """
    par = par_sucursales_reparto_gasto_oficina(sucursal)
    if not par:
        return 0
    otra = par['corrientes'] if par['local_key'] == 'colon' else par['colon']

    qs = (
        GastoOficina.objects.filter(
            sucursal=otra,
            movimiento_caja__isnull=False,
            porcentaje__isnull=False,
            monto_total__isnull=False,
        )
        .select_related(
            'categoria',
            'categoria__parent',
            'gasto_relacionado',
            'movimiento_caja',
            'vendedor',
        )
        .order_by('id')
    )
    # Ampliar un poco el rango: el par usa fecha de transferencia (puede ser mes anterior).
    if fecha_desde:
        from datetime import timedelta

        qs = qs.filter(fecha__gte=fecha_desde - timedelta(days=45))
    if fecha_hasta:
        qs = qs.filter(fecha__lte=fecha_hasta)

    creados = 0
    for g in qs:
        try:
            pct_otra = Decimal(str(g.porcentaje or 0)).quantize(Decimal('0.01'))
        except Exception:
            continue
        if pct_otra >= Decimal('99.99'):
            continue
        pct_local = (Decimal('100') - pct_otra).quantize(Decimal('0.01'))
        if pct_local <= Decimal('0.01'):
            continue

        # ¿Ya existe el par en esta sucursal?
        if g.gasto_relacionado_id and getattr(g.gasto_relacionado, 'sucursal_id', None) == sucursal.id:
            continue
        pareja = GastoOficina.objects.filter(
            sucursal=sucursal, gasto_relacionado_id=g.id
        ).first()
        if not pareja and g.gasto_relacionado_id:
            pareja = GastoOficina.objects.filter(
                sucursal=sucursal, id=g.gasto_relacionado_id
            ).first()
        if pareja:
            if g.gasto_relacionado_id != pareja.id:
                g.gasto_relacionado = pareja
                g.save(update_fields=['gasto_relacionado', 'fecha_modificacion'])
            continue

        cat_local = _asegurar_categoria_espejo(g.categoria, sucursal)
        if not cat_local:
            continue

        total = Decimal(str(g.monto_total or 0))
        monto_ya = Decimal(str(g.monto or 0))
        monto_local = (total - monto_ya).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if abs(monto_local) < Decimal('0.005'):
            monto_local = _monto_por_porcentaje(total, pct_local)

        mov = g.movimiento_caja
        mov_id = getattr(mov, 'id', None)
        nota = (
            f'Reparto reparado desde {otra.nombre} '
            f'(mov. caja #{mov_id}).'
            if mov_id
            else f'Reparto reparado desde {otra.nombre}.'
        )
        obs = _limpiar_notas_reparto_observaciones(g.observaciones or '')
        # Reconstruir nota de % si estaba en el origen
        import re

        m_rep = re.search(
            r'Reparto:\s*Col[oó]n\s+([\d.,]+)%\s*/\s*Corrientes\s+([\d.,]+)%',
            g.observaciones or '',
            re.IGNORECASE,
        )
        if m_rep:
            nota_reparto = (
                f'Reparto: Colón {m_rep.group(1)}% / Corrientes {m_rep.group(2)}%'
                f' (total ${abs(total):.2f}).'
            )
        else:
            nota_reparto = (
                f'Reparto: parte {_fmt_pct_reparto(pct_local)}% en {sucursal.nombre}'
                f' (total ${abs(total):.2f}).'
            )
        obs_local = '\n'.join(x for x in (obs, nota_reparto, nota) if x).strip()

        vendedor_local = None
        if g.vendedor_id:
            vendedor_local = _resolver_vendedor_espejo(sucursal, g.vendedor)

        nuevo = GastoOficina.objects.create(
            sucursal=sucursal,
            categoria=cat_local,
            fecha=g.fecha,
            monto=monto_local,
            descripcion=g.descripcion,
            observaciones=obs_local[:2000],
            movimiento_caja=None,
            vendedor=vendedor_local,
            usuario_creacion=g.usuario_creacion,
            porcentaje=pct_local,
            monto_total=total,
            gasto_relacionado=g,
        )
        g.gasto_relacionado = nuevo
        g.save(update_fields=['gasto_relacionado', 'fecha_modificacion'])
        creados += 1
    return creados


def eliminar_gastos_oficina_de_movimiento(movimiento):
    """Borra gastos de oficina del movimiento y su par en la otra sucursal."""
    if not movimiento:
        return
    gastos = list(
        GastoOficina.objects.filter(movimiento_caja=movimiento).select_related('gasto_relacionado')
    )
    ids_borrar = set()
    for g in gastos:
        ids_borrar.add(g.id)
        if g.gasto_relacionado_id:
            ids_borrar.add(g.gasto_relacionado_id)
        # También pares que apuntan a este gasto
        for pareja_id in GastoOficina.objects.filter(
            gasto_relacionado_id=g.id
        ).values_list('id', flat=True):
            ids_borrar.add(pareja_id)
    if ids_borrar:
        GastoOficina.objects.filter(id__in=ids_borrar).delete()


def validar_gasto_oficina_post(sucursal, categoria_id, descripcion, vendedor_id_raw):
    """
    Valida datos de gasto de oficina desde nuevo movimiento.
    Retorna (categoria, vendedor, error_msg).
    """
    if not categoria_id.isdigit():
        return None, None, 'Elegí la categoría del gasto de oficina.'

    categoria = CategoriaGastoOficina.objects.filter(
        id=int(categoria_id),
        sucursal=sucursal,
        activa=True,
    ).select_related('parent', 'vendedor').first()
    if not categoria:
        return None, None, 'La categoría de gasto de oficina no es válida.'

    descripcion = (descripcion or '').strip()
    if not descripcion:
        return None, None, 'La descripción del gasto de oficina es obligatoria.'

    vendedor = vendedor_desde_categoria(categoria)
    if not vendedor and categoria_gasto_requiere_productor(categoria):
        if not vendedor_id_raw:
            if categoria_gasto_es_vale(categoria):
                return None, None, 'Para Vales tenés que elegir el productor.'
            return None, None, 'Para esta categoría tenés que elegir el productor.'
        try:
            vid = int(vendedor_id_raw)
        except (TypeError, ValueError):
            return None, None, 'ID de productor inválido.'
        vendedor = Vendedor.objects.filter(id=vid, sucursal=sucursal).first()
        if not vendedor:
            return None, None, 'El productor elegido no pertenece a esta sucursal.'

    return categoria, vendedor, None
