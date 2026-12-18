# Manual de Instalacion - ISP PAY

Este documento explica como dejar la aplicacion lista en un equipo nuevo o en un servidor Windows.

## 1. Requisitos previos

- Python 3.10 o superior.
- PostgreSQL en ejecucion.
- Acceso de red a los routers MikroTik.
- Un usuario de PostgreSQL con permisos para crear esquemas, tablas, vistas, funciones y triggers.
- PowerShell o CMD en Windows.

## 2. Revision del archivo requirements.txt

El archivo [requirements.txt](requirements.txt) contiene solo las dependencias necesarias para esta aplicacion:

- Flask
- Flask-SQLAlchemy
- SQLAlchemy
- librouteros
- requests
- urllib3
- psycopg2-binary

No se necesitan paquetes adicionales para ejecutar las migraciones ni el panel de automatizaciones.

## 3. Crear el entorno virtual

Desde la raiz del proyecto:

```bat
py -3 -m venv .venv
```

Si ya existe `.venv`, puedes omitir este paso.

## 4. Instalar dependencias

Activa el entorno virtual e instala los paquetes:

```bat
.venv\Scripts\activate
pip install --upgrade pip
pip install -r requirements.txt
```

## 5. Configuracion de base de datos

La aplicacion usa PostgreSQL y crea sus objetos dentro del esquema `genius`.

La cadena de conexion por defecto esta definida en el proyecto, pero en instalacion real conviene ajustar `instance/config.py` si necesitas otra base de datos.

Ejemplo de `instance/config.py`:

```python
SECRET_KEY = 'pega_aqui_una_clave_aleatoria_de_al_menos_32_caracteres'
SQLALCHEMY_DATABASE_URI = 'postgresql://usuario:clave@localhost:5432/tu_base'
AUTO_INIT_DB = True
MIKROTIK_READ_ONLY = False  # True en el entorno de pruebas para bloquear escrituras en routers
SESSION_COOKIE_SECURE = True  # usar True cuando el sitio este publicado por HTTPS
```

Puedes generar la clave con `python -c "import secrets; print(secrets.token_urlsafe(48))"`. La aplicacion rechaza claves menores de 32 caracteres.

### Entorno de pruebas con routers de solo lectura

En el entorno de pruebas configura una base de datos PostgreSQL separada y activa el bloqueo de escrituras a RouterOS en `instance/config.py`:

```python
SQLALCHEMY_DATABASE_URI = 'postgresql://usuario:clave@localhost:5432/isp_pay_test'
MIKROTIK_READ_ONLY = True
```

Tambien puedes activar el bloqueo con la variable de entorno `MIKROTIK_READ_ONLY=true`. En este modo se permiten consultas al router, pero se rechazan las operaciones de activacion/desactivacion. Las automatizaciones de vencidos y pagos quedan bloqueadas por completo, tanto desde la web como desde los comandos CLI, para evitar cambios parciales en la base de pruebas.

Como defensa adicional, registra solamente el CHR de laboratorio en la base de pruebas y crea en ese CHR un usuario API sin permisos de escritura:

```routeros
/user group add name=isp-pay-read policy=read,api
/user add name=isp-pay-test group=isp-pay-read password="una-clave-temporal"
```

No reutilices contrasenas de produccion. Las operaciones normales de escritura en PostgreSQL no quedan bloqueadas por `MIKROTIK_READ_ONLY`; por eso las automatizaciones se deshabilitan en su totalidad y la URI debe apuntar a la base de pruebas.

## 6. Crear tablas en el esquema genius

La aplicacion ya incluye el comando para crear la estructura de base de datos y aplicar migraciones.

Ejecuta:

```bat
flask --app flaskr migrate-db
```

Ese comando hace lo siguiente:

- Ejecuta `flaskr/schema.sql`
- Crea el esquema `genius` si no existe
- Crea tablas base como `genius.plans`, `genius.subscription`, `genius.installations`, etc.
- Aplica las migraciones `V*.sql` pendientes
- Registra cada migracion en `genius.schema_migrations`

## 7. Inicio de sesion y usuarios

Configura `SECRET_KEY` con un valor aleatorio y privado en `instance/config.py` o en el entorno antes de iniciar la aplicacion. No uses una clave de desarrollo. Si la aplicacion se publica mediante HTTPS, configura tambien `SESSION_COOKIE_SECURE = True`.

Los instaladores `bootstrap_install.bat` y `full_install_isp_pay` generan y guardan una clave aleatoria cuando no se proporciona una. Si ya existe una configuracion con una clave corta, reemplazala por una de al menos 32 caracteres antes de iniciar la aplicacion.

Despues de aplicar las migraciones, abre la aplicacion: si no hay cuentas, se mostrara el formulario de registro para crear el primer administrador. Esa ruta se bloquea en cuanto la primera cuenta queda guardada. Como alternativa, puedes crear el administrador desde una consola:

```bat
flask --app flaskr create-admin
```

El comando solicita usuario, nombre y contrasena de forma interactiva; no hay credenciales iniciales predeterminadas. Las contrasenas nuevas deben tener al menos 4 caracteres. Inicia sesion en ISP PAY y administra las cuentas desde **Configuracion > Usuarios**. Solo los administradores pueden crear, actualizar, bloquear, activar o eliminar usuarios. No se permite bloquear, eliminar o degradar al ultimo administrador activo.

## 8. Automatizaciones

La aplicacion ya trae dos procesos de automatizacion:

```bat
flask --app flaskr check-overdue-subscriptions
flask --app flaskr check-paid-subscriptions
```

Uso recomendado:

- `check-overdue-subscriptions`: suspende suscripciones vencidas y crea la cuenta por cobrar.
- `check-paid-subscriptions`: reactiva la suscripcion cuando la cuenta por cobrar vinculada queda totalmente pagada.

## 9. Opcion automatica con un solo comando

Si prefieres automatizar la instalacion, usa el script:

- [bootstrap_install.bat](bootstrap_install.bat)

Ese script instala dependencias, aplica migraciones y deja la base lista.

## 10. Opcion totalmente automatizada con configuracion incluida

Si quieres que el instalador tambien cree `instance/config.py`, usa preferentemente:

- [full_install_isp_pay.ps1](full_install_isp_pay.ps1)

Como alternativa, tambien existe:

- [full_install_isp_pay.bat](full_install_isp_pay.bat)

Este script:

- crea `.venv` si no existe
- instala dependencias
- genera `instance/config.py` con los datos de conexion
- aplica migraciones y crea las tablas del esquema `genius`
- ejecuta las automatizaciones para validar la instalacion

Puedes definir antes de ejecutarlo estas variables de entorno:

- `SECRET_KEY`
- `DB_HOST`
- `DB_PORT`
- `DB_NAME`
- `DB_USER`
- `DB_PASSWORD`
- `AUTO_INIT_DB` (usa `true`, `false`, `1`, `0`, `yes` o `no`; el instalador lo convierte a `True`/`False` para Python)

Ejemplo de ejecucion en PowerShell:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\full_install_isp_pay.ps1
```

## 11. Verificacion final

Despues de instalar, valida que las tablas y vistas existan:

```sql
SELECT to_regclass('genius.subscription');
SELECT to_regclass('genius.subscription_receivable_link');
SELECT to_regclass('genius.subscription_reactivation_queue');
SELECT to_regclass('genius.automation_event_log');
SELECT to_regclass('genius.v_subscription_receivable_audit');
SELECT to_regclass('genius.app_users');
```

Tambien puedes probar el panel web y el menu de automatizaciones.

## 12. Despliegue en produccion

Para produccion, ejecuta los comandos desde una consola con acceso al entorno virtual y programa las tareas del sistema operativo para llamar:

- `check-overdue-subscriptions`
- `check-paid-subscriptions`

