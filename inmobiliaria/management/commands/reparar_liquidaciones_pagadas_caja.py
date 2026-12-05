"""
Vincula egresos de caja y pasa a «pagada» todas las liquidaciones «cerrada»
que ya se cobraron por caja.

Uso:
  python manage.py reparar_liquidaciones_pagadas_caja --dry-run
  python manage.py reparar_liquidaciones_pagadas_caja
  python manage.py reparar_liquidaciones_pagadas_caja --id 1815
  python manage.py reparar_liquidaciones_pagadas_caja --sucursal 1
"""
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db.models import F, Sum, Value
from django.db.models import DecimalField
from django.db.models.functions import Coalesce
from django.utils import timezone

from inmobiliaria.models import LiquidacionPropietario
from inmobiliaria.views import (
    _asegurar_liquidacion_pagada_si_corresponde,
    _buscar_egreso_pago_para_liquidacion,
    _index_egresos_pago_liquidacion_por_id,
    _monto_total_egreso_caja,
    _reparar_liquidaciones_cerradas_ya_pagadas,
)


class Command(BaseCommand):
    help = (
        'Vincula egresos de caja y marca como pagadas todas las liquidaciones '
        'cerradas ya cobradas por caja'
    )

    def add_arguments(self, parser):
        parser.add_argument('--sucursal', type=int, default=None, help='ID de sucursal (opcional)')
        parser.add_argument('--id', type=int, default=None, help='Reparar solo esta liquidación')
        parser.add_argument('--dry-run', action='store_true', help='Solo mostrar, no guardar')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        sucursal_id = options.get('sucursal')
        liq_id = options.get('id')

        qs = LiquidacionPropietario.objects.filter(estado='cerrada').select_related(
            'movimiento_caja', 'propietario', 'propiedad'
        )
        if sucursal_id:
            qs = qs.filter(sucursal_id=sucursal_id)
        if liq_id:
            qs = qs.filter(id=liq_id)

        total_cerradas = qs.count()
        self.stdout.write(f'Liquidaciones cerradas a revisar: {total_cerradas}')

        if liq_id:
            liq = qs.first()
            if not liq:
                self.stdout.write(self.style.ERROR(f'No hay liquidación #{liq_id} en estado cerrada.'))
                return
            if dry_run:
                mov = liq.movimiento_caja or _buscar_egreso_pago_para_liquidacion(liq)
                if mov:
                    self.stdout.write(
                        f'  [dry-run] #{liq.id} → mov #{mov.id} '
                        f'(${_monto_total_egreso_caja(mov)}) → pagada'
                    )
                else:
                    self.stdout.write(self.style.WARNING(
                        f'  [dry-run] #{liq.id} → no se encontró egreso de caja'
                    ))
                return
            ok = _asegurar_liquidacion_pagada_si_corresponde(liq)
            if ok:
                self.stdout.write(self.style.SUCCESS(f'#{liq.id} → pagada y vinculada'))
            else:
                self.stdout.write(self.style.WARNING(
                    f'#{liq.id} sigue cerrada (sin egreso/pago detectable)'
                ))
            return

        if dry_run:
            zero = Value(Decimal('0'), output_field=DecimalField(max_digits=14, decimal_places=2))
            tol = Value(Decimal('0.02'), output_field=DecimalField(max_digits=14, decimal_places=2))
            con_pagos = (
                qs.annotate(
                    pagado=Coalesce(Sum('pagos__monto'), zero),
                    monto=Coalesce(F('monto_a_pagar'), zero),
                )
                .filter(pagado__gt=0)
                .filter(pagado__gte=F('monto') - tol)
                .count()
            )
            con_mov = qs.filter(movimiento_caja_id__isnull=False).count()
            index = _index_egresos_pago_liquidacion_por_id(sucursal_id)
            sin_mov_ids = set(
                qs.filter(movimiento_caja_id__isnull=True).values_list('id', flat=True)
            )
            por_indice = len(sin_mov_ids & set(index.keys()))
            self.stdout.write(f'  Con pagos suficientes: {con_pagos}')
            self.stdout.write(f'  Con movimiento_caja ya vinculado: {con_mov}')
            self.stdout.write(f'  Egresos huérfanos indexados: {len(index)}')
            self.stdout.write(f'  Cerradas sin vínculo matcheables por índice: {por_indice}')
            muestra = list(sin_mov_ids & set(index.keys()))[:30]
            for lid in muestra:
                mov = index[lid]
                self.stdout.write(f'  [dry-run] #{lid} → mov #{mov.id}')
            if len(muestra) < por_indice:
                self.stdout.write(f'  ... y {por_indice - len(muestra)} más')
            self.stdout.write(self.style.WARNING('Dry-run: no se guardó nada.'))
            return

        n = _reparar_liquidaciones_cerradas_ya_pagadas(sucursal_id)
        quedan = LiquidacionPropietario.objects.filter(estado='cerrada')
        if sucursal_id:
            quedan = quedan.filter(sucursal_id=sucursal_id)
        quedan_n = quedan.count()
        self.stdout.write(self.style.SUCCESS(
            f'Reparadas/vinculadas a pagada: {n}. '
            f'Siguen cerradas: {quedan_n} '
            f'(sin egreso de caja detectable).'
        ))
        self.stdout.write(f'Fecha reparación: {timezone.now().isoformat()}')
