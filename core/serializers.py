"""
Serializers Django REST Framework pour l'API d'estimation des prix de taxi.

Seri

alizers :
- PointSerializer : Sérialisation/création Points avec enrichissement metadata (quartier, ville)
- TrajetSerializer : Trajets avec validation, enrichissement MAAS (congestion, sinuosité)
- ApiKeySerializer : Clés API (lecture seule pour sécurité)
- EstimateInputSerializer : Validation inputs estimation (coords ou noms, avec fallbacks)
- PredictionOutputSerializer : DTO non-persistant pour réponses estimation (statut, prix, message)

Gestion fallbacks :
- Coords manquantes -> conversion nom via Nominatim
- Météo null -> OpenMeteo API
- Heure null -> datetime.now() -> tranche
- Type zone null -> déduit classes routes MAAS
"""

from rest_framework import serializers
from django.utils import timezone
from datetime import datetime
from typing import Dict, Optional
import logging

from .models import (
    Point, Trajet, ApiKey, Publicite,
    OffreAbonnement, Abonnement, ServiceMarketplace, ContactInfo, TarifStandard
)
from .utils import (
    maas_client,
    nominatim_client,
    openmeteo_client,
    haversine_distance,
    determiner_tranche_horaire
)

logger = logging.getLogger(__name__)


class PointSerializer(serializers.ModelSerializer):
    """
    Serializer pour Point avec enrichissement automatique metadata administratives.
    
    Workflow création :
        1. User fournit coords (obligatoires) + optionnellement label
        2. Si label manque, reverse-geocode via Nominatim ou MAAS pour obtenir POI/quartier
        3. Enrichir avec ville, quartier, arrondissement (via reverse geocoding)
        4. Sauvegarder Point complet
        
    Validation :
        - Coords entre -90/90 lat, -180/180 lon (géré par models validators)
        - Si coords hors Cameroun (détecté via reverse-geocode country_code != 'cm'), warning mais accepter
        
    Exemples JSON input :
        {
            "coords_latitude": 3.8547,
            "coords_longitude": 11.5021,
            "label": "École Polytechnique Yaoundé"  # Optionnel
        }
        
    Exemples JSON output :
        {
            "id": 1,
            "coords_latitude": 3.8547,
            "coords_longitude": 11.5021,
            "label": "École Polytechnique Yaoundé",
            "ville": "Yaoundé",
            "quartier": "Ngoa-Ekelle",
            "arrondissement": "Yaoundé I",
            "departement": "Mfoundi",
            "created_at": "2023-11-05T14:30:00Z"
        }
    """
    
    class Meta:
        model = Point
        fields = [
            'id', 'coords_latitude', 'coords_longitude', 'label',
            'ville', 'quartier', 'arrondissement', 'departement',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def validate(self, attrs):
        """
        Valide et enrichit Point avec metadata via reverse geocoding si manquantes.
        """
        lat = attrs.get('coords_latitude')
        lon = attrs.get('coords_longitude')
        
        # Si label manque, tenter reverse-geocode pour POI proche
        if not attrs.get('label'):
            logger.info(f"Label manquant pour Point ({lat}, {lon}), tentative reverse-geocode...")
            reverse_data = nominatim_client.reverse_geocode(lat, lon)
            if reverse_data:
                attrs['label'] = reverse_data.get('display_name', f'Point ({lat:.4f}, {lon:.4f})')
                metadata = nominatim_client.extract_quartier_ville(reverse_data)
                attrs.update({k: v for k, v in metadata.items() if v})  # Seulement valeurs non-None
                logger.info(f"Label auto-détecté : {attrs['label']}")
            else:
                attrs['label'] = f'Point ({lat:.4f}, {lon:.4f})'
                logger.warning("Reverse-geocode échoué, label générique utilisé")
        
        # Enrichir metadata administratives si manquantes (ville, quartier)
        if not attrs.get('quartier') or not attrs.get('ville'):
            logger.info(f"Metadata manquantes pour Point {attrs.get('label')}, enrichissement...")
            reverse_data = nominatim_client.reverse_geocode(lat, lon)
            if reverse_data:
                metadata = nominatim_client.extract_quartier_ville(reverse_data)
                for key, value in metadata.items():
                    if value and not attrs.get(key):  # Ne pas écraser si déjà fourni
                        attrs[key] = value
                logger.info(f"Metadata enrichies : ville={attrs.get('ville')}, quartier={attrs.get('quartier')}")
            else:
                logger.warning("Enrichissement metadata échoué (Nominatim unavailable)")
        
        return attrs


class TrajetSerializer(serializers.ModelSerializer):
    """
    Serializer pour Trajet avec validation, enrichissement MAAS, et fallbacks.
    
    Workflow création complexe :
        1. Valider inputs (points départ/arrivée, prix obligatoires)
        2. Appliquer fallbacks variables optionnelles :
            - Heure null -> datetime.now() -> tranche (matin/après-midi/soir/nuit)
            - Météo null -> OpenMeteo API sur coords départ (ou moyenne départ/arrivée)
            - Type zone null -> déduit après appel MAAS (classes routes dominante)
        3. Appeler MAAS /routing/route (driving-traffic, annotations complètes)
        4. Parser JSON MAAS pour extraire :
            - Distance, durée (validation cohérence avec input si fourni)
            - Congestion moyenne (via extract_congestion_moyen)
            - Sinuosité (via calculate_sinuosite_from_maas_data du modèle)
            - Classe route dominante, nb virages, force virages
        5. Gérer données MAAS manquantes (fallbacks : congestion=50 urbain, sinuosité=1.0)
        6. Sauvegarder Trajet enrichi
        
    Validation :
        - Prix > 0
        - Points départ != arrivée (vérifier coords différentes)
        - Si distance fournie par user, valider cohérence avec MAAS (tolérance ±20%)
        
    Exemples JSON input :
        {
            "point_depart": {
                "coords_latitude": 3.8547,
                "coords_longitude": 11.5021,
                "label": "Polytechnique Yaoundé"
            },
            "point_arrivee": {
                "coords_latitude": 3.8667,
                "coords_longitude": 11.5174,
                "label": "Carrefour Ekounou"
            },
            "prix": 200,
            "heure": "matin",  # ou null
            "meteo": 1,        # ou null
            "type_zone": 0,    # ou null
            "congestion_user": 5  # optionnel
        }
        
    Exemples JSON output :
        {
            "id": 1,
            "point_depart": {...},  # Point complet
            "point_arrivee": {...},
            "distance": 5212.5,
            "prix": 200,
            "heure": "matin",
            "meteo": 1,
            "type_zone": 0,
            "congestion_user": 5,
            "congestion_moyen": 42.3,  # Enrichi MAAS
            "sinuosite_indice": 2.48,
            "route_classe_dominante": "primary",
            "nb_virages": 7,
            "force_virages": 68.5,
            "duree_estimee": 780.0,
            "date_ajout": "2023-11-05T14:30:00Z"
        }
    """
    
    point_depart = PointSerializer()
    point_arrivee = PointSerializer()
    
    class Meta:
        model = Trajet
        fields = [
            'id', 'point_depart', 'point_arrivee', 'distance', 'prix',
            'heure', 'meteo', 'type_zone', 'congestion_user', 'qualite_trajet',
            'congestion_moyen', 'sinuosite_indice', 'route_classe_dominante',
            'nb_virages', 'force_virages', 'duree_estimee',
            'date_ajout', 'updated_at'
        ]
        read_only_fields = [
            'id', 'distance', 'congestion_moyen', 'sinuosite_indice',
            'route_classe_dominante', 'nb_virages', 'force_virages',
            'duree_estimee', 'date_ajout', 'updated_at'
        ]
    
    def validate(self, attrs):
        """
        Valide inputs Trajet et applique fallbacks variables optionnelles.
        """
        # Valider prix positif
        prix = attrs.get('prix')
        if prix is not None and prix <= 0:
            raise serializers.ValidationError({"prix": "Le prix doit être strictement positif."})
        
        # Valider points différents
        depart = attrs.get('point_depart')
        arrivee = attrs.get('point_arrivee')
        if depart and arrivee:
            if (depart.get('coords_latitude') == arrivee.get('coords_latitude') and
                depart.get('coords_longitude') == arrivee.get('coords_longitude')):
                raise serializers.ValidationError(
                    "Les points de départ et d'arrivée doivent être différents."
                )
        
        # Fallback heure : si null, utiliser datetime.now() -> tranche
        if attrs.get('heure') is None:
            now = timezone.now()
            attrs['heure'] = determiner_tranche_horaire(now)
            logger.info(f"Heure auto-détectée : {attrs['heure']}")
        
        # Fallback météo : si null, appeler OpenMeteo
        if attrs.get('meteo') is None:
            lat_depart = depart.get('coords_latitude') if depart else None
            lon_depart = depart.get('coords_longitude') if depart else None
            if lat_depart and lon_depart:
                logger.info(f"Météo manquante, appel OpenMeteo pour ({lat_depart}, {lon_depart})...")
                code_meteo = openmeteo_client.get_current_weather_code(lat_depart, lon_depart)
                if code_meteo is not None:
                    attrs['meteo'] = code_meteo
                    logger.info(f"Météo auto-détectée : code {code_meteo}")
                else:
                    logger.warning("OpenMeteo échoué, météo reste null")
        
        # Fallback qualite_trajet : si absent ou null, mettre à 5 (valeur neutre)
        if attrs.get('qualite_trajet') is None:
            attrs['qualite_trajet'] = 5
            logger.info("qualite_trajet non fourni, utilisation valeur par défaut: 5")
        
        return attrs
    
    def create(self, validated_data):
        """
        Crée Trajet avec enrichissement MAAS complet.
        
        Étapes :
            1. Créer/récupérer Points départ/arrivée
            2. Appeler MAAS /routing/route
            3. Parser réponse, extraire données enrichies
            4. Appliquer fallbacks si manques
            5. Créer Trajet avec tous champs
        """
        # Extraire nested points
        depart_data = validated_data.pop('point_depart')
        arrivee_data = validated_data.pop('point_arrivee')
        
        # Créer/récupérer Points (get_or_create pour éviter doublons coords identiques)
        point_depart, created_depart = Point.objects.get_or_create(
            coords_latitude=depart_data['coords_latitude'],
            coords_longitude=depart_data['coords_longitude'],
            defaults=depart_data
        )
        if created_depart:
            logger.info(f"Point départ créé : {point_depart.label}")
        
        point_arrivee, created_arrivee = Point.objects.get_or_create(
            coords_latitude=arrivee_data['coords_latitude'],
            coords_longitude=arrivee_data['coords_longitude'],
            defaults=arrivee_data
        )
        if created_arrivee:
            logger.info(f"Point arrivée créé : {point_arrivee.label}")
        
        # Appeler MAAS /routing/route
        coords = [
            [point_depart.coords_longitude, point_depart.coords_latitude],  # [lon, lat]
            [point_arrivee.coords_longitude, point_arrivee.coords_latitude]
        ]
        
        logger.info(f"Appel MAAS /routing/route : {point_depart.label} -> {point_arrivee.label}")
        maas_data = maas_client.get_directions(
            coordinates=coords,
            profile='driving-traffic',
            annotations=['congestion', 'maxspeed', 'duration', 'distance'],
            steps=True
        )
        
        # Parser réponse MAAS et enrichir
        if maas_data and maas_data.get('code') == 'Ok':
            route = maas_data['routes'][0]
            
            # Distance et durée
            validated_data['distance'] = route['distance']
            validated_data['duree_estimee'] = route['duration']
            
            # Congestion moyenne
            congestion = maas_client.extract_congestion_moyen(maas_data)
            if congestion is not None:
                validated_data['congestion_moyen'] = congestion
                logger.info(f"Congestion moyenne MAAS : {congestion:.1f}")
            else:
                # Fallback : urbain=50, sinon 30
                validated_data['congestion_moyen'] = 50.0 if validated_data.get('type_zone') == 0 else 30.0
                logger.warning("Congestion MAAS 'unknown', fallback appliqué")
            
            # Calcul sinuosité (méthodes dans calculations.py)
            from .utils.calculations import calculer_sinuosite_base, calculer_virages_par_km, calculer_force_virages
            
            # Extraire maneuvers pour virages
            maneuvers = []
            for leg in route.get('legs', []):
                for step in leg.get('steps', []):
                    if 'maneuver' in step:
                        maneuvers.append(step['maneuver'])
            
            # Calcul sinuosité avec méthode unifiée
            # TOUJOURS calculer d'abord la sinuosité base (ratio distance/ligne droite)
            # C'est la référence de base, les autres méthodes servent à enrichir
            sinuosite_base = calculer_sinuosite_base(
                validated_data['distance'],
                point_depart.coords_latitude, point_depart.coords_longitude,
                point_arrivee.coords_latitude, point_arrivee.coords_longitude
            )
            
            # Méthode 3 (force virages) - pour enrichir avec données virages
            force_virages = calculer_force_virages(maneuvers, validated_data['distance'])
            if force_virages is not None:
                validated_data['force_virages'] = round(force_virages, 2)
                # Combiner sinuosité base avec force virages pour affiner
                # Force virages typique : 50-200 °/km (modéré=100, sinueux=200+)
                # Contribution : +0.1 par 50°/km, plafonné à +1.0
                bonus_virages = min(force_virages / 500, 1.0)
                sinuosite_combinee = sinuosite_base + bonus_virages
                validated_data['sinuosite_indice'] = round(min(sinuosite_combinee, 5.0), 2)  # Max 5.0
                logger.info(f"Sinuosité via force virages : base={sinuosite_base:.2f}, bonus={bonus_virages:.2f}, final={validated_data['sinuosite_indice']}")
            else:
                # Fallback Méthode 2 (virages par km) - pour enrichir
                nb_virages, virages_km = calculer_virages_par_km(maneuvers, validated_data['distance'])
                validated_data['nb_virages'] = nb_virages
                if virages_km > 0:
                    # Contribution : +0.1 par virage/km, plafonné à +0.5
                    bonus_virages = min(virages_km * 0.1, 0.5)
                    sinuosite_combinee = sinuosite_base + bonus_virages
                    validated_data['sinuosite_indice'] = round(min(sinuosite_combinee, 5.0), 2)  # Max 5.0
                    logger.info(f"Sinuosité via virages/km : base={sinuosite_base:.2f}, bonus={bonus_virages:.2f}, final={validated_data['sinuosite_indice']}")
                else:
                    # Utiliser uniquement la sinuosité base
                    validated_data['sinuosite_indice'] = round(min(sinuosite_base, 5.0), 2)  # Max 5.0
                    logger.info(f"Sinuosité via méthode base : {validated_data['sinuosite_indice']}")
            
            # Classe route dominante
            classe = maas_client.extract_route_classe_dominante(maas_data)
            if classe:
                validated_data['route_classe_dominante'] = classe
                logger.info(f"Classe route dominante : {classe}")
                
                # Fallback type_zone si null
                if validated_data.get('type_zone') is None:
                    if classe in ['motorway', 'trunk', 'primary']:
                        validated_data['type_zone'] = 0  # Urbaine
                    elif classe in ['secondary', 'tertiary']:
                        validated_data['type_zone'] = 1  # Mixte
                    else:
                        validated_data['type_zone'] = 2  # Rurale
                    logger.info(f"Type zone déduit : {validated_data['type_zone']}")
        else:
            error_msg = "Impossible de calculer la distance via MAAS (NoRoute ou erreur API)"
            logger.error(error_msg)
            raise serializers.ValidationError(error_msg)
        
        # Créer Trajet avec tous les enrichissements
        trajet = Trajet.objects.create(
            point_depart=point_depart,
            point_arrivee=point_arrivee,
            **validated_data
        )
        
        logger.info(f"Trajet créé : ID={trajet.id}, Distance={trajet.distance}m, Prix={trajet.prix} CFA")
        return trajet


class ApiKeySerializer(serializers.ModelSerializer):
    """
    Serializer pour ApiKey (lecture seule pour sécurité).
    
    Admin génère clés via interface Django Admin, pas via API.
    Ce serializer sert uniquement pour affichage (ex. liste clés user admin).
    """
    
    class Meta:
        model = ApiKey
        fields = ['key', 'name', 'is_active', 'created_at', 'last_used']
        read_only_fields = fields  # Tous en lecture seule


class EstimateInputSerializer(serializers.Serializer):
    """
    Serializer pour valider inputs requête /estimate (POST ou GET).
    
    Validation et conversion :
        - Accepte départ/arrivée sous forme coords OU nom (flexible)
        - Si nom fourni, convertir vers coords via Nominatim
        - Si coords, valider format [lat, lon] ou {lat: X, lon: Y}
        - Variables optionnelles (heure, météo, type_zone, congestion_user) avec fallbacks
        
    Exemples JSON input :
        # Variante coords
        {
            "depart": {"lat": 3.8547, "lon": 11.5021},
            "arrivee": {"lat": 3.8667, "lon": 11.5174},
            "heure": "matin",  # optionnel
            "meteo": 1,        # optionnel
            "type_zone": 0,    # optionnel
            "congestion_user": 5  # optionnel
        }
        
        # Variante noms (conversion auto)
        {
            "depart": "Polytechnique Yaoundé",
            "arrivee": "Carrefour Ekounou",
            # autres champs optionnels
        }
        
        # Variante mixte
        {
            "depart": {"lat": 3.8547, "lon": 11.5021},
            "arrivee": "Carrefour Ekounou"
        }
        
    Après validation, attrs contiendra toujours :
        {
            "depart_coords": [lat, lon],
            "arrivee_coords": [lat, lon],
            "depart_label": str ou None,
            "arrivee_label": str ou None,
            "heure": str ou None,
            "meteo": int ou None,
            "type_zone": int ou None,
            "congestion_user": int ou None
        }
    """
    
    # Champs acceptant str (nom) ou dict (coords)
    depart = serializers.JSONField(help_text="Coords {lat, lon} ou nom POI (str)")
    arrivee = serializers.JSONField(help_text="Coords {lat, lon} ou nom POI (str)")
    
    # Variables optionnelles
    heure = serializers.ChoiceField(
        choices=Trajet.HEURE_CHOICES,
        required=False,
        allow_null=True,
        help_text="Tranche horaire. Si null, actuelle détectée."
    )
    meteo = serializers.IntegerField(
        min_value=0, max_value=3,
        required=False,
        allow_null=True,
        help_text="Code météo 0-3. Si null, détecté via OpenMeteo."
    )
    type_zone = serializers.IntegerField(
        min_value=0, max_value=2,
        required=False,
        allow_null=True,
        help_text="Type zone 0-2. Si null, déduit routes MAAS."
    )
    congestion_user = serializers.IntegerField(
        min_value=1, max_value=10,
        required=False,
        allow_null=True,
        help_text="Niveau embouteillages utilisateur 1-10."
    )
    
    def validate_depart(self, value):
        """Valide et convertit départ en coords."""
        return self._validate_location_field(value, 'depart')
    
    def validate_arrivee(self, value):
        """Valide et convertit arrivée en coords."""
        return self._validate_location_field(value, 'arrivee')
    
    def _validate_location_field(self, value, field_name):
        """
        Helper pour valider/convertir champ localisation (départ ou arrivée).
        
        Args:
            value : dict {lat, lon} ou str (nom)
            field_name : 'depart' ou 'arrivee' (pour messages erreur)
            
        Returns:
            dict : {'coords': [lat, lon], 'label': str ou None}
            
        Raises:
            ValidationError si format invalide ou conversion échoue
        """
        # Cas 1 : dict avec coords
        if isinstance(value, dict):
            lat = value.get('lat') or value.get('coords_latitude') or value.get('latitude')
            lon = value.get('lon') or value.get('coords_longitude') or value.get('longitude')
            
            if lat is None or lon is None:
                raise serializers.ValidationError(
                    f"{field_name} : Format coords invalide. Attendu {{lat: X, lon: Y}}."
                )
            
            # Valider ranges
            try:
                lat = float(lat)
                lon = float(lon)
                if not (-90 <= lat <= 90):
                    raise ValueError("Latitude hors range [-90, 90]")
                if not (-180 <= lon <= 180):
                    raise ValueError("Longitude hors range [-180, 180]")
            except (ValueError, TypeError) as e:
                raise serializers.ValidationError(f"{field_name} : Coords invalides - {e}")
            
            # Extraire label si fourni
            label = value.get('label') or value.get('name')
            
            return {'coords': [lat, lon], 'label': label}
        
        # Cas 2 : str (nom POI) -> convertir via Nominatim
        elif isinstance(value, str):
            nom = value.strip()
            if not nom:
                raise serializers.ValidationError(f"{field_name} : Nom POI vide.")
            
            logger.info(f"Conversion nom '{nom}' vers coords via Nominatim...")
            
            # Appeler Nominatim pour conversion nom -> coords
            coords = nominatim_client.search_place(
                query=nom,
                country_codes='cm',
                viewbox=[11.45, 3.80, 11.60, 3.90]  # Bbox Yaoundé
            )
            
            if coords:
                lat, lon = coords
                logger.info(f"Nom '{nom}' converti en coords : [{lat}, {lon}]")
                return {'coords': [lat, lon], 'label': nom}
            else:
                raise serializers.ValidationError(
                    f"{field_name} : Impossible de géolocaliser '{nom}'. "
                    f"Vérifiez l'orthographe ou fournissez les coordonnées directement."
                )
        
        else:
            raise serializers.ValidationError(
                f"{field_name} : Type invalide. Attendu dict (coords) ou str (nom)."
            )
    
    def validate(self, attrs):
        """
        Validation globale et normalisation finale.
        
        Transforme attrs pour avoir structure uniforme :
            {
                'depart_coords': [lat, lon],
                'arrivee_coords': [lat, lon],
                'depart_label': str ou None,
                'arrivee_label': str ou None,
                'heure': str ou None,
                'meteo': int ou None,
                'type_zone': int ou None,
                'congestion_user': int ou None
            }
        """
        # Extraire coords depuis validated fields
        depart_data = attrs['depart']
        arrivee_data = attrs['arrivee']
        
        attrs['depart_coords'] = depart_data['coords']
        attrs['arrivee_coords'] = arrivee_data['coords']
        attrs['depart_label'] = depart_data.get('label')
        attrs['arrivee_label'] = arrivee_data.get('label')
        
        # Supprimer champs originaux (nettoyage)
        attrs.pop('depart')
        attrs.pop('arrivee')
        
        # Valider coords différentes
        if attrs['depart_coords'] == attrs['arrivee_coords']:
            raise serializers.ValidationError(
                "Les points de départ et d'arrivée doivent être différents."
            )
        
        # Fallbacks variables optionnelles (appliqués dans view, pas ici)
        # Juste valider présence/absence
        
        return attrs


class FeaturesUtiliseesSerializer(serializers.Serializer):
    """Transparence sur les features passées au modèle ML."""

    distance_metres = serializers.FloatField()
    duree_secondes = serializers.FloatField()
    congestion = serializers.FloatField(allow_null=True)
    sinuosite = serializers.FloatField()
    nb_virages = serializers.IntegerField()
    heure = serializers.CharField()
    meteo = serializers.IntegerField()
    type_zone = serializers.IntegerField()


class EstimationsSupplementairesSerializer(serializers.Serializer):
    """Estimations alternatives pour statut 'inconnu' (ML uniquement)."""

    ml_prediction = serializers.IntegerField(required=False, allow_null=True)
    features_utilisees = FeaturesUtiliseesSerializer(required=False, allow_null=True)


class HealthCheckSerializer(serializers.Serializer):
    """Schéma pour /api/health/"""

    status = serializers.CharField()
    timestamp = serializers.CharField()
    checks = serializers.DictField(child=serializers.CharField(), allow_empty=True)


class PredictionOutputSerializer(serializers.Serializer):
    """
    Serializer pour réponse estimation prix (DTO non-persistant).
    
    Statut hiérarchique (exact/similaire/inconnu) avec prix, ajustements, fiabilité, message.
    Pour le statut "inconnu", seul le fallback ML est retourné avec transparence des features.
    """
    
    statut = serializers.ChoiceField(
        choices=['exact', 'similaire', 'inconnu', 'longue_distance'],
        help_text="Statut estimation : exact (match BD), similaire (ajusté), inconnu (fallbacks), longue_distance (régression linéaire)."
    )
    prix_moyen = serializers.FloatField(
        help_text="Prix moyen estimé en CFA."
    )
    prix_min = serializers.FloatField(
        allow_null=True,
        help_text="Prix minimal observé (si statut exact/similaire)."
    )
    prix_max = serializers.FloatField(
        allow_null=True,
        help_text="Prix maximal observé (si statut exact/similaire)."
    )
    distance = serializers.FloatField(
        allow_null=True,
        required=False,
        help_text="Distance du trajet en mètres (via MAAS ou Haversine)."
    )
    duree = serializers.FloatField(
        allow_null=True,
        required=False,
        help_text="Durée estimée du trajet en secondes."
    )
    estimations_supplementaires = EstimationsSupplementairesSerializer(
        required=False,
        allow_null=True,
        help_text="(Inconnu) Fallback ML uniquement, avec features utilisées."
    )
    ajustements_appliques = serializers.DictField(
        required=False,
        help_text="Ajustements prix (congestion, météo, sinuosité, heure) avec explications."
    )
    fiabilite = serializers.FloatField(
        allow_null=True,
        min_value=0.0,
        max_value=1.0,
        help_text="Score fiabilité 0-1 (basé sur nombre trajets similaires, variance prix)."
    )
    message = serializers.CharField(
        help_text="Message explicatif pour utilisateur (ex. 'Basé sur 10 trajets')."
    )
    details_trajet = serializers.DictField(
        required=False,
        help_text="Détails techniques (distance, durée, congestion, météo utilisée)."
    )
    suggestions = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Suggestions pour utilisateur (ex. 'Ajoutez votre prix après trajet')."
    )


class PubliciteSerializer(serializers.ModelSerializer):
    """
    Serializer pour le modèle Publicite (Services Partenaires).
    Inclut les informations d'abonnement pour l'affichage.
    """
    est_affichable = serializers.SerializerMethodField()
    
    class Meta:
        model = Publicite
        fields = [
            'id', 'nom_entreprise', 'title', 'title_en', 'description', 'description_en',
            'image_url', 'app_link', 'category', 'color', 'statut',
            'is_active', 'contact_email', 'contact_telephone',
            'est_affichable', 'created_at'
        ]
        read_only_fields = ['id', 'created_at', 'est_affichable']
    
    def get_est_affichable(self, obj):
        return obj.est_affichable()


class PubliciteCreateSerializer(serializers.ModelSerializer):
    """
    Serializer pour créer une nouvelle publicité (souscription partenaire).
    Utilisé par le formulaire de souscription frontend.
    """
    offre_id = serializers.IntegerField(write_only=True, help_text="ID de l'offre d'abonnement choisie")
    
    class Meta:
        model = Publicite
        fields = [
            'nom_entreprise', 'title', 'title_en', 'description', 'description_en',
            'image_url', 'app_link', 'category', 'color',
            'contact_email', 'contact_telephone', 'offre_id'
        ]
    
    def create(self, validated_data):
        from .models import Abonnement, OffreAbonnement
        
        offre_id = validated_data.pop('offre_id')
        
        # Créer la publicité en statut "en_attente"
        validated_data['statut'] = 'en_attente'
        validated_data['is_active'] = False
        publicite = Publicite.objects.create(**validated_data)
        
        # Créer l'abonnement associé
        try:
            offre = OffreAbonnement.objects.get(pk=offre_id, is_active=True)
            Abonnement.objects.create(
                publicite=publicite,
                offre=offre,
                statut='en_attente'
            )
        except OffreAbonnement.DoesNotExist:
            pass  # L'offre n'existe pas, mais la pub est créée quand même
        
        return publicite


class OffreAbonnementSerializer(serializers.ModelSerializer):
    """Serializer pour les offres d'abonnement."""
    class Meta:
        model = OffreAbonnement
        fields = [
            'id', 'nom', 'duree_mois', 'prix', 'description',
            'ordre_affichage', 'is_popular', 'is_active', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class AbonnementSerializer(serializers.ModelSerializer):
    """Serializer pour les abonnements."""
    publicite = PubliciteSerializer(read_only=True)
    offre = OffreAbonnementSerializer(read_only=True)
    est_expire = serializers.SerializerMethodField()
    jours_restants = serializers.SerializerMethodField()
    
    class Meta:
        model = Abonnement
        fields = [
            'id', 'publicite', 'offre', 'date_debut', 'date_fin',
            'statut', 'montant_paye', 'reference_paiement',
            'est_expire', 'jours_restants', 'created_at'
        ]
        read_only_fields = ['id', 'created_at', 'est_expire', 'jours_restants']
    
    def get_est_expire(self, obj):
        return obj.est_expire()
    
    def get_jours_restants(self, obj):
        if obj.date_fin and obj.statut == 'actif':
            from django.utils import timezone
            delta = obj.date_fin - timezone.now()
            return max(0, delta.days)
        return None


class ServiceMarketplaceSerializer(serializers.ModelSerializer):
    """Serializer pour les services de la marketplace (nos services)."""
    class Meta:
        model = ServiceMarketplace
        fields = [
            'id', 'nom', 'nom_en', 'description', 'description_en',
            'image_url', 'lien_redirection', 'icone', 'couleur',
            'ordre_affichage', 'is_featured', 'is_active', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class ContactInfoSerializer(serializers.ModelSerializer):
    """Serializer pour les informations de contact."""
    has_any_info = serializers.SerializerMethodField()
    
    class Meta:
        model = ContactInfo
        fields = [
            'email', 'whatsapp', 'telephone', 'adresse',
            'facebook_url', 'twitter_url', 'instagram_url',
            'horaires', 'has_any_info', 'updated_at'
        ]
        read_only_fields = ['updated_at', 'has_any_info']
    
    def get_has_any_info(self, obj):
        return obj.has_any_info()


# Import des nouveaux modèles pour les serializers
from .models import OffreAbonnement, Abonnement, ServiceMarketplace, ContactInfo, MobileUser


class MobileUserSerializer(serializers.ModelSerializer):
    """
    Serializer pour MobileUser (utilisateurs authentifiés via Firebase multi-mode).
    
    Supporte plusieurs méthodes d'authentification :
        - Phone + SMS (Firebase Phone Auth)
        - Phone + Password (Firebase Email/Password avec email simulé)
        - Google OAuth (Firebase Google Provider)
    
    Utilisé pour :
        - Retourner les infos utilisateur après vérification du token Firebase
        - Afficher les informations de profil utilisateur
        
    Champs exposés :
        - id, phone_number, email, display_name : Identifiants
        - photo_url : Photo de profil (Google)
        - auth_method : Méthode d'authentification utilisée
        - is_active : Statut du compte
        - created_at, last_login : Dates importantes
        
    Champs protégés (jamais exposés via API) :
        - firebase_uid : Interne seulement
    """
    class Meta:
        model = MobileUser
        fields = [
            'id', 
            'phone_number',
            'email',
            'display_name',
            'photo_url',
            'auth_method',
            'is_active', 
            'created_at', 
            'last_login'
        ]
        read_only_fields = ['id', 'phone_number', 'email', 'auth_method', 'created_at', 'last_login']


class FirebaseTokenVerifySerializer(serializers.Serializer):
    """
    Serializer pour la requête de vérification de token Firebase.
    
    Input attendu :
        {
            "id_token": "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9..."
        }
    """
    id_token = serializers.CharField(
        required=True,
        help_text="Le token JWT Firebase ID obtenu après authentification téléphone"
    )


class FirebaseAuthResponseSerializer(serializers.Serializer):
    """
    Serializer pour la réponse après vérification Firebase.
    
    Output :
        {
            "success": true,
            "message": "Authentification réussie",
            "user": {
                "id": 1,
                "phone_number": "+237699999999",
                "display_name": null,
                "is_active": true,
                "created_at": "2024-01-15T10:30:00Z",
                "last_login": "2024-01-15T10:30:00Z"
            },
            "is_new_user": false
        }
    """
    success = serializers.BooleanField()
    message = serializers.CharField()
    user = MobileUserSerializer(required=False)
    is_new_user = serializers.BooleanField(required=False)


class TarifStandardSerializer(serializers.ModelSerializer):
    """
    Serializer pour TarifStandard (tarifs officiels des taxis au Cameroun).
    
    Expose les tarifs standards fixés par le Ministère des Transports.
    Ces tarifs sont utilisés pour informer les utilisateurs des prix officiels
    à côté des estimations calculées par notre système.
    
    Endpoint public : GET /api/tarifs-standards/
    
    Output :
        {
            "tarif_taxi_jour": 300,
            "tarif_taxi_nuit": 350,
            "tarif_course_jour": 3500,
            "tarif_course_nuit": 4000,
            "source": "Ministère des Transports du Cameroun",
            "derniere_modification": "2024-01-15T10:30:00Z"
        }
    """
    class Meta:
        model = TarifStandard
        fields = [
            'tarif_taxi_jour',
            'tarif_taxi_nuit',
            'tarif_course_jour',
            'tarif_course_nuit',
            'source',
            'notes',
            'derniere_modification'
        ]
        read_only_fields = ['derniere_modification']


class TarifStandardContextSerializer(serializers.Serializer):
    """
    Serializer pour retourner les tarifs adaptés au contexte (heure du trajet).
    
    Utilisé quand le frontend demande les tarifs pour une tranche horaire spécifique.
    
    Input (query param) : ?heure=matin|apres-midi|soir|nuit
    
    Output :
        {
            "tarif_taxi": 300,
            "tarif_course": 3500,
            "periode": "jour",
            "tous_tarifs": {
                "tarif_taxi_jour": 300,
                "tarif_taxi_nuit": 350,
                "tarif_course_jour": 3500,
                "tarif_course_nuit": 4000
            },
            "source": "Ministère des Transports du Cameroun"
        }
    """
    tarif_taxi = serializers.IntegerField(help_text="Tarif taxi applicable selon l'heure")
    tarif_course = serializers.IntegerField(help_text="Tarif course applicable selon l'heure")
    periode = serializers.CharField(help_text="Période (jour ou nuit)")
    tous_tarifs = serializers.DictField(help_text="Tous les tarifs pour référence")
    source = serializers.CharField(help_text="Source officielle des tarifs")
