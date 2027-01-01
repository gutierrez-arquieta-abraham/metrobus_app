#!/usr/bin/env bash
# Emite el certificado cliente (.p12) de un supervisor del panel :8443, firmado con la CA del
# panel (la misma que geomb-admin.p12). Correr DONDE ESTÉ LA LLAVE DE LA CA (nunca en el repo
# ni en el servidor). Git Bash en Windows o cualquier Linux/macOS con openssl.
#
#   bash tools/emitir_cert_supervisor.sh <CN> <ca.crt> <ca.key> [días]
#   ej.: bash tools/emitir_cert_supervisor.sh sup-patio-norte geomb-admin-ca.crt geomb-admin-ca.key 730
#
# El CN debe ser el mismo que des de alta en /admin/supervisores. Pide una contraseña para el
# .p12: entrégasela al supervisor por un medio distinto al del archivo.
set -euo pipefail
CN="${1:?falta el CN}"; CA_CRT="${2:?falta ca.crt}"; CA_KEY="${3:?falta ca.key}"; DIAS="${4:-730}"
[[ "$CN" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{1,62}$ ]] || { echo "CN inválido"; exit 1; }
[ "$CN" = "abraham-admin" ] && { echo "ese CN es del administrador"; exit 1; }
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
openssl req -new -newkey rsa:2048 -nodes -keyout "$TMP/$CN.key" -subj "/CN=$CN/O=GeoMB supervisor" -out "$TMP/$CN.csr" 2>/dev/null
printf "basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=clientAuth\n" > "$TMP/ext.cnf"
openssl x509 -req -in "$TMP/$CN.csr" -CA "$CA_CRT" -CAkey "$CA_KEY" -CAcreateserial -days "$DIAS" -sha256 \
  -extfile "$TMP/ext.cnf" -out "$TMP/$CN.crt" 2>/dev/null
openssl pkcs12 -export -inkey "$TMP/$CN.key" -in "$TMP/$CN.crt" -certfile "$CA_CRT" -name "$CN" -out "$CN.p12"
openssl x509 -in "$TMP/$CN.crt" -noout -subject -enddate
echo "Listo: $CN.p12 (dalo de alta en /admin/supervisores con el CN $CN)"
