"""
Client ASYNC pour l'API MAAS-Yowyob (version asynchrone de MaasClient, avec httpx).

Usage:
    async with AsyncMaasClient() as client:
        route_data = await client.get_directions(
            coordinates=[[11.5021, 3.8547], [11.5174, 3.8667]],
        )
"""

import hashlib
import json
import logging
from typing import Dict, List, Optional

import httpx
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache

from .maas_client import (
    MaasTokenProvider,
    _point,
    congestion_moyenne,
    geocode_results_to_features,
    profile_to_mode,
    route_to_directions,
)

logger = logging.getLogger(__name__)


class AsyncMaasClient:
    """Client async MAAS avec cache ; sorties identiques à MaasClient."""

    def __init__(self):
        self.base_url = getattr(settings, 'MAAS_BASE_URL', 'https://map.yowyob.com/maas-api/v1').rstrip('/')
        self.cache_enabled = getattr(settings, 'MAAS_CACHE_ENABLED', True)
        self.cache_ttl = getattr(settings, 'MAAS_CACHE_TTL_SECONDS', 3600)
        self.timeout = getattr(settings, 'MAAS_TIMEOUT_SECONDS', 15)
        self._client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(timeout=float(self.timeout))
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._client:
            await self._client.aclose()

    async def _request(self, method: str, path: str, params: Optional[Dict] = None, json_body=None):
        raw = json.dumps([method, path, params, json_body], sort_keys=True, default=str)
        cache_key = f"maas_async:{hashlib.md5(raw.encode()).hexdigest()}" if self.cache_enabled else None
        if cache_key:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached

        url = f"{self.base_url}/{path.lstrip('/')}"
        for attempt in range(2):
            token = await sync_to_async(MaasTokenProvider.get, thread_sensitive=False)()
            headers = {'Accept': 'application/json'}
            if token:
                headers['Authorization'] = f'Bearer {token}'
            try:
                response = await self._client.request(method, url, params=params, json=json_body, headers=headers)
                if response.status_code == 401 and attempt == 0:
                    MaasTokenProvider.invalidate()
                    continue
                if response.is_error:
                    logger.error(f"MAAS {method} {path} -> HTTP {response.status_code}: {response.text[:300]}")
                    return None
                data = response.json() if response.content else None
                if cache_key and data is not None:
                    cache.set(cache_key, data, self.cache_ttl)
                return data
            except httpx.RequestError as e:
                logger.error(f"MAAS request error {path}: {e}")
                return None
            except ValueError as e:
                logger.error(f"MAAS JSON parse error ({path}): {e}")
                return None
        return None

    async def get_directions(
        self,
        coordinates: List[List[float]],
        profile: str = 'driving-traffic',
        annotations: Optional[List[str]] = None,
        geometries: str = 'geojson',
        steps: bool = True,
    ) -> Optional[Dict]:
        """Voir MaasClient.get_directions."""
        if not coordinates or len(coordinates) < 2:
            logger.error("get_directions: au moins 2 coordonnées requises")
            return None
        body = {'waypoints': [_point(lon, lat) for lon, lat in coordinates], 'mode': profile_to_mode(profile)}
        return route_to_directions(await self._request('POST', 'routing/route', json_body=body))

    async def get_matrix(
        self,
        coordinates: List[List[float]],
        profile: str = 'driving-traffic',
        sources: Optional[List[int]] = None,
        destinations: Optional[List[int]] = None,
        annotations: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        """Voir MaasClient.get_matrix."""
        if not coordinates or len(coordinates) < 2:
            return None
        src = sources if sources is not None else list(range(len(coordinates)))
        dst = destinations if destinations is not None else list(range(len(coordinates)))
        body = {
            'origins': [_point(*coordinates[i]) for i in src],
            'destinations': [_point(*coordinates[i]) for i in dst],
            'mode': profile_to_mode(profile),
        }
        data = await self._request('POST', 'routing/matrix', json_body=body)
        if not data:
            return None
        return {'code': 'Ok', 'distances': data.get('distancesMeters', []),
                'durations': data.get('durationsSeconds', []), 'sources': src, 'destinations': dst}

    async def search_forward(self, query: str, proximity: Optional[List[float]] = None,
                             country: str = 'cm', limit: int = 5) -> Optional[Dict]:
        """Voir MaasClient.search_forward."""
        if not query:
            return None
        params = {'query': query}
        if proximity:
            params.update({'lon': proximity[0], 'lat': proximity[1]})
        results = await self._request('GET', 'places/search', params=params) or []
        if not results:
            results = await self._request('GET', 'geocode/forward', params={'query': query}) or []
        data = geocode_results_to_features(results)
        data['features'] = data['features'][:limit]
        return data

    async def reverse_geocoding(self, coordinates: List[float]) -> Optional[Dict]:
        """Voir MaasClient.reverse_geocoding."""
        if not coordinates or len(coordinates) != 2:
            return None
        lon, lat = coordinates
        data = await self._request('GET', 'geocode/reverse', params={'lat': lat, 'lon': lon})
        if not data:
            return None
        address = data.get('nearestAddress') or ''
        features = []
        if address:
            features.append({
                'type': 'Feature',
                'properties': {'name': address.split(',')[0].strip(), 'full_address': address},
                'geometry': {'type': 'Point', 'coordinates': [lon, lat]},
            })
        return {'type': 'FeatureCollection', 'features': features}

    def extract_congestion_moyen(self, directions_data: Dict) -> Optional[float]:
        """MAAS ne fournit pas de congestion par segment -> None (fallback appelant)."""
        return congestion_moyenne(directions_data)
