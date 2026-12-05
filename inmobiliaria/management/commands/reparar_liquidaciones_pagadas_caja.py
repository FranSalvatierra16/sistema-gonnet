"""
Pasa a estado «pagada» las liquidaciones «cerrada» que ya tienen pagos
o egreso de caja (vinculado o buscado por número LQ / concepto).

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

from inmobiliaria.models import LiquidacionPropietario
from inmobiliaria.views import _asegurar_liquidacion_pagada_si_corresponde


class Command(BaseCommand):
    help = 'Marca como pagadas las liquidaciones cerradas ya cobradas por caja'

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

        zero = Value(Decimal('0'), output_field=DecimalField(max_digits=14, decimal_places=2))
        tol = Value(Decimal('0.02'), output_field=DecimalField(max_digits=14, decimal_places=2))

        con_pagos = (
            qs.annotate(
                pagado=Coalesce(Sum('pagos__monto'), zero),
                monto=Coalesce(F('monto_a_pagar'), zero),
            )
            .filter(pagado__gt=0)
            .filter(pagado__gte=F('monto') - tol)
        )
        ids_pagos = list(con_pagos.values_list('id', flat=True))
        self.stdout.write(f'Cerradas con pagos suficientes: {len(ids_pagos)}')

        # Sin pagos: buscar egreso LQ / concepto y vincular.
        sin_pagos = list(
            qs.annotate(pagado=Coalesce(Sum('pagos__monto'), zero))
            .filter(pagado=0)
            .order_by('-id')[:500]
        )
        vinculadas = 0
        for liq in sin_pagos:
            if dry_run:
                from inmobiliaria.views import _buscar_egreso_pago_para_liquidacion, _monto_total_egreso_caja
                mov = liq.movimiento_caja or _buscar_egreso_pago_para_liquidacion(liq)
                if mov:
                    total = _monto_total_egreso_caja(mov)
                    self.stdout.write(
                        f'  [dry-run] #{liq.id} → vincular mov #{mov.id} '
                        f'(${total}) y marcar pagada'
                    )
                    vinculadas += 1
            else:
                if _asegurar_liquidacion_pagada_si_corresponde(liq):
                    vinculadas += 1
                    self.stdout.write(f'  #{liq.id} → pagada (vinculada a caja)')

        self.stdout.write(f'Cerradas vinculadas/reparadas por egreso: {vinculadas}')

        if dry_run:
            for lid in ids_pagos[:50]:
                self.stdout.write(f'  [dry-run] #{lid} → pagada (ya tenía pagos)')
            if len(ids_pagos) > 50:
                self.stdout.write(f'  ... y {len(ids_pagos) - 50} más')
            self.stdout.write(self.style.WARNING('Dry-run: no se guardó nada.'))
            return

        n = LiquidacionPropietario.objects.filter(id__in=ids_pagos, estado='cerrada').update(
            estado='pagada'
        )
        self.stdout.write(self.style.SUCCESS(
            f'Actualizadas a pagada: {n} (con pagos) + {vinculadas} (vinculadas).'
        ))
