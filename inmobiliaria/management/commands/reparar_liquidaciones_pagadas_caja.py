"""
Vincula egresos de caja concepto 1 («Pago liquidación #ID») a su liquidación
y marca «pagada» solo si el pago cubre el monto. Corrige pagadas falsas.

Uso:
  python manage.py reparar_liquidaciones_pagadas_caja --dry-run
  python manage.py reparar_liquidaciones_pagadas_caja
  python manage.py reparar_liquidaciones_pagadas_caja --id 1815
  python manage.py reparar_liquidaciones_pagadas_caja --sucursal 1
"""
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.utils import timezone

from inmobiliaria.models import LiquidacionPropietario
from inmobiliaria.views import (
    _asegurar_liquidacion_pagada_si_corresponde,
    _buscar_egreso_pago_para_liquidacion,
    _extraer_ids_liquidacion_desde_egreso,
    _index_egresos_pago_liquidacion_por_id,
    _monto_total_egreso_caja,
    _reparar_liquidaciones_cerradas_ya_pagadas,
    _suma_pagos_reales_liquidacion,
)


class Command(BaseCommand):
    help = (
        'Vincula egresos concepto 1 / Pago liquidación #ID y marca pagadas '
        'solo cuando el pago cubre el monto'
    )

    def add_arguments(self, parser):
        parser.add_argument('--sucursal', type=int, default=None, help='ID de sucursal')
        parser.add_argument('--id', type=int, default=None, help='Solo esta liquidación')
        parser.add_argument('--dry-run', action='store_true', help='Solo mostrar')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        sucursal_id = options.get('sucursal')
        liq_id = options.get('id')

        if liq_id:
            liq = LiquidacionPropietario.objects.filter(id=liq_id).select_related(
                'movimiento_caja', 'propietario', 'propiedad'
            ).first()
            if not liq:
                self.stdout.write(self.style.ERROR(f'No existe liquidación #{liq_id}.'))
                return
            mov = liq.movimiento_caja or _buscar_egreso_pago_para_liquidacion(liq)
            pagado = _suma_pagos_reales_liquidacion(liq)
            monto = Decimal(str(liq.monto_a_pagar or 0))
            self.stdout.write(
                f'#{liq.id} estado={liq.estado} monto={monto} pagado={pagado} '
                f'mov={getattr(mov, "id", None)}'
            )
            if mov:
                self.stdout.write(
                    f'  egreso ids={_extraer_ids_liquidacion_desde_egreso(mov)} '
                    f'total=${_monto_total_egreso_caja(mov)} '
                    f'concepto={(mov.concepto or "")[:120]}'
                )
            if dry_run:
                return
            ok = _asegurar_liquidacion_pagada_si_corresponde(liq)
            liq.refresh_from_db()
            self.stdout.write(self.style.SUCCESS(
                f'Resultado: ok={ok} estado={liq.estado} mov={liq.movimiento_caja_id}'
            ))
            return

        if dry_run:
            index = _index_egresos_pago_liquidacion_por_id(sucursal_id)
            self.stdout.write(f'Egresos indexados por #liquidación: {len(index)}')
            qs = LiquidacionPropietario.objects.filter(
                estado__in=('pendiente', 'cerrada')
            )
            if sucursal_id:
                qs = qs.filter(sucursal_id=sucursal_id)
            match = 0
            for lid, mov in list(index.items())[:80]:
                if qs.filter(id=lid).exists():
                    match += 1
                    self.stdout.write(
                        f'  [dry-run] #{lid} ← mov #{mov.id} '
                        f'(${_monto_total_egreso_caja(mov)})'
                    )
            self.stdout.write(f'Matcheables pendiente/cerrada (muestra): {match}')
            self.stdout.write(self.style.WARNING('Dry-run: no se guardó nada.'))
            return

        stats = _reparar_liquidaciones_cerradas_ya_pagadas(sucursal_id)
        self.stdout.write(self.style.SUCCESS(
            f'Reparación aplicada: {stats}. {timezone.now().isoformat()}'
        ))
