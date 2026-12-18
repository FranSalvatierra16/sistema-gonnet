"""
Cancelar liquidaciones #1852 y #1853 (Santa Fe 2179 / Marmillon):
solo tenían Comisión Gestión Cobranzas proporcional (−$36.000) sin alquiler
a favor, y aparecían duplicadas en «Liquidaciones pendientes».
También limpia los gastos de arrastre generados por esas liquidaciones.
"""
from django.db import migrations
from django.db.models import Q


LIQ_IDS = (1852, 1853)


def forwards(apps, schema_editor):
    LiquidacionPropietario = apps.get_model('inmobiliaria', 'LiquidacionPropietario')
    GastoPropietario = apps.get_model('inmobiliaria', 'GastoPropietario')

    for lid in LIQ_IDS:
        marker = f'liquidacion_pendiente_origen:{lid}'
        GastoPropietario.objects.filter(
            liquidacion__isnull=True,
            observaciones__contains=marker,
        ).delete()
        # Por si quedaron gastos con la descripción pero sin marker.
        GastoPropietario.objects.filter(
            liquidacion__isnull=True,
        ).filter(
            Q(descripcion__icontains=f'Liquidación Nº {lid}')
            | Q(descripcion__icontains=f'Liquidación N° {lid}')
            | Q(descripcion__icontains=f'Liquidacion N {lid}')
        ).filter(
            descripcion__icontains='saldo en contra',
        ).delete()

    LiquidacionPropietario.objects.filter(id__in=LIQ_IDS).exclude(
        estado='cancelada',
    ).update(estado='cancelada')


def backwards(apps, schema_editor):
    # No reabrir: eran liquidaciones erróneas / duplicadas.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('inmobiliaria', '0244_desactivar_24_meses_por_dia_solapados'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
