from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):

    dependencies = [
        ('inmobiliaria', '0239_contratoalquiler_fecha_salida'),
    ]

    operations = [
        migrations.CreateModel(
            name='ObservacionCobroPago',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('monto', models.DecimalField(decimal_places=2, max_digits=14)),
                ('fecha', models.DateTimeField(default=django.utils.timezone.now, help_text='Fecha del cobro (normalmente la del movimiento de caja).')),
                ('cuota', models.ForeignKey(blank=True, help_text='Cuota/mes en la que se cobró este impuesto o gasto.', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='obs_cobro_pagos', to='inmobiliaria.cuotamensual')),
                ('movimiento', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='observaciones_cobro_pagos', to='inmobiliaria.movimientocaja')),
                ('observacion', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='pagos', to='inmobiliaria.observacioncobroinquilino')),
            ],
            options={
                'verbose_name': 'Pago de observación cobro',
                'verbose_name_plural': 'Pagos de observaciones cobro',
                'ordering': ['fecha', 'id'],
            },
        ),
    ]
