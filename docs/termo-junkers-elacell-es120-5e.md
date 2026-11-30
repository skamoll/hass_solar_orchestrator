# Termo Junkers Elacell Excellence ES 120-5E — estudio y algoritmo

Datos: 31-oct → 30-nov-2026 de Home Assistant (recorder, 30 días). 39 ciclos de calentamiento,
673 consumos de agua (7.437 L). Medidores: magnetotérmico CE-05 P10 y enchufe Tasmota (coinciden).

## 1. Ficha vs. realidad

| Parámetro | Ficha (distribuidor) | **Medido en casa** |
|---|---|---|
| Capacidad | 120 L | **≈ 80–90 L efectivos** (estratificación + posición del sensor) |
| Potencia | 2 kW | **1,07 kW** constante (1.050–1.100 W, ambos medidores) |
| Clase ErP | C / perfil L | — |
| Corte del termostato | regulable | **48,4 °C ± 0,2** en el sensor (10 de 10 cortes) |
| Velocidad de calentamiento | — | **10,4 °C/h** sin consumo → **5,8 min por °C** |
| Energía por °C | 0,14 kWh/°C teórico (120 L) | **0,104 kWh/°C** |
| Pérdida en reposo (UA) | — | **2,56 W/K** · τ = 41 h |
| Pérdida a 45 °C (amb. 23 °C) | — | **56 W · 0,54 °C/h · 1,3 kWh/día** |
| Temperatura ambiente real | — | ≈ 23 °C (el sensor del magnetotérmico marca ~29 °C: se autocalienta, no sirve) |
| Agua de red (estimada) | — | ≈ 15–17 °C |

> La ficha de 2 kW no coincide con lo medido. El algoritmo usa siempre los valores **aprendidos**.

## 2. Cómo se usa hoy

- **Calentamiento del mes: 91 kWh.** Pérdidas en reposo: ≈ 17 kWh (19 %).
- **Reparto horario:**
  - 03–05 h (automatización de las 03:01, hasta 40,5 °C): **29 kWh** (P3).
  - 10–16 h (sol): **12 kWh** (solo un 13 %).
  - 17–23 h: **49 kWh (54 %)**, casi todo en **P1** (18–22 h) y tras la puesta de sol.
- **Consumo de agua:** mediana de 211 L/día (máximo 506). Picos a las 07 h (1.243 L/mes) y a las 19–20 h.
  65 consumos de tipo ducha (≥ 25 L): mediana de 37 L, que bajan el sensor ~8,8 °C.
- **Disponibilidad:** a las 07:00 la mediana es de 39,5 °C (solo 2 días por debajo de 38 °C). **A las 20:00 la
  mediana es de 30,4 °C, con 21 de 30 días por debajo de 38 °C.** Por eso se calienta caro por la tarde.

## 3. Hallazgos accionables

1. **`heater_start_export_w = 2000` en tu configuración**, pero el termo consume 1.070 W. El orquestador
   espera a tener 2 kW de excedente para arrancarlo, así que pierde casi todo el sol de noviembre.
   → Bajarlo a **~1.150 W** (que ya es el valor por defecto del código).
2. **La consigna del orquestador (45 °C) está por debajo del corte físico (48,4 °C).** No hace daño, pero
   desaprovecha 3,4 °C (≈ 0,35 kWh) de «batería térmica» gratuita cuando hay sol.
3. **Calentar en la ventana solar sirve para la tarde y para la mañana siguiente.** A 48,4 °C a las 16 h quedan
   ~45,5 °C a las 20 h, y si no hay consumo, ~42,9 °C a las 07 h.
   Eso evitaría gran parte de los 49 kWh en P1 y parte de los 29 kWh nocturnos.
4. **Entidad de caudal mal enlazada:** el valor por defecto del código es
   `sensor.galeria_galeria_sensor_termo_galeria_caudal_instantaneo` (no existe). El real es
   `sensor.galeria_sensor_agua_termo_galeria_caudal_instantaneo`.

## 4. Modelo térmico

Un nodo con mezcla perfecta, adecuado para un horizonte horario:

```
C · dT/dt = P_res·u(t) − UA·(T − T_amb) − ṁ_agua·c·(T − T_red)

C       = 0,104 kWh/K        (aprendido: kWh de calentamiento limpio / ΔT)
P_res   = 1,07 kW            (mediana de la potencia medida con u=1)
UA      = 2,56 W/K           (ajuste exponencial en reposo: ln(T−Ta) vs t)
T_amb   = 23 °C              (aprendido: temperatura de reposo a largo plazo)
T_red   ≈ 16 °C              (aprendido: V_eff y caída por litro en consumos sin calentamiento)
T_max   = 48,4 °C            (aprendido: mediana de las temperaturas de corte del termostato)
Consumo = 0,104 kWh/K × caída  ⇔  ΔT_consumo ≈ L / V_eff × (T − T_red),  V_eff ≈ 80 L
```

Comprobación: una ducha de 37 L a 40 °C → 37/80 × 24 ≈ 11 °C (medido: mediana de 8,8 °C con el
calentamiento parcial incluido).

**Aprendizaje en línea**, robusto y sin dependencias:
- `P_res`: EWMA de la potencia mientras `u=1` y P > 500 W.
- `C`: por cada ciclo limpio (sin caudal y ΔT > 3 °C), kWh / ΔT, mediana móvil de los últimos 10.
- `UA`: por cada ventana en reposo de ≥ 3 h con T > 34 °C, pendiente de ln(T−T_amb), mediana móvil.
- `T_max`: mediana de las temperaturas de corte cuando la potencia cae a 0 con el interruptor en ON.
- `T_amb`: percentil 10 de la temperatura del agua en reposo (≥ 12 h sin calentar ni consumir).
- Perfil de demanda: litros esperados por hora del día y tipo de día (laborable/fin de semana), EWMA.

## 5. Algoritmo propuesto: «agua caliente garantizada al menor coste»

**Objetivo.** Para cada ventana de uso aprendida (por ejemplo 07:00 y 20:00) garantizar `T ≥ T_ducha` (38–40 °C)
con la energía más barata. El orden de preferencia es: excedente solar > P3 > P2 > P1.

**Cada 5 minutos, igual que el `HourlyPlan` del VE y en modo sombra al principio:**

1. **Simular sin calentar.** Con el modelo y el perfil de demanda se calcula `T(t)` en las próximas 24 h.
2. **Déficit por ventana.** `E_def = C · max(0, T_ducha + margen − T_pred(t_ventana))`.
3. **Asignar energía por horas**, de la más barata a la más cara, siempre antes de cada ventana:
   - Las horas con FV prevista ≥ ~1,15 kW de excedente sobre la carga base cuentan como **gratis**.
     Si sobra sol, se llena hasta `T_max` (batería térmica). Las pérdidas cuestan ~0,6 °C/h y la ganancia es neta.
   - Las horas solares se penalizan si chocan con el VE (prioridad VE > termo): se usa el excedente que
     el plan del VE deja libre.
   - Con red, se carga el mínimo **lo más tarde posible** dentro de la tarifa barata, para que las pérdidas
     sean mínimas (calentar a las 05 h en vez de a las 03 h ahorra ~0,8 °C de pérdidas).
4. **Ejecución.** El motor reactivo actual sigue mandando: ICP, `solar_owned`, overrides, cesión confirmada,
   corte del termostato. El plan solo le dice **cuándo tiene permiso para usar red** y **a qué temperatura
   llegar**.
5. **Medición en sombra.** Igual que el VE: T prevista vs. real a la hora de cada ventana, kWh previstos vs.
   reales, y € frente a la línea base (la automatización de las 03:01 + el calentamiento de la tarde).

**Ahorro esperado** (estimación sobre este mes; hay que validarlo en sombra):
- Pasar de P1 a sol o P3 unos 30–40 kWh/mes. Con la diferencia P1–P3 (~0,10–0,15 €/kWh) son unos **3–6 €/mes**.
  Con sol el ahorro es mayor.
- Recortar unos 0,5 kWh/día de pérdidas al calentar «justo a tiempo».

**Para el usuario:**
- «Agua para ducha a las 07:00 ✅ (42 °C previstos)».
- «Hoy el termo se llenará con sol entre 12 y 15 h».
- «Faltan 6 °C para la ducha de las 20 h: se calentará en P2 a las 18:40 (0,6 kWh, ~0,09 €)».

## Fuentes de la ficha
- [Habitium – Junkers Elacell Excellence ES 120-5E](https://habitium.com/ie/electric-water-heaters/375856-junkers-elacell-excellence-es-120-5e-water-heater.html) (2 kW, 120 L, clase C/L, 1110 × 486 mm)
- [Bosch Home Comfort – ficha Elacell Excellence (familia)](https://www.bosch-homecomfort.com/ocsmedia/optimized/full/o512627v272_JUBO_FICHA_TERMO_ELACELL_EXCELLENCE_4500_210x297_JUNIO_2022_V2.pdf) (modelo hermano; no se usó para valores)
