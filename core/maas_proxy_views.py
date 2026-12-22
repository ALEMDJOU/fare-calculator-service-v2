"""
Relais (backend-for-frontend) vers l'API MAAS-Yowyob.

Pourquoi : MAAS exige un jeton Bearer qui ne doit jamais arriver dans le navigateur, et
n'envoie pas d'en-têtes CORS. Le front appelle donc /api/maas/<chemin> (protégé par
l'ApiKeyMiddleware comme le reste de /api/), et ce relais ajoute le jeton.

Règles (GUIDE_MAAS/app-architecture.html) :
    - seule une liste précise d'endpoints est relayée (jamais la modération) ;
    - le fond de carte (style + tuiles) passe aussi par ici, avec mise en cache des tuiles
      (chaque tuile compte dans le quota MAAS).
"""

import json
import logging
import re

import requests
from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.views import View
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt

from .utils.maas_client import MaasTokenProvider

logger = logging.getLogger(__name__)

# [méthode, motif du chemin] : tout le reste est refusé
ALLOWED = [
    ('GET', re.compile(r'^tiles/styles/by-name/basemap$')),
    ('GET', re.compile(r'^tiles/tilesets/basemap/\d+/\d+/\d+$')),
    ('GET', re.compile(r'^tiles/(fonts|glyphs|sprites?)/[\w\-./%, ]+$')),
    ('GET', re.compile(r'^places/(autocomplete|search)$')),
    ('GET', re.compile(r'^places/(osm|yowyob)(:|%3A)[^/]+$', re.I)),
    ('GET', re.compile(r'^geocode/(forward|reverse)$')),
    ('POST', re.compile(r'^routing/(route|isochrone|matrix)$')),
]

TILE_PATH = re.compile(r'^tiles/tilesets/')
MAX_BODY = 1024 * 1024


def _allowed(method: str, path: str) -> bool:
    return '..' not in path and any(m == method and p.match(path) for m, p in ALLOWED)


@method_decorator(csrf_exempt, name='dispatch')
class MaasProxyView(View):
    """GET/POST /api/maas/<path> -> MAAS_BASE_URL/<path> avec le jeton Bearer du serveur."""

    def get(self, request, path):
        return self._forward(request, path)

    def post(self, request, path):
        return self._forward(request, path)

    def _forward(self, request, path):
        method = request.method
        if not _allowed(method, path):
            return JsonResponse({'error': "Endpoint MAAS non exposé par le serveur de l'application"}, status=404)

        is_tile = bool(TILE_PATH.match(path))
        cache_key = f"maas_tile:{path}" if is_tile else None
        if cache_key:
            cached = cache.get(cache_key)
            if cached is not None:
                return self._tile_response(cached)

        body = None
        if method == 'POST':
            if len(request.body) > MAX_BODY:
                return JsonResponse({'error': 'Requête trop volumineuse'}, status=413)
            try:
                body = json.loads(request.body or b'{}')
            except ValueError:
                return JsonResponse({'error': 'JSON invalide'}, status=400)

        url = f"{settings.MAAS_BASE_URL.rstrip('/')}/{path}"
        params = request.GET.dict()
        upstream = None
        for attempt in range(2):
            token = MaasTokenProvider.get()
            if not token:
                return JsonResponse({'error': 'Service cartographique non configuré (MAAS_ACCESS_TOKEN)'}, status=503)
            try:
                upstream = requests.request(
                    method, url, params=params, json=body,
                    headers={'Authorization': f'Bearer {token}', 'Accept': request.headers.get('Accept', '*/*')},
                    timeout=getattr(settings, 'MAAS_TIMEOUT_SECONDS', 15),
                )
            except requests.RequestException as e:
                logger.error(f"[MAAS PROXY] {method} {path} injoignable : {e}")
                return JsonResponse({'error': 'Service cartographique injoignable'}, status=502)
            if upstream.status_code == 401 and attempt == 0:
                MaasTokenProvider.invalidate()
                continue
            break

        if is_tile and upstream.ok:
            data = upstream.content
            cache.set(cache_key, data, getattr(settings, 'MAAS_TILE_CACHE_SECONDS', 86400))
            return self._tile_response(data)

        if not upstream.ok:
            logger.warning(f"[MAAS PROXY] {method} {path} -> HTTP {upstream.status_code}")

        response = HttpResponse(
            upstream.content,
            status=upstream.status_code,
            content_type=upstream.headers.get('Content-Type', 'application/json'),
        )
        if path.startswith('tiles/') and upstream.ok:
            response['Cache-Control'] = 'private, max-age=3600'
        return response

    @staticmethod
    def _tile_response(data: bytes) -> HttpResponse:
        # Une tuile vide signifie « rien ici »
        if not data:
            return HttpResponse(status=204)
        response = HttpResponse(data, content_type='application/x-protobuf')
        response['Cache-Control'] = 'private, max-age=3600'
        return response
