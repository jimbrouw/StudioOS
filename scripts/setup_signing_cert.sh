#!/bin/bash
# Creates a persistent local Code Signing certificate ("StudioOS Code Signing")
# in the current user's login keychain so macOS TCC remembers Microphone and
# Network Volumes permissions across StudioOS V4 Service rebuilds.
#
# Run ONCE interactively on the California Mac Mini:
#   ./scripts/setup_signing_cert.sh

set -euo pipefail

CERT_NAME="${STUDIOOS_SIGNING_CERT_NAME:-StudioOS Code Signing}"
TMP_DIR="$(mktemp -d /tmp/studioos-cert.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

if security find-identity -v -p codesigning 2>/dev/null | grep -Fq "\"$CERT_NAME\""; then
  echo "Code signing identity '$CERT_NAME' already exists:"
  security find-identity -v -p codesigning | grep -F "\"$CERT_NAME\""
  exit 0
fi

cat >"$TMP_DIR/cert.conf" <<EOF
[ req ]
default_bits       = 2048
distinguished_name = req_distinguished_name
x509_extensions    = v3_codesign
prompt             = no

[ req_distinguished_name ]
CN = $CERT_NAME
O  = StudioOS Local

[ v3_codesign ]
keyUsage = critical, digitalSignature
extendedKeyUsage = critical, codeSigning
basicConstraints = critical, CA:false
EOF

openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout "$TMP_DIR/key.pem" \
  -out "$TMP_DIR/cert.pem" \
  -days 3650 \
  -config "$TMP_DIR/cert.conf"

# Package into PKCS#12 (legacy flags ensure macOS Keychain compatibility across OpenSSL 3)
P12_PASS="$(openssl rand -hex 16)"
if openssl pkcs12 -legacy -export \
  -inkey "$TMP_DIR/key.pem" \
  -in "$TMP_DIR/cert.pem" \
  -out "$TMP_DIR/cert.p12" \
  -passout "pass:$P12_PASS" >/dev/null 2>&1; then
  true
else
  openssl pkcs12 -export \
    -inkey "$TMP_DIR/key.pem" \
    -in "$TMP_DIR/cert.pem" \
    -out "$TMP_DIR/cert.p12" \
    -passout "pass:$P12_PASS"
fi

KEYCHAIN="$HOME/Library/Keychains/login.keychain-db"
security import "$TMP_DIR/cert.p12" -k "$KEYCHAIN" -P "$P12_PASS" -T /usr/bin/codesign -T /usr/bin/security
security add-trusted-cert -d -r trustRoot -p codeSign -k "$KEYCHAIN" "$TMP_DIR/cert.pem"

echo "Created and trusted '$CERT_NAME'. Verifying:"
security find-identity -v -p codesigning | grep -F "\"$CERT_NAME\""
