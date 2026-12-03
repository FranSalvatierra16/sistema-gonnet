from decimal import Decimal

from django.conf import settings
from django.db import models


class CategoriaGastoOficina(models.Model):
    """Categoría de gasto de oficina; puede tener subcategorías (parent → hijos)."""

    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='categorias_gasto_oficina',
    )
    parent = models.ForeignKey(
        'self',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='subcategorias',
        verbose_name='Categoría padre',
    )
    nombre = models.CharField(max_length=120)
    activa = models.BooleanField(default=True)
    eliminada = models.BooleanField(
        default=False,
        help_text='Borrada por el usuario; no se vuelve a crear al sincronizar el seed.',
    )
    orden = models.PositiveSmallIntegerField(default=0)
    vendedor = models.ForeignKey(
        'Vendedor',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='categorias_gasto_oficina',
        verbose_name='Vendedor vinculado',
        help_text='Subcategorías de Sueldos, Vales o Comisiones generadas por vendedor.',
    )

    class Meta:
        verbose_name = 'Categoría gasto oficina'
        verbose_name_plural = 'Categorías gasto oficina'
        ordering = ['orden', 'nombre']
        constraints = [
            models.UniqueConstraint(
                fields=['sucursal', 'parent', 'nombre'],
                name='uniq_categoria_gasto_oficina_sucursal_parent_nombre',
            ),
        ]

    def __str__(self):
        return self.nombre_ruta()

    def nombre_ruta(self):
        if self.parent_id:
            return f'{self.parent.nombre} › {self.nombre}'
        return self.nombre

    def es_raiz(self):
        return self.parent_id is None


class GastoOficina(models.Model):
    """Gasto imputable a la oficina (sueldos, servicios, contables, etc.)."""

    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='gastos_oficina',
    )
    categoria = models.ForeignKey(
        CategoriaGastoOficina,
        on_delete=models.PROTECT,
        related_name='gastos',
        verbose_name='Categoría / subcategoría',
    )
    fecha = models.DateField()
    monto = models.DecimalField(max_digits=14, decimal_places=2)
    descripcion = models.CharField(max_length=255)
    observaciones = models.TextField(blank=True)
    movimiento_caja = models.ForeignKey(
        'MovimientoCaja',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='gastos_oficina_vinculados',
        help_text='Egreso de caja que pagó este gasto.',
    )
    vendedor = models.ForeignKey(
        'Vendedor',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='gastos_oficina_sueldo',
        verbose_name='Productor / vendedor',
        help_text='Obligatorio para sueldos a productores.',
    )
    porcentaje = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='% imputado a esta sucursal',
        help_text='Porcentaje del total en el reparto Colón / Corrientes.',
    )
    monto_total = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Monto total del movimiento',
        help_text='Monto completo antes de repartir entre sucursales.',
    )
    gasto_relacionado = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='gastos_reparto_pareja',
        verbose_name='Gasto en la otra sucursal',
        help_text='Par del reparto Colón ↔ Corrientes.',
    )
    reciclable = models.BooleanField(
        default=False,
        verbose_name='Gasto reciclable',
        help_text='Se informa aparte en el cierre (no cambia los totales).',
    )
    usuario_creacion = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='gastos_oficina_creados',
    )
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    fecha_modificacion = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Gasto de oficina'
        verbose_name_plural = 'Gastos de oficina'
        ordering = ['-fecha', '-id']

    def __str__(self):
        return f'{self.descripcion} — ${self.monto}'

    @property
    def categoria_raiz(self):
        cat = self.categoria
        while cat and cat.parent_id:
            cat = cat.parent
        return cat


def _fecha_inicio_caja_default():
    from datetime import date

    return date(2026, 6, 7)


class InicioCajaLibroPropiedad(models.Model):
    """
    Saldo de inicio de caja del libro por departamento (uno distinto por propiedad).
    Solo afecta la fila «Inicio de caja». Fecha por defecto 07/06/2026.
    """

    propiedad = models.OneToOneField(
        'Propiedad',
        on_delete=models.CASCADE,
        related_name='inicio_caja_libro',
    )
    fecha = models.DateField(
        default=_fecha_inicio_caja_default,
        verbose_name='Fecha inicio de caja',
        help_text='Por defecto 07/06/2026.',
    )
    gastos_ars = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0'),
        verbose_name='Gastos ARS (inicio)',
    )
    alquileres_ars = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0'),
        verbose_name='Alquileres ARS (inicio)',
    )
    gastos_usd = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0'),
        verbose_name='Gastos USD (inicio)',
    )
    ingreso_usd = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0'),
        verbose_name='Ingreso USD (inicio)',
    )
    tipo_cambio = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Tipo de cambio (inicio)',
    )
    actualizado_en = models.DateTimeField(auto_now=True)
    actualizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='inicios_caja_libro_actualizados',
    )

    class Meta:
        verbose_name = 'Inicio de caja libro propiedad'
        verbose_name_plural = 'Inicios de caja libro propiedad'

    def __str__(self):
        return f'Inicio caja #{self.propiedad_id} — alquileres ${self.alquileres_ars}'


class FilaManualLibroPropiedad(models.Model):
    """
    Anotación manual en el libro de un departamento.
    Permite cargar gastos/alquileres en ARS y USD aparte de caja.
    """

    propiedad = models.ForeignKey(
        'Propiedad',
        on_delete=models.CASCADE,
        related_name='filas_manuales_libro',
    )
    fecha = models.DateField()
    descripcion = models.CharField(max_length=255, blank=True, default='')
    gastos_ars = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0')
    )
    alquileres_ars = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0')
    )
    gastos_usd = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0')
    )
    ingreso_usd = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0')
    )
    tipo_cambio = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name='Tipo de cambio',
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
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='filas_manuales_libro_creadas',
    )

    class Meta:
        verbose_name = 'Fila manual libro propiedad'
        verbose_name_plural = 'Filas manuales libro propiedad'
        ordering = ['fecha', 'id']

    def __str__(self):
        return f'{self.fecha} — {self.descripcion or "sin desc."} (#{self.propiedad_id})'


class CotizacionLibroOperacion(models.Model):
    """
    Tipo de cambio del libro para una operación (reserva) sin movimiento de caja,
    o override para calcular Ingreso USD desde el monto al propietario.
    """

    reserva = models.OneToOneField(
        'Reserva',
        on_delete=models.CASCADE,
        related_name='cotizacion_libro',
    )
    cotizacion_dolar = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        verbose_name='Tipo de cambio (ARS por USD)',
    )
    actualizado_en = models.DateTimeField(auto_now=True)
    actualizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cotizaciones_libro_operacion',
    )

    class Meta:
        verbose_name = 'Cotización libro operación'
        verbose_name_plural = 'Cotizaciones libro operación'

    def __str__(self):
        return f'Op {self.reserva_id} — TC {self.cotizacion_dolar}'


class CostosCompraLibroPropiedad(models.Model):
    """
    Costos de compra/venta del departamento (uno por propiedad), editables en el libro.
    Se usan en el resumen final: restan compra/escritura/honorarios/gastos;
    suman valor vendido e ingresos USD del libro.
    """

    propiedad = models.OneToOneField(
        'Propiedad',
        on_delete=models.CASCADE,
        related_name='costos_compra_libro',
    )
    valor_depto_comprado = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name='Valor depto comprado (USD)',
    )
    gastos_escritura = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name='Gastos de escritura compra (USD)',
    )
    honorarios_pagados = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name='Honorarios pagados compra (USD)',
    )
    valor_depto_vendido = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name='Valor depto vendido (USD)',
    )
    gastos_escritura_venta = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name='Gastos de escritura venta (USD)',
    )
    honorarios_venta = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0'),
        verbose_name='Honorarios pagados venta (USD)',
    )
    escribania = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name='Escribanía',
        help_text='Escribanía donde se realizó la escritura.',
    )
    observaciones = models.TextField(
        blank=True,
        default='',
        verbose_name='Observaciones del departamento',
        help_text='Notas libres del depto (visible en el libro de oficina).',
    )
    actualizado_en = models.DateTimeField(auto_now=True)
    actualizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='costos_compra_libro_actualizados',
    )

    class Meta:
        verbose_name = 'Costos de compra libro propiedad'
        verbose_name_plural = 'Costos de compra libro propiedad'

    def __str__(self):
        return f'Costos compra #{self.propiedad_id} — U$S {self.valor_depto_comprado}'


class PersonaOficina(models.Model):
    """
    Personas (no productores) a las que se les cargan vales desde caja/oficina.
    Quedan guardadas por sucursal para no reescribir el nombre cada vez.
    """

    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='personas_oficina',
    )
    apellido = models.CharField(max_length=100, blank=True)
    nombre = models.CharField(max_length=100, blank=True)
    dni = models.CharField(max_length=20, blank=True)
    activa = models.BooleanField(default=True)
    notas = models.CharField(max_length=255, blank=True)
    fecha_creacion = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Persona de oficina (vales)'
        verbose_name_plural = 'Personas de oficina (vales)'
        ordering = ['apellido', 'nombre', 'id']

    def __str__(self):
        return self.nombre_completo()

    def nombre_completo(self):
        ap = (self.apellido or '').strip()
        nom = (self.nombre or '').strip()
        if ap and nom:
            texto = f'{ap}, {nom}'
        else:
            texto = ap or nom or 'Sin nombre'
        dni = (self.dni or '').strip()
        if dni:
            texto = f'{texto} (DNI {dni})'
        return texto


class SueldoBasicoVigencia(models.Model):
    """
    Sueldo básico vigente desde un mes (inclusive).
    El valor de un mes = la vigencia más reciente con vigente_desde <= 1° de ese mes.
    Un aumento en agosto no cambia julio.
    """

    vendedor = models.ForeignKey(
        'Vendedor',
        on_delete=models.CASCADE,
        related_name='sueldos_basicos_vigencia',
    )
    vigente_desde = models.DateField(
        help_text='Primer día del mes desde el que rige este básico.',
    )
    monto = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))

    class Meta:
        verbose_name = 'Sueldo básico por vigencia'
        verbose_name_plural = 'Sueldos básicos por vigencia'
        ordering = ['vendedor_id', '-vigente_desde']
        constraints = [
            models.UniqueConstraint(
                fields=['vendedor', 'vigente_desde'],
                name='uniq_sueldo_basico_vigencia_vendedor_desde',
            ),
        ]

    def __str__(self):
        return f'{self.vendedor_id} desde {self.vigente_desde}: {self.monto}'


class BasicoNoSumaVigencia(models.Model):
    """
    «Si las comisiones superan el básico, no sumar el básico» desde un mes (inclusive).
    El valor de un mes = la vigencia más reciente con vigente_desde <= 1° de ese mes;
    sin vigencias rige el tilde de la ficha del vendedor.
    """

    vendedor = models.ForeignKey(
        'Vendedor',
        on_delete=models.CASCADE,
        related_name='basico_no_suma_vigencias',
    )
    vigente_desde = models.DateField(
        help_text='Primer día del mes desde el que rige.',
    )
    activo = models.BooleanField(default=False)

    class Meta:
        verbose_name = 'Básico no suma por vigencia'
        verbose_name_plural = 'Básico no suma por vigencia'
        ordering = ['vendedor_id', '-vigente_desde']
        constraints = [
            models.UniqueConstraint(
                fields=['vendedor', 'vigente_desde'],
                name='uniq_basico_no_suma_vigencia_vendedor_desde',
            ),
        ]

    def __str__(self):
        return f'{self.vendedor_id} desde {self.vigente_desde}: {self.activo}'


class AjusteLiquidacionProductorMes(models.Model):
    """
    Diferencia de sueldo de un productor en un mes.
    Se suma al básico cuando cobra el básico (las comisiones no lo superan).
    """

    vendedor = models.ForeignKey(
        'Vendedor',
        on_delete=models.CASCADE,
        related_name='ajustes_liquidacion_mes',
    )
    anio = models.PositiveSmallIntegerField()
    mes = models.PositiveSmallIntegerField()
    diferencia_sueldo = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))
    no_pagar = models.BooleanField(
        default=False,
        help_text='Este mes no se le paga: el detalle se ve y el total de la columna queda en 0.',
    )

    class Meta:
        verbose_name = 'Diferencia de sueldo del mes'
        verbose_name_plural = 'Diferencias de sueldo del mes'
        constraints = [
            models.UniqueConstraint(
                fields=['vendedor', 'anio', 'mes'],
                name='uniq_ajuste_liq_productor_mes',
            ),
        ]

    def __str__(self):
        return f'{self.vendedor_id} {self.mes:02d}/{self.anio}: {self.diferencia_sueldo}'


class LiquidacionProductoresCierre(models.Model):
    """
    Liquidación de productores de un mes cerrada: foto de la planilla y de lo
    liquidado a cada productor. Mientras exista, el mes se muestra desde la foto
    y no se modifica; reabrir = borrar el registro.
    """

    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='liquidaciones_productores_cerradas',
    )
    anio = models.PositiveSmallIntegerField()
    mes = models.PositiveSmallIntegerField()
    cuadro = models.JSONField(default=dict)
    totales_vendedores = models.JSONField(
        default=dict,
        help_text=(
            'vendedor_id → {comisiones, basico, total}. '
            'Formato viejo: vendedor_id → monto (se interpreta como comisión).'
        ),
    )
    fecha_cierre = models.DateTimeField(auto_now_add=True)
    usuario_cierre = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='liquidaciones_productores_cerradas',
    )

    class Meta:
        verbose_name = 'Liquidación de productores cerrada'
        verbose_name_plural = 'Liquidaciones de productores cerradas'
        constraints = [
            models.UniqueConstraint(
                fields=['sucursal', 'anio', 'mes'],
                name='uniq_liq_productores_cierre_mes',
            ),
        ]

    def __str__(self):
        return f'{self.sucursal_id} {self.mes:02d}/{self.anio} cerrada'


class CuadroHonorariosColumna(models.Model):
    """Vendedores que aparecen como columna en la planilla de honorarios de la sucursal."""

    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='cuadro_honorarios_columnas',
    )
    vendedor = models.ForeignKey(
        'Vendedor',
        on_delete=models.CASCADE,
        related_name='cuadro_honorarios_columnas',
    )
    # 1° del mes desde el que aparece (vacío = desde siempre).
    vigente_desde = models.DateField(null=True, blank=True)
    # 1° del mes desde el que deja de aparecer (vacío = sigue).
    oculto_desde = models.DateField(null=True, blank=True)

    class Meta:
        verbose_name = 'Columna de planilla de honorarios'
        verbose_name_plural = 'Columnas de planilla de honorarios'

    def __str__(self):
        return f'{self.sucursal_id} · {self.vendedor_id} ({self.vigente_desde} → {self.oculto_desde})'


class CuadroHonorariosTotalGral(models.Model):
    """Productores que entran en el recuadro TOTAL GRAL de la planilla."""

    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='cuadro_honorarios_totales',
    )
    vendedor = models.ForeignKey(
        'Vendedor',
        on_delete=models.CASCADE,
        related_name='cuadro_honorarios_totales',
        null=True,
        blank=True,
    )
    categoria = models.ForeignKey(
        'CategoriaGastoOficina',
        on_delete=models.CASCADE,
        related_name='cuadro_honorarios_totales',
        null=True,
        blank=True,
        help_text='Fila de Sueldos sin vendedor vinculado (cargada a mano).',
    )
    # 1° del mes desde el que rige la selección (vacío = desde siempre).
    # Cada mes usa las filas con el vigente_desde más reciente <= ese mes;
    # una fila sin vendedor ni categoría marca «listado automático».
    vigente_desde = models.DateField(null=True, blank=True)

    class Meta:
        verbose_name = 'Productor en TOTAL GRAL'
        verbose_name_plural = 'Productores en TOTAL GRAL'

    def __str__(self):
        return f'{self.sucursal_id} · total {self.vendedor_id}'


class CierreOficinaMes(models.Model):
    """
    Mes de oficina cerrado: foto del resumen de cierre y del reporte de
    departamentos. Mientras exista, ese detalle no se recalcula ni se edita.
    Reabrir borra la foto (y reabre la liquidación de productores).
    """

    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='cierres_oficina_mes',
    )
    anio = models.PositiveSmallIntegerField()
    mes = models.PositiveSmallIntegerField()
    resumen = models.JSONField(default=dict)
    reporte_deptos = models.JSONField(default=dict)
    fecha_cierre = models.DateTimeField(auto_now_add=True)
    usuario_cierre = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cierres_oficina_mes',
    )

    class Meta:
        verbose_name = 'Cierre mensual de oficina'
        verbose_name_plural = 'Cierres mensuales de oficina'
        constraints = [
            models.UniqueConstraint(
                fields=['sucursal', 'anio', 'mes'],
                name='uniq_cierre_oficina_mes',
            ),
        ]

    def __str__(self):
        return f'{self.sucursal_id} {self.mes:02d}/{self.anio} cerrado'


class ReporteDeptosOficinaPreferencia(models.Model):
    """
    Preferencias del resumen mensual de departamentos de oficina por sucursal.
    - oculto: no aparece en el resumen (aunque tenga movimientos).
    - oculto_desde: primer día del mes desde el cual aplica el ocultar
      (meses anteriores siguen visibles en el reporte).
    - forzado: aparece aunque no tenga movimientos en el mes.
    """

    sucursal = models.ForeignKey(
        'Sucursal',
        on_delete=models.CASCADE,
        related_name='prefs_reporte_deptos_oficina',
    )
    propiedad = models.ForeignKey(
        'Propiedad',
        on_delete=models.CASCADE,
        related_name='prefs_reporte_deptos_oficina',
    )
    oculto = models.BooleanField(default=False)
    oculto_desde = models.DateField(
        null=True,
        blank=True,
        help_text='Mes desde el cual el depto queda fuera del resumen (meses anteriores siguen).',
    )
    forzado = models.BooleanField(default=False)

    class Meta:
        verbose_name = 'Preferencia depto en reporte oficina'
        verbose_name_plural = 'Preferencias depto en reporte oficina'
        constraints = [
            models.UniqueConstraint(
                fields=['sucursal', 'propiedad'],
                name='uniq_pref_reporte_deptos_oficina_suc_prop',
            ),
        ]

    def __str__(self):
        flags = []
        if self.oculto:
            flags.append('oculto')
            if self.oculto_desde:
                flags.append(f'desde {self.oculto_desde:%m/%Y}')
        if self.forzado:
            flags.append('forzado')
        return f'{self.sucursal_id} · {self.propiedad_id} ({", ".join(flags) or "—"})'

    def esta_oculto_en_mes(self, anio: int, mes: int) -> bool:
        """True si no debe listarse en el resumen de ese mes."""
        if not self.oculto:
            return False
        if self.oculto_desde is None:
            # Preferencias viejas sin fecha: oculto en todos los meses.
            return True
        return (int(anio), int(mes)) >= (self.oculto_desde.year, self.oculto_desde.month)
