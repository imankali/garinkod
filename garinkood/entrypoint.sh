#!/bin/sh
# Boot sequence for the GarinKood API: static manifest, schema, optional
# content seed, then gunicorn. set -e so a failed migrate never serves a
# half-schema.
set -e

python manage.py collectstatic --noinput
python manage.py migrate --noinput

# SEED_ON_START=true loads the idempotent content fixtures (locations, agri
# inputs, site copy, FAQ, legal pages). Demo products are deliberately NOT
# seeded here — see docs/deploy-koyeb.md for the demo commands.
if [ "$SEED_ON_START" = "true" ]; then
  python manage.py seed_locations
  python manage.py seed_agri_inputs
  python manage.py seed_site_content
  python manage.py seed_faq_page
  python manage.py seed_legal_pages
fi

# Standard Django bootstrap: with DJANGO_SUPERUSER_USERNAME (and PASSWORD,
# EMAIL) set, creates the admin account once; later boots fail the UNIQUE
# constraint and are ignored.
if [ -n "$DJANGO_SUPERUSER_USERNAME" ]; then
  python manage.py createsuperuser --noinput || true
fi

exec gunicorn garinkood.wsgi:application \
  --bind "0.0.0.0:${PORT:-8888}" \
  --workers "${WEB_CONCURRENCY:-2}" \
  --timeout 60 \
  --access-logfile - --error-logfile -
