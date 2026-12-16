# Operación y transición del control energético unificado

Este documento recoge las garantías de lectura/escritura, la comparación en sombra y el procedimiento seguro de activación y reversión para el control unificado (fases 1 a 5 de [control-unificado.md](control-unificado.md)).

## 1. Capacidad de lectura y ausencia de escritura verificada en inversor/BMS

- **Qué lee el orquestador:**
  - Potencia FV, consumo de casa, potencia de red y potencia/SoC de batería desde las entidades configuradas en la integración (`sungrow_modbus_*` y respaldo en nube opcional `cloud_*`).
  - Identifica explícitamente la fuente (`battery_soc_source`: `modbus`, `cloud_fallback`, `unavailable`, `stale`, `none`), la entidad leída (`battery_soc_entity`) y la escala configurada (`battery_soc_scale`: `configured`, `usable` o `battery`).
- **Separación de reservas sin conversiones implícitas:**
  - `house_soc_floor` (por defecto **20 %**): mínimo de batería para aprovechar su potencia de carga como excedente común.
  - `ev_battery_soc_floor` (por defecto **10 %**): mínimo de reserva de batería para el VE en la **misma escala configurada** en la entidad de SoC. Nunca se realizan conversiones implícitas entre SOC útil y SOC de batería.
  - Con reserva baja (`<= ev_battery_soc_floor`), se bloquean el apoyo de red y los desvíos de carga de batería, y cualquier descarga de batería (inmediata por encima del umbral de descarga o sostenida por debajo) fuerza el paso a `FV Exclusivo` sin esperar el tiempo mínimo de marcha; solo se permite carga solar neta sostenida sin descarga de batería.
  - **Pausa real de sesión del VE (`ev_pause_switch_entity`, opcional, `on` = pausado):** en V2C Trydan el Modo 3 (`FV Exclusivo`) no detiene la carga por sí solo. Cuando se configura un interruptor opcional de pausa de sesión (p. ej. `switch.trydan_pausar_sesion`, sin entidad fija en código), al llegar a `<= ev_battery_soc_floor` en `auto_solar` o `auto_ev_modulated` se activa la pausa real si el VE sigue cargando y la batería descarga de forma sostenida o importante (incluso en `FV Exclusivo`), o si ya está en mínimo modulado y hay déficit; nunca se apaga con solar suficiente estable.
  - **Reanudación y confirmación por lectura:** solo se reanudan (`turn_off`) pausas propias (`ev_pause_owned`) tras cumplir `ev_min_stop_seconds` (180 s), lecturas locales/batería/VE frescas, cero descarga de batería y margen solar neto estable (`step_up_hold_seconds`), respetando límites ICP. Nunca levanta pausas manuales ni pausas de otra sesión: al desconectar el coche (en cualquier modo) o tras un cambio manual del interruptor de pausa, el motor olvida toda propiedad, confirmación y temporizadores previos; mientras el mismo vehículo siga conectado y pausado, conserva la propiedad ante cambios de modo o modo sombra (donde los efectos quedan aislados en simulación). Confirma parada y reanudación por lectura y emite alerta si el VE no se detiene (`ev_pause_not_stopped`), si no reanuda (`ev_resume_failed`) o si falta actuador (`ev_pause_actuator_missing`).
  - Si faltan lecturas fiables (valor `unavailable`/`unknown` o marca temporal superior a `stale_timeout_seconds`), se bloquean los incrementos dependientes de esas lecturas (`battery_telemetry_unreliable` / `ev_telemetry_stale`).
- **Ausencia de escritura verificada:**
  - El inversor conserva siempre el control físico del límite de descarga para toda la casa.
  - El motor puro (`engine.py`) únicamente emite acciones sobre cinco objetivos: `ev_mode`, `ev_min_amps`, `ev_pause`, `heater` y `pool`.
  - El coordinador (`coordinator.py`) aplica además la lista de bloqueo inmutable `FORBIDDEN_ENTITY_PATTERNS` (`SecurityDenylistViolation`), que impide cualquier llamada de servicio sobre entidades de inversor, BMS, BYD, cuadro general o ICP.

## 2. Comparación de decisiones en modo sombra (sin enviar órdenes)

1. Para simular la modulación sin enviar órdenes al Trydan, comprueba primero que el VE esté en `observing` y selecciona `auto_ev_modulated`.
   - Si el termo o la depuradora siguen en `active`, pueden recibir órdenes. Para una simulación sin ninguna escritura de carga, deja las tres cargas en `observing` antes de seleccionar el modo modulado.
   - El modo global `observing` simula la política solar autónoma. Para comparar amperios de la política modulada usa la simulación por carga indicada arriba.
2. En Home Assistant localiza las entidades por nombre dentro de la integración. Los identificadores dependen del idioma y del registro local.
   - En el resumen de decisión (`sensor.solar_excess_orchestrator_resumen_de_decision` en la instalación revisada) comprueba la reserva, fuente, escala y valor usados.
   - Revisa el motivo de espera del VE y compara las propuestas de `shadow_comparison` con los datos del Trydan. Verifica que las acciones reales no incluyen objetivos del VE.
   - Panel lateral (`Solar Orchestrator`): cabecera, tarjeta del VE (`Estado:` y `Sombra vs vivo:`) y Caja Negra filtrada por equipo `VE / BYD`.

## 3. Transferencia de autoridad del VE a un solo controlador

El orquestador rechaza activar el control del VE si detecta automatizaciones rivales habilitadas:

1. Abre **Configuración → Integración con Home Assistant** y revisa la detección de conflictos (`detect_conflicts("ev")`), que cubre `ev_mode_entity`, `ev_current_entity`, `ev_min_current_entity`, `ev_pause_switch_entity` y el servicio `ev_mode_service` (p. ej. `rest_command.trydan_modo_fv`).
2. Antes de cambiar `ev` a `active`, guarda el estado previo y revisa tanto el control continuo como el retorno a solo sol al apagar HA. Desactiva los dos si escriben en el Trydan, verifica el relevo de la función de apagado y comprueba que no haya otros servicios actuando sobre el cargador. Si persisten conflictos, mantén el VE en observación.
3. Si una automatización rival se reactiva posteriormente mientras `ev` está en `active`, `detect_all_conflicts()` degrada automáticamente `ev` a `observing` y registra un evento `conflict` en la Caja Negra.

## 4. Verificación ante pérdida de datos y telemetría

- **Pérdida de telemetría local Modbus (`grid` o `solar` > `stale_timeout_seconds`):** el sistema entra en `DEGRADED` (y `SAFE_HOLD` tras `safe_hold_seconds`), congela arranques/subidas y envía al Trydan a Modo 3 (`FV Exclusivo`) con `ev_min_amps`.
- **Pérdida de telemetría de batería:** bloquea el desvío de potencia de carga de batería y los arranques/subidas del VE (`ev_wait_reason = battery_telemetry_unreliable`).
- **Pérdida de telemetría del VE:** congela subidas y reduce a `ev_min_amps` tras `ev_stale_hold_seconds` (o de inmediato si hay importación de red / sobrecarga ICP).

## 5. Vuelta al estado previo (reversión)

Si necesitas devolver el control inmediatamente durante o después de una sesión:

1. Pulsa **Manual total (1h)** en el panel o llama a `hass_solar_orchestrator.set_mode` con `mode: manual_total` (purga la cola de acciones pendientes y expira a `observing`), o cambia la carga `ev` a `observing` mediante `set_load_mode`.
2. Comprueba que el Trydan queda en Modo 3 (`FV Exclusivo`) o el modo manual deseado y `ev_min_amps` en `6 A`.
3. Deja el VE en observación y restaura el estado anterior de ambas automatizaciones. Verifica que solo el controlador previo emite órdenes y que las lecturas coinciden con la respuesta del cargador.

## 6. Lista de comprobación previa a cualquier activación en vivo

- [ ] Comprobar en el inversor real qué escala reporta la entidad `battery_soc_entity` (`usable` o `battery`) y configurarla explícitamente en `battery_soc_scale`.
- [ ] Confirmar la reserva física de descarga configurada directamente en el inversor para la casa.
- [ ] Verificar potencia contratada (`contracted_power_w`, p. ej. 4000 W) y margen ICP (`icp_margin_w`).
- [ ] Confirmar en sombra que `detect_conflicts("ev")` está limpio y que las propuestas en `shadow_comparison` coinciden con lo esperado.
- [ ] Activar `ev` en `active` supervisando una sesión real completa (arranque sostenido, modulación, nube/bajada de margen y parada sin ciclos).

## 7. Protección Sungrow SH6.0RS opt-in (Min SoC 15 % y emergencia / carga de red)

Por defecto está **desactivada** (`sungrow_protection_enabled: false`). Solo debe activarse en la instalación verificada **Sungrow SH6.0RS** con el hub Modbus de Home Assistant `sungrow_sh6rs` (esclavo `1`).

### Alcance y garantías de escritura
- **Única escritura permitida:** `modbus.write_register` con `hub: sungrow_sh6rs`, `slave: 1`, `address: 13058`, `value: 150` (`15.0 %`).
- Solo se ejecuta si `sensor.sungrow_modbus_battery_min_soc` está por debajo de `15 %`, confirmado en **3 muestras distintas** (`last_reported` fresco `<= 180 s`, rango válido `0..100 %` y `max_soc >= 15 %`), en modo activo (nunca en `observing`, `manual_total`, `degraded` ni `boot_grace`).
- **Jamás** reduce `Min SoC` si es `>= 15 %` ni fuerza carga de batería.
- **Lectura posterior y anti-bucle:** espera verificación posterior en `last_reported` (`<= 150 s`), aplica enfriamiento (`300 s`), límite de `3` intentos en ventana de `24 h` y bloqueo tras `3` fallos consecutivos persistidos incluso tras reiniciar HA.
- **Separación de escalas:** `sensor.sungrow_modbus_battery_level` es el SoC útil local; `sensor.battery1_soc_de_bateria` es el SoC físico en nube (con retraso) y **nunca se mezcla** en cálculos de excedente; solo genera alerta persistente cuando baja de `12 %`.

### Activación y desactivación persistente (solo administrador)
No edites `.storage` manualmente. Usa el servicio de administrador de Home Assistant (`Developer Tools → Services`):

```yaml
service: hass_solar_orchestrator.set_sungrow_protection
data:
  enabled: true
```

Para desactivar y limpiar alertas activas:

```yaml
service: hass_solar_orchestrator.set_sungrow_protection
data:
  enabled: false
```

### Coordinación durante emergencia (`system_state = 16385`) o carga de red significativa (`>= 500 W`)
- No contabiliza la carga de batería como excedente utilizable e inhibe cualquier arranque o subida.
- Reduce cargas controlables preventivamente para proteger el margen ICP (p. ej. `3500 W` de `4000 W`): pausa real de sesión VE (`ev_pause`) y deslastre de cargas auxiliares **gestionadas** (`termo`, `depuradora`) con rearme seguro (`180 s` tras desaparecer la emergencia/carga de red), sin intervenir jamás sobre cargas manuales, en cuarentena, con override externo o marcadas como protegidas.
- Si tras deslastrar las cargas gestionadas el consumo restante sigue superando el límite ICP, emite alerta crítica y notificación persistente (`battery_grid_charge_shed_insufficient`).
