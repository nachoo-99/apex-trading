# Correr APEX en una VM y mudarlo cuando haga falta

Todo lo que APEX necesita para vivir (base, `.env` y versiones) se guarda cifrado, cada hora, **fuera** de la máquina. Si la VM muere, se vence el crédito de Azure o querés cambiar de proveedor, un comando lo levanta en otra.

Corre en simulación (`DRY_RUN=1`). La cuenta de Azure para estudiantes no es para operar plata real.

## 1. Una sola vez: el lugar de los backups

1. Creá una cuenta en [Backblaze B2](https://www.backblaze.com/cloud-storage). Los primeros 10 GB son gratis.
2. Creá un bucket **privado**. Anotá su nombre y su *Endpoint*.
3. En *Application Keys*, creá una clave con lectura y escritura solo para ese bucket, y tildá *Allow List All Bucket Names*. Anotá `keyID` y `applicationKey`, que se muestra una única vez.

Sirve cualquier servicio compatible con S3, no solo Backblaze.

Se puede dejar para después: en la instalación apretá Enter cuando pida el endpoint. Para sumarlo, dentro de la VM corré `sudo bash /opt/apex-trading/scripts/install.sh`. Hasta entonces no hay ninguna copia.

## 2. Crear la VM en Azure

Desde tu PC, en Git Bash:

```bash
winget install -e --id Microsoft.AzureCLI   # una sola vez; después reabrí Git Bash
az login
git clone https://github.com/nachoo-99/apex-trading.git && cd apex-trading
bash infra/azure/create_vm.sh
```

Busca una región permitida fuera de Estados Unidos, muestra lo que va a crear y no crea nada hasta que escribas `CREAR`. Después instala el bot y te pide las claves en esa misma terminal.

> **Guardá en tu gestor de contraseñas los cinco datos del backup:** endpoint, bucket, `keyID`, `applicationKey` y la contraseña que muestra el instalador. Son lo único que necesitás para mudarte. Sin la contraseña, los backups no se pueden abrir.

En el portal, creá también un presupuesto con aviso por mail (*Cost Management > Presupuestos*).

## 3. Mudarse a otra máquina

En cualquier Ubuntu 24.04, sea una VM de otro proveedor, una PC o WSL:

```bash
curl -fsSL https://raw.githubusercontent.com/nachoo-99/apex-trading/main/scripts/install.sh -o install.sh
sudo bash install.sh --restore
```

Te pide los cinco datos y vuelve todo: operaciones, posiciones simuladas, claves y configuración. Para una VM nueva en Azure: `bash infra/azure/create_vm.sh --restore`.

**Apagá la máquina vieja antes.** Dos copias encendidas operarían a la vez y mezclarían sus backups:

```bash
cd /opt/apex-trading && sudo docker compose -f docker-compose.slim.yml down
sudo rm /etc/cron.d/apex-offsite-backup
```

Se puede perder como máximo lo ocurrido desde el último backup, hasta una hora.

## 4. Día a día

Dentro de la VM (`ssh apex@<IP>`), desde `/opt/apex-trading`:

| Para | Comando |
| --- | --- |
| Ver el bot | `sudo docker logs -f --tail 50 apex-trader` |
| Actualizar el código | `sudo git pull && sudo docker compose -f docker-compose.slim.yml up -d --build` |
| Hacer un backup ya | `sudo scripts/backup_offsite.sh` |
| Ver los backups | `sudo bash -c '. /etc/apex-backup.env && restic snapshots'` |
| Ver si falló alguno | `journalctl -t apex-backup --since yesterday` |

Si cambió la IP de tu casa y no entra el SSH, desde tu PC: `bash infra/azure/create_vm.sh --ssh`.

Para ver el panel: `ssh -L 8000:127.0.0.1:8000 apex@<IP>` y abrí `http://localhost:8000`.

## Qué se guarda y por cuánto tiempo

Una copia por hora de los últimos 2 días, una por día de los últimos 90 días y una por mes para siempre. Si un backup falla y configuraste Telegram, llega un aviso. Si se cae la VM entera, no avisa nadie.

Para volver a una copia anterior, en una máquina sin APEX: `sudo SNAPSHOT=<id> bash install.sh --restore`.
