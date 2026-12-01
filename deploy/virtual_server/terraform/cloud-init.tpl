#!/bin/bash
# Point the DNS A record for ${domain} at this instance before first boot so
# Caddy can issue a certificate on the first attempt.
set -euxo pipefail
export DOMAIN="${domain}"
export CEO_EMAIL="${ceo_email}"
export REPO_URL="${repo_url}"
export BRANCH="${branch}"
export SKIP_VERIFY="0"
curl -fsSL "${setup_script_url}" -o /tmp/finesse-setup.sh
chmod +x /tmp/finesse-setup.sh
bash /tmp/finesse-setup.sh >> /var/log/finesse-setup.log 2>&1
