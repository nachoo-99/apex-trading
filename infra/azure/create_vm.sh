#!/usr/bin/env bash
# Create the APEX VM in Azure and install the bot on it.
#
# Run it on your PC (Git Bash or WSL) after `az login`:
#   bash infra/azure/create_vm.sh             create VM + install
#   bash infra/azure/create_vm.sh --restore   create VM + restore the backups
#   bash infra/azure/create_vm.sh --ssh       allow SSH from your current IP
#
# Only creates things inside the resource group "apex-rg".
set -euo pipefail

RG=apex-rg
VM=apex-vm
ADMIN=apex
SIZE="${APEX_SIZE:-Standard_B2ats_v2}"
REF="${APEX_REF:-main}"
RAW="https://raw.githubusercontent.com/nachoo-99/apex-trading/$REF/scripts/install.sh"
# Outside the US, Canada and the Netherlands, where Binance restricts access.
REGIONS="${APEX_REGION:-brazilsouth chilecentral northeurope swedencentral spaincentral francecentral germanywestcentral polandcentral italynorth}"

die() { echo "ERROR: $*" >&2; exit 1; }

INSTALL_ARGS=""
case "${1:-}" in
    "" | --ssh) ;;
    --restore) INSTALL_ARGS="--restore" ;;
    *) die "uso: create_vm.sh [--restore | --ssh]" ;;
esac

command -v az >/dev/null || die "falta Azure CLI: winget install -e --id Microsoft.AzureCLI"
az account show >/dev/null 2>&1 || die "entrá primero con: az login"
my_ip="$(curl -4fsS https://api.ipify.org)"
[[ "$my_ip" =~ ^[0-9]+(\.[0-9]+){3}$ ]] || die "no pude averiguar tu IP"

if [ "${1:-}" = --ssh ]; then
    az network nsg rule update -g "$RG" --nsg-name apex-nsg -n ssh \
        --source-address-prefixes "$my_ip/32" -o none
    echo "SSH abierto solo para $my_ip"
    exit 0
fi

[ "$(az group exists -n "$RG" | tr -d '\r')" = false ] ||
    die "el grupo $RG ya existe: revisalo en el portal antes de seguir"

echo "Buscando una región donde tu cuenta permita $SIZE..."
region=""
for r in $REGIONS; do
    free="$(az vm list-skus --location "$r" --size "$SIZE" --resource-type virtualMachines \
        --query "length([?name=='$SIZE' && length(restrictions)==\`0\`])" -o tsv 2>/dev/null | tr -d '\r' || true)"
    if [ "${free:-0}" -gt 0 ]; then region="$r"; break; fi
    echo "  $r: no disponible"
done
[ -n "$region" ] || die "ninguna región sirve. Mirá las permitidas en Portal > Policy > Assignments y probá: APEX_REGION=<región> bash $0"

cat <<MSG

  Suscripción: $(az account show --query name -o tsv | tr -d '\r')
  Región:      $region
  VM:          $SIZE, disco P6 de 64 GB, IP pública fija
  Acceso:      solo SSH, solo desde $my_ip

  Con los cupos gratis disponibles se paga la IP, unos USD 3,70 por mes.
  Confirmá en el portal ("Servicios gratuitos") que $SIZE y
  "Premium Page Blob, P6" figuren con cupo libre.

MSG
read -r -p "Escribí CREAR para seguir: " ok
[ "$ok" = CREAR ] || die "cancelado, no se creó nada"

az group create -n "$RG" -l "$region" -o none
az network nsg create -g "$RG" -n apex-nsg -l "$region" -o none
az network nsg rule create -g "$RG" --nsg-name apex-nsg -n ssh --priority 100 \
    --access Allow --protocol Tcp --direction Inbound \
    --source-address-prefixes "$my_ip/32" --destination-port-ranges 22 -o none
az vm create -g "$RG" -n "$VM" -l "$region" \
    --image Ubuntu2404 --size "$SIZE" \
    --admin-username "$ADMIN" --authentication-type ssh --generate-ssh-keys \
    --nsg apex-nsg \
    --public-ip-address apex-ip --public-ip-sku Standard --public-ip-address-allocation static \
    --os-disk-size-gb 64 --storage-sku Premium_LRS -o none
ip="$(az network public-ip show -g "$RG" -n apex-ip --query ipAddress -o tsv | tr -d '\r')"
echo "VM creada: $ip"

echo "Esperando que acepte conexiones..."
for _ in $(seq 30); do
    ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=5 "$ADMIN@$ip" true 2>/dev/null && break
    sleep 5
done
# -t: the installer asks for the keys in this terminal; they never touch the repo.
ssh -t "$ADMIN@$ip" "curl -fsSL '$RAW' -o /tmp/install.sh && sudo APEX_REF='$REF' bash /tmp/install.sh $INSTALL_ARGS"

echo
echo "Para entrar:       ssh $ADMIN@$ip"
echo "Para ver el panel: ssh -L 8000:127.0.0.1:8000 $ADMIN@$ip"
