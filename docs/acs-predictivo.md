# Plan de desarrollo del agua caliente sanitaria

Rama `feature/acs-predictivo` desde `a5aa93d`. Hydrogen implementa en ramas o archivos independientes. Codex integra y audita cada entrega con Ruff, pytest, revisión de cambios y reproducción de casos. Las fases posteriores dependen de la validación de las precedentes.

## 1. Calibración y saneamiento — Hydrogen térmico

El 17 de diciembre de 2026 la instalación guardaba tres muestras de capacidad de 0,01175, 0,00848 y 0,01106 kWh/°C. La mediana quedó limitada a 0,020 frente a 0,104 del [estudio](termo-junkers-elacell-es120-5e.md). La potencia caduca en 30 s y el enchufe puede tardar 300 s en informar. HeaterLearner avanza el reloj incluso cuando falta potencia, conserva el ciclo y divide la energía parcial por el salto térmico completo.

Reproducción con observe cada 10 s durante 4000 s desde t=0. Temperatura 30 + min(t,3600)/360 °C, potencia 1040 W hasta t=3600, luego cero, relé activo y sin caudal. Con potencia continua resulta 0,10371. Entregando None cuando t % 300 >= 30 resulta 0,01011 y el modelo cae a 0,020.

- Medir cobertura del ciclo. Invalidar ciclos incompletos, reinicios, caudal desconocido y picos posteriores contaminados. Evaluar contador de energía o telemetría dedicada con unidades verificadas. Mantener intacta la caducidad de seguridad.
- Sanear al cargar los históricos incompatibles de forma idempotente, conservar calibraciones válidas de otros equipos y registrar el motivo del descarte. Volver a parámetros configurados o predeterminados con confianza baja. Evitar confundir un apagado externo con el corte del termostato.
- Verificar los dos casos anteriores y el almacenamiento heredado. Ninguna muestra parcial debe reducir la capacidad aprendida.

## 2. Consumos — Hydrogen demanda

En acs_demand.py detectar episodios por caudal y duración reales. Separar pequeñas extracciones de duchas probables. No asumir caudal sostenido durante huecos. Contrastar litros con contador acumulado si existe. Aprender sobre 30 días locales completos incluyendo días sin consumo, con festivos configurables y cambios de hora. Guardar resúmenes acotados, sin exportar datos. Ante cobertura insuficiente conservar el plan previo.

Caso de control del 17 de diciembre, hora de Madrid. Separar los consumos de 06:46–06:53 y 07:20–07:31, aun con pausas breves. El segundo coincide con 1025–1037 W. La sonda volvió a 40 °C a las 08:45. No interpretar la caída como avería.

## 3. Reserva y planificación — Hydrogen planificación

Reutilizar HeaterModel y build_heater_plan. Estimar litros mezclados a temperatura configurable con incertidumbre, sin confundirlos con litros de entrada. Simular extracciones en pasos de 15 minutos, sin sumarlas de nuevo al perfil horario. Anticipar la primera ducha y comprobar las sucesivas, indicando déficit si el corte físico impide cubrirlas. Recalcular tras consumo, cambio térmico significativo o dato recuperado. Conservar precios, previsión FV, ventanas manuales y límites de potencia, batería, EV y depuradora. El motor actual sigue siendo el único emisor de órdenes.

## 4. Integración y evaluación — Hydrogen integración

Exponer en el panel reserva, próxima demanda, cobertura, riesgo, próximo arranque y motivo. Probar primero en observación sin alterar órdenes ni relés. Comparar contra dev5 en reproducción cronológica con entrenamiento solo anterior a cada día. Registrar días útiles, error de temperatura y litros, ventanas incumplidas, kWh de red, coste y violaciones de límites. Marcar datos ausentes y evitar usar producción futura como previsión. No presentar una estimación como garantía.

Validar también reinicio, sensores obsoletos, noche, batería en reserva, ducha durante carga del coche y bloqueo manual. Exigir cero órdenes extra en observación y cero infracciones de límites. Para activar, demostrar mejora de confort sin regresión de seguridad con datos representativos, auditar consumo y coste, respaldar, validar HA y comprobar retorno al plan anterior al deshabilitar. Documentar resultados y reversión en el vault.

## Cobertura histórica comprobada el 17 de diciembre

Consultas de solo lectura por Hub, agregadas por día local desde el 17 de noviembre incluido hasta el 17 de diciembre excluido. El caudal y la temperatura presentan registros en 30 de 30 días. La potencia del enchufe y la del circuito P10 presentan cambios en 28 de 30, sin tramos el 20 de noviembre ni el 10 de diciembre. La ausencia de cambios no prueba que falten datos ni que el consumo sea cero. Recuperar el estado inicial y comprobar disponibilidad y continuidad antes de aceptar cada ciclo. Integrar caudal por tiempo, nunca multiplicar la media de cambios por la duración del día. Estos recuentos no equivalen a una simulación retrospectiva.

## Caso independiente para la revisión térmica

17 de diciembre de 2026 de 08:00 a 09:00 en Madrid. En el historial del Hub la sonda pasó de 29,53 a 43,03 °C (última lectura 08:59:48), con caudal máximo registrado de 0,178 L/min. El enchufe indicó 1024–1038 W y P10 registró 1041–1063 W. Integrar por intervalos el último valor del enchufe arroja aproximadamente 1,031 kWh. La capacidad aparente de ese tramo es 0,076 kWh/°C. El valor almacenado de 0,020 habría anticipado el salto en unos 16 minutos sin pérdidas, frente a los 60 observados.

Es una comprobación de orden de magnitud. La estratificación, la posición de la sonda y los intervalos sin cambios impiden usar este tramo como calibración definitiva. No prolongar lecturas caducadas para control en vivo. Verificar por separado la marca de último informe y de último cambio.

El detector de la rama se probó con 1098 registros de consultas consecutivas entre 06:40 y 07:40. Estimó 28,2 y 46,0 L en los dos consumos principales y 2,3 y 1,6 L en los menores. Son volúmenes del caudalímetro, pendientes de contrastar con un contador acumulado. Las pruebas del predictor siguen siendo sintéticas.

## Comprobación del contador y prueba retrospectiva parcial

Para el 17 de diciembre, la diferencia del contador acumulado entre las 06:44 y las 06:54 fue de unos 28,4 L. Entre las 07:10 y las 07:32 fue de unos 46,2 L al arrastrar la última lectura del tramo anterior. El detector por caudal dio 28,2 y 46,0 L. Ambos sensores pueden compartir el mismo caudalímetro.

Se ensayó predict_draws desde el 17 de noviembre hasta el 17 de diciembre para las mañanas de 06:00 a 09:00 de Madrid. Se aproximaron episodios con diferencias del contador por tramos de dos minutos, uniendo pausas de hasta dos minutos y reteniendo episodios de al menos 10 L. Para cada día se usaron solo mañanas anteriores, sin calendario festivo. Tras siete días iniciales, en 18 mañanas de lunes a viernes, el error absoluto medio de volumen fue de 21,8 L. El 17 se anticiparon unos 44 L a las 07:18 y se observaron unos 74 L en dos episodios. El primero quedó fuera de la previsión.

Esta prueba aproxima el histórico con agregados parciales, sin comprobar cobertura intradía ni representar consumos menores. No valida el control. Hasta comparar con días completos, conservar horarios manuales, presentar incertidumbre y evitar inferir demanda nula cuando no hay patrones. Evaluar por separado anticipación del primer consumo y volumen total, incluyendo días atípicos.

## Auditoría de Opus del 17 de diciembre — borrador sin desplegar

La restauración de una copia de los datos reales descarta las tres muestras inválidas y conserva 0,104 kWh/°C con estado sin calibrar tras una segunda lectura. El ensayo continuo da 0,10371 y el de cobertura parcial rechaza el ciclo. Los ciclos con caudal desconocido o 6 L/min tampoco aportan muestras.

Antes de integrar quedan estas correcciones y pruebas de regresión.

- Validar el cociente antes de insertar cada muestra, además de sanear al restaurar. Con 1040 W durante 400 s, subida lineal de 30 a 40 °C, caudal cero y muestreo cada 10 s seguido de reposo se admite 0,01127 y vuelve a fijarse 0,020. Rechazarlo y conservar el modelo anterior. Añadir tests de migración, huecos y ciclos parciales en test_acs_calibration.py.
- Sin patrones, marcar riesgo desconocido y evitar presentar viabilidad afirmativa por lista vacía. Revisar la confianza cuando la calibración es insuficiente.
- La suite dio 374 pruebas correctas y dos fallidas. El simulador del 25 de octubre omite la hora repetida al avanzar en hora local. Repitiendo en UTC se obtuvieron 90 000 s de cobertura. Añadir también marzo. Tras el primer consumo simulado quedaban 39,7 °C, por encima de 38 °C, por lo que la recuperación al objetivo es cero. La preparación para el siguiente consumo exige 39 minutos. Verificar ambas magnitudes por separado.
- Ruff señala cuatro líneas largas en test_acs_observer.py. Repetir auditoría completa tras corregirlas. No desplegar este borrador.

## Revisión con Claude Code y Opus 5.5 — 0.6.9.dev6

La revisión posterior al borrador rechaza cocientes fuera de rango antes de aprender y anota el motivo en last_cycle. Los tests cubren también la migración repetida y la conservación de calibraciones válidas. La corrección del aprendizaje sí afecta al planificador existente.

La demanda aprendida y la reserva se muestran en observación. No emiten órdenes. Sin patrones se declara el riesgo desconocido y la viabilidad queda sin determinar. Con calibración incompleta se limita la confianza. Los minutos para volver a la temperatura objetivo se distinguen de los necesarios para preparar el consumo siguiente. Los tests de cambio de hora avanzan en UTC para cubrir las 23 y 25 horas reales.

Se repitió la mañana del día 17 con la cadencia de 10 s del coordinador. Los dos episodios principales se estimaron en 28,17 y 45,58 L. Sigue pendiente medir cobertura y rendimiento con días completos antes de usar los patrones para cambiar horarios.
