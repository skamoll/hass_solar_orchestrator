# Control energético unificado

Base v0.6.8, 197 pruebas aprobadas. Desarrollo delegado a Antigravity Hydrogen. Codex revisa el código, reproduce las decisiones y verifica la integración antes de cualquier activación.

## 1. Reproducir la intermitencia

Crear una prueba temporal determinista con lecturas sintéticas representativas. En el incidente el SOC Modbus pasó del 8 % al 0 % durante la carga. El control anterior bajó a 6 A, pasó a FV exclusivo y volvió a arrancar al recuperarse hasta el 5 %. La importación máxima fue 679 W. Comprobar que recuperar unos puntos de batería sin excedente sostenido no reinicia ese ciclo.

## 2. Presupuesto común y batería

Separar el límite para aprovechar potencia de carga de la batería del mínimo de reserva para el VE. Representar el 10 % en la escala configurada, identificar la fuente y evitar conversiones implícitas entre SOC útil y SOC de batería. Si faltan lecturas fiables, impedir incrementos dependientes de ellas. Con reserva baja, permitir solar neta sostenida sin gastar batería. El inversor conserva el control físico del límite de descarga para toda la casa. Documentar la capacidad de lectura y la ausencia de escritura verificada.

## 3. Modulación del Trydan

En modo modulado, respetar el mínimo del cargador, exigir margen sostenido antes de arrancar, bajar al perder margen y evitar ciclos sin energía suficiente. Contabilizar la casa, termo, depuradora y VE una sola vez. Probar límite total de red de 4 kW, apoyo de red explícito, objetivo del BYD, desconexión y falta de telemetría. Las reducciones por seguridad prevalecen sobre los tiempos mínimos.

## 4. Integración y explicación

Mantener compatibilidad con instalaciones existentes, automatizaciones externas y modo manual. Exponer reserva, dato utilizado y motivo de espera en HA. Verificar que la planificación existente y las previsiones de demanda y producción respeten los límites al ejecutar. En sombra, comparar propuestas sin enviar órdenes. Mantener el rechazo de controladores rivales.

## 5. Validación y transición

Ejecutar la suite completa, Ruff y revisión del diff. Documentar cómo comparar decisiones en sombra, transferir la autoridad del VE a un solo controlador, verificar pérdida de datos y volver al estado previo. Ningún cambio en vivo durante el desarrollo. La activación requiere comprobar escala del inversor, reserva física, controles externos y estabilidad durante una sesión real.
