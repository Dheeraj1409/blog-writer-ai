#!/usr/bin/env bash
# A local WordPress for a brand to publish drafts to, set up from nothing:
#   wordpress/setup.sh [brands/nisargsattva]
# Starts the site (docker-compose.yml, profile wordpress) on http://localhost:8090, installs
# WordPress with an admin (its password printed once), adds an Author account `blogwriter`
# (enough to upload images and save drafts; it can't install plugins or touch others' posts),
# adds the brand's default categories and tags (blogwriter uses only terms that exist), makes an
# application password for `blogwriter` and stores it encrypted (`blogwriter brand wordpress`)
# without printing it. Run it again to make a new application password; the rest is kept.
# Needs SECRET_KEYS in .env, the database migrated and the brand set up.
set -euo pipefail
cd "$(dirname "$0")/.."

FOLDER=${1:-brands/nisargsattva}
URL=${WP_URL:-http://localhost:8090}
USER_NAME=blogwriter

wp() { docker compose --profile wordpress run --rm -T wp-cli wp "$@"; }
brand_field() {  # a value from the brand's brand.yaml, as lines
  uv run python -c '
import sys, yaml
d = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
if sys.argv[2] == "terms":
    for tax, key in (("category", "categories"), ("post_tag", "tags")):
        for name in d.get("defaults", {}).get(key, []):
            print(f"{tax}\t{name}")
else:
    print(d[sys.argv[2]])' "$FOLDER/brand.yaml" "$1"
}

if ! grep -q '^SECRET_KEYS=.' .env 2>/dev/null; then
  echo "error: set SECRET_KEYS in .env first (\`uv run blogwriter secret-key\`)" >&2
  exit 1
fi
SLUG=$(brand_field slug)
NAME=$(brand_field name)

docker compose --profile wordpress up -d --wait wordpress

if ! wp core is-installed 2>/dev/null; then
  ADMIN_PASSWORD=$(openssl rand -base64 18)
  wp core install --url="$URL" --title="$NAME (local)" --admin_user=admin \
    --admin_password="$ADMIN_PASSWORD" --admin_email=admin@example.com --skip-email
  echo "WordPress admin: admin / $ADMIN_PASSWORD (shown once; to change it:"
  echo "  docker compose --profile wordpress run --rm wp-cli wp user update admin --user_pass=...)"
fi
wp rewrite structure '/%postname%/' --quiet

if ! wp user get "$USER_NAME" --field=ID >/dev/null 2>&1; then
  wp user create "$USER_NAME" "$USER_NAME@example.com" --role=author \
    --user_pass="$(openssl rand -base64 24)" --display_name="$NAME" --quiet
  echo "added the Author account $USER_NAME"
fi

# The terms on fd 3: `docker compose run` in the loop would read stdin, and eat the list.
while IFS=$'\t' read -r -u 3 TAXONOMY TERM; do
  if [ -z "$(wp term list "$TAXONOMY" --name="$TERM" --field=term_id)" ]; then
    wp term create "$TAXONOMY" "$TERM" --quiet
    echo "added the $TAXONOMY $TERM"
  fi
done 3< <(brand_field terms)

for OLD in $(wp user application-password list "$USER_NAME" --name=blogwriter --field=uuid); do
  wp user application-password delete "$USER_NAME" "$OLD" --quiet
done
WP_APP_PASSWORD=$(wp user application-password create "$USER_NAME" blogwriter --porcelain) \
  uv run blogwriter brand wordpress "$SLUG" --url "$URL" --user "$USER_NAME"
echo "WordPress for $SLUG: $URL (log in at $URL/wp-admin as admin to preview drafts)"
