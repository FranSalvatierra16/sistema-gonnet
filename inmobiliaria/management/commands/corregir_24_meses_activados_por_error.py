"""
Apaga alquiler 24 meses solo en fichas claramente de por día (sin precio 24 meses).

También puede restaurar ofertas 24 meses con precio que se apagaron de más.

Uso:
  python manage.py corregir_24_meses_activados_por_error --dry-run
  python manage.py corregir_24_meses_activados_por_error
  python manage.py corregir_24_meses_activados_por_error --restaurar-anio-siguiente --dry-run
"""
from django.core.management.base import BaseCommand

from inmobiliaria.models.propiedad import (
    corregir_24_meses_activados_por_error_invierno,
    restaurar_24_meses_oferta_anio_siguiente,
)

MANTENER_APAGADAS = (
    '102043', '128', '1623', '17', '123',
    '4160', '28545', '200338', '300265',
)


class Command(BaseCommand):
    help = (
        'Corrige 24 meses mal activados (solo por día sin precio) o restaura '
        'ofertas 24 meses del año siguiente con precio mensual'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Solo listar cambios, sin guardar',
        )
        parser.add_argument(
            '--restaurar-anio-siguiente',
            action='store_true',
            help='Reactivar 24 meses con precio mensual apagados por limpieza agresiva',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']

        if options['restaurar_anio_siguiente']:
            ids = restaurar_24_meses_oferta_anio_siguiente(
                dry_run=dry_run,
                mantener_apagadas=MANTENER_APAGADAS,
            )
            pref = '[dry-run] ' if dry_run else ''
            self.stdout.write(self.style.SUCCESS(
                f'{pref}Fichas 24 meses restauradas: {len(ids)}'
            ))
            for prop_id in ids[:50]:
                self.stdout.write(f'  - {prop_id}')
            if len(ids) > 50:
                self.stdout.write(f'  ... y {len(ids) - 50} más')
            return

        ids = corregir_24_meses_activados_por_error_invierno(dry_run=dry_run)
        pref = '[dry-run] ' if dry_run else ''
        self.stdout.write(self.style.SUCCESS(
            f'{pref}Fichas 24 meses apagadas (solo por día sin precio): {len(ids)}'
        ))
        for prop_id in ids[:50]:
            self.stdout.write(f'  - {prop_id}')
        if len(ids) > 50:
            self.stdout.write(f'  ... y {len(ids) - 50} más')
