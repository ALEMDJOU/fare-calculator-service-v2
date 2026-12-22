"""
Client pour l'API cartographique MAAS-Yowyob (https://map.yowyob.com).

MAAS remplace Mapbox dans tout le projet. Il fournit :
- Itinéraires (POST /routing/route, moteur GraphHopper)
- Matrices distances/durées (POST /routing/matrix)
- Isochrones (POST /routing/isochrone)
- Recollage GPS (POST /routing/map-match)
- Géocodage (GET /geocode/forward, /geocode/reverse, moteur Nominatim)
- Recherche de lieux (GET /places/autocomplete, /places/search)
- Fond de carte (GET /tiles/styles/by-name/basemap, /tiles/tilesets/basemap/{z}/{x}/{y})

Compatibilité : les méthodes gardent les signatures de l'ancien client Mapbox et
renvoient des dictionnaires de même forme (routes/legs/steps/maneuver, distances/durations,
FeatureCollection...). Le calcul du prix, la sinuosité et le ML fonctionnent donc sans
modification.

Ce que MAAS ne fournit pas (et que le code gère déjà par des valeurs de repli) :
- congestion par segment -> extract_congestion_moyen renvoie None (fallback 50)
- classe de route (primary, secondary...) -> extract_route_classe_dominante renvoie None

Authentification (voir GUIDE_MAAS/securite.html) :
    Chaque appel porte "Authorization: Bearer <jeton Kernel>". Le jeton reste côté serveur.
    MAAS_ACCESS_TOKEN : jeton fixe, ou
    MAAS_TOKEN_URL    : URL qui renvoie {"access_token": "..."} (émetteur de jetons), mis en cache.

Configuration (settings.py / .env) :
    MAAS_BASE_URL            : https://map.yowyob.com/maas-api/v1
    MAAS_ACCESS_TOKEN        : jeton Bearer (optionnel si MAAS_TOKEN_URL)
    MAAS_TOKEN_URL           : émetteur de jetons (optionnel)
    MAAS_CACHE_ENABLED       : True
    MAAS_CACHE_TTL_SECONDS   : 3600
"""

import hashlib
import json
import logging
import math
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)


# ============================================================================
# Conversions partagées (client sync et async)
# ============================================================================

# Profils hérités de Mapbox -> modes MAAS
PROFILE_TO_MODE = {
    'driving-traffic': 'CAR',
    'driving': 'CAR',
    'car': 'CAR',
    'walking': 'PEDESTRIAN',
    'cycling': 'BICYCLE',
    'motorcycle': 'MOTORCYCLE',
}

# maneuverType MAAS (GraphHopper) -> (type, modifier) au format attendu par calculations.py
MANEUVER_MAP = {
    'DEPART': ('depart', None),
    'CONTINUE_ON_STREET': ('continue', 'straight'),
    'CONTINUE': ('continue', 'straight'),
    'TURN_SLIGHT_LEFT': ('turn', 'slight left'),
    'TURN_LEFT': ('turn', 'left'),
    'TURN_SHARP_LEFT': ('turn', 'sharp left'),
    'TURN_SLIGHT_RIGHT': ('turn', 'slight right'),
    'TURN_RIGHT': ('turn', 'right'),
    'TURN_SHARP_RIGHT': ('turn', 'sharp right'),
    'U_TURN': ('turn', 'uturn'),
    'U_TURN_LEFT': ('turn', 'uturn'),
    'U_TURN_RIGHT': ('turn', 'uturn'),
    'U_TURN_UNKNOWN': ('turn', 'uturn'),
    'KEEP_LEFT': ('fork', 'slight left'),
    'KEEP_RIGHT': ('fork', 'slight right'),
    'USE_ROUNDABOUT': ('roundabout', None),
    'LEAVE_ROUNDABOUT': ('continue', None),
    'REACHED_VIA': ('arrive', None),
    'FINISH': ('arrive', None),
    'ARRIVE': ('arrive', None),
}

_ISO_DURATION = re.compile(r'^P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?$')


def profile_to_mode(profile: Optional[str]) -> str:
    return PROFILE_TO_MODE.get((profile or 'driving').lower(), 'CAR')


def parse_iso_duration(value) -> float:
    """'PT3M0.571S' -> 180.571 secondes. Accepte aussi un nombre."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    match = _ISO_DURATION.match(str(value).strip())
    if not match:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0
    days, hours, minutes, seconds = (float(g) if g else 0.0 for g in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def _haversine(lon1, lat1, lon2, lat2) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _bearing(lon1, lat1, lon2, lat2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def _route_coordinates(route: Dict) -> List[List[float]]:
    """Géométrie [lon, lat] d'une route MAAS (encodedGeometry GeoJSON, sinon corridorPoints)."""
    encoded = route.get('encodedGeometry')
    if encoded:
        try:
            geometry = json.loads(encoded) if isinstance(encoded, str) else encoded
            coords = geometry.get('coordinates') or []
            if coords:
                return [[float(c[0]), float(c[1])] for c in coords]
        except (ValueError, AttributeError, TypeError, IndexError):
            pass
    return [
        [float(p['longitude']), float(p['latitude'])]
        for p in route.get('corridorPoints', [])
        if isinstance(p, dict) and 'latitude' in p and 'longitude' in p
    ]


def _build_steps(coords: List[List[float]], instructions: List[Dict]) -> List[Dict]:
    """
    Construit des steps façon Mapbox (maneuver.type/modifier/bearing_before/bearing_after/location).

    MAAS donne pour chaque instruction sa distance, pas sa position : on place chaque manœuvre
    le long de la géométrie grâce aux distances cumulées, puis on calcule les caps avant/après.
    """
    if not coords:
        return []

    cumul = [0.0]
    for i in range(1, len(coords)):
        cumul.append(cumul[-1] + _haversine(coords[i - 1][0], coords[i - 1][1], coords[i][0], coords[i][1]))

    def vertex_at(distance: float) -> int:
        for idx, d in enumerate(cumul):
            if d >= distance:
                return idx
        return len(coords) - 1

    def segment_bearing(i: int, j: int) -> Optional[float]:
        if i < 0 or j >= len(coords) or i == j:
            return None
        return round(_bearing(coords[i][0], coords[i][1], coords[j][0], coords[j][1]), 1)

    steps = []
    position = 0.0
    for index, instr in enumerate(instructions or []):
        m_type, modifier = MANEUVER_MAP.get(str(instr.get('maneuverType', '')).upper(), ('continue', None))
        if index == 0 and m_type == 'continue':
            m_type = 'depart'
        vertex = vertex_at(position)
        maneuver = {
            'type': m_type,
            'instruction': instr.get('text', ''),
            'location': coords[vertex],
            'bearing_before': segment_bearing(vertex - 1, vertex) if vertex > 0 else 0,
            'bearing_after': segment_bearing(vertex, vertex + 1) if vertex < len(coords) - 1 else 0,
        }
        if modifier:
            maneuver['modifier'] = modifier
        distance = float(instr.get('distanceMeters') or 0.0)
        steps.append({'distance': distance, 'maneuver': maneuver, 'name': instr.get('text', '')})
        position += distance
    return steps


def route_to_directions(proposal: Dict) -> Optional[Dict]:
    """Réponse MAAS /routing/route -> structure façon Mapbox Directions (code/routes/legs/steps)."""
    routes = (proposal or {}).get('routes') or []
    converted = []
    for route in routes:
        coords = _route_coordinates(route)
        distance = float(route.get('distanceMeters') or 0.0)
        duration = parse_iso_duration(route.get('duration'))
        converted.append({
            'distance': distance,
            'duration': duration,
            'geometry': {'type': 'LineString', 'coordinates': coords},
            'legs': [{
                'distance': distance,
                'duration': duration,
                'steps': _build_steps(coords, route.get('instructions') or []),
                'annotation': {},  # MAAS ne fournit pas de congestion par segment
            }],
            'classification': route.get('classification'),
            'maas_instructions': route.get('instructions') or [],
        })
    if not converted:
        return None
    return {'code': 'Ok', 'routes': converted, 'source': 'maas'}


def _point(lon: float, lat: float) -> Dict:
    return {'lat': float(lat), 'lon': float(lon)}


def geocode_results_to_features(results) -> Dict:
    """Résultats /geocode/forward ou /places/search -> FeatureCollection façon Mapbox Search."""
    features = []
    for r in results or []:
        loc = r.get('location') or {}
        if 'lat' not in loc or 'lon' not in loc:
            continue
        name = r.get('label') or r.get('name') or (r.get('matchedAddress') or '').split(',')[0]
        full_address = r.get('matchedAddress') or r.get('address') or name
        features.append({
            'type': 'Feature',
            'properties': {
                'name': name,
                'full_address': full_address,
                'place_formatted': full_address,
                'category': r.get('category'),
                'ref': r.get('ref'),
                'confidence': r.get('confidence', r.get('score')),
            },
            'geometry': {'type': 'Point', 'coordinates': [loc['lon'], loc['lat']]},
        })
    return {'type': 'FeatureCollection', 'features': features}


def congestion_moyenne(directions_data: Optional[Dict]) -> Optional[float]:
    """Moyenne des niveaux de congestion si présents ; MAAS n'en fournit pas -> None (fallback)."""
    if not directions_data or not directions_data.get('routes'):
        return None
    congestion_map = {'low': 15, 'moderate': 40, 'heavy': 70, 'severe': 95,
                      'FLUID': 15, 'SLOW': 40, 'HEAVY': 70, 'STANDSTILL': 95}
    values = [
        congestion_map[c]
        for leg in directions_data['routes'][0].get('legs', [])
        for c in (leg.get('annotation') or {}).get('congestion', [])
        if c in congestion_map
    ]
    return round(sum(values) / len(values), 2) if values else None


# ============================================================================
# Jeton Bearer (partagé)
# ============================================================================

class MaasTokenProvider:
    """Fournit le jeton Bearer : fixe (MAAS_ACCESS_TOKEN) ou demandé à MAAS_TOKEN_URL et mis en cache."""

    _lock = threading.Lock()
    _token: Optional[str] = None
    _until: float = 0.0

    @classmethod
    def get(cls) -> Optional[str]:
        static = getattr(settings, 'MAAS_ACCESS_TOKEN', None)
        if static:
            return static
        url = getattr(settings, 'MAAS_TOKEN_URL', None)
        if not url:
            return None
        with cls._lock:
            if cls._token and time.time() < cls._until:
                return cls._token
            try:
                response = requests.get(url, timeout=10)
                response.raise_for_status()
                payload = response.json()
                cls._token = payload.get('access_token')
                expires_in = float(payload.get('expires_in') or 300)
                cls._until = time.time() + max(30.0, expires_in - 60)
            except (requests.RequestException, ValueError) as e:
                logger.error(f"MAAS: impossible d'obtenir un jeton depuis MAAS_TOKEN_URL ({e})")
                cls._token = None
            return cls._token

    @classmethod
    def invalidate(cls):
        with cls._lock:
            cls._token = None
            cls._until = 0.0


# ============================================================================
# Client synchrone
# ============================================================================

class MaasClient:
    """
    Client MAAS-Yowyob avec cache et sorties compatibles avec l'ancien client Mapbox.

    Usage :
        from core.utils import maas_client
        data = maas_client.get_directions([[11.5021, 3.8547], [11.5174, 3.8667]])
        route = data['routes'][0]  # distance (m), duration (s), legs[0].steps[].maneuver
    """

    def __init__(self):
        self.base_url = getattr(settings, 'MAAS_BASE_URL', 'https://map.yowyob.com/maas-api/v1').rstrip('/')
        self.cache_enabled = getattr(settings, 'MAAS_CACHE_ENABLED', True)
        self.cache_ttl = getattr(settings, 'MAAS_CACHE_TTL_SECONDS', 3600)
        self.timeout = getattr(settings, 'MAAS_TIMEOUT_SECONDS', 15)
        if not (getattr(settings, 'MAAS_ACCESS_TOKEN', None) or getattr(settings, 'MAAS_TOKEN_URL', None)):
            logger.warning("MAAS_ACCESS_TOKEN / MAAS_TOKEN_URL non configurés. Les appels MAAS échoueront (401).")

    # ---------------------------------------------------------------- bas niveau

    def _cache_key(self, method: str, path: str, params, body) -> str:
        raw = json.dumps([method, path, params, body], sort_keys=True, default=str)
        return f"maas:{hashlib.md5(raw.encode()).hexdigest()}"

    def headers(self, extra: Optional[Dict] = None) -> Dict:
        headers = {'Accept': 'application/json'}
        token = MaasTokenProvider.get()
        if token:
            headers['Authorization'] = f'Bearer {token}'
        if extra:
            headers.update(extra)
        return headers

    def request(self, method: str, path: str, params: Optional[Dict] = None, json_body=None,
                use_cache: bool = True):
        """Appel JSON vers MAAS. Renvoie le JSON décodé, ou None en cas d'erreur."""
        cache_key = self._cache_key(method, path, params, json_body) if (self.cache_enabled and use_cache) else None
        if cache_key:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached

        url = f"{self.base_url}/{path.lstrip('/')}"
        for attempt in range(2):
            try:
                response = requests.request(method, url, params=params, json=json_body,
                                            headers=self.headers(), timeout=self.timeout)
                if response.status_code == 401 and attempt == 0:
                    MaasTokenProvider.invalidate()  # jeton expiré : on en redemande un
                    continue
                if not response.ok:
                    logger.error(f"MAAS {method} {path} -> HTTP {response.status_code}: {response.text[:300]}")
                    return None
                data = response.json() if response.content else None
                if cache_key and data is not None:
                    cache.set(cache_key, data, self.cache_ttl)
                return data
            except requests.RequestException as e:
                logger.error(f"Erreur requête MAAS {method} {path}: {e}")
                return None
            except ValueError as e:
                logger.error(f"Réponse MAAS non JSON ({path}): {e}")
                return None
        return None

    # ---------------------------------------------------------------- itinéraires

    def get_directions(
        self,
        coordinates: List[List[float]],
        profile: str = 'driving-traffic',
        annotations: Optional[List[str]] = None,
        geometries: str = 'geojson',
        steps: bool = True,
        banner_instructions: bool = False,
    ) -> Optional[Dict]:
        """
        Itinéraire via POST /routing/route.

        Args:
            coordinates : [[lon, lat], ...] (au moins 2, dans l'ordre)
            profile     : 'driving-traffic'/'driving' -> CAR, 'walking' -> PEDESTRIAN, 'cycling' -> BICYCLE
            annotations, geometries, steps, banner_instructions : conservés pour compatibilité (ignorés)

        Returns:
            {'code': 'Ok', 'routes': [{'distance', 'duration', 'geometry', 'legs': [{'steps': [...]}]}]}
            ou None si aucune route (point hors zone couverte, service indisponible...).
        """
        if not coordinates or len(coordinates) < 2:
            logger.error("get_directions: au moins 2 coordonnées requises")
            return None
        body = {
            'waypoints': [_point(lon, lat) for lon, lat in coordinates],
            'mode': profile_to_mode(profile),
        }
        data = route_to_directions(self.request('POST', 'routing/route', json_body=body))
        if not data:
            logger.warning("MAAS routing/route : aucune route trouvée")
        return data

    def get_matrix(
        self,
        coordinates: List[List[float]],
        profile: str = 'driving-traffic',
        sources: Optional[List[int]] = None,
        destinations: Optional[List[int]] = None,
        annotations: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        """Matrice via POST /routing/matrix. Renvoie {'code': 'Ok', 'distances': [[m]], 'durations': [[s]]}."""
        if not coordinates or len(coordinates) < 2:
            logger.error("get_matrix: au moins 2 coordonnées requises")
            return None
        src = sources if sources is not None else list(range(len(coordinates)))
        dst = destinations if destinations is not None else list(range(len(coordinates)))
        body = {
            'origins': [_point(*coordinates[i]) for i in src],
            'destinations': [_point(*coordinates[i]) for i in dst],
            'mode': profile_to_mode(profile),
        }
        data = self.request('POST', 'routing/matrix', json_body=body)
        if not data:
            return None
        return {
            'code': 'Ok',
            'distances': data.get('distancesMeters', []),
            'durations': data.get('durationsSeconds', []),
            'sources': src,
            'destinations': dst,
        }

    def get_isochrone(
        self,
        coordinates: List[float],
        contours_minutes: List[int],
        profile: str = 'driving-traffic',
        polygons: bool = True,
    ) -> Optional[Dict]:
        """Isochrones via POST /routing/isochrone (un appel par contour). Renvoie une FeatureCollection."""
        if not coordinates or len(coordinates) != 2:
            logger.error("get_isochrone: coordonnées [lon, lat] requises")
            return None
        if not contours_minutes or not all(1 <= c <= 60 for c in contours_minutes):
            logger.error("get_isochrone: contours_minutes invalides (attendu 1-60 min)")
            return None
        lon, lat = coordinates
        features = []
        for minutes in contours_minutes:
            body = {'origin': _point(lon, lat), 'maxDurationSeconds': int(minutes) * 60,
                    'mode': profile_to_mode(profile)}
            feature = self.request('POST', 'routing/isochrone', json_body=body)
            if not feature or not feature.get('geometry'):
                logger.warning(f"get_isochrone: échec pour {coordinates} ({minutes} min)")
                return None
            feature = dict(feature)
            feature['properties'] = {**(feature.get('properties') or {}), 'contour': minutes, 'metric': 'minutes'}
            features.append(feature)
        return {'type': 'FeatureCollection', 'features': features}

    def map_matching(
        self,
        coordinates: List[List[float]],
        profile: str = 'driving',
        radiuses: Optional[List[int]] = None,
        timestamps: Optional[List[int]] = None,
    ) -> Optional[Dict]:
        """Recollage GPS via POST /routing/map-match. Renvoie {'code', 'matchings', 'tracepoints'}."""
        if not coordinates or len(coordinates) < 2:
            logger.error("map_matching: au moins 2 coordonnées requises")
            return None
        data = self.request('POST', 'routing/map-match', json_body=[_point(lon, lat) for lon, lat in coordinates])
        if not data or not data.get('matchedPoints'):
            return None
        matched = [[p['longitude'], p['latitude']] for p in data['matchedPoints']]
        confidence = data.get('confidence', 1.0)
        if confidence is not None and confidence < 0.7:
            logger.warning(f"Map Matching: confiance faible {confidence:.2f}")
        return {
            'code': 'Ok',
            'matchings': [{'confidence': confidence, 'geometry': {'type': 'LineString', 'coordinates': matched}}],
            'tracepoints': [{'location': c, 'waypoint_index': i} for i, c in enumerate(matched)],
        }

    # ---------------------------------------------------------------- géocodage / lieux

    def search_forward(
        self,
        query: str,
        proximity: Optional[List[float]] = None,
        bbox: Optional[List[float]] = None,
        country: str = 'cm',
        limit: int = 5,
        types: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        """Recherche de lieux (/places/search), puis adresse (/geocode/forward) si rien. FeatureCollection."""
        if not query:
            return None
        params = {'query': query}
        if proximity:
            params.update({'lon': proximity[0], 'lat': proximity[1]})
        results = self.request('GET', 'places/search', params=params) or []
        if not results:
            results = self.request('GET', 'geocode/forward', params={'query': query}) or []
        data = geocode_results_to_features(results)
        data['features'] = data['features'][:limit]
        return data

    def reverse_geocoding(self, coordinates: List[float], types: Optional[List[str]] = None) -> Optional[Dict]:
        """Adresse la plus proche via /geocode/reverse. FeatureCollection (0 ou 1 feature)."""
        if not coordinates or len(coordinates) != 2:
            return None
        lon, lat = coordinates
        data = self.request('GET', 'geocode/reverse', params={'lat': lat, 'lon': lon})
        if not data:
            return None
        address = data.get('nearestAddress') or ''
        features = []
        if address:
            parts = [p.strip() for p in address.split(',') if p.strip()]
            features.append({
                'type': 'Feature',
                'properties': {
                    'name': parts[0] if parts else address,
                    'full_address': address,
                    'distance_meters': data.get('distanceMeters'),
                },
                'geometry': {'type': 'Point', 'coordinates': [lon, lat]},
            })
        return {'type': 'FeatureCollection', 'features': features}

    # ---------------------------------------------------------------- extractions

    def extract_congestion_moyen(self, directions_data: Dict) -> Optional[float]:
        """MAAS ne renvoie pas de congestion par segment : None -> les appelants appliquent leur fallback."""
        return congestion_moyenne(directions_data)

    def extract_route_classe_dominante(self, directions_data: Dict) -> Optional[str]:
        """MAAS ne renvoie pas de classe de route : None -> type_zone garde son fallback."""
        return None


# Instance singleton pour import facile
maas_client = MaasClient()
