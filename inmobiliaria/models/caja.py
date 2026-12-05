import re

from django.db import models

# Abreviatura «RE» (= recibo) en tipo de comprobante o al inicio del texto de concepto
_RE_ABREV_RECIBO_INICIO = re.compile(r'^RE\s+', re.IGNORECASE)
from django.conf import settings
from django.utils import timezone
from decimal import Decimal

# Palabra "vale" / "vales" en nombre de concepto (caja) para registrar ValeVendedor automático.
_CONCEPTO_VALE_NOMBRE_RE = re.compile(r"\bvales?\b", re.IGNORECASE)
_COMPROBANTE_PLACEHOLDER_RE = re.compile(r'^0+-0+$')


def _es_comprobante_placeholder(valor) -> bool:
    """True si el N° de comprobante está vacío o es el placeholder del formulario (0000-00000000)."""
    n = (valor or '').strip()
    if not n:
        return True
    if n in ('0', '0000-00000000', '0000-0000000'):
        return True
    return bool(_COMPROBANTE_PLACEHOLDER_RE.match(n))


class TipoMovimientoCajaEnum(models.TextChoices):
    INGRESO = 'IN', 'Ingreso'
    EGRESO = 'EG', 'Egreso'

class TipoComprobanteEnum(models.TextChoices):
    RECIBO = 'RC', 'Recibo'
    LIQUIDACION = 'LQ', 'Liquidación'
    GASTO = 'GS', 'Gasto'
    OTRO = 'OT', 'Otro'

class TipoDescuentoEnum(models.TextChoices):
    PROPIETARIO = 'PR', 'Propietario'
    INQUILINO = 'IN', 'Inquilino'
    OFICINA = 'OF', 'Oficina'


class MovimientoCajaActivosManager(models.Manager):
    """Movimientos que siguen vigentes en la caja (no anulados)."""

    def get_queryset(self):
        return super().get_queryset().filter(fecha_eliminacion__isnull=True)


class Caja(models.Model):
    ESTADO_CHOICES = [
        ('abierta', 'Abierta'),
        ('cerrada', 'Cerrada'),
    ]
    
    numero = models.AutoField(primary_key=True)
    sucursal = models.ForeignKey('Sucursal', on_delete=models.PROTECT)
    fecha_apertura = models.DateTimeField(auto_now_add=True)
    fecha_cierre = models.DateTimeField(null=True, blank=True)
    # 14 dígitos: soporta saldos acumulados altos (10,2 overflow > ~100M)
    saldo_inicial = models.DecimalField(max_digits=14, decimal_places=2)
    saldo_final = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    cotizacion_dolar = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Cotización dólar del día',
        help_text='ARS por 1 USD. Se define al abrir la caja y se usa en los movimientos del día.',
    )
    estado = models.CharField(max_length=10, choices=ESTADO_CHOICES, default='abierta')
    usuario_apertura = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='cajas_abiertas')
    usuario_cierre = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='cajas_cerradas', null=True, blank=True)
    observaciones_apertura = models.TextField(blank=True)
    observaciones_cierre = models.TextField(blank=True)
    
    def get_saldo_actual(self):
        """
        Saldo = inicial + ingresos − egresos.
        En transferencia usa cupones si existen; si no, ``monto_deposito``
        (evita ingresos con cupones que no sumaban cuando el campo quedó en 0).
        """
        movimientos = (
            MovimientoCaja.objects.filter(caja=self)
            .prefetch_related('transferencias')
            .only(
                'id',
                'tipo',
                'monto_efectivo',
                'monto_cheque',
                'monto_tarjeta',
                'monto_deposito',
            )
        )
        ingresos = Decimal('0')
        egresos = Decimal('0')
        for m in movimientos:
            cups = [
                t for t in m.transferencias.all()
                if Decimal(str(t.monto or 0)) > 0
            ]
            if cups:
                dep = sum((Decimal(str(t.monto or 0)) for t in cups), Decimal('0'))
            else:
                dep = Decimal(str(m.monto_deposito or 0))
            total = (
                Decimal(str(m.monto_efectivo or 0))
                + Decimal(str(m.monto_cheque or 0))
                + Decimal(str(m.monto_tarjeta or 0))
                + dep
            )
            if (m.tipo or '').upper() in (
                TipoMovimientoCajaEnum.INGRESO,
                'IN',
                'I',
                'INGRESO',
            ):
                ingresos += total
            else:
                egresos += total
        return (
            Decimal(str(self.saldo_inicial or 0))
            + ingresos.quantize(Decimal('0.01'))
            - egresos.quantize(Decimal('0.01'))
        )

    def __str__(self):
        return f"Caja #{self.numero} - {self.sucursal}"
    
    class Meta:
        db_table = 'inmobiliaria_caja'
        unique_together = ('numero', 'sucursal')
        verbose_name = 'Caja'
        verbose_name_plural = 'Cajas'
        ordering = ['-fecha_apertura']


class CajaArqueoCierre(models.Model):
    """Conteo físico al cierre (superusuario): saldo por medio de pago / cuenta."""

    caja = models.OneToOneField(
        Caja,
        on_delete=models.CASCADE,
        related_name='arqueo_cierre',
    )
    efectivo = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    cheque = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tarjeta = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    dolares = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    deposito_galicia = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    deposito_mp = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    cuentas_json = models.JSONField(default=dict, blank=True)
    registrado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='arqueos_caja_registrados',
    )
    fecha_registro = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'inmobiliaria_caja_arqueo_cierre'
        verbose_name = 'Arqueo de cierre de caja'
        verbose_name_plural = 'Arqueos de cierre de caja'

    def __str__(self):
        return f'Arqueo caja #{self.caja_id} — ${self.total_ars()}'

    def total_ars(self):
        total = Decimal('0')
        for attr in ('efectivo', 'cheque', 'tarjeta', 'deposito_galicia', 'deposito_mp'):
            total += Decimal(str(getattr(self, attr, None) or 0))
        for val in (self.cuentas_json or {}).values():
            try:
                total += Decimal(str(val or 0))
            except Exception:
                pass
        return total

    def monto_cuenta(self, cuenta_id):
        raw = (self.cuentas_json or {}).get(str(cuenta_id))
        if raw is None:
            return Decimal('0')
        try:
            return Decimal(str(raw))
        except Exception:
            return Decimal('0')


class CajaArqueoManual(models.Model):
    """Conteo físico ajustado por super admin mientras la caja está abierta."""

    caja = models.OneToOneField(
        Caja,
        on_delete=models.CASCADE,
        related_name='arqueo_manual',
    )
    efectivo = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    cheque = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tarjeta = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    dolares = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    deposito_galicia = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    deposito_mp = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    cuentas_json = models.JSONField(default=dict, blank=True)
    anteriores_json = models.JSONField(
        default=dict,
        blank=True,
        help_text='Saldos ANTERIOR por medio (fijos). El saldo actual = anterior + ingresos − egresos.',
    )
    registrado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='arqueos_manuales_caja',
    )
    fecha_registro = models.DateTimeField(auto_now_add=True)
    fecha_actualizacion = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'inmobiliaria_caja_arqueo_manual'
        verbose_name = 'Arqueo manual de caja'
        verbose_name_plural = 'Arqueos manuales de caja'

    def __str__(self):
        return f'Arqueo manual caja #{self.caja_id} — ${self.total_ars()}'

    def total_ars(self):
        total = Decimal('0')
        for attr in ('efectivo', 'cheque', 'tarjeta', 'deposito_galicia', 'deposito_mp'):
            total += Decimal(str(getattr(self, attr, None) or 0))
        for val in (self.cuentas_json or {}).values():
            try:
                total += Decimal(str(val or 0))
            except Exception:
                pass
        return total

    def monto_cuenta(self, cuenta_id):
        raw = (self.cuentas_json or {}).get(str(cuenta_id))
        if raw is None:
            return Decimal('0')
        try:
            return Decimal(str(raw))
        except Exception:
            return Decimal('0')

    def como_dict_arqueo(self):
        return {
            'efectivo': self.efectivo,
            'cheque': self.cheque,
            'tarjeta': self.tarjeta,
            'dolares': self.dolares,
            'deposito_galicia': self.deposito_galicia,
            'deposito_mp': self.deposito_mp,
            'cuentas_json': self.cuentas_json or {},
        }


class MovimientoCaja(models.Model):
    fecha = models.DateTimeField(
        default=timezone.now,
        help_text='Fecha del movimiento (comprobante/transferencia). Puede ser anterior al día de carga en caja.',
    )
    tipo = models.CharField(
        max_length=2,
        choices=TipoMovimientoCajaEnum.choices,
        default=TipoMovimientoCajaEnum.INGRESO
    )
    tipo_comprobante = models.CharField(
        max_length=2,
        choices=TipoComprobanteEnum.choices,
        default=TipoComprobanteEnum.RECIBO
    )
    numero_liquidacion = models.CharField(max_length=50, blank=True)
    concepto = models.TextField(blank=True)
    concepto_detalle = models.TextField(blank=True, help_text='JSON completo de conceptos para recibos de contrato')
    cuenta = models.ForeignKey('Cuenta', on_delete=models.SET_NULL, null=True, blank=True)
    propiedad = models.ForeignKey('Propiedad', on_delete=models.SET_NULL, null=True, blank=True)
    fecha_desde = models.DateField(null=True, blank=True)
    fecha_hasta = models.DateField(null=True, blank=True)
    monto_efectivo = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    monto_cheque = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    monto_tarjeta = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    monto_deposito = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    monto_dolares = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        help_text='Dólares (USD) del movimiento: ingreso o egreso en efectivo dólar; no suma al total en ARS.',
    )
    destino_deposito = models.CharField(
        max_length=50,  # ✅ Aumentado para permitir "cuenta_1", "cuenta_2", etc.
        choices=[
            ('galicia', 'Galicia'),
            ('mp', 'Mercado Pago'),
            ('mixto', 'Mixto'),
        ],
        null=True,
        blank=True,
        help_text="Puede ser 'galicia', 'mp', 'mixto', o 'cuenta_X' para cuentas bancarias dinámicas"
    )

    def get_destino_deposito_display(self):
        """Etiqueta corta del destino: solo nombre de banco (sin titular/alias)."""
        dest = (self.destino_deposito or '').strip()
        if not dest:
            return ''
        if dest == 'galicia':
            return 'Banco Galicia'
        if dest == 'mp':
            return 'Mercado Pago'
        if dest == 'mixto':
            return 'Mixto'
        if dest.startswith('cuenta_'):
            try:
                from inmobiliaria.models.sucursal import CuentaBancaria
                cid = int(dest.replace('cuenta_', '', 1))
                nb = (
                    CuentaBancaria.objects.filter(pk=cid)
                    .values_list('nombre_banco', flat=True)
                    .first()
                )
                if nb:
                    return (nb or '').strip()
            except Exception:
                pass
            return dest
        try:
            return dict(self._meta.get_field('destino_deposito').choices).get(dest, dest)
        except Exception:
            return dest
    # Datos opcionales de medios de pago (nuevo movimiento de caja)
    tarjeta_numero = models.CharField(
        max_length=32,
        blank=True,
        help_text='Referencia o últimos dígitos; opcional',
    )
    tarjeta_cupon = models.CharField(max_length=64, blank=True)
    tarjeta_tipo = models.CharField(
        max_length=10,
        blank=True,
        choices=[('credito', 'Crédito'), ('debito', 'Débito')],
        default='',
    )
    cheque_numero = models.CharField(max_length=32, blank=True)
    cheque_banco = models.CharField(max_length=100, blank=True)
    cheque_fecha_vencimiento = models.DateField(null=True, blank=True)
    cotizacion_dolar = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Cotización ARS por USD del día al cargar el movimiento (opcional, ARS o USD).',
    )
    fecha_transferencia = models.DateField(
        null=True,
        blank=True,
        verbose_name='Fecha transferencia/depósito',
        help_text='Fecha real en que se acreditó o envió la transferencia/depósito (conciliación bancaria).',
    )
    a_descontar = models.CharField(
        max_length=20,
        choices=[
            ('propietario', 'Propietario'),
            ('oficina', 'Oficina'),
            ('inquilino', 'Inquilino'),
        ],
        null=True,  # Hacemos el campo opcional
        blank=True,  # Permitimos que esté vacío
        help_text='Solo necesario para egresos'
    )
    monto_a_oficina = models.DecimalField(
        max_digits=14, decimal_places=2, default=0,
        help_text='Parte del total que corresponde a la oficina / depto.',
    )
    monto_a_propietario = models.DecimalField(
        max_digits=14, decimal_places=2, default=0,
        help_text='Parte del total que corresponde al propietario.',
    )
    monto_a_inquilino = models.DecimalField(
        max_digits=14, decimal_places=2, default=0,
        help_text='Parte del total que corresponde al inquilino.',
    )
    sucursal = models.ForeignKey('Sucursal', on_delete=models.CASCADE)
    empleado = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    caja = models.ForeignKey('Caja', on_delete=models.CASCADE, null=True, blank=True)
    
    # Campos para contratos de 24 meses
    honorarios = models.DecimalField(max_digits=14, decimal_places=2, default=0, blank=True)
    sellados = models.DecimalField(max_digits=14, decimal_places=2, default=0, blank=True)

    reciclable = models.BooleanField(
        default=False,
        verbose_name='Gasto reciclable',
        help_text='Se informa aparte en el cierre (no cambia los totales).',
    )

    # Anulación en caja abierta: el registro permanece para auditoría y no entra en totales/saldo.
    fecha_eliminacion = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text='Si está informado, el movimiento fue anulado y no suma en el saldo de la caja.',
    )
    eliminado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='movimientos_caja_eliminados',
    )
    CLASIFICACION_LIBRO_CHOICES = [
        ('facturado', 'Facturado'),
        ('negro', 'En negro'),
    ]
    clasificacion_libro = models.CharField(
        max_length=20,
        choices=CLASIFICACION_LIBRO_CHOICES,
        blank=True,
        default='',
        db_index=True,
        verbose_name='Clasificación libro (facturado / en negro)',
        help_text='Solo para propiedades que exigen esta clasificación en el libro de oficina.',
    )

    all_objects = models.Manager()
    objects = MovimientoCajaActivosManager()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Inicializar montos en 0 si son None (después de cargar desde DB)
        if self.pk:
            # Con .only()/.defer() los campos no cargados no están en __dict__: leerlos
            # dispara otra consulta que vuelve a pasar por __init__ (recursión infinita).
            for campo in ('monto_efectivo', 'monto_cheque', 'monto_tarjeta', 'monto_deposito', 'monto_dolares'):
                if campo in self.__dict__ and self.__dict__[campo] is None:
                    self.__dict__[campo] = 0

    def __str__(self):
        return f"{self.get_tipo_display()} - ${self.monto_total}"

    @property
    def fecha_banco_efectiva(self):
        """Fecha para conciliación bancaria: transferencia real o día del movimiento en caja."""
        if self.fecha_transferencia:
            return self.fecha_transferencia
        if self.fecha:
            dt = self.fecha
            if timezone.is_aware(dt):
                dt = timezone.localtime(dt)
            return dt.date()
        return None

    @property
    def monto_efectivo_safe(self):
        """Retorna monto_efectivo asegurando que nunca sea None"""
        return float(self.monto_efectivo or 0)
    
    @property
    def monto_cheque_safe(self):
        """Retorna monto_cheque asegurando que nunca sea None"""
        return float(self.monto_cheque or 0)
    
    @property
    def monto_tarjeta_safe(self):
        """Retorna monto_tarjeta asegurando que nunca sea None"""
        return float(self.monto_tarjeta or 0)
    
    @property
    def monto_deposito_safe(self):
        """Retorna monto_deposito asegurando que nunca sea None"""
        return float(self.monto_deposito or 0)

    @property
    def monto_total(self):
        """Calcula el monto total sumando todos los métodos de pago (solo ARS; USD va aparte en monto_dolares)."""
        return (
            self.monto_efectivo_safe +
            self.monto_cheque_safe +
            self.monto_tarjeta_safe +
            self.monto_deposito_safe
        )

    @property
    def monto_dolares_safe(self):
        return float(self.monto_dolares or 0)

    def concepto_sin_pipe_conceptos(self):
        """Texto descriptivo del concepto sin el sufijo estructurado |CONCEPTOS:…"""
        raw = (self.concepto or '').strip()
        if '|CONCEPTOS:' in raw:
            raw = raw.split('|CONCEPTOS:', 1)[0].strip()
        return raw

    def _texto_concepto_sin_abrev_re(self, texto):
        """«RE …» al inicio del texto libre → «RECIBO …» (solo presentación)."""
        if not texto:
            return texto
        t = texto.strip()
        if t.upper() == 'RE':
            return 'RECIBO'
        return _RE_ABREV_RECIBO_INICIO.sub('RECIBO ', t, count=1)

    def _tipo_comprobante_display_upper(self):
        try:
            raw = (self.get_tipo_comprobante_display() or '').strip().upper()
        except Exception:
            raw = ''
        clave = (self.tipo_comprobante or '').strip().upper()
        if clave == 'RE' or raw == 'RE':
            return 'RECIBO'
        return raw

    def concepto_catalogo_id(self):
        """ID del concepto de catálogo si el campo `concepto` guardó solo el código."""
        raw = self.concepto_sin_pipe_conceptos().strip()
        if not raw or '|CONCEPTOS:' in raw:
            return None
        if raw.lower().startswith('operaci'):
            return None
        if '\n' in raw:
            raw = raw.split('\n', 1)[0].strip()
        if ' — ' in raw:
            head = raw.split(' — ', 1)[0].strip()
            if head and not head.isdigit() and len(head) > 1:
                return None
            raw = head
        if len(raw) <= 20 and ' ' not in raw:
            return raw
        return None

    @property
    def nombre_concepto_catalogo(self):
        """Nombre legible del concepto (catálogo o texto ya guardado)."""
        cached = getattr(self, '_concepto_nombre_cache', None)
        if cached is not None:
            return cached
        raw = self.concepto_sin_pipe_conceptos().strip()
        if ' — ' in raw:
            head = raw.split(' — ', 1)[0].strip()
            if head and not head.isdigit():
                return self._texto_concepto_sin_abrev_re(head)[:120]
        cid = self.concepto_catalogo_id()
        if cid:
            try:
                c = Concepto.objects.filter(pk=cid).only('nombre').first()
                if c and (c.nombre or '').strip():
                    return (c.nombre or '').strip()[:120]
            except Exception:
                pass
            return ''
        if raw.isdigit():
            return ''
        first = raw.split('\n', 1)[0].strip()
        return self._texto_concepto_sin_abrev_re(first)[:120] if first else ''

    @classmethod
    def precargar_nombres_concepto(cls, movimientos, sucursal=None):
        ids = set()
        for m in movimientos:
            cid = m.concepto_catalogo_id()
            if cid:
                ids.add(cid)
        if not ids:
            for m in movimientos:
                m._concepto_nombre_cache = m.nombre_concepto_catalogo
            return
        qs = Concepto.objects.filter(id__in=ids)
        if sucursal is not None:
            qs = qs.filter(models.Q(sucursal=sucursal) | models.Q(sucursal__isnull=True))
        nmap = {(c.id or '').strip(): (c.nombre or '').strip() for c in qs.only('id', 'nombre')}
        for m in movimientos:
            cid = m.concepto_catalogo_id()
            if cid and cid in nmap and nmap[cid]:
                m._concepto_nombre_cache = nmap[cid][:120]
            else:
                m._concepto_nombre_cache = m.nombre_concepto_catalogo

    @property
    def listado_concepto_l1(self):
        """Primera línea del bloque «Concepto» (categoría, estilo listado de caja)."""
        texto = self.concepto_sin_pipe_conceptos().lower()
        detalle = (self.concepto_detalle or '').lower()
        blob = f'{texto}\n{detalle}'
        es_egreso = (self.tipo or '').strip().upper() in (
            TipoMovimientoCajaEnum.EGRESO,
            'EG',
            'E',
            'EGRESO',
        )
        # D.D.G. antes que vale: «Valentina» contiene «vale» y no debe ganar.
        # También egresos con «Depósito de Garantía» mal cargados como Vale Personal
        # (ej. Caja 251 / Contrato #278 Ley Valentina).
        if (
            'devolucion_deposito_operacion_id' in detalle
            or 'devolucion_deposito_contrato_id' in detalle
            or 'devolucion_deposito_reserva_id' in detalle
            or (
                'devoluc' in blob
                and ('garant' in blob or 'deposito' in blob or 'depósito' in blob)
            )
            or (
                es_egreso
                and (
                    'deposito de garantia' in blob
                    or 'depósito de garantía' in blob
                    or 'deposito de garantía' in blob
                    or 'depósito de garantia' in blob
                )
            )
        ):
            return 'D.D.G.'
        # Palabra completa «vale(s)» (no substring de Valentina).
        if _CONCEPTO_VALE_NOMBRE_RE.search(texto):
            return 'VALE PERSONAL'
        clave = (self.tipo_comprobante or '').strip().upper()
        if clave == 'RE':
            clave = 'RC'
        if clave == 'LQ' or 'liquid' in texto:
            return 'LIQUIDACIONES'
        if clave == 'GS':
            return 'GASTOS'
        if clave == 'RC':
            if self.tipo == TipoMovimientoCajaEnum.INGRESO and self.propiedad_id:
                return 'ALQUILER A COBRAR'
            return 'RECIBO'
        if clave == 'OT':
            return 'OTROS'
        return self._tipo_comprobante_display_upper() or 'MOVIMIENTO'

    @staticmethod
    def _texto_piso_depto_propiedad(prop):
        """« — Piso X, Dpto Y» si la propiedad tiene esos datos."""
        if not prop:
            return ''
        piso = (getattr(prop, 'piso', None) or '').strip()
        depto = (getattr(prop, 'departamento', None) or '').strip()
        bits = []
        if piso:
            bits.append(f'Piso {piso}')
        if depto:
            bits.append(f'Dpto {depto}')
        if not bits:
            return ''
        return ' — ' + ', '.join(bits)

    @property
    def listado_concepto_l2(self):
        """Segunda línea: dirección / piso / depto / referencia de propiedad."""
        if not self.propiedad_id:
            return ''
        try:
            prop = self.propiedad
            dir_ = (getattr(prop, 'direccion', None) or '').strip()
        except Exception:
            prop = None
            dir_ = ''
        if not dir_:
            return ''
        unidad = self._texto_piso_depto_propiedad(prop)
        return f'{dir_.upper()}{unidad.upper() if unidad else ""} ({self.propiedad_id})'

    def _primer_texto_detalle_desde_json(self):
        raw = (self.concepto_detalle or '').strip()
        if not raw.startswith('{'):
            return ''
        try:
            import json

            data = json.loads(raw)
        except Exception:
            return ''
        tr = (data.get('mes_alquiler_texto_recibo') or '').strip()
        if tr:
            return self._texto_concepto_sin_abrev_re(tr)[:200]
        cons = data.get('conceptos')
        if isinstance(cons, list) and cons:
            first = cons[0]
            if isinstance(first, dict):
                for key in ('nombre', 'concepto', 'descripcion', 'label'):
                    v = first.get(key)
                    if v:
                        return self._texto_concepto_sin_abrev_re(str(v).strip())[:200]
        return ''

    @property
    def listado_detalle_l1(self):
        """Primera línea del bloque «Detalle» (nombre del concepto / operación)."""
        from_json = self._primer_texto_detalle_desde_json()
        if from_json:
            return from_json
        nombre = self.nombre_concepto_catalogo
        if nombre:
            return nombre
        t = self._texto_concepto_sin_abrev_re(self.concepto_sin_pipe_conceptos().strip())
        if not t:
            return '—'
        if '\n' in t:
            primera = self._texto_concepto_sin_abrev_re(t.split('\n', 1)[0].strip())
            return primera[:160]
        if len(t) > 120:
            return t[:117] + '...'
        return t

    @staticmethod
    def _texto_sin_datos_cuenta(texto):
        """Quita líneas de CBU/banco/titular del detalle visible en listados."""
        if not texto:
            return ''
        keep = []
        for line in str(texto).splitlines():
            low = line.strip().casefold()
            if not low:
                continue
            if low.startswith('cuenta propietario'):
                continue
            if 'cbu' in low or 'cbu/alias' in low:
                continue
            if low.startswith('banco:') or low.startswith('titular:'):
                continue
            keep.append(line.strip())
        return '\n'.join(keep)

    @property
    def listado_detalle_observacion(self):
        """Texto libre del movimiento (detalle del formulario o segunda línea del concepto)."""
        raw = self.concepto_sin_pipe_conceptos().strip()
        obs = ''
        if ' — ' in raw:
            parts = raw.split(' — ')
            # Formato caja: «id — nombre — detalle…»
            if len(parts) >= 3:
                tail = ' — '.join(parts[2:]).strip()
                if tail:
                    obs = tail[:200]
            if not obs:
                tail = raw.split(' — ', 1)[1].strip()
                if tail:
                    # Si no hay 3 partes, no repetir el nombre de catálogo como “detalle”.
                    nombre = (self.nombre_concepto_catalogo or '').strip()
                    if nombre and tail.casefold() == nombre.casefold():
                        obs = ''
                    elif nombre and tail.casefold().startswith(nombre.casefold() + ' — '):
                        obs = tail[len(nombre) + 3:].strip()[:200]
                    else:
                        obs = tail[:200]
        elif '\n' in raw:
            tail = raw.split('\n', 1)[1].strip()
            if tail:
                obs = tail[:200]
        return self._texto_sin_datos_cuenta(obs)

    @property
    def listado_detalle_l2(self):
        """Segunda línea: comprobante, período, a quién corresponde."""
        # Liquidaciones: solo el propietario (dirección ya va en concepto).
        if (self.listado_concepto_l1 or '').strip().upper() == 'LIQUIDACIONES':
            return self._propietario_resumen_liquidacion() or '—'
        parts = []
        base = self._texto_concepto_sin_abrev_re(self.concepto_sin_pipe_conceptos())
        if '\n' in base:
            second = self._texto_sin_datos_cuenta(
                self._texto_concepto_sin_abrev_re(base.split('\n', 1)[1].strip())
            )
            if second:
                parts.append(second[:140])
        if self.numero_liquidacion:
            parts.append(str(self.numero_liquidacion).strip())
        if self.fecha_desde and self.fecha_hasta:
            parts.append(
                f"{self.fecha_desde.strftime('%d/%m/%Y')} — {self.fecha_hasta.strftime('%d/%m/%Y')}"
            )
        elif self.fecha_desde:
            parts.append(self.fecha_desde.strftime('%d/%m/%Y'))
        imput = self.etiqueta_imputacion_corresponde()
        if imput:
            parts.append(imput)
        elif self.a_descontar:
            try:
                parts.append(self.get_a_descontar_display().upper())
            except Exception:
                pass
        if not parts:
            return '—'
        return ' · '.join(parts)

    def etiqueta_imputacion_corresponde(self):
        """Texto del reparto oficina / propietario / inquilino si hay montos cargados."""
        from inmobiliaria.decimal_utils import format_monto_argentino

        bloques = []
        for etiqueta, val in (
            ('OF', getattr(self, 'monto_a_oficina', None)),
            ('PROP', getattr(self, 'monto_a_propietario', None)),
            ('INQ', getattr(self, 'monto_a_inquilino', None)),
        ):
            m = Decimal(str(val or 0))
            if m > 0:
                bloques.append(f'{etiqueta} ${format_monto_argentino(m)}')
        return ' · '.join(bloques)

    def _extraer_numero_operacion_desde_concepto(self):
        texto = self.concepto_sin_pipe_conceptos()
        if not texto:
            return ''
        for pat in (
            r'Operaci[oó]n\s*#?\s*(\d+)',
            r'Operacion\s*#?\s*(\d+)',
            r'Reserva\s*#?\s*(\d+)',
        ):
            m = re.search(pat, texto, re.IGNORECASE)
            if m:
                return m.group(1).strip()
        return ''

    @property
    def tipo_letra_listado(self):
        """I / E como en consulta de caja clásica."""
        return 'I' if (self.tipo or '').strip().upper() == TipoMovimientoCajaEnum.INGRESO else 'E'

    @property
    def numero_operacion_listado(self):
        """Nº de operación/reserva inferido del concepto; 0 si no hay."""
        n = self._extraer_numero_operacion_desde_concepto()
        return n if n else '0'

    @property
    def comprobante_listado(self):
        """Número de comprobante/recibo; prioriza numero_liquidacion y luego Recibo vinculado."""
        n = (self.numero_liquidacion or '').strip()
        if n and not _es_comprobante_placeholder(n):
            return n
        try:
            # related_name='recibo' (OneToOne); puede no existir.
            rec = getattr(self, 'recibo', None)
            rn = (getattr(rec, 'numero_recibo', None) or '').strip() if rec is not None else ''
            if rn:
                return rn
        except Exception:
            pass
        # Egreso sin recibo: no inventar 0000-00000000 (solo ingreso/contrasiento llevan N°).
        tipo = (self.tipo or '').strip().upper()
        if tipo in (TipoMovimientoCajaEnum.EGRESO, 'EG'):
            return '—'
        return '0000-00000000'

    @property
    def listado_detalle_tabla_secundario(self):
        """Línea secundaria de detalle sin repetir el nº de comprobante (ya va en columna propia)."""
        # Liquidaciones: solo el propietario (sin CBU, fechas ni «PROPIETARIO»).
        if (self.listado_concepto_l1 or '').strip().upper() == 'LIQUIDACIONES':
            return self._propietario_resumen_liquidacion() or '—'
        parts = []
        obs = (self.listado_detalle_observacion or '').strip()
        if obs:
            if obs.casefold().startswith('pago liquidaci'):
                m = re.search(
                    r'Pago\s+liquidaci[oó]n\s*#?\s*\d*\s*[—\-–]\s*([^(\n·]+)',
                    obs,
                    re.I,
                )
                if m:
                    nombre = m.group(1).strip().rstrip('—-– ').strip()
                    if nombre:
                        parts.append(nombre[:120])
            else:
                parts.append(obs)
        base = self._texto_concepto_sin_abrev_re(self.concepto_sin_pipe_conceptos())
        if '\n' in base:
            second = self._texto_sin_datos_cuenta(
                self._texto_concepto_sin_abrev_re(base.split('\n', 1)[1].strip())
            )
            if second and second not in parts and not second.casefold().startswith('pago liquidaci'):
                parts.append(second[:140])
        if self.fecha_desde and self.fecha_hasta:
            parts.append(
                f"{self.fecha_desde.strftime('%d/%m/%Y')} — {self.fecha_hasta.strftime('%d/%m/%Y')}"
            )
        elif self.fecha_desde:
            parts.append(self.fecha_desde.strftime('%d/%m/%Y'))
        if self.a_descontar:
            try:
                parts.append(self.get_a_descontar_display().upper())
            except Exception:
                pass
        if not parts:
            return '—'
        return ' · '.join(parts)

    def _direccion_solo_resumen(self):
        """Dirección de la propiedad (con piso/depto) sin nº de ficha (resumen impreso)."""
        if self.propiedad_id:
            try:
                prop = self.propiedad
                dir_ = (getattr(prop, 'direccion', None) or '').strip()
                if dir_:
                    unidad = self._texto_piso_depto_propiedad(prop)
                    return f'{dir_.upper()}{unidad.upper() if unidad else ""}'
            except Exception:
                pass
        l2 = (self.listado_concepto_l2 or '').strip()
        if l2 and '(' in l2:
            return l2.rsplit('(', 1)[0].strip()
        return l2

    def _propietario_resumen_liquidacion(self):
        """Apellido y nombre del propietario (pago de liquidación)."""
        if self.propiedad_id:
            try:
                prop = self.propiedad
                po = getattr(prop, 'propietario', None)
                if po:
                    ap = (getattr(po, 'apellido', None) or '').strip()
                    nom = (getattr(po, 'nombre', None) or '').strip()
                    if ap and nom:
                        return f'{ap}, {nom}'
                    return ap or nom or ''
            except Exception:
                pass
        for fuente in (
            self.concepto_sin_pipe_conceptos() or '',
            self.listado_detalle_l1 or '',
        ):
            m = re.search(
                r'Pago\s+liquidaci[oó]n\s*#?\s*\d*\s*[—\-–]\s*(.+)',
                fuente,
                re.I,
            )
            if m:
                tail = m.group(1).split('\n')[0].strip()
                tail = re.split(r'\s*[·|]\s*', tail, 1)[0].strip()
                tail = re.sub(r'\s*\([^)]*\)\s*$', '', tail).strip()
                if 'cuenta' in tail.casefold():
                    tail = re.split(r'\s*cuenta\s+', tail, maxsplit=1, flags=re.I)[0].strip()
                if tail:
                    return tail[:120]
        return ''

    @property
    def listado_detalle_resumen_imprimir(self):
        """
        Detalle breve para el resumen de caja impreso (sin CBU, fechas ni texto largo).
        """
        cat = (self.listado_concepto_l1 or '').strip()
        cat_u = cat.upper()
        direccion = self._direccion_solo_resumen()

        if cat_u == 'ALQUILER A COBRAR':
            return direccion or '—'

        if cat_u == 'LIQUIDACIONES':
            prop = self._propietario_resumen_liquidacion()
            if prop and direccion:
                return f'{prop} — {direccion}'
            return prop or direccion or '—'

        det = (self.listado_detalle_l1 or '').strip()
        if det in ('—', cat):
            det = ''
        if direccion:
            if cat:
                return f'{cat}\n{direccion}'
            return direccion
        if det and det.upper() != cat_u:
            return f'{cat}\n{det}' if cat else det
        return cat or det or '—'

    def detalle_libre_para_liquidacion_propietario(self):
        """Texto libre cargado en el movimiento (lo que el usuario detalla al cargar el egreso)."""
        return (self.listado_detalle_observacion or '').strip()

    def descripcion_para_gasto_liquidacion_propietario(self):
        """
        Concepto legible para liquidaciones (egreso descontable al propietario).
        Solo el nombre del concepto; el detalle libre va en observaciones / impresión.
        """
        l1 = (self.listado_detalle_l1 or '').strip()
        if l1 and l1 != '—':
            return l1[:200]
        base = self.concepto_sin_pipe_conceptos().strip()
        if base:
            primera = self._texto_concepto_sin_abrev_re(base.split('\n', 1)[0].strip())
            if primera:
                return primera[:200]
        try:
            tipo_c = (self.get_tipo_comprobante_display() or '').strip() or (self.tipo_comprobante or '')
        except Exception:
            tipo_c = self.tipo_comprobante or ''
        suf = f' · {tipo_c}' if tipo_c else ''
        return f'Egreso de caja #{self.id}{suf}'

    class Meta:
        db_table = 'inmobiliaria_movimientocaja'
        ordering = ['-fecha']
        default_manager_name = 'objects'
        base_manager_name = 'all_objects'


class ChequeMovimientoCaja(models.Model):
    """Detalle de uno o más cheques asociados a un MovimientoCaja."""
    movimiento = models.ForeignKey(
        MovimientoCaja,
        on_delete=models.CASCADE,
        related_name='cheques',
    )
    monto = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    numero = models.CharField(max_length=32, blank=True)
    banco = models.CharField(max_length=100, blank=True)
    fecha_vencimiento = models.DateField(null=True, blank=True)
    orden = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = 'inmobiliaria_chequemovimientocaja'
        ordering = ['orden', 'id']
        verbose_name = 'Cheque de movimiento'
        verbose_name_plural = 'Cheques de movimiento'

    def __str__(self):
        num = self.numero or 's/n'
        return f'Cheque {num} ${self.monto} (mov #{self.movimiento_id})'


class CuponTarjetaMovimientoCaja(models.Model):
    """Detalle de uno o más cupones de tarjeta asociados a un MovimientoCaja."""
    TIPO_CHOICES = [
        ('credito', 'Crédito'),
        ('debito', 'Débito'),
    ]
    movimiento = models.ForeignKey(
        MovimientoCaja,
        on_delete=models.CASCADE,
        related_name='cupones_tarjeta',
    )
    monto = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    cupon = models.CharField(max_length=64, blank=True)
    numero = models.CharField(max_length=32, blank=True, help_text='Nº / referencia de tarjeta')
    tipo = models.CharField(max_length=10, choices=TIPO_CHOICES, blank=True, default='')
    orden = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = 'inmobiliaria_cupontarjetamovimientocaja'
        ordering = ['orden', 'id']
        verbose_name = 'Cupón de tarjeta'
        verbose_name_plural = 'Cupones de tarjeta'

    def __str__(self):
        cup = self.cupon or 's/n'
        return f'Cupón {cup} ${self.monto} (mov #{self.movimiento_id})'


class TransferenciaMovimientoCaja(models.Model):
    """
    Detalle de una o más transferencias/depósitos asociados a un MovimientoCaja.
    En la práctica operativa se llaman «cupones» de transferencia.
    """
    movimiento = models.ForeignKey(
        MovimientoCaja,
        on_delete=models.CASCADE,
        related_name='transferencias',
    )
    monto = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    destino = models.CharField(
        max_length=50,
        blank=True,
        help_text="cuenta_X, galicia, mp, etc.",
    )
    fecha = models.DateField(
        null=True,
        blank=True,
        verbose_name='Fecha de transferencia',
        help_text='Fecha real del banco para este cupón/transferencia.',
    )
    referencia = models.CharField(
        max_length=64,
        blank=True,
        help_text='Nº de cupón / referencia opcional',
    )
    orden = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = 'inmobiliaria_transferenciamovimientocaja'
        ordering = ['orden', 'id']
        verbose_name = 'Transferencia de movimiento'
        verbose_name_plural = 'Transferencias de movimiento'

    def __str__(self):
        ref = self.referencia or 's/n'
        return f'Transferencia {ref} ${self.monto} (mov #{self.movimiento_id})'

    def get_destino_display(self):
        dest = (self.destino or '').strip()
        if not dest:
            return ''
        if dest == 'galicia':
            return 'Banco Galicia'
        if dest == 'mp':
            return 'Mercado Pago'
        if dest == 'mixto':
            return 'Mixto'
        if dest.startswith('cuenta_'):
            try:
                from inmobiliaria.models.sucursal import CuentaBancaria

                cid = int(dest.replace('cuenta_', '', 1))
                nb = (
                    CuentaBancaria.objects.filter(pk=cid)
                    .values_list('nombre_banco', flat=True)
                    .first()
                )
                return (nb or '').strip() or f'Cuenta #{cid}'
            except Exception:
                return dest
        return dest


class Concepto(models.Model):
    id = models.CharField(max_length=20, primary_key=True)  # ID personalizado
    nombre = models.CharField(max_length=100)
    fecha_creacion = models.DateTimeField(default=timezone.now)  # Cambiado de auto_now_add a default
    sucursal = models.ForeignKey('Sucursal', on_delete=models.CASCADE, related_name='conceptos', null=True)  # null=True temporalmente

    class Meta:
        verbose_name = "Concepto"
        verbose_name_plural = "Conceptos"
        ordering = ['id']
        unique_together = ['id', 'sucursal']  # ID único por sucursal

    def __str__(self):
        return f"{self.id} - {self.nombre}"

    @property
    def etiqueta_numero_catalogo(self):
        """Texto del número en pantallas: el id «RE» se muestra como RECIBO."""
        cid = (self.id or '').strip().upper()
        if cid == 'RE':
            return 'RECIBO'
        return self.id or ''

    def indica_movimiento_vale_productor(self):
        """
        True si este concepto de caja debe asociar un ValeVendedor al grabar un movimiento
        con productor (id «90», que empiece por «vale» o nombre que contenga «vale»).
        """
        nid = (self.id or "").strip().lower()
        if nid in ("90",) or nid.startswith("vale"):
            return True
        return bool(_CONCEPTO_VALE_NOMBRE_RE.search(self.nombre or ""))

class Banco(models.Model):
    nombre = models.CharField(max_length=100)
    
    def __str__(self):
        return self.nombre

class Registro(models.Model):
    # Datos básicos
    interno_caja = models.CharField(max_length=50, unique=True)
    fecha = models.DateTimeField(auto_now_add=True)
    tipo = models.CharField(
        max_length=2,
        choices=TipoMovimientoCajaEnum.choices,
        default=TipoMovimientoCajaEnum.INGRESO
    )
    
    # Comprobante
    tipo_comprobante = models.CharField(
        max_length=2,
        choices=TipoComprobanteEnum.choices
    )
    fecha_comprobante = models.DateField()
    
    # Montos
    liquidacion = models.DecimalField(max_digits=10, decimal_places=2)
    efectivo = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    cheques = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    tarjeta = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    deposito = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    qr = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    
    # Referencias
    cuenta = models.ForeignKey('Cuenta', on_delete=models.SET_NULL, null=True)
    propiedad = models.ForeignKey('Propiedad', on_delete=models.SET_NULL, null=True)
    concepto = models.ForeignKey(Concepto, on_delete=models.SET_NULL, null=True)
    
    # Fechas de período
    fecha_desde = models.DateField(null=True, blank=True)
    fecha_hasta = models.DateField(null=True, blank=True)
    
    # Opciones adicionales
    tipo_descuento = models.CharField(
        max_length=2,
        choices=TipoDescuentoEnum.choices,
        null=True,
        blank=True
    )
    con_iva = models.BooleanField(default=False)
    pasa_liquidaciones = models.BooleanField(default=False)
    
    # Metadata
    sucursal = models.ForeignKey('Sucursal', on_delete=models.CASCADE)
    empleado = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    
    def __str__(self):
        return f"Interno {self.interno_caja} - {self.get_tipo_display()}"

class Cuenta(models.Model):
    numero = models.CharField(max_length=50)
    nombre = models.CharField(max_length=200)
    
    def __str__(self):
        return f"{self.numero} - {self.nombre}"

class BancoTarjeta(models.Model):
    nombre = models.CharField(max_length=100)
    
    def __str__(self):
        return self.nombre
