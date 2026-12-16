"""
Apaga alquiler 24 meses en departamentos de alquiler por día que se activaron
al liberar fichas de invierno (reactivar_24_meses_si_invierno_libre).

Uso:
  python manage.py corregir_24_meses_activados_por_error --dry-run
  python manage.py corregir_24_meses_activados_por_error
  python manage.py corregir_24_meses_activados_por_error --propiedad-id 102043
"""
from django.core.management.base import BaseCommand

from inmobiliaria.models.propiedad import (
    AlquilerMeses,
    corregir_24_meses_activados_por_error_invierno,
)


class Command(BaseCommand):
    help = (
        'Desactiva 24 meses en fichas con alquiler por día sin historial de '
        'contrato 24 meses (corrección por reactivación indebida al liberar invierno)'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Solo listar fichas afectadas, sin guardar',
        )
        parser.add_argument(
            '--propiedad-id',
            type=str,
            default=None,
            help='Limitar a una ficha (id de propiedad)',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        pid = options['propiedad_id']

        if pid is not None:
            qs = AlquilerMeses.objects.filter(
                disponible=True,
                estado='disponible',
                propiedad_id=pid,
            )
            if not qs.exists():
                self.stdout.write(self.style.WARNING(
                    f'Ficha {pid}: no está con 24 meses disponible/estado disponible.'
                ))
                return
            from inmobiliaria.models.contrato import ContratoAlquiler
            from inmobiliaria.models.propiedad import Disponibilidad, Precio

            info = qs.first()
            tuvo_24 = ContratoAlquiler.objects.filter(
                propiedad_id=pid,
            ).exclude(duracion_meses=9).exists()
            tiene_dia = (
                Disponibilidad.objects.filter(propiedad_id=pid).exists()
                or Precio.objects.filter(propiedad_id=pid, precio_por_dia__gt=0).exists()
            )
            if tuvo_24:
                self.stdout.write(self.style.WARNING(
                    f'Ficha {pid}: tiene historial de contrato 24 meses; no se toca.'
                ))
                return
            if not tiene_dia:
                self.stdout.write(self.style.WARNING(
                    f'Ficha {pid}: no tiene señales de alquiler por día; no se toca.'
                ))
                return
            if dry_run:
                self.stdout.write(f'[dry-run] Desactivaría 24 meses en ficha {pid}')
                return
            info.disponible = False
            info.save(update_fields=['disponible', 'fecha_actualizacion'])
            self.stdout.write(self.style.SUCCESS(f'Desactivado 24 meses en ficha {pid}'))
            return

        ids = corregir_24_meses_activados_por_error_invierno(dry_run=dry_run)
        pref = '[dry-run] ' if dry_run else ''
        self.stdout.write(self.style.SUCCESS(
            f'{pref}Fichas a corregir: {len(ids)}'
        ))
        for prop_id in ids[:50]:
            self.stdout.write(f'  - {prop_id}')
        if len(ids) > 50:
            self.stdout.write(f'  ... y {len(ids) - 50} más')
