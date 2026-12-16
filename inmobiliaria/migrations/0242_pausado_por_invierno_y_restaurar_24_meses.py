"""
1) Marca pausado_por_invierno para reactivar 24 meses solo cuando invierno los pausó.
2) Restaura oferta 24 meses del año siguiente (con precio mensual) que la limpieza
   agresiva de 0241 había apagado, excepto fichas solo por día confirmadas.
"""
from decimal import Decimal

from django.db import migrations, models


# Confirmadas como alquiler por día (no deben volver a 24 meses solos).
MANTENER_APAGADAS = ('102043', '128', '1623', '17')


def forwards(apps, schema_editor):
    AlquilerMeses = apps.get_model('inmobiliaria', 'AlquilerMeses')
    ContratoAlquiler = apps.get_model('inmobiliaria', 'ContratoAlquiler')
    Disponibilidad = apps.get_model('inmobiliaria', 'Disponibilidad')
    Precio = apps.get_model('inmobiliaria', 'Precio')

    # Restaurar 24 meses intencionales (tienen precio) apagados por 0241.
    qs = AlquilerMeses.objects.filter(
        disponible=False,
        estado='disponible',
        precio_mensual__isnull=False,
    ).exclude(precio_mensual=Decimal('0')).exclude(
        propiedad_id__in=MANTENER_APAGADAS,
    )
    for info in qs.iterator():
        prop_id = info.propiedad_id
        if ContratoAlquiler.objects.filter(propiedad_id=prop_id).exclude(duracion_meses=9).exists():
            # Con historial 24 meses: si está apagada a mano, no forzar.
            # (0241 no las tocaba; no hace falta restaurar.)
            continue
        tiene_dia = (
            Disponibilidad.objects.filter(propiedad_id=prop_id).exists()
            or Precio.objects.filter(propiedad_id=prop_id, precio_por_dia__gt=0).exists()
        )
        if not tiene_dia:
            continue
        info.disponible = True
        info.save(update_fields=['disponible'])

    # Asegurar que las confirmadas como por día queden apagadas.
    AlquilerMeses.objects.filter(
        propiedad_id__in=MANTENER_APAGADAS,
        disponible=True,
    ).update(disponible=False)


def backwards(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('inmobiliaria', '0241_corregir_24_meses_reactivados_por_invierno'),
    ]

    operations = [
        migrations.AddField(
            model_name='alquilermeses',
            name='pausado_por_invierno',
            field=models.BooleanField(
                default=False,
                help_text=(
                    'True si 24 meses se apagó porque invierno estaba reservado/ocupado; '
                    'al liberar invierno se puede reactivar.'
                ),
                verbose_name='Pausado por exclusión de invierno',
            ),
        ),
        migrations.RunPython(forwards, backwards),
    ]
