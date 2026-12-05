"""
Pasa a estado «pagada» las liquidaciones «cerrada» que ya tienen pagos
(o egreso de caja vinculado) que cubren el monto.

Uso:
  python manage.py reparar_liquidaciones_pagadas_caja --dry-run
  python manage.py reparar_liquidaciones_pagadas_caja
  python manage.py reparar_liquidaciones_pagadas_caja --sucursal 1
"""
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db.models import F, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from inmobiliaria.models import LiquidacionPropietario
from inmobiliaria.models.liquidacion import PagoLiquidacion


class Command(BaseCommand):
    help = 'Marca como pagadas las liquidaciones cerradas ya cobradas por caja'

    def add_arguments(self, parser):
        parser.add_argument('--sucursal', type=int, default=None, help='ID de sucursal (opcional)')
        parser.add_argument('--dry-run', action='store_true', help='Solo mostrar, no guardar')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        sucursal_id = options.get('sucursal')

        qs = LiquidacionPropietario.objects.filter(estado='cerrada').select_related(
            'movimiento_caja', 'propietario', 'propiedad'
        )
        if sucursal_id:
            qs = qs.filter(sucursal_id=sucursal_id)

        # 1) Con filas de pago que cubren el monto
        con_pagos = (
            qs.annotate(pagado=Coalesce(Sum('pagos__monto'), Decimal('0')))
            .filter(pagado__gt=0)
            .filter(pagado__gte=F('monto_a_pagar') - Decimal('0.02'))
        )
        ids_pagos = list(con_pagos.values_list('id', flat=True))
        self.stdout.write(f'Cerradas con pagos suficientes: {len(ids_pagos)}')

        # 2) Sin pagos pero con egreso vinculado
        sin_pagos = qs.filter(pagos__isnull=True, movimiento_caja_id__isnull=False).distinct()
        ids_mov = []
        for liq in sin_pagos:
            mov = liq.movimiento_caja
            if not mov:
                continue
            total_mov = (
                Decimal(str(mov.monto_efectivo or 0))
                + Decimal(str(mov.monto_cheque or 0))
                + Decimal(str(mov.monto_tarjeta or 0))
                + Decimal(str(mov.monto_deposito or 0))
            ).quantize(Decimal('0.01'))
            if total_mov <= Decimal('0.01'):
                total_mov = Decimal(str(mov.monto_dolares or 0)).quantize(Decimal('0.01'))
            monto = Decimal(str(liq.monto_a_pagar or 0)).quantize(Decimal('0.01'))
            if total_mov <= Decimal('0.01'):
                continue
            if monto > Decimal('0.01') and total_mov + Decimal('0.02') < monto:
                continue
            ids_mov.append(liq.id)
            if dry_run:
                self.stdout.write(
                    f'  [dry-run] #{liq.id} → crear PagoLiquidacion + pagada '
                    f'(egreso ${total_mov}, monto ${monto})'
                )
            else:
                PagoLiquidacion.objects.create(
                    liquidacion=liq,
                    movimiento_caja=mov,
                    monto=min(total_mov, monto) if monto > 0 else total_mov,
                )
                liq.estado = 'pagada'
                if not liq.fecha_procesamiento:
                    liq.fecha_procesamiento = timezone.now()
                liq.save(update_fields=['estado', 'fecha_procesamiento'])

        self.stdout.write(f'Cerradas con egreso sin PagoLiquidacion: {len(ids_mov)}')

        if dry_run:
            for lid in ids_pagos[:50]:
                self.stdout.write(f'  [dry-run] #{lid} → pagada')
            if len(ids_pagos) > 50:
                self.stdout.write(f'  ... y {len(ids_pagos) - 50} más')
            self.stdout.write(self.style.WARNING('Dry-run: no se guardó nada.'))
            return

        n = LiquidacionPropietario.objects.filter(id__in=ids_pagos, estado='cerrada').update(
            estado='pagada'
        )
        self.stdout.write(self.style.SUCCESS(
            f'Actualizadas a pagada: {n} (con pagos) + {len(ids_mov)} (con egreso).'
        ))
