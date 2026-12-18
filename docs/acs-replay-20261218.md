# Evaluación retrospectiva del agua caliente del 18 de diciembre de 2026

## Datos y límites

Se consultó Home Assistant por el Hub desde el 18 de noviembre incluido hasta el 18 de diciembre excluido, hora de Madrid. Son 30 días y 8640 tramos de cinco minutos. Se usó la última temperatura de cada tramo como temperatura final y la precedente como inicial. Hubo muestras en todos los tramos. Los acumulados se reconstruyeron por diferencias entre últimos valores. En tramos sin cambios registrados se mantuvo el acumulado anterior, una aproximación que puede desplazar consumos entre tramos. Los datos brutos no se publican.

- El contador de agua del termo avanzó 7436,25 L. Mide entrada al depósito. No equivale al agua mezclada en la ducha.
- El acumulado del enchufe retrocedió 2,89 kWh el 1 de diciembre en el tramo de las 12:55. Se sustituyó esa diferencia por la del medidor P10, que no aumentó en ese tramo. P10 se reinició el día 2 a las 09:10. Descartando el salto, los totales fueron 112,51 kWh en el enchufe y 111,76 kWh en P10. Diferencia relativa del 0,67 %.
- Para la vivienda se observaron 410,6 kWh de generación solar, 500,3 kWh de importación y 121,4 kWh de descarga. Los acumulados de la casa tienen resolución limitada y no permiten atribuir al termo toda la descarga simultánea. No se conoce el ahorro real de un escenario alternativo.
- El único precio numérico de importación observado fue 0,184385 €/kWh desde la tarde del 18 de noviembre, con interrupciones. Un cálculo a precio constante es una estimación, no una liquidación.

## Referencia de confort

Aplicando el calendario actual a los 30 días anteriores, la última sonda previa a las 07:00 llegó a 40 °C en 12 de 30 mañanas. El segundo objetivo se cumplió en 12 de 30 ocasiones. Lunes y miércoles se comprobaron 45 °C a las 19:00, martes y jueves 40 °C a las 20:00, viernes a las 15:00 y sábados y domingos a las 14:00. El calendario puede haber cambiado y algunos consumos ya habían comenzado. Es un contraste retrospectivo, no una tasa de fallos de dev6 ni una medición de duchas frías.

## Resultado de la simulación cronológica

Se reservaron siete días iniciales. Del 25 de noviembre al 17 de diciembre se recalibró con los días anteriores, reproduciendo cada jornada desde la primera temperatura medida, con el calendario indicado, 1,03 kW y corte a 48,4 °C. El instante de decisión solo ve el último precio conocido y la exportación de intervalos finalizados. El consumo posterior observado se utiliza para simular la evolución, no para tomar decisiones. No se introdujeron festivos ni vacaciones. Las simulaciones aproximan el planificador sin reproducir todos los vetos y acciones de Home Assistant.

| Estrategia en 23 días | Horarios cumplidos | Energía del termo | Litros con sonda inicial a 40 °C o más |
|---|---:|---:|---:|
| Histórico medido | 19/46 | 89,28 kWh | 30,2 % |
| Plan horario simulado | 44/46 | 62,32 kWh | 32,6 % |
| Reserva de tres horas, anticipo de 30 minutos | 45/46 | 94,76 kWh | 49,0 % |
| Reserva de una hora, anticipo de 30 minutos | 45/46 | 82,06 kWh | 45,1 % |

La última columna emplea el umbral común de 40 °C antes de cada intervalo de cinco minutos. No mide la temperatura de salida de la ducha. El último escenario es exploratorio, elegido tras comparar seis variantes en los mismos datos, y necesita otra muestra de validación. Ahorra 12,70 kWh simulados frente al horizonte de tres horas y pierde 3,9 puntos en ese indicador. Ninguna variante demuestra ahorro económico. En 98 tramos los contadores no permiten asignar la importación al termo de manera coherente. Se descartan costes y atribuciones de batería no identificables.

El 8 de diciembre se registraron 101,88 L entre las 19:00 y las 20:00. El candidato de tres horas falló a las 20:00. La temperatura teórica de inicio de la reserva calculada para ese horario fue de 64,5 °C. El objetivo simulado se limitó a 48,4 °C. En 39 de 46 horarios la reserva conservadora pidió más de lo físicamente admisible, aunque el consumo real a menudo fue menor. No elevar el termostato para compensar el error de previsión.

## Calibración y límites de la predicción

Con los 30 días se estimaron 0,0999 kWh/°C de capacidad y 2,60 W/K de pérdidas, con 23 °C ambientales y entrada a 16 °C supuestos. La aproximación a dos zonas descuenta un volumen en cada intervalo sin conservar el estado de las capas. Una sucesión de pequeños consumos puede quedar infravalorada. En los nueve días finales reservados para comparar modelos el error absoluto medio a una hora fue 1,12 °C frente a 1,47 °C con un nodo. En la evaluación móvil de 23 días fue 1,13 °C. Estos errores usan litros y energía observados y no miden el acierto de la previsión de hábitos.

Con el modelo de referencia fijo de un nodo (80 L efectivos, 0,104 kWh/°C, 2,56 W/K), el candidato de tres horas bajó a 39/46 horarios y subió a 119,40 kWh. Esta sensibilidad impide dar por válida una mejora de confort en la vivienda.

En 23 mañanas de 06:00 a 09:00, la previsión realizada a las 06:00 tuvo un error absoluto medio de 32,55 L. La reserva conservadora cubrió el volumen agregado en 20 de 23. El 17 de diciembre se previeron 65,4 L y se reservaron teóricamente 108,1 L frente a 87,9 L medidos. Cubrir volumen no garantiza temperatura.

## Decisión

Mantener la gestión predictiva en observación. El 97,83 % simulado queda por debajo del 98 % propuesto. Comprobar con nuevos días el horizonte de una hora, la temperatura al inicio y durante extracciones sucesivas, la cobertura de ciclos completos y los cambios de propiedad del relé. No hay evidencia suficiente para ceder el interruptor a la nueva estrategia.

## dev8 · Referencia histórica y evaluación de días nuevos

En un entorno de análisis con las filas del contrato de acs_history, build_prior(rows, entry_id) genera un perfil JSON sin lecturas ni horarios individuales. El perfil es opcional, local y específico de la entrada de Home Assistant. Guardar únicamente el resultado validado en `/config/acs_prior_<entry_id>.json` con permisos restringidos y reiniciar la integración. Conservar una copia del perfil anterior si existe. Para retirarlo, mover el archivo fuera de esa ruta y volver a cargar la integración. El perfil se valida al cargar y durante la ejecución. El plazo de vigencia es de 35 días desde el último día incluido. No hay renovación automática.

Solo se transfieren capacidad y pérdidas cuando el equipo carece de calibración propia válida. Se mantiene la confianza baja. No se transfieren el modelo de dos zonas, sus litros efectivos, el umbral del termostato ni órdenes. El perfil de 30 días hasta el 17 de diciembre produjo 0,09988 kWh/°C y 2,5961 W/K con 104 y 117 muestras de ajuste respectivamente. La validación del modelo de un nodo sobre 216 intervalos de una hora obtuvo 1,4655 °C de error absoluto medio.

Para comparar estrategias, replay admite window_h de 1 o 3. evaluate_holdout separa el día nuevo, puntúa horas completas y distingue objetivos transcurridos y pendientes. La primera evaluación del 18 de diciembre, de 00:00 a 03:00, no contenía ninguna ventana de confort. Los resultados de la madrugada no validan por sí mismos las duchas. La simulación de una hora anticipa 58,9 L entre las 06:30 y las 08:00, con necesidad teórica de 50,8 °C y límite simulado de 48,4 °C. Mantener el control predictivo en observación.
