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
