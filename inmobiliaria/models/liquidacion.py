from django.db import models
from django.db.models import Q, Sum
from django.utils import timezone
from decimal import Decimal
from .persona import Propietario
from .propiedad import Reserva, Propiedad
from .caja import MovimientoCaja
from .contrato import ContratoAlquiler


class LiquidacionPropietario(models.Model):
    """
    Modelo para gestionar las liquidaciones de pagos a propietarios.
    Cuando se alquila una propiedad, parte del dinero va al propietario y parte a la inmobiliaria.
    """
    ESTADO_CHOICES = [
        ('pendiente', 'Pendiente'),
        ('cerrada', 'Cerrada'),
        ('pagada', 'Pagada'),
        ('oficina', 'Oficina'),
        ('procesada', 'Procesada (legacy)'),
        ('cancelada', 'Cancelada'),
    ]

    # Relaciones
    propietario = models.ForeignKey(
        Propietario,
        on_delete=models.CASCADE,
        related_name='liquidaciones',
        verbose_name="Propietario"
    )
    propiedad = models.ForeignKey(
        Propiedad,
        on_delete=models.CASCADE,
        related_name='liquidaciones',
        verbose_name="Propiedad"
    )
    reserva = models.ForeignKey(
        Reserva,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='liquidaciones',
        verbose_name="Reserva"
    )
    contrato = models.ForeignKey(
        ContratoAlquiler,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='liquidaciones',
        verbose_name="Contrato"
    )
    movimiento_caja = models.ForeignKey(
        MovimientoCaja,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='liquidaciones',
        verbose_name="Movimiento de Caja"
    )

    MONEDA_CHOICES = [
        ('ARS', 'Pesos (ARS)'),
        ('USD', 'Dólares (USD)'),
    ]
    moneda = models.CharField(
        max_length=3,
        choices=MONEDA_CHOICES,
        default='ARS',
        verbose_name='Moneda',
        help_text='Moneda en la que se expresan los montos de esta liquidación.',
    )
    cotizacion_dolar = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Cotización del dólar',
        help_text='Cotización ARS por USD del día al crear la liquidación (opcional).',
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
    )

    # Montos
    monto_total_operacion = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name="Monto Total de la Operación",
        help_text="Monto total recibido del inquilino"
    )
    monto_propietario = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name="Monto para el Propietario",
        help_text="Monto que corresponde pagar al propietario"
    )
    monto_inmobiliaria = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name="Monto para la Inmobiliaria",
        help_text="Monto que corresponde a la inmobiliaria (comisión)"
    )
    monto_cochera = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name="Monto cochera",
        help_text="Ingreso de oficina (cochera); no se descuenta del propietario.",
    )
    monto_fondo_mantenimiento = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name="Fondo de mantenimiento",
        help_text="Ingreso de oficina (fondo de mantenimiento); no se descuenta del propietario.",
    )
    comision_locador = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name="Comisión locador",
        help_text="Primera operación (9/24 meses): comisión a cargo del locador.",
    )
    comision_locatario = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name="Comisión locatario",
        help_text="Primera operación (9/24 meses): honorarios / comisión locatario.",
    )
    monto_gastos = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0,
        verbose_name="Total de Gastos",
        help_text="Suma de gastos aceptados del propietario"
    )
    monto_a_pagar = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name="Monto a Pagar",
        help_text="Monto final a pagar al propietario (monto_propietario − gastos). Cochera y fondo son ingreso de oficina.",
    )

    # Estado y fechas
    estado = models.CharField(
        max_length=20,
        choices=ESTADO_CHOICES,
        default='pendiente',
        verbose_name="Estado"
    )
    fecha_creacion = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha de Creación"
    )
    fecha_procesamiento = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Fecha de Procesamiento"
    )
    fecha_desde = models.DateField(
        null=True,
        blank=True,
        verbose_name="Fecha Desde",
        help_text="Fecha de inicio del período liquidado"
    )
    fecha_hasta = models.DateField(
        null=True,
        blank=True,
        verbose_name="Fecha Hasta",
        help_text="Fecha de fin del período liquidado"
    )

    # Información adicional
    observaciones = models.TextField(
        blank=True,
        verbose_name="Observaciones"
    )
    # Reservas/contratos incluidos cuando la liquidación agrupa varias filas (formulario /liquidaciones/crear/)
    operaciones_incluidas = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Operaciones incluidas",
        help_text='Lista de {"tipo": "reserva"|"contrato", "id": <pk>} para excluir del listado de pendientes',
    )
    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='liquidaciones',
        verbose_name="Sucursal"
    )
    usuario_creacion = models.ForeignKey(
        'Vendedor',
        on_delete=models.SET_NULL,
        null=True,
        related_name='liquidaciones_creadas',
        verbose_name="Usuario que creó la liquidación"
    )

    def gasto_en_dolares_aparte(self, gasto) -> bool:
        """
        Movimiento en U$S dentro de una liquidación en pesos (ej. depósito en garantía en dólares):
        no se suma al neto en pesos, se liquida aparte en dólares.
        """
        return (self.moneda or 'ARS').upper() != 'USD' and (
            (getattr(gasto, 'moneda', None) or '').upper() == 'USD'
        )

    def _gastos_aceptados_iter(self):
        if not self.pk:
            return []
        if 'gastos' in getattr(self, '_prefetched_objects_cache', {}):
            return [g for g in self.gastos.all() if g.aceptado]
        return list(self.gastos.filter(aceptado=True))

    def totales_dolares_aparte(self):
        """(haber, debe, saldo) de los movimientos en U$S de una liquidación en pesos."""
        haber = Decimal('0')
        debe = Decimal('0')
        for g in self._gastos_aceptados_iter():
            if not self.gasto_en_dolares_aparte(g):
                continue
            m = g.monto if g.monto is not None else Decimal('0')
            if g.tipo_movimiento == 'ingreso':
                haber += m
            else:
                debe += m
        q = Decimal('0.01')
        return haber.quantize(q), debe.quantize(q), (haber - debe).quantize(q)

    @property
    def saldo_dolares_aparte(self):
        return self.totales_dolares_aparte()[2]

    def _recalcular_monto_a_pagar_fields(self):
        """Neto al propietario: depto ± movimientos. Cochera y fondo son ingreso de oficina."""
        prop = self.monto_propietario if self.monto_propietario is not None else Decimal('0')
        ingresos = Decimal('0')
        egresos = Decimal('0')
        if self.pk:
            for g in self._gastos_aceptados_iter():
                if self.gasto_en_dolares_aparte(g):
                    continue
                m = g.monto if g.monto is not None else Decimal('0')
                if g.tipo_movimiento == 'ingreso':
                    ingresos += m
                else:
                    egresos += m
        else:
            egresos = self.monto_gastos if self.monto_gastos is not None else Decimal('0')
        neto = prop - egresos + ingresos
        self.monto_gastos = egresos
        self.monto_a_pagar = neto.quantize(Decimal('0.01'))

    def save(self, *args, **kwargs):
        self._recalcular_monto_a_pagar_fields()

        # Calcular monto de inmobiliaria solo si no fue informado (cochera/fondo no restan del propietario)
        if (
            self.monto_total_operacion
            and self.monto_propietario is not None
            and self.monto_inmobiliaria is None
        ):
            self.monto_inmobiliaria = self.monto_total_operacion - self.monto_propietario

        super().save(*args, **kwargs)

    def calcular_monto_a_pagar(self):
        """Recalcula el monto a pagar según movimientos aceptados (sin descontar fondo/cochera)."""
        self._recalcular_monto_a_pagar_fields()
        self.save(update_fields=['monto_gastos', 'monto_a_pagar'])
        self.sync_gasto_saldo_negativo_pendiente()

    def sync_gasto_saldo_negativo_pendiente(self):
        """Si el saldo es negativo, genera gasto pendiente para descontar en la próxima liquidación."""
        return sync_gasto_saldo_negativo_liquidacion(self)

    def monto_ya_pagado(self):
        """Suma de los pagos registrados. Una pagada de antes, sin filas, cuenta como saldada."""
        if not self.pk:
            return Decimal('0')
        agg = self.pagos.aggregate(t=Sum('monto'))['t']
        if agg:
            return Decimal(str(agg)).quantize(Decimal('0.01'))
        if self.estado == 'pagada':
            return Decimal(str(self.monto_a_pagar or 0)).quantize(Decimal('0.01'))
        return Decimal('0')

    def saldo_pendiente_pago(self):
        saldo = Decimal(str(self.monto_a_pagar or 0)) - self.monto_ya_pagado()
        if saldo < 0:
            saldo = Decimal('0')
        return saldo.quantize(Decimal('0.01'))

    def __str__(self):
        return f"Liquidación {self.id} - {self.propietario} - {self.propiedad} - ${self.monto_a_pagar}"

    class Meta:
        verbose_name = "Liquidación Propietario"
        verbose_name_plural = "Liquidaciones Propietarios"
        ordering = ['-fecha_creacion']


class PagoLiquidacion(models.Model):
    """Un pago (total o parcial) de una liquidación, con su egreso de caja."""

    liquidacion = models.ForeignKey(
        LiquidacionPropietario,
        on_delete=models.CASCADE,
        related_name='pagos',
    )
    movimiento_caja = models.ForeignKey(
        MovimientoCaja,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pagos_liquidacion',
    )
    monto = models.DecimalField(max_digits=12, decimal_places=2)
    fecha = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Pago de liquidación'
        verbose_name_plural = 'Pagos de liquidación'
        ordering = ['fecha', 'id']

    def __str__(self):
        return f'Pago {self.monto} de liquidación {self.liquidacion_id}'


class GastoPropietario(models.Model):
    """
    Modelo para registrar gastos del propietario (luz, gas, etc.)
    que se pueden descontar de la liquidación.
    """
    ESTADO_CHOICES = [
        ('pendiente', 'Pendiente'),
        ('aceptado', 'Aceptado'),
        ('rechazado', 'Rechazado'),
    ]
    TIPO_MOVIMIENTO_CHOICES = [
        ('egreso', 'Egreso'),
        ('ingreso', 'Ingreso'),
    ]
    EFECTO_INQUILINO_CHOICES = [
        ('favor', 'A favor del inquilino'),
        ('contra', 'En contra del inquilino'),
    ]
    OPERACION_MONTO_CHOICES = [
        ('resta', 'Resta'),
        ('suma', 'Suma'),
    ]

    liquidacion = models.ForeignKey(
        LiquidacionPropietario,
        on_delete=models.CASCADE,
        related_name='gastos',
        verbose_name="Liquidación",
        null=True,
        blank=True,
        help_text="Si está vacío, es un gasto pendiente del propietario"
    )
    propietario = models.ForeignKey(
        Propietario,
        on_delete=models.CASCADE,
        related_name='gastos_pendientes',
        verbose_name="Propietario",
        null=True,
        blank=True,
        help_text="Propietario al que pertenece el gasto (si no hay liquidación)"
    )
    propiedad = models.ForeignKey(
        Propiedad,
        on_delete=models.CASCADE,
        related_name='gastos_pendientes',
        verbose_name="Propiedad",
        null=True,
        blank=True,
        help_text="Propiedad relacionada con el gasto"
    )
    descripcion = models.CharField(
        max_length=200,
        verbose_name="Descripción",
        help_text="Nombre del concepto de caja"
    )
    concepto_caja_id = models.CharField(
        max_length=20,
        blank=True,
        verbose_name='Concepto caja',
        help_text='ID del concepto del catálogo de caja',
    )
    monto = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        verbose_name="Monto"
    )
    moneda = models.CharField(
        max_length=3,
        choices=LiquidacionPropietario.MONEDA_CHOICES,
        default='ARS',
        verbose_name='Moneda',
    )
    tipo_movimiento = models.CharField(
        max_length=10,
        choices=TIPO_MOVIMIENTO_CHOICES,
        default='egreso',
        verbose_name='Tipo de movimiento',
    )
    efecto_inquilino = models.CharField(
        max_length=10,
        choices=EFECTO_INQUILINO_CHOICES,
        default='contra',
        verbose_name='Efecto sobre el inquilino',
    )
    operacion_monto = models.CharField(
        max_length=10,
        choices=OPERACION_MONTO_CHOICES,
        default='resta',
        verbose_name='Operación',
        help_text='Suma aumenta lo que se paga al propietario; resta lo descuenta.',
    )
    fecha_gasto = models.DateField(
        null=True,
        blank=True,
        verbose_name="Fecha del Gasto"
    )
    aceptado = models.BooleanField(
        default=False,
        verbose_name="Aceptado",
        help_text="Si está aceptado, se descuenta del monto a pagar"
    )
    fecha_creacion = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha de Creación"
    )
    observaciones = models.TextField(
        blank=True,
        verbose_name="Observaciones"
    )
    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='gastos_propietario',
        verbose_name="Sucursal",
        null=True,
        blank=True
    )

    def monto_signed(self):
        """Impacto neto del movimiento sobre el monto a pagar al propietario."""
        m = self.monto if self.monto is not None else Decimal('0')
        if self.tipo_movimiento == 'ingreso':
            return m
        return -m

    def save(self, *args, **kwargs):
        if self.tipo_movimiento == 'ingreso':
            self.operacion_monto = 'suma'
            self.efecto_inquilino = 'favor'
        else:
            self.operacion_monto = 'resta'
            self.efecto_inquilino = 'contra'
        # Si no hay liquidación pero hay propietario, obtener la sucursal del propietario
        if not self.sucursal and self.propietario:
            self.sucursal = self.propietario.sucursal
        elif not self.sucursal and self.liquidacion:
            self.sucursal = self.liquidacion.sucursal
        super().save(*args, **kwargs)
        # Recalcular monto a pagar de la liquidación si está asociado
        if self.liquidacion:
            self.liquidacion.calcular_monto_a_pagar()

    def __str__(self):
        estado = "Aceptado" if self.aceptado else "Pendiente"
        return f"{self.descripcion} - ${self.monto} ({estado})"

    class Meta:
        verbose_name = "Gasto Propietario"
        verbose_name_plural = "Gastos Propietarios"
        ordering = ['-fecha_creacion']


def marcador_gasto_liquidacion_pendiente(liquidacion_id):
    return f'liquidacion_pendiente_origen:{int(liquidacion_id)}'


def asegurar_gastos_saldo_negativo_propiedad(propiedad, sucursal=None):
    """
    Genera/actualiza gastos pendientes por liquidaciones con saldo negativo de la propiedad.
    Se invoca al listar pendientes para crear liquidación (no hace falta abrir cada detalle).
    """
    if not propiedad:
        return

    qs = (
        LiquidacionPropietario.objects.filter(propiedad=propiedad)
        .exclude(estado='cancelada')
        .prefetch_related('gastos')
    )
    # No filtrar por sucursal de la liquidación: tras un traslado de ficha
    # las liquidaciones pueden seguir con la branch vieja.

    for liq in qs:
        monto_prev = liq.monto_a_pagar
        gastos_prev = liq.monto_gastos
        liq._recalcular_monto_a_pagar_fields()
        if monto_prev != liq.monto_a_pagar or gastos_prev != liq.monto_gastos:
            liq.save(update_fields=['monto_gastos', 'monto_a_pagar'])
        if (liq.monto_a_pagar or Decimal('0')) < Decimal('0'):
            sync_gasto_saldo_negativo_liquidacion(liq)


def sync_gasto_saldo_negativo_liquidacion(liquidacion):
    """
    Liquidación con saldo negativo (propietario debe a la inmobiliaria):
    crea/actualiza un GastoPropietario pendiente para descontar en la próxima liquidación.
    """
    if not liquidacion or not liquidacion.pk:
        return None

    marker = marcador_gasto_liquidacion_pendiente(liquidacion.id)
    # Solo al confirmar/cerrar/pagar: mientras está Pendiente no generamos el arrastre
    # (evita que aparezca en el propio detalle y se duplique al reenviar el form).
    estados_con_deuda_descontable = ('cerrada', 'pagada', 'oficina', 'procesada')

    pendientes_qs = GastoPropietario.objects.filter(
        liquidacion__isnull=True,
        observaciones__contains=marker,
    )
    if liquidacion.sucursal_id:
        pendientes_qs = pendientes_qs.filter(
            Q(sucursal_id=liquidacion.sucursal_id) | Q(propiedad_id=liquidacion.propiedad_id)
        )
    cobrado_en_otra = GastoPropietario.objects.filter(
        observaciones__contains=marker,
        liquidacion__isnull=False,
    ).exists()

    if liquidacion.estado == 'cancelada' or liquidacion.estado not in estados_con_deuda_descontable:
        pendientes_qs.delete()
        return None

    if cobrado_en_otra:
        pendientes_qs.delete()
        return None

    monto = liquidacion.monto_a_pagar
    if monto is None or monto >= Decimal('0'):
        pendientes_qs.delete()
        return None

    deuda = abs(monto).quantize(Decimal('0.01'))
    if deuda <= Decimal('0'):
        pendientes_qs.delete()
        return None

    fp = liquidacion.fecha_procesamiento or liquidacion.fecha_creacion
    try:
        fecha_g = timezone.localtime(fp).date() if fp else timezone.now().date()
    except Exception:
        fecha_g = timezone.now().date()

    obs = (
        f'{marker}\n'
        f'Saldo en contra del propietario'
    )

    existing = pendientes_qs.order_by('id').first()
    if existing:
        # Si hubo duplicados (reenvío / atrás del navegador), dejar uno solo.
        pendientes_qs.exclude(pk=existing.pk).delete()
        existing.monto = deuda
        existing.descripcion = f'Liquidación Nº {liquidacion.id} — saldo en contra propietario'
        existing.propietario = liquidacion.propietario
        existing.propiedad = liquidacion.propiedad
        existing.moneda = getattr(liquidacion, 'moneda', 'ARS') or 'ARS'
        existing.tipo_movimiento = 'egreso'
        existing.fecha_gasto = fecha_g
        existing.observaciones = obs
        existing.save()
        return existing

    return GastoPropietario.objects.create(
        liquidacion=None,
        propietario=liquidacion.propietario,
        propiedad=liquidacion.propiedad,
        descripcion=f'Liquidación Nº {liquidacion.id} — saldo en contra propietario',
        monto=deuda,
        moneda=getattr(liquidacion, 'moneda', 'ARS') or 'ARS',
        tipo_movimiento='egreso',
        observaciones=obs,
        fecha_gasto=fecha_g,
        aceptado=False,
        sucursal=liquidacion.sucursal,
    )


def eliminar_gastos_pendientes_liquidacion_origen(liquidacion_id, sucursal=None):
    """Quita gastos pendientes generados por una liquidación (p. ej. al borrar la liquidación)."""
    marker = marcador_gasto_liquidacion_pendiente(liquidacion_id)
    qs = GastoPropietario.objects.filter(
        liquidacion__isnull=True,
        observaciones__contains=marker,
    )
    if sucursal is not None:
        qs = qs.filter(sucursal=sucursal)
    qs.delete()


def q_gastos_del_propietario_actual(propiedad):
    """
    Gastos que corresponden al titular actual de la propiedad.
    - Con propietario asignado: solo los del titular vigente.
    - Sin propietario (legacy): solo si no hay «titular desde», o la fecha del gasto
      es posterior a ese corte.
    """
    from django.db.models import Q

    if not propiedad:
        return Q(pk__in=[])
    pid = getattr(propiedad, 'propietario_id', None)
    desde = getattr(propiedad, 'propietario_desde', None)

    q_titular = Q(propiedad=propiedad, propietario_id=pid) if pid else Q(pk__in=[])
    if pid:
        q_titular |= Q(propiedad__isnull=True, propietario_id=pid)

    if desde:
        q_legacy = Q(propiedad=propiedad, propietario__isnull=True) & (
            Q(fecha_gasto__isnull=True) | Q(fecha_gasto__gte=desde)
        )
    else:
        q_legacy = Q(propiedad=propiedad, propietario__isnull=True)

    return q_titular | q_legacy


def sincronizar_sucursal_al_trasladar_propiedad(propiedad, sucursal_nueva):
    """
    Al cambiar la sucursal de una ficha, los gastos / liquidaciones / movimientos
    de esa propiedad siguen con la sucursal vieja y desaparecen de los listados
    (filtran por sucursal del usuario). Esta función los alinea a la nueva.

    También intenta recuperar huérfanos de otra sucursal (mismo titular o
    texto con el ID / dirección de la ficha).
    """
    import re

    from django.db.models import Q

    from inmobiliaria.models.caja import MovimientoCaja
    from inmobiliaria.models.contrato import ContratoAlquiler
    from inmobiliaria.models.propiedad import Reserva

    if not propiedad or not sucursal_nueva:
        return {}

    sid = getattr(sucursal_nueva, 'pk', sucursal_nueva)
    pid = propiedad.pk

    n_gastos = GastoPropietario.objects.filter(propiedad=propiedad).exclude(
        sucursal_id=sid
    ).update(sucursal_id=sid)
    n_liqs = LiquidacionPropietario.objects.filter(propiedad=propiedad).exclude(
        sucursal_id=sid
    ).update(sucursal_id=sid)
    n_movs = MovimientoCaja.objects.filter(propiedad=propiedad).exclude(
        sucursal_id=sid
    ).update(sucursal_id=sid)
    n_reservas = Reserva.objects.filter(propiedad=propiedad).exclude(
        sucursal_id=sid
    ).update(sucursal_id=sid)
    n_contratos = ContratoAlquiler.objects.filter(propiedad=propiedad).exclude(
        sucursal_id=sid
    ).update(sucursal_id=sid)

    # Gastos del titular sin FK a la ficha (quedaron solo con propietario en otra branch).
    n_gastos_tit = 0
    propi_id = getattr(propiedad, 'propietario_id', None)
    if propi_id:
        n_gastos_tit = GastoPropietario.objects.filter(
            propietario_id=propi_id,
            propiedad__isnull=True,
        ).exclude(sucursal_id=sid).update(sucursal_id=sid, propiedad_id=pid)

    # Movimientos/gastos huérfanos que mencionan la ficha o la dirección.
    n_movs_txt = 0
    n_gastos_txt = 0
    dir_txt = (getattr(propiedad, 'direccion', None) or '').strip()
    tokens = []
    if dir_txt:
        tokens = [
            t for t in re.findall(r'[A-Za-zÁÉÍÓÚÜáéíóúüÑñ]{4,}|\d{3,}', dir_txt)
            if t.lower() not in {
                'avenida', 'calle', 'pasaje', 'boulevard', 'dept', 'depto', 'piso',
            }
        ]
    q_txt = Q(concepto__icontains=f'#{pid}') | Q(concepto__icontains=f'ficha {pid}')
    q_txt |= Q(concepto__icontains=f'propiedad {pid}') | Q(concepto__icontains=f'propiedad #{pid}')
    if len(tokens) >= 2:
        q_dir = Q()
        for t in tokens[:4]:
            q_dir &= Q(concepto__icontains=t)
        q_txt |= q_dir

    n_movs_txt = MovimientoCaja.objects.filter(
        fecha_eliminacion__isnull=True,
        propiedad__isnull=True,
    ).filter(q_txt).exclude(sucursal_id=sid).update(
        sucursal_id=sid, propiedad_id=pid
    )

    q_gasto_txt = (
        Q(descripcion__icontains=f'#{pid}')
        | Q(descripcion__icontains=str(pid))
        | Q(observaciones__icontains=f'#{pid}')
        | Q(observaciones__icontains=f'propiedad {pid}')
    )
    if len(tokens) >= 2:
        q_dir_g = Q()
        for t in tokens[:4]:
            q_dir_g &= Q(descripcion__icontains=t) | Q(observaciones__icontains=t)
        q_gasto_txt |= q_dir_g

    n_gastos_txt = GastoPropietario.objects.filter(
        propiedad__isnull=True,
    ).filter(q_gasto_txt).exclude(sucursal_id=sid).update(
        sucursal_id=sid, propiedad_id=pid
    )

    # Si el titular tiene gastos en otra sucursal YA con otra ficha null o esta,
    # no tocamos otras fichas; solo reforzamos los de esta propiedad.
    if propi_id:
        n_gastos += GastoPropietario.objects.filter(
            propietario_id=propi_id,
            propiedad=propiedad,
        ).exclude(sucursal_id=sid).update(sucursal_id=sid)

    return {
        'gastos': n_gastos + n_gastos_tit + n_gastos_txt,
        'liquidaciones': n_liqs,
        'movimientos': n_movs + n_movs_txt,
        'reservas': n_reservas,
        'contratos': n_contratos,
    }


def diagnosticar_gastos_propiedad_otras_sucursales(propiedad):
    """
    Cuenta qué hay de esta ficha en otras sucursales (para mensajes / comando).
    No modifica datos.
    """
    from inmobiliaria.models.caja import MovimientoCaja

    if not propiedad:
        return {}
    sid = propiedad.sucursal_id
    return {
        'gastos_otra_sucursal': GastoPropietario.objects.filter(
            propiedad=propiedad
        ).exclude(sucursal_id=sid).count(),
        'gastos_titular_sin_ficha_otra': (
            GastoPropietario.objects.filter(
                propietario_id=propiedad.propietario_id,
                propiedad__isnull=True,
            ).exclude(sucursal_id=sid).count()
            if propiedad.propietario_id
            else 0
        ),
        'movimientos_otra_sucursal': MovimientoCaja.objects.filter(
            propiedad=propiedad,
            fecha_eliminacion__isnull=True,
        ).exclude(sucursal_id=sid).count(),
        'gastos_esta_sucursal': GastoPropietario.objects.filter(
            propiedad=propiedad, sucursal_id=sid
        ).count(),
        'movimientos_esta_sucursal': MovimientoCaja.objects.filter(
            propiedad=propiedad,
            fecha_eliminacion__isnull=True,
            sucursal_id=sid,
        ).count(),
    }


def sellar_gastos_al_cambiar_propietario(propiedad, propietario_anterior_id):
    """
    Al cambiar el titular de una propiedad:
    - Los gastos pendientes quedan asociados al propietario anterior (no al nuevo).
    - Los egresos de caja aún no vinculados se archivan como gasto del titular anterior,
      para que no reaparezcan en la liquidación del nuevo.
    """
    from django.db.models import Q
    from inmobiliaria.models.caja import MovimientoCaja, TipoMovimientoCajaEnum
    import re

    if not propiedad or not propietario_anterior_id:
        return 0

    actualizados = GastoPropietario.objects.filter(
        propiedad=propiedad,
        liquidacion__isnull=True,
    ).filter(
        Q(propietario_id__isnull=True) | Q(propietario_id=propietario_anterior_id)
    ).exclude(
        propietario_id=getattr(propiedad, 'propietario_id', None)
    ).update(propietario_id=propietario_anterior_id)

    # Egresos de caja pendientes → archivar para el titular anterior
    ya_vinculados = set()
    for obs in GastoPropietario.objects.filter(
        propiedad=propiedad,
        observaciones__icontains='Movimiento de caja #',
    ).values_list('observaciones', flat=True):
        m = re.search(r'Movimiento de caja #(\d+)', obs or '')
        if m:
            try:
                ya_vinculados.add(int(m.group(1)))
            except (TypeError, ValueError):
                pass

    egresos = (
        MovimientoCaja.objects.filter(
            propiedad=propiedad,
            tipo=TipoMovimientoCajaEnum.EGRESO,
            fecha_eliminacion__isnull=True,
        )
        .filter(
            Q(a_descontar='propietario')
            | Q(a_descontar='oficina')
            | Q(a_descontar__isnull=True)
            | Q(a_descontar='')
            | Q(monto_a_propietario__gt=0)
        )
        .exclude(concepto__icontains='Liquidación Propietario')
        .order_by('id')
    )
    archivados = 0
    for egreso in egresos[:500]:
        if egreso.id in ya_vinculados:
            continue
        monto = Decimal(str(getattr(egreso, 'monto_a_propietario', None) or 0))
        if monto <= 0:
            monto = (
                Decimal(str(egreso.monto_efectivo or 0))
                + Decimal(str(egreso.monto_cheque or 0))
                + Decimal(str(egreso.monto_tarjeta or 0))
                + Decimal(str(egreso.monto_deposito or 0))
            )
        if monto <= 0:
            continue
        fecha_g = None
        if egreso.fecha:
            try:
                fecha_g = timezone.localtime(egreso.fecha).date()
            except Exception:
                fecha_g = egreso.fecha.date() if hasattr(egreso.fecha, 'date') else None
        desc = (egreso.concepto or f'Egreso caja #{egreso.id}')[:200]
        GastoPropietario.objects.create(
            liquidacion=None,
            propietario_id=propietario_anterior_id,
            propiedad=propiedad,
            descripcion=desc.split('|')[0].strip()[:200] or f'Egreso #{egreso.id}',
            monto=monto.quantize(Decimal('0.01')),
            tipo_movimiento='egreso',
            fecha_gasto=fecha_g,
            observaciones=(
                f'Movimiento de caja #{egreso.id}\n'
                f'archivado_cambio_propietario={propietario_anterior_id}'
            ),
            aceptado=False,
            sucursal_id=getattr(propiedad, 'sucursal_id', None) or getattr(egreso, 'sucursal_id', None),
        )
        archivados += 1

    return actualizados + archivados

