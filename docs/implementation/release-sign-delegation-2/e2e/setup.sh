#!/usr/bin/env bash
# setup.sh <runtime dir>: generate throwaway secrets + env for the fleet-e2e-dg2 project (never printed, mode 600) and
# copy the compose file and the live stack's tracked nginx conf, TSA relay and pinned roots next to them.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
run=${1:?runtime dir}
live=${LIVE_DEPLOY:-/root/worktrees/fd-c1b/deploy/do1}
mkdir -p "$run/env" "$run/secrets" "$run/out"
cp "$here/compose.yml" "$run/compose.yml"
cp "$live/send-nginx.conf" "$run/secrets/send-nginx.conf"
cp "$live/tsa/egress-proxy.py" "$run/secrets/egress-proxy.py"
cp "$live/tsa/tsa-roots.pem" "$run/secrets/tsa-roots.pem"
chmod 644 "$run/secrets/send-nginx.conf" "$run/secrets/egress-proxy.py" "$run/secrets/tsa-roots.pem"
rnd() { openssl rand -hex "${1:-32}"; }
glue_pw=$(rnd 16) sign_pw=$(rnd 16)
cat > "$run/env/send-db.env" <<EOF
POSTGRES_DB=glue
POSTGRES_USER=glue
POSTGRES_PASSWORD=$glue_pw
EOF
cat > "$run/env/sign-db.env" <<EOF
POSTGRES_DB=sign
POSTGRES_USER=sign
POSTGRES_PASSWORD=$sign_pw
EOF
cat > "$run/env/sign.env" <<EOF
NEXT_PRIVATE_DATABASE_URL=postgres://sign:$sign_pw@database:5432/sign
NEXT_PRIVATE_DIRECT_DATABASE_URL=postgres://sign:$sign_pw@database:5432/sign
NEXTAUTH_SECRET=$(rnd 32)
NEXT_PRIVATE_ENCRYPTION_KEY=$(rnd 32)
NEXT_PRIVATE_ENCRYPTION_SECONDARY_KEY=$(rnd 32)
NEXT_PRIVATE_SIGNING_PASSPHRASE=
EOF
cat > "$run/env/send.env" <<EOF
SECRET_KEY=$(rnd 32)
DATABASE_URL=postgres://glue:$glue_pw@db:5432/glue
REDIS_URL=redis://redis:6379/0
CELERY_BROKER_URL=redis://redis:6379/0
CELERY_RESULT_BACKEND=redis://redis:6379/0
CORE_API_URL=http://web:8080
INTERNAL_API_TOKEN=$(rnd 24)
SITE_DOMAIN=http://127.0.0.1:19780
FRONTEND_URL=http://127.0.0.1:19780
ALLOWED_HOSTS=127.0.0.1,localhost,web
CSRF_TRUSTED_ORIGINS=http://127.0.0.1:19780,https://127.0.0.1:19784
SIGN_INTERNAL_URL=http://sign:3000
SIGN_PUBLIC_URL=http://127.0.0.1:19782
SIGN_RECIPIENT_ORIGIN=https://127.0.0.1:19784
SIGN_RECIPIENT_INTERNAL_URL=http://sign:3001
SIGN_DEPLOYMENT_ID=fleet-e2e-dg2
SIGN_WEBHOOK_SECRET=$(rnd 24)
SIGN_CAPABILITY_KEY=$(rnd 32)
BOARD_SIGN_PROXY_KEY=$(rnd 32)
BOARD_SIGN_BOARDS={}
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=mailpit
EMAIL_PORT=1025
EMAIL_USE_TLS=False
EMAIL_TIMEOUT=10
DEFAULT_FROM_EMAIL=deals@e2e.test
SIGN_FROM_EMAIL=sign@e2e.test
SIGN_REPORT_EMAIL=support@e2e.test
SIGN_MESSAGE_DOMAIN=e2e.test
SIGN_MAIL_MAX_BYTES=14680064
STORAGE_PATH=/data
GUNICORN_WORKERS=1
GUNICORN_THREADS=3
PLACEMENT_SIMPLE_ENABLED=1
SIGN_TSA_URL=http://timestamp.digicert.com
SIGN_TSA_ROOTS=/run/tsa/roots.pem
SIGN_TSA_TIMEOUT=20
SIGN_DELEGATION_CERTIFICATE={"include_signing_certificate": true, "playwright_pdf": false, "tested_image_digest": "${SIGN_IMAGE_ID:?SIGN_IMAGE_ID}"}
SIGN_IMAGE_DIGEST=${SIGN_IMAGE_ID}
EOF
openssl rand -hex 32 > "$run/secrets/fleet-proxy-key"
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj '/C=US/O=Fleet/CN=Fleet Dealroom Sign (e2e)' \
  -keyout "$run/secrets/seal.key" -out "$run/secrets/seal.pem" 2>/dev/null
openssl pkcs12 -export -inkey "$run/secrets/seal.key" -in "$run/secrets/seal.pem" -passout pass: -out "$run/secrets/signing.p12"
rm -f "$run/secrets/seal.key"
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj '/CN=127.0.0.1' -addext 'subjectAltName=IP:127.0.0.1' \
  -keyout "$run/secrets/recipient-tls.key" -out "$run/secrets/recipient-tls.pem" 2>/dev/null
cat > "$run/secrets/recipient-tls.conf" <<'EOF'
# e2e only: the recipient origin https://127.0.0.1:19784 in front of send-web's recipient listener (:81).
server {
  listen 443 ssl;
  server_name 127.0.0.1;
  ssl_certificate /etc/nginx/tls/recipient.pem;
  ssl_certificate_key /etc/nginx/tls/recipient.key;
  client_max_body_size 16m;
  access_log off;
  location / {
    proxy_set_header Host 127.0.0.1:19784;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Host 127.0.0.1:19784;
    proxy_set_header X-Forwarded-Proto https;
    proxy_pass http://web:81;
  }
}
EOF
: > "$run/secrets/e2e-sign.env"
# Containers read these as other uids: readable files, private directory.
chmod 755 "$run/secrets"; chmod 644 "$run/secrets/"*; chmod 700 "$run/env"; chmod 600 "$run/env/"*
chmod 711 "$run"; chmod 777 "$run/out"
echo "setup done in $run"
