"""WSGI entry for Vercel's Python runtime.

The SPA lives on Cloudflare Pages and proxies /api/* to this function
(functions/api/[[path]].ts on the Pages project). vercel.json routes every
request here with its original PATH_INFO (verified: the runtime preserves
it), so Django resolves URLs exactly as it does in development.

Static admin/browsable-API assets are served by WhiteNoise from the
staticfiles/ tree bundled at build time (see vercel.json's includeFiles).
"""
import os
import sys

# The function file is served from <root>/api/; the Django project package
# (<root>/garinkood/) must be importable, so put <root> on the path.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "garinkood.settings")

from django.core.wsgi import get_wsgi_application  # noqa: E402

app = get_wsgi_application()
