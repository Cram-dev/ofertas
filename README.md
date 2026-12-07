# Monitor de ofertas — xxxxxx.com

Revisa `https://xxxxxx.com/` cada 60 segundos **sólo entre el 7 y el 31 de diciembre**. Detecta tarjetas que contengan `NAVIDAD` (sin importar mayúsculas) y/o algún precio exacto de `$1` (precio normal o contado).

## Instalación

```bash
cd C:\Cram\Ganar
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python -m playwright install chromium
```

## Configuración

Editá `.env`:

- `STORE_URL`: sitio a revisar (por defecto `https://xxxxxx.com/`). Si la home no muestra tarjetas de producto, podés poner `https://xxxxxx.com/productos`.
- Si completás **las dos** variables `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`, las alertas se envían también a Telegram; si alguna falta, sólo se muestran en consola.

En GitHub Actions no se sube `.env`: `STORE_URL` usa el valor por defecto. Para cambiarlo ahí, agregá un secret `STORE_URL` y pásalo al step *Revisar ofertas*.

## Ejecución

```bash
python monitor.py
```

Para probar hoy mismo aunque estemos fuera del 7–31 de diciembre:

```bash
python monitor.py --force
```

Para verificar las credenciales de Telegram antes de dejarlo corriendo:

```bash
python monitor.py --test-telegram
```

Envía un mensaje de prueba y sale sin iniciar el monitoreo. Si falta alguna credencial en `.env`, avisa y termina con código de error.

## Modo de ejecución única (GitHub Actions)

`--once` hace una sola revisión y termina. Si definís `MONITOR_STATE_FILE=notified.json`, el set de URLs notificadas se guarda en ese archivo y se recupera en la próxima corrida, para no repetir alertas.

```bash
python monitor.py --once
```

## Correrlo en GitHub Actions (sin PC encendida)

Ya está incluido `.github/workflows/monitor.yml`. Corre cada **10 minutos** en la nube.

### 1. Crear el repositorio y subir los archivos

En GitHub: **New repository**. Recomendado: **público**, para tener minutos ilimitados gratis. Luego, desde esta carpeta:

```bash
git init
git remote add origin https://github.com/TU_USUARIO/TU_REPO.git
git add monitor.py requirements.txt README.md .github/workflows/monitor.yml
git commit -m "Monitor de ofertas"
git branch -M main
git push -u origin main
```

No subas `.env`: ya está en `.gitignore`. Las credenciales van como *secrets*.

### 2. Cargar los secrets

En el repo: **Settings → Secrets and variables → Actions → New repository secret**. Creá dos:

| Nombre | Valor |
|---|---|
| `TELEGRAM_BOT_TOKEN` | El token de @BotFather |
| `TELEGRAM_CHAT_ID` | Tu `chat.id` de `getUpdates` |

### 3. Probar

**Actions → Monitor de ofertas → Run workflow**. Abrí el log de `Revisar ofertas`: debe decir `Token válido` y `Revisión terminada`. Si es 7–31 de diciembre y hay coincidencias, te llega el Telegram.

### Limitaciones honestas de GitHub Actions

- El `cron` mínimo es **5 minutos**; acá usamos 10 para no gastar minutos gratis. No es cada 60s como en local.
- GitHub corre el cron en **UTC** y puede **atrasarlo varios minutos** bajo carga. El workflow fija `TZ=America/Argentina/Buenos_Aires` para que la ventana 7–31 de diciembre use hora argentina.
- Los workflows programados se **desactivan después de 60 días sin actividad** en el repo (un `workflow_dispatch` o un `push` los reactiva).
- **Costo: $0.** En repos **públicos**, los minutos de Actions son gratis e ilimitados. En repos **privados**, el plan Free incluye 2.000 min/mes; este workflow consume ~1.100 min en diciembre y ~360 min el resto del año (~1.460 en el peor mes), porque fuera de la ventana salta todas las instalaciones con un primer step de fecha.
- Cada corrida usa un proceso nuevo, por eso el estado se guarda en la rama `monitor-state` del mismo repo.

Para un intervalo real de 60s, la opción sigue siendo un VPS; GitHub Actions no está pensado para eso.
