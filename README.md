# isp-pay

Ver manual de instalacion: [MANUAL_INSTALACION.md](MANUAL_INSTALACION.md)

Comando automatizado de instalacion: [bootstrap_install.bat](bootstrap_install.bat)

## Pagos de servicios

La opción **Pago de Servicios** muestra las cuentas por cobrar pendientes de Internet
por defecto. Permite buscar por cliente/documento, consultar todos los servicios o
cambiar el estado de pago. Cada recibo se aplica a una sola cuenta; se permiten
abonos parciales y combinar medios de pago. El saldo se valida y actualiza mediante
las funciones contables existentes de PostgreSQL. Los recibos usan el código contable
de usuario y estación `00`, que es el valor estándar de automatización mientras no
exista un mapeo entre las cuentas de ISP PAY y los usuarios contables. El usuario
selecciona la moneda del recibo; las tasas de venta vigentes de `public.coin` se usan
para calcular el monto equivalente aplicado a la cuenta por cobrar.
