"""
Povo Civic Hub - Geographic Data Analysis Pipeline (ICC Edition, outdoor-sport focus)

1. ESTRAZIONE OSM AMPLIATA:
   - Downloads Nodes and Polygons (converted to centroids) via OSMnx/Overpass:
     amenity, shop, tourism, leisure, sport=* (any value, not just climbing --
     used to label sports pitches), highway=bus_stop, railway=station/halt,
     place=square, historic, office, public_transport=platform.
   - Benches and viewpoints are intentionally NOT extracted (2026-07-25
     feedback: street-furniture noise, not signal for this project's goal).
     `amenity=recycling` IS fetched, but only `recycling_type=centre` (a real
     staffed/drop-off "isola ecologica") is kept -- individual street
     recycling bins/containers are dropped as clutter (2026-07-26 feedback).
   - `amenity=parking` and off-route `tourism=information` trail signage are
     both fetched and shown on the map/table with a normal icon + popup, but
     flagged `solo_riferimento=True` (2026-07-26 feedback: "punti di cui fai
     uso e che non fanno parte del calcolo" should still be queryable) --
     they're excluded from W_cat/ICC/mix_index scoring the same way
     place_of_worship/private PoIs are (see calculate_scores_and_mixite).
     Parking is additionally used to compute a distance-to-parking
     accessibility indicator (d_parking_m, see calculate_accessibility_distances).
     `tourism=information` is flagged `solo_riferimento=False` only when it
     falls within 30m of a named trail/track way (fetch_named_hiking_routes) --
     those genuinely mark a route and count normally toward occa_score.

2. DATASET LOCALE (Circoscrizione di Povo):
   - Loads raw_data/dati_circoscrizione.geojson, drops the exact duplicate
     features present in the source export (each POI appears twice), and maps
     its Italian schema onto the pipeline's snake_case fields (indirizzo,
     orari_apertura, contatti, sito_web, accessibilita_disabili, ...).

3. DEDUPLICAZIONE E FUSIONE LOCALE <-> OSM:
   - Matches local POIs to OSM features within 25m using RapidFuzz name
     similarity (> 80%). Matches are fused (local hyper-local fields + OSM
     geometry/tags); unmatched records on either side are kept standalone.

4. ARRICCHIMENTO (Wikidata):
   - For POIs carrying an OSM `wikidata` tag with missing photo/website,
     queries the Wikidata API for P18 (image) and P856 (official website).
     Scoped to tagged features only (no geographic-proximity search: too slow
     and unreliable to run as part of a repeatable build).
   - Normalizes the OSM `opening_hours` tag into a human-readable string.
   - Sports pitches (`leisure=pitch`) get an `amenity_type` of "Campo da
     <sport>" (e.g. "Campo da pallavolo") built from the OSM `sport` tag,
     instead of the raw English word "pitch".

5. CLASSIFICAZIONE SOCIOLOGICA E INDICE DI CLASSE CIVICA (ICC):
   - 'cross_civic' (W=1.0, Oldenburg Third Places), 'residenti' (W=0.8,
     Klinenberg neighborhood infrastructure), 'occasionali' (W=0.6, outdoor/
     historic/leisure), 'pendolari' (W=0.4, academic/commuter flow hubs).
   - ICC = (0.6154*W_cat + 0.3846*A_bus) * 100 -- A_bus is a
     network-distance decay factor to the nearest bus/rail stop (pedestrian
     graph, no redundant second download). Q_data (share of key fields
     populated) is computed but no longer part of ICC. The original formula's P_park term was dropped and the
     remaining weights renormalized (parking distance is still computed as
     its own d_parking_m indicator, just no longer scored into ICC/mix_index).

6. RICALCOLO GRIGLIA H3 E MIXITE:
   - H3 resolution 10 (finer than the previous res 9, 2026-07-25 feedback).
   - Same Shannon-entropy mix_index/res_score/comm_score/occa_score as before,
     now computed over the unified, deduplicated, enriched POI set.

7. EXPORT:
   - public/data/povo_boundary.json, povo_grid.json, povo_pois.json
   - public/data/report_elaborazione.md (coverage, enrichment, ICC, anomalies)
"""

import csv
import json
import os
import re
import math
import zipfile
import numpy as np
import pandas as pd
import geopandas as gpd
import shapely
from shapely.geometry import Polygon, MultiPolygon, shape, Point
import rasterio
import h3
import networkx as nx
import osmnx as ox
import requests
from rapidfuzz import fuzz

# Paths
BOUNDARY_INPUT = "../raw_data/povo_boundary.geojson"
DTM_INPUT = "../raw_data/dtm_povo.tif"
GTFS_URBANO_INPUT = "../raw_data/google_transit_urbano_tte.zip"
GTFS_EXTRAURBANO_INPUT = "../raw_data/google_transit_extraurbano_tte.zip"
LOCAL_DATASET_INPUT = "../raw_data/dati_circoscrizione.geojson"

GRID_OUTPUT = "../public/data/povo_grid.json"
BOUNDARY_OUTPUT = "../public/data/povo_boundary.json"
POIS_OUTPUT = "../public/data/povo_pois.json"
REPORT_OUTPUT = "../public/data/report_elaborazione.md"

TARGET_CRS = "EPSG:25832"  # UTM 32N (meters)
WGS84_CRS = "EPSG:4326"

DEDUP_RADIUS_M = 25
DEDUP_NAME_THRESHOLD = 80

# Ray Oldenburg (1989), Eric Klinenberg (2018), Jane Jacobs (1961) category weights.
W_CAT = {'cross_civic': 1.0, 'residenti': 0.8, 'occasionali': 0.6, 'pendolari': 0.4}

# Per-sub_type weight for compute_raw_poi_score (mix_index/res_score/comm_score/
# occa_score input): every PoI used to count identically regardless of how much
# activity it actually draws, so a drinking fountain and a university pulled
# equal weight (2026-08-02 feedback: "ogni oggetto dovrebbe avere un peso
# diverso"). This is a deliberately small, coarse first pass -- major anchors
# that draw sustained daily footfall vs. minor street-furniture that's real but
# low-signal -- rather than a fully differentiated per-sub_type table, so the
# values stay easy to review and justify. Anything not listed keeps the
# original flat weight of 1.0.
POI_WEIGHT = {
    # Major anchors: consistently pull people in, function as a neighbourhood hub.
    'university': 1.5,
    'research_institute': 1.5,
    'school': 1.5,
    'kindergarten': 1.3,
    'supermarket': 1.5,
    'library': 1.3,
    'sports_centre': 1.5,
    'sports_hall': 1.5,
    'community_centre': 1.3,
    'townhall': 1.3,
    'station': 1.3,
    'clinic': 1.3,
    'marketplace': 1.3,
    'museum': 1.2,
    # Minor / low-signal: real destinations, but a much smaller individual draw.
    'drinking_water': 0.5,
    'public_bookcase': 0.5,
    'bbq': 0.6,
    'picnic_site': 0.6,
    'shelter': 0.5,
    'bench': 0.5,
}

# Sub-types that function as shared/third-place infrastructure regardless of
# which sociological category they happen to be bucketed into -- a "campo da
# calcio ad accesso pubblico lo possono usare tutti" (2026-07-25 feedback).
# This generalizes the old cross_civic-only cross-feed (park/garden/square/
# community_centre/public_bookcase/drinking_water/social_facility/
# association/ngo -- cross_civic's own sub-types) to also cover sport and
# leisure facilities that live under residenti/pendolari/occasionali but are
# just as usable by every other community: pitches, sports halls/centres,
# fitness stations, climbing crags, playgrounds, picnic sites, nature
# reserves, amphitheatres, museums, libraries.
PUBLIC_INTEREST_SUB_TYPES = {
    'park', 'garden', 'square', 'community_centre', 'public_bookcase', 'drinking_water',
    'social_facility', 'association', 'ngo',
    'pitch', 'sports_centre', 'sports_hall', 'fitness_station', 'climbing', 'playground',
    'picnic_site', 'nature_reserve', 'amphitheatre', 'museum', 'library',
    # amenity=bbq (2026-07-28 feedback: "aggiungi amenity=bbq fra i punti per
    # pendolari") -- same outdoor-lunch-spot role as picnic_site, so it gets
    # the exact same treatment: home category occasionali, cross-feeds every
    # axis here, and its pendolari/comm_score contribution is additionally
    # gated on the takeaway-food-within-5min-walk check below (see
    # `OUTDOOR_LUNCH_SUB_TYPES` in calculate_scores_and_mixite).
    'bbq'
}

# Icon names that represent a constructed sport facility (pitches, courts,
# sports centres) rather than an open-air natural feature like a climbing
# crag. Used to fully drop private-access ones from the dataset (2026-07-26
# feedback: "sarei per eliminarli" -- a private=access facility is even more
# restricted than a residenti-only one, since only the owner's guests can use
# it, so unlike other private PoIs (which stay on the map/table but are
# excluded from indicators, see calculate_scores_and_mixite) these shouldn't
# be shown at all). Deliberately excludes 'climbing': an outdoor crag isn't a
# constructed "impianto" in the sense the feedback meant.
SPORT_FACILITY_ICONS = {'sport', 'basketball_court', 'volleyball_court', 'tennis_court'}

# Places that hand out ready-to-eat/takeaway food: pizza al taglio, pizzerie,
# fast-food, ristoranti, bar, supermercati (2026-07-25 feedback). Used to
# gate whether a picnic area is realistically useful to pendolari on a lunch
# break -- see calculate_scores_and_mixite, where this determines
# `offre_asporto` per PoI. `shop == 'supermarket'` and the OSM `takeaway=yes`
# tag are checked separately (a supermarket sells takeaway-able food without
# being one of these amenity sub-types, and `takeaway=yes` can appear on
# other shop/amenity types this list doesn't otherwise cover).
TAKEAWAY_FOOD_SUB_TYPES = {'fast_food', 'restaurant', 'pub', 'bar', 'cafe'}

# Fields counted in the report's data-completeness section.
KEY_QUALITY_FIELDS = ['orari_apertura', 'contatti', 'image_url', 'accessibilita_disabili']
# Fields that feed ICC's Q_data term. image_url is deliberately left out
# (2026-11-24): whether someone photographed a place says nothing about its
# civic role, yet it moved ICC by ~6 points as soon as review photos arrived.
# KEY_QUALITY_FIELDS (with the photo) still drives the report's
# data-completeness counts.
ICC_QUALITY_FIELDS = ['orari_apertura', 'contatti', 'accessibilita_disabili']


def load_boundary():
    """Load boundary GeoJSON and return both WGS84 and projected EPSG:25832 GeoDataFrames."""
    print("--> Loading boundary from", BOUNDARY_INPUT)
    gdf_boundary = gpd.read_file(BOUNDARY_INPUT)
    if gdf_boundary.crs is None:
        gdf_boundary.set_crs(WGS84_CRS, inplace=True)

    gdf_wgs84 = gdf_boundary.to_crs(WGS84_CRS)
    gdf_utm = gdf_boundary.to_crs(TARGET_CRS)
    return gdf_wgs84, gdf_utm


def fetch_osm_graph_and_pois(gdf_wgs84):
    """Download pedestrian graph and exhaustive POIs/features from OSM."""
    print("--> Downloading pedestrian graph and massive POIs from OpenStreetMap...")
    poly_wgs84 = gdf_wgs84.geometry.union_all()

    # 1. Download pedestrian network
    G = ox.graph_from_polygon(poly_wgs84, network_type='walk')
    G_utm = ox.project_graph(G, to_crs=TARGET_CRS)
    print(f"    Pedestrian network retrieved: {len(G_utm.nodes)} nodes, {len(G_utm.edges)} edges.")

    # 2. Comprehensive POI tags. NOTE: viewpoints are intentionally excluded
    # (2026-07-25 feedback): street-furniture noise for this project's goal,
    # not signal. Benches (amenity=bench) were excluded for the same reason
    # until 2026-08-02, when feedback asked for them back with a proximity-
    # based twist: a bench's social role depends on where it sits, not on
    # being a bench per se -- see the BENCH_AGGREGATION_SUB_TYPES
    # reclassification in calculate_scores_and_mixite. `sport` is kept as its
    # own column even for `leisure=pitch` features (not just climbing) so
    # pitches can be labelled "Campo da <sport>" instead of the raw OSM word
    # "pitch". `parking` and `recycling` ARE fetched, but
    # classify_and_transform_pois flags them `solo_riferimento=True` (or, for
    # recycling, drops non-`recycling_type=centre` ones entirely) so they
    # never feed W_cat/ICC/mix_index -- see the module docstring and
    # calculate_accessibility_distances (d_parking_m).
    tags = {
        'amenity': [
            'university', 'research_institute', 'library', 'school', 'kindergarten',
            'pharmacy', 'post_office', 'townhall', 'community_centre', 'social_facility',
            'cafe', 'restaurant', 'pub', 'bar', 'canteen', 'fast_food', 'bank', 'atm',
            'public_bookcase', 'drinking_water', 'shelter', 'place_of_worship',
            'theatre', 'arts_centre', 'parking', 'recycling', 'marketplace',
            'fire_station', 'clinic', 'doctors', 'bbq', 'bench'
        ],
        'shop': [
            'supermarket', 'bakery', 'convenience', 'butcher', 'greengrocer', 'chemist', 'books',
            'copyshop', 'beauty', 'hairdresser', 'deli'
        ],
        'tourism': [
            'information', 'picnic_site', 'alpine_hut', 'wilderness_hut',
            'guest_house', 'hotel', 'attraction', 'museum', 'artwork', 'chalet', 'camp_site'
        ],
        'leisure': ['park', 'playground', 'sports_centre', 'pitch', 'garden', 'nature_reserve', 'amphitheatre', 'sports_hall', 'fitness_station'],
        'sport': True,
        'highway': ['bus_stop'],
        'railway': ['station', 'halt'],
        'place': ['square'],
        'historic': ['fort', 'castle', 'monument', 'memorial', 'archaeological_site', 'ruins', 'trench'],
        'office': ['research', 'educational_institution', 'association', 'ngo', 'it'],
        # 'stop_position' nodes duplicate the bus_stop/platform representation of
        # the same physical stop and are routing-only infra, not shown on the map.
        'public_transport': ['platform']
    }

    try:
        raw_pois = ox.features_from_polygon(poly_wgs84, tags=tags)
        if raw_pois.crs is None:
            raw_pois.set_crs(WGS84_CRS, inplace=True)
        raw_pois_utm = raw_pois.to_crs(TARGET_CRS)
        print(f"    Raw POIs/features fetched: {len(raw_pois_utm)}")
    except Exception as e:
        print("    Warning querying POIs:", e)
        raw_pois_utm = gpd.GeoDataFrame(geometry=[], crs=TARGET_CRS)

    return G_utm, raw_pois_utm


def fetch_named_hiking_routes(gdf_wgs84):
    """
    Download named trail/track ways (highway=path/track/footway/bridleway with
    a name) and return a single buffered UTM polygon (30m) used to keep only
    the `tourism=information` signage that actually sits on a named route --
    everywhere else those points are noise (2026-07-25 feedback).

    NOTE: OSM route=hiking/running *relations* would be the more "correct"
    source, but osmnx's features_from_polygon can't resolve route relations
    into geometries in this area (returns "no matching features" even for any
    route=* at all) -- named trail/track ways are used instead, which osmnx
    fetches natively as LineStrings.
    """
    print("--> Downloading named trail/track ways (to filter trail signage)...")
    poly_wgs84 = gdf_wgs84.geometry.union_all()
    try:
        trails = ox.features_from_polygon(poly_wgs84, tags={'highway': ['path', 'track', 'footway', 'bridleway']})
    except Exception as e:
        print("    Warning querying trails:", e)
        return None

    if len(trails) == 0 or 'name' not in trails.columns:
        print("    No named trail/track ways found.")
        return None

    named = trails[trails['name'].notna()]
    if len(named) == 0:
        print("    Trail ways found but none carry a name.")
        return None

    if named.crs is None:
        named.set_crs(WGS84_CRS, inplace=True)
    named_utm = named.to_crs(TARGET_CRS)
    buffer_poly = named_utm.geometry.buffer(30).union_all()
    print(f"    Found {len(named_utm)} named trail/track ways; built a 30m trail-signage buffer.")
    return buffer_poly


# Stock photo fallback for sub_types that are real, physical, photographable
# places but are anonymous OSM nodes with no name/Wikidata entry of their own
# to enrich a photo from (2026-07-25 feedback: "per le immagini di area
# fitness vorrei una foto, pesca dalla rete"). Sourced from Wikimedia Commons
# (Category:Outdoor gyms), reachable and CC-licensed like the other Commons
# photos this pipeline already links to.
DEFAULT_IMAGE_BY_SUB_TYPE = {
    'fitness_station': 'https://commons.wikimedia.org/wiki/Special:FilePath/Bench%20press%20at%20an%20outdoor%20fitness%20station.jpg',
    # Generic indoor gym/sports-hall interior (2026-08-02 feedback: "recupera
    # anche le fotografie" for leisure=sports_hall PoIs like the newly-added
    # Povo gyms, which are anonymous OSM ways with no Wikidata entry to pull
    # a photo from). CC BY-SA 4.0, Wikimedia Commons.
    'sports_hall': 'https://commons.wikimedia.org/wiki/Special:FilePath/Gymnastikksal%20Selfors%2020200329%20151709.jpg',
}

# Maps (osm_key, osm_value) pairs to a MapLibre-renderable icon name. Checked in
# priority order (historic > amenity > tourism > leisure > highway > railway) since
# a POI can carry tags from more than one of these keys at once.
ICON_MAP = {
    ('historic', 'fort'): 'castle',
    ('historic', 'castle'): 'castle',
    ('historic', 'monument'): 'monument',
    ('historic', 'memorial'): 'monument',
    ('historic', 'archaeological_site'): 'ruins',
    ('historic', 'ruins'): 'ruins',
    ('historic', 'trench'): 'ruins',
    ('amenity', 'theatre'): 'theater',
    ('amenity', 'arts_centre'): 'theater',
    ('amenity', 'restaurant'): 'restaurant',
    ('amenity', 'cafe'): 'cafe',
    ('amenity', 'pub'): 'cafe',
    ('amenity', 'bar'): 'cafe',
    ('amenity', 'fast_food'): 'cafe',
    ('amenity', 'canteen'): 'canteen',
    ('amenity', 'public_bookcase'): 'library',
    ('amenity', 'library'): 'library',
    ('amenity', 'university'): 'college',
    ('amenity', 'research_institute'): 'college',
    ('amenity', 'drinking_water'): 'drinking_water',
    ('amenity', 'bench'): 'bench',
    ('tourism', 'museum'): 'museum',
    ('tourism', 'attraction'): 'attraction',
    ('tourism', 'artwork'): 'attraction',
    ('tourism', 'information'): 'information',
    ('tourism', 'picnic_site'): 'park',
    ('tourism', 'hotel'): 'hotel',
    ('tourism', 'guest_house'): 'hotel',
    ('tourism', 'chalet'): 'hotel',
    ('tourism', 'camp_site'): 'hotel',
    ('tourism', 'alpine_hut'): 'hotel',
    ('tourism', 'wilderness_hut'): 'hotel',
    ('leisure', 'amphitheatre'): 'theater',
    ('leisure', 'park'): 'park',
    ('leisure', 'garden'): 'park',
    ('leisure', 'pitch'): 'sport',
    ('leisure', 'sports_centre'): 'sport',
    ('leisure', 'sports_hall'): 'sports_hall',
    ('leisure', 'playground'): 'playground',
    ('leisure', 'nature_reserve'): 'nature_reserve',
    ('leisure', 'fitness_station'): 'fitness_station',
    ('highway', 'bus_stop'): 'bus',
    ('railway', 'station'): 'bus',
    ('railway', 'halt'): 'bus',
    ('public_transport', 'platform'): 'bus',
    ('sport', 'climbing'): 'climbing',
    # Sport-specific pitch icons (2026-07-25 feedback) -- checked before
    # `sport` falls through to the generic ('leisure', 'pitch'): 'sport'
    # mapping below, since `assign_icon_name` tries the `sport` key ahead of
    # `leisure` in its priority order.
    ('sport', 'basketball'): 'basketball_court',
    ('sport', 'volleyball'): 'volleyball_court',
    ('sport', 'tennis'): 'tennis_court',
    # Every other common `sport=*` value gets its own recognizable icon too
    # (2026-07-28 feedback: "dammi l'icona corretta di ogni sport: chess =
    # scacchi, tennis table = ping pong ecc.") instead of collapsing onto the
    # generic ball-icon fallback in assign_icon_name. padel/beachvolleyball/
    # futsal/fitness reuse the closest existing court/icon rather than adding
    # a near-duplicate glyph.
    ('sport', 'table_tennis'): 'table_tennis',
    ('sport', 'chess'): 'chess',
    ('sport', 'athletics'): 'athletics',
    ('sport', 'skateboard'): 'skateboard',
    ('sport', 'rugby'): 'rugby',
    ('sport', 'baseball'): 'baseball',
    ('sport', 'cricket'): 'cricket',
    ('sport', 'hockey'): 'hockey',
    ('sport', 'gymnastics'): 'gymnastics',
    ('sport', 'american_football'): 'american_football',
    ('sport', 'bocce'): 'bocce',
    ('sport', 'boules'): 'bocce',
    ('sport', 'padel'): 'tennis_court',
    ('sport', 'beachvolleyball'): 'volleyball_court',
    ('sport', 'fitness'): 'fitness_station',
    ('shop', 'copyshop'): 'copyshop',
    ('shop', 'supermarket'): 'supermarket',
    ('shop', 'bakery'): 'bakery',
    ('shop', 'convenience'): 'convenience',
    ('shop', 'butcher'): 'butcher',
    ('shop', 'greengrocer'): 'greengrocer',
    ('shop', 'chemist'): 'pharmacy',
    ('shop', 'books'): 'books',
    ('shop', 'beauty'): 'beauty',
    ('shop', 'hairdresser'): 'hairdresser',
    ('shop', 'deli'): 'deli',
    ('office', 'association'): 'association',
    ('office', 'ngo'): 'association',
    ('office', 'research'): 'college',
    ('office', 'educational_institution'): 'college',
    ('office', 'it'): 'office_it',
    # Civic/"Luoghi Pubblici" building types that used to all collapse onto the
    # generic gray marker/info pin, making a church indistinguishable from a
    # town hall on the map (2026-07-26 feedback: keep the gray background --
    # these aren't tied to one social-function color the way e.g. sport is --
    # but give each its own glyph so the icon itself says what the place is).
    ('amenity', 'place_of_worship'): 'place_of_worship',
    ('amenity', 'community_centre'): 'community_centre',
    ('amenity', 'townhall'): 'townhall',
    ('amenity', 'social_facility'): 'social_facility',
    ('amenity', 'shelter'): 'shelter',
    ('place', 'square'): 'square',
    # Reference-only PoIs (2026-07-26 feedback): shown with their own icon +
    # popup even though they're excluded from indicator scoring (see
    # `solo_riferimento` in classify_and_transform_pois).
    ('amenity', 'parking'): 'parking',
    ('amenity', 'recycling'): 'recycling',
    # Neighbourhood-service icons that were fetched from OSM but still fell
    # back to the generic 'marker' pin, indistinguishable from an unclassified
    # feature (2026-07-26 feedback: "mancano ancora icone" -- audited every
    # tag this pipeline fetches against ICON_MAP and filled every gap, not
    # just the examples given).
    ('amenity', 'school'): 'school',
    ('amenity', 'kindergarten'): 'kindergarten',
    ('amenity', 'pharmacy'): 'pharmacy',
    ('amenity', 'post_office'): 'post_office',
    ('amenity', 'bank'): 'bank',
    ('amenity', 'atm'): 'atm',
    ('amenity', 'marketplace'): 'market',
    ('amenity', 'fire_station'): 'fire_station',
    ('amenity', 'clinic'): 'clinic',
    ('amenity', 'doctors'): 'clinic',
    ('amenity', 'bbq'): 'bbq',
}


def assign_icon_name(historic, amenity, tourism, leisure, highway, railway,
                      sport='nan', office='nan', shop='nan', public_transport='nan', place='nan'):
    """Pick a MapLibre icon name for a POI from its OSM tags, with a 'marker' fallback."""
    for key, value in [
        ('historic', historic), ('amenity', amenity), ('tourism', tourism),
        ('sport', sport), ('office', office), ('shop', shop),
        ('leisure', leisure), ('highway', highway), ('railway', railway),
        ('public_transport', public_transport), ('place', place)
    ]:
        if value != 'nan' and (key, value) in ICON_MAP:
            return ICON_MAP[(key, value)]
    # Any other sport=* value (e.g. table_tennis, athletics, multi) not
    # specifically mapped above still deserves the generic sport icon rather
    # than the plain marker pin (2026-07-26 feedback: audited every PoI that
    # still fell back to 'marker' on a real pipeline run).
    if sport != 'nan':
        return 'sport'
    return 'marker'


# Sociological rationale attached to every POI, keyed by its assigned category.
SOCIAL_FUNCTION_BY_CATEGORY = {
    'cross_civic': (
        "Terzo Luogo (Oldenburg). Spazio aperto e inclusivo per la nascita di "
        "relazioni informali e capitale sociale."
    ),
    'residenti': (
        "Infrastruttura di Vicinato (Klinenberg / Jacobs). Garantisce i servizi "
        "primari e il presidio vigile della strada."
    ),
    'pendolari': (
        "Hub di Flusso Accademico. Spazio funzionale allo studio e alla mobilità "
        "quotidiana di studenti e lavoratori."
    ),
    'occasionali': (
        "Attrattore Eco-Ricreativo. Promuove il benessere attivo, lo sport all'aperto "
        "e la valorizzazione del paesaggio."
    ),
}


# Italian translation for a POI's raw OSM sub_type value, used to build
# `amenity_type`. Mirrors src/config/mapConfig.js's SUB_TYPE_LABELS -- kept in
# sync by hand since Python and the frontend don't share a single source of
# truth; update both when adding a new OSM tag value (2026-07-25 feedback:
# raw English tag names like "drinking_water" shouldn't reach the UI).
AMENITY_TYPE_LABELS_IT = {
    'fort': 'Forte / Sito Storico',
    'castle': 'Castello',
    'monument': 'Monumento',
    'memorial': 'Monumento Commemorativo',
    'archaeological_site': 'Sito Archeologico',
    'ruins': 'Rovine',
    'museum': 'Museo',
    'attraction': 'Attrazione Turistica',
    'artwork': "Opera d'Arte Pubblica",
    'viewpoint': 'Punto Panoramico',
    'picnic_site': 'Area Picnic',
    'guest_house': 'Agriturismo',
    'hotel': 'Hotel',
    'chalet': 'Chalet',
    'camp_site': 'Campeggio',
    'alpine_hut': 'Rifugio Alpino',
    'theatre': 'Teatro',
    'arts_centre': 'Centro Culturale',
    'cafe': 'Caffè',
    'restaurant': 'Ristorante',
    'pub': 'Pub',
    'bar': 'Bar',
    'fast_food': 'Fast Food',
    'public_bookcase': 'Bookcrossing',
    'community_centre': 'Centro Civico',
    'drinking_water': 'Fontanella',
    'bench': 'Panchina',
    'shelter': 'Riparo',
    'townhall': 'Municipio',
    'social_facility': 'Servizio Sociale',
    'place_of_worship': 'Luogo di Culto',
    'square': 'Piazza',
    'university': 'Università',
    'research_institute': 'Istituto di Ricerca',
    'library': 'Biblioteca',
    'canteen': 'Mensa',
    'parking': 'Parcheggio',
    'bus_stop': 'Fermata Bus',
    'station': 'Stazione',
    'halt': 'Fermata Ferroviaria',
    'park': 'Parco Pubblico',
    'garden': 'Giardino Pubblico',
    'copyshop': 'Copisteria',
    'beauty': 'Centro Estetico',
    'hairdresser': 'Parrucchiere',
    'deli': 'Gastronomia',
    'association': 'Associazione / Circolo',
    'ngo': 'Associazione / ONG',
    'wilderness_hut': 'Bivacco',
    'trench': 'Trincea Storica',
    'market': 'Mercato Settimanale',
    'historic': 'Stoi Militari',
    'sports_centre': 'Centro Sportivo',
    'bank': 'Banca',
    'climbing': "Falesia d'Arrampicata",
    'fitness_station': 'Area Fitness',
    'footway': 'Percorso Pedonale',
    'kindergarten': "Asilo Nido / Scuola dell'Infanzia",
    'platform': 'Fermata Bus',
    'post_office': 'Ufficio Postale',
    'school': 'Scuola',
    'sports_hall': 'Palestra',
    'recycling': 'Isola Ecologica',
    'playground': 'Parco Giochi',
    'information': 'Punto Informativo',
    'it': 'Azienda ICT',
    'research': 'Ufficio di Ricerca',
    'educational_institution': 'Istituto Formativo',
    # Added 2026-07-26 -- these OSM tags were already fetched (or newly added
    # to the fetch list, see fetch_osm_graph_and_pois) but had no Italian
    # label, so they fell back to a raw/title-cased English word in the UI.
    'pharmacy': 'Farmacia',
    'supermarket': 'Supermercato',
    'convenience': 'Minimarket',
    'butcher': 'Macelleria',
    'greengrocer': 'Fruttivendolo',
    'chemist': 'Drogheria',
    'books': 'Libreria',
    'atm': 'Bancomat',
    'marketplace': 'Mercato Rionale',
    'fire_station': 'Vigili del Fuoco',
    'clinic': 'Ambulatorio Medico',
    'doctors': 'Studio Medico',
    'nature_reserve': 'Riserva Naturale',
    'bbq': 'Area Barbecue',
    'bakery': 'Panificio',
    'table_tennis': 'Campo da ping pong',
}


def format_amenity_type(sub_type):
    """Italian label for a raw OSM sub_type value, e.g. 'drinking_water' -> 'Fontanella'."""
    if not sub_type or sub_type == 'nan':
        return ''
    if sub_type in AMENITY_TYPE_LABELS_IT:
        return AMENITY_TYPE_LABELS_IT[sub_type]
    return sub_type.replace('_', ' ').title()


# OSM `sport` tag value -> Italian sport name, used to turn the raw word
# "pitch" into "Campo da <sport>" (2026-07-25 feedback).
SPORT_NAME_IT = {
    'soccer': 'calcio', 'multi': 'sport misti', 'basketball': 'basket',
    'volleyball': 'pallavolo', 'tennis': 'tennis', 'table_tennis': 'ping pong',
    'athletics': 'atletica', 'skateboard': 'skateboard', 'climbing': 'arrampicata',
    'beachvolleyball': 'beach volley', 'bocce': 'bocce', 'boules': 'bocce',
    'padel': 'padel', 'futsal': 'calcetto', 'american_football': 'football americano',
    'rugby': 'rugby', 'baseball': 'baseball', 'cricket': 'cricket', 'hockey': 'hockey',
    'fitness': 'fitness', 'gymnastics': 'ginnastica', 'chess': 'scacchi'
}


def format_pitch_label(sport):
    """Build a 'Campo da <sport>' label from an OSM `sport` tag value."""
    if not sport or sport == 'nan':
        return 'Campo Sportivo'
    it_name = SPORT_NAME_IT.get(sport, sport.replace('_', ' '))
    return f'Campo da {it_name}'


# Affittacamere, guest house, hotel and agriturismi are all the same kind of
# thing to a visitor -- a place to sleep -- so they're unified under one
# "Tipo di Servizio" label rather than split by OSM's `tourism=guest_house`
# vs `tourism=hotel` vs the `guest_house=agritourism/bed_and_breakfast/...`
# sub-tag (2026-07-25 feedback: "vanno sotto la stessa categoria"). Covers
# every sub_type in ACCOMMODATION_SUB_TYPES; sub_type/osm_tag still keep the
# precise underlying OSM value if that distinction is ever needed again.
ACCOMMODATION_LABEL_IT = 'Struttura Ricettiva'
ACCOMMODATION_SUB_TYPES = {'guest_house', 'hotel'}


OPENING_HOURS_DAY_MAP = {'Mo': 'Lun', 'Tu': 'Mar', 'We': 'Mer', 'Th': 'Gio', 'Fr': 'Ven', 'Sa': 'Sab', 'Su': 'Dom'}


def normalize_opening_hours(raw):
    """Lightly normalize an OSM `opening_hours` tag into an Italian-readable string."""
    if not raw or raw == 'nan':
        return ''
    text = raw
    for en, it in OPENING_HOURS_DAY_MAP.items():
        text = re.sub(rf'\b{en}\b', it, text)
    return text.replace(';', ' · ').strip()


# OSM `access=*` values that mean "not open to the general public" (2026-07-25
# feedback: a PoI's sociological category shouldn't be the only signal --
# e.g. a publicly-accessible football pitch is useful to every community, not
# just the one its category happens to bucket it into). Anything else,
# including no `access` tag at all, is treated as public per the same
# feedback ("se non c'è assumi public"). `customers`/`customers_only` was
# dropped from this set 2026-08-02: "tutti gli impianti sportivi sono
# access=customers e non sono tanto diversi dagli accessi al supermercato" --
# anyone can walk in and become a customer (unlike `private`, which really
# does mean a closed guest/owner list), and a supermarket carries the exact
# same implicit condition without ever being tagged for it. Only `private`
# and `no` remain genuinely restricted.
RESTRICTED_ACCESS_VALUES = {'private', 'no'}


def compute_accesso_pubblico(access_raw):
    """True unless OSM's `access` tag explicitly restricts entry (see RESTRICTED_ACCESS_VALUES)."""
    value = str(access_raw).strip().lower()
    if value in ('', 'nan', 'none'):
        return True
    return value not in RESTRICTED_ACCESS_VALUES


def classify_and_transform_pois(raw_pois_utm, named_routes_buffer=None):
    """
    Transform polygon POIs to centroids in EPSG:25832, assign category, name, sub_type,
    osm_tag, icon_name, sociological/ICC metadata, and return GeoDataFrames in
    EPSG:25832 and EPSG:4326. Individual recycling bins (recycling_type != 'centre')
    are dropped entirely. Parking and off-route `tourism=information` signage (outside
    `named_routes_buffer`) are kept but flagged `solo_riferimento=True` -- shown on the
    map/table with their own icon and popup, excluded from indicator scoring
    (see calculate_scores_and_mixite).
    """
    print("--> Classifying POIs and converting polygon geometries to centroids...")
    empty_cols = [
        'id', 'osm_id', 'name', 'category', 'sub_type', 'osm_tag', 'icon_name', 'amenity_type',
        'social_function', 'image_url', 'indirizzo', 'orari_apertura', 'contatti',
        'sito_web', 'accessibilita_disabili', 'source', 'wikidata_id', 'wikipedia_title',
        'accesso_pubblico', 'offre_asporto', 'solo_riferimento', 'geometry'
    ]
    if len(raw_pois_utm) == 0:
        empty_gdf_utm = gpd.GeoDataFrame(columns=empty_cols, crs=TARGET_CRS)
        empty_gdf_wgs84 = gpd.GeoDataFrame(columns=empty_cols, crs=WGS84_CRS)
        return empty_gdf_utm, empty_gdf_wgs84

    # Convert polygon/multipolygon geometries to centroids in metric UTM 32N
    centroids_utm = raw_pois_utm.geometry.centroid
    gdf_pts_utm = gpd.GeoDataFrame(raw_pois_utm.drop(columns=['geometry']), geometry=centroids_utm, crs=TARGET_CRS)
    gdf_pts_wgs84 = gdf_pts_utm.to_crs(WGS84_CRS)

    # Bus stop locations, used below to recognize an amenity=shelter as a bus
    # stop's pensilina rather than generic civic infrastructure (2026-07-25
    # feedback) when it doesn't carry the (rarer) shelter_type=public_transport
    # tag itself.
    BUS_SHELTER_RADIUS_M = 15.0
    if 'highway' in gdf_pts_utm.columns:
        bus_stop_geoms = gdf_pts_utm.loc[gdf_pts_utm['highway'] == 'bus_stop', 'geometry']
    else:
        bus_stop_geoms = gpd.GeoSeries([], crs=TARGET_CRS)

    poi_records_utm = []
    poi_records_wgs84 = []

    n_signage_reference_only = 0
    n_parking_reference_only = 0
    n_recycling_dropped = 0
    n_private_access_dropped = 0
    for idx, row in gdf_pts_utm.iterrows():
        pt_utm = row.geometry
        pt_wgs84 = gdf_pts_wgs84.loc[idx].geometry
        if pt_utm is None or pt_utm.is_empty:
            continue

        # Anything explicitly tagged access=private is dropped entirely --
        # not shown, not calculated (2026-07-28 feedback: "dove un oggetto ha
        # il tag access=private non devi considerarlo"). This is stricter than
        # `accesso_pubblico`/RESTRICTED_ACCESS_VALUES below (which also treats
        # access=no/customers as non-public but still keeps those PoIs visible
        # on the map/table, just excluded from indicator scoring) and applies
        # to every fetched tag/category alike -- including amenity=parking,
        # which used to always stay in the dataset regardless of access.
        if str(row.get('access', '')).strip().lower() == 'private':
            n_private_access_dropped += 1
            continue

        amenity = str(row.get('amenity', ''))
        shop = str(row.get('shop', ''))
        leisure = str(row.get('leisure', ''))
        office = str(row.get('office', ''))
        highway = str(row.get('highway', ''))
        tourism = str(row.get('tourism', ''))
        railway = str(row.get('railway', ''))
        place = str(row.get('place', ''))
        historic = str(row.get('historic', ''))
        sport = str(row.get('sport', ''))
        public_transport = str(row.get('public_transport', ''))
        wikidata = str(row.get('wikidata', ''))
        wikipedia = str(row.get('wikipedia', ''))
        opening_hours = str(row.get('opening_hours', ''))
        takeaway_tag = str(row.get('takeaway', '')).lower()
        recycling_type = str(row.get('recycling_type', '')).lower()
        cuisine = str(row.get('cuisine', '')).lower()
        accesso_pubblico = compute_accesso_pubblico(row.get('access', ''))
        # OSM's own `website` (falling back to `contact:website`) straight into
        # the info-card field -- previously left blank for every OSM-sourced
        # PoI and only ever filled later by the Wikidata enrichment step
        # (2026-07-28 feedback: "sei nei tag trovi website aggiungilo nella
        # scheda informativa" -- e.g. CNR-IFN Trento / HIT carry it directly).
        website = str(row.get('website', ''))
        if website == 'nan' or not website:
            website = str(row.get('contact:website', ''))
        if website == 'nan':
            website = ''

        # Address, built straight from OSM's own addr:street/addr:housenumber
        # tags (2026-08-10 feedback: previously left blank for every
        # OSM-sourced PoI even when OSM had the data). CAP/comune are never
        # read from addr:postcode/addr:city -- format_indirizzo always uses
        # the fixed CAP_TRENTO/COMUNE_TRENTO constants instead (see there).
        addr_street = str(row.get('addr:street', ''))
        if addr_street == 'nan':
            addr_street = ''
        addr_housenumber = str(row.get('addr:housenumber', ''))
        if addr_housenumber == 'nan':
            addr_housenumber = ''
        indirizzo = format_indirizzo(addr_street, addr_housenumber)

        name = str(row.get('name', ''))
        if name == 'nan':
            name = ''

        # An amenity=shelter can mean very different things -- a bus stop's
        # pensilina, an open-air civic third-place shelter, a small enclosed
        # mountain/trail hut you could actually take cover in overnight, a
        # freestanding open-sided pavilion (gazebo), or an attached/simple
        # roof with no walls (tettoia) -- and OSM's own `shelter_type` sub-tag
        # is what actually distinguishes these (2026-07-26 feedback: "devi
        # capire quando sei davanti ad una pensilina dell'autobus ... o
        # davanti ad un rifugio"; 2026-08-02 feedback: "gazebo, pensiline
        # dell'autobus, bivacchi di montagna, baite, tettoie ... sono molto
        # diverse fra loro" for the category split, then "se è una pensilina
        # scrivi 'pensilina' se è un gazebo scrivi 'gazebo' se è un bivacco
        # scrivi 'bivacco' ... non scrivere 'pensilina/rifugio'" -- each gets
        # its own exact single-word label below, no more combined "X / Y"
        # names). Checked in this order: explicit shelter_type=public_transport,
        # then proximity to a mapped bus stop (shelter_type is often left
        # blank even on real bus shelters), then bivacco/gazebo/tettoia
        # shelter_type values. A shelter with NO shelter_type tag at all can't
        # be told apart from tags alone -- it falls through to the generic
        # "Riparo" bucket below, and needs shelter_type added on OSM to be
        # recognized here.
        BIVACCO_SHELTER_TYPES = {'basic_hut', 'rock_shelter'}
        GAZEBO_SHELTER_TYPES = {'gazebo', 'picnic_shelter', 'sun_shelter'}
        TETTOIA_SHELTER_TYPES = {'lean_to', 'weather_shelter', 'field_shelter'}
        is_bus_shelter = False
        is_outdoor_shelter = False
        is_bivacco_shelter = False
        is_gazebo_shelter = False
        is_tettoia_shelter = False
        if amenity == 'shelter':
            shelter_type = str(row.get('shelter_type', '')).lower()
            if shelter_type == 'public_transport':
                is_bus_shelter = True
            elif len(bus_stop_geoms) > 0 and bus_stop_geoms.distance(pt_utm).min() <= BUS_SHELTER_RADIUS_M:
                is_bus_shelter = True
            elif shelter_type in BIVACCO_SHELTER_TYPES:
                is_outdoor_shelter = True
                is_bivacco_shelter = True
            elif shelter_type in GAZEBO_SHELTER_TYPES:
                is_outdoor_shelter = True
                is_gazebo_shelter = True
            elif shelter_type in TETTOIA_SHELTER_TYPES:
                is_outdoor_shelter = True
                is_tettoia_shelter = True

        # Individual street recycling bins/containers are noise; only a real
        # staffed/drop-off "isola ecologica" (recycling_type=centre) is kept
        # (2026-07-26 feedback).
        if amenity == 'recycling' and recycling_type != 'centre':
            n_recycling_dropped += 1
            continue

        # Parking feeds the distance-to-parking accessibility indicator
        # (calculate_accessibility_distances reads it straight from
        # raw_pois_utm) and generic off-route trail signage is otherwise just
        # clutter (2026-07-25 feedback: too many points on mountain trails) --
        # neither represents a neighbourhood service in its own right, so both
        # are marked `solo_riferimento` below and excluded from indicator
        # scoring (see calculate_scores_and_mixite), but they're still shown
        # on the map/table with their own icon and a query popup (2026-07-26
        # feedback: "punti di cui fai uso e che non fanno parte del calcolo"
        # should still be identifiable).
        is_reference_only_parking = amenity == 'parking'
        on_named_route = tourism == 'information' and named_routes_buffer is not None and named_routes_buffer.contains(pt_utm)
        is_reference_only_signage = tourism == 'information' and not on_named_route
        solo_riferimento = is_reference_only_parking or is_reference_only_signage
        if is_reference_only_parking:
            n_parking_reference_only += 1
        if is_reference_only_signage:
            n_signage_reference_only += 1

        # Classification Logic
        # 1. Cross / Civic (Luoghi Pubblici) -- an unnamed amenity=shelter that's
        # actually a bus-stop shelter is NOT third-place civic infrastructure,
        # it's transit infra, so it's carved out here and picked up by the
        # pendolari branch below instead (2026-07-25 feedback); an outdoor/
        # hiking-hut shelter is carved out too, picked up by the occasionali
        # branch instead (2026-07-26 feedback).
        is_cross_civic_amenity = (
            amenity in ['public_bookcase', 'community_centre', 'drinking_water', 'shelter', 'townhall', 'social_facility', 'place_of_worship', 'marketplace']
            and not (amenity == 'shelter' and (is_bus_shelter or is_outdoor_shelter))
        )
        if (is_cross_civic_amenity or
            leisure in ['park', 'garden'] or
            place == 'square' or
            office in ['association', 'ngo']):
            category = 'cross_civic'
            sub_type = (amenity if amenity != 'nan' else
                        (leisure if leisure != 'nan' else
                         (place if place != 'nan' else office)))
            osm_tag = (f'amenity={amenity}' if amenity != 'nan' else
                       (f'leisure={leisure}' if leisure != 'nan' else
                        (f'place={place}' if place != 'nan' else f'office={office}')))

        # 2. Pendolari (Campus UniTN/FBK, biblioteche, mense, TPL, copisterie,
        #    uffici/aziende ICT -- office=it, come le altre sedi di ricerca,
        #    pensiline delle fermate -- amenity=shelter riconosciuto come
        #    tale, 2026-07-25 feedback)
        elif (amenity in ['university', 'research_institute', 'library', 'canteen'] or
              (amenity == 'shelter' and is_bus_shelter) or
              shop == 'copyshop' or
              highway == 'bus_stop' or
              railway in ['station', 'halt'] or
              public_transport == 'platform' or
              office in ['research', 'educational_institution', 'it']):
            category = 'pendolari'
            # NOTE: `office` was previously missing from this fallback chain,
            # so an office-only POI (no amenity/shop/highway/railway/
            # public_transport) would end up with sub_type/osm_tag == 'nan'.
            # `public_transport` is checked *before* `highway` here (2026-07-25
            # feedback: "i percorsi pedonali sono fermate dell'autobus") --
            # a bus platform mapped as a way often carries an incidental
            # highway=footway tag alongside public_transport=platform, and
            # without this ordering it showed up mislabeled as "Percorso
            # Pedonale" instead of the bus platform it actually is.
            sub_type = (amenity if amenity != 'nan' else
                        (shop if shop != 'nan' else
                         (public_transport if public_transport != 'nan' else
                          (highway if highway != 'nan' else
                           (railway if railway != 'nan' else office)))))
            osm_tag = (f'amenity={amenity}' if amenity != 'nan' else
                       (f'shop={shop}' if shop != 'nan' else
                        (f'public_transport={public_transport}' if public_transport != 'nan' else
                         (f'highway={highway}' if highway != 'nan' else
                          (f'railway={railway}' if railway != 'nan' else f'office={office}')))))

        # 3. Occasionali (forti/castelli, monumenti/trincee, teatri/anfiteatri, musei/
        #    attrazioni, falesie, bivacchi, sentieri, punti panoramici, picnic, ristorazione,
        #    rifugi/ripari escursionistici -- amenity=shelter con shelter_type di tipo
        #    outdoor, 2026-07-26 feedback)
        elif (historic != 'nan' or
              amenity in ['cafe', 'restaurant', 'pub', 'bar', 'fast_food', 'theatre', 'arts_centre', 'bbq'] or
              (amenity == 'shelter' and is_outdoor_shelter) or
              tourism != 'nan' or
              leisure in ['nature_reserve', 'amphitheatre'] or
              sport == 'climbing'):
            category = 'occasionali'
            sub_type = (historic if historic != 'nan' else
                        (tourism if tourism != 'nan' else
                         (amenity if amenity != 'nan' else
                          (sport if sport != 'nan' else leisure))))
            osm_tag = (f'historic={historic}' if historic != 'nan' else
                       (f'tourism={tourism}' if tourism != 'nan' else
                        (f'amenity={amenity}' if amenity != 'nan' else
                         (f'sport={sport}' if sport != 'nan' else f'leisure={leisure}'))))

        # 4. Residenti (Servizi vicinato, scuole, farmacie, alimentari, estetica, parco giochi).
        # `sport` is the last resort in the chain -- catches a bare sport=*
        # node/way with no amenity/shop/leisure tag of its own (2026-07-26
        # feedback: found via a real pipeline run producing a nonsensical
        # "leisure=nan" name/osm_tag for exactly this case).
        else:
            category = 'residenti'
            sub_type = (amenity if amenity != 'nan' else
                        (shop if shop != 'nan' else
                         (leisure if leisure != 'nan' else sport)))
            osm_tag = (f'amenity={amenity}' if amenity != 'nan' else
                       (f'shop={shop}' if shop != 'nan' else
                        (f'leisure={leisure}' if leisure != 'nan' else f'sport={sport}')))

        # "Campo da <sport>" instead of the raw OSM word "pitch" (2026-07-25
        # feedback). An indoor climbing wall (leisure=sports_centre +
        # sport=climbing) reads as "Parete d'Arrampicata" rather than the
        # generic AMENITY_TYPE_LABELS_IT['climbing'] "Falesia d'Arrampicata"
        # (a falesia is specifically an outdoor natural crag, 2026-07-28
        # feedback: "per il discorso di amenity=climb traduci come parete
        # d'arrampicata"). Computed here (before the name fallback below) so
        # it can also serve as the fallback display name for an unnamed PoI.
        # amenity=shelter's Tipo di Servizio (this same amenity_type also
        # backs the PoI table's filter/column, see CategoryTablesModal.jsx)
        # needs the same bus/bivacco/gazebo/tettoia split as the name fallback
        # and icon below -- each type gets its own exact single-word label,
        # never a combined "X / Y" one (2026-08-02 feedback: "se è una
        # pensilina scrivi 'pensilina' ... non scrivere 'pensilina/rifugio'").
        # "Riparo" (the final else, via format_amenity_type/AMENITY_TYPE_LABELS_IT)
        # is reserved for the genuinely-ambiguous case: a shelter with no
        # shelter_type tag at all, which can't be told apart from tags alone.
        if amenity == 'shelter' and is_bus_shelter:
            amenity_type = 'Pensilina Autobus'
        elif amenity == 'shelter' and is_bivacco_shelter:
            amenity_type = 'Bivacco'
        elif amenity == 'shelter' and is_gazebo_shelter:
            amenity_type = 'Gazebo'
        elif amenity == 'shelter' and is_tettoia_shelter:
            amenity_type = 'Tettoia'
        elif sub_type == 'climbing' and leisure == 'sports_centre':
            amenity_type = "Parete d'Arrampicata"
        elif sub_type == 'pitch':
            amenity_type = format_pitch_label(sport)
        elif sub_type in ACCOMMODATION_SUB_TYPES:
            amenity_type = ACCOMMODATION_LABEL_IT
        else:
            amenity_type = format_amenity_type(sub_type)

        # Always surface a name -- an anonymous OSM node/way shouldn't reach
        # the UI as a nameless "Punto di interesse": fall back to its translated
        # service type (2026-07-28 feedback: "non usare il tag come nome, ma
        # prendi la chiave principale e traduci il valore in italiano" --
        # supersedes the previous raw "amenity=shelter"-style fallback).
        # amenity_type above already disambiguates an unnamed amenity=shelter
        # (bus shelter / bivacco / gazebo-tettoia / generic ambiguous) using
        # the same shelter_type-driven checks as its category/icon.
        if not name:
            name = amenity_type or osm_tag

        icon_name = assign_icon_name(historic, amenity, tourism, leisure, highway, railway,
                                      sport, office, shop, public_transport, place)
        # A bus-stop shelter is transit infra (already routed to category=
        # 'pendolari' above), not the generic civic "shelter" glyph added for
        # amenity=shelter -- keep it visually grouped with the other transit
        # icons instead. A small enclosed mountain/trail hut (bivacco) and an
        # open-sided canopy/gazebo are functionally different enough that
        # they get their own distinct glyphs too, rather than sharing one
        # "outdoor shelter" icon (2026-07-26 feedback for the original split;
        # 2026-08-02 feedback: the bivacco-vs-gazebo/tettoia distinction, plus
        # "l'icona di un capanno... sembra una capanna in un villaggio" -- the
        # generic ambiguous-shelter glyph read as a village hut, wrong tone
        # for either case).
        if amenity == 'shelter' and is_bus_shelter:
            icon_name = 'bus'
        elif amenity == 'shelter' and is_bivacco_shelter:
            icon_name = 'mountain_shelter'
        elif amenity == 'shelter' and is_outdoor_shelter:
            icon_name = 'gazebo'

        # A pizzeria/pizza-al-taglio place is usually just tagged
        # amenity=restaurant or amenity=fast_food with cuisine=pizza -- give
        # it its own icon instead of the generic restaurant/fast_food one
        # (2026-07-26 feedback: "pizza al taglio" / "pizzeria" in the list of
        # PoI types that need a distinguishable icon).
        if amenity in ('restaurant', 'fast_food') and 'pizza' in cuisine:
            icon_name = 'pizza'

        # Does this PoI hand out ready-to-eat/takeaway food? Used only to gate
        # picnic areas' relevance to pendolari lunch breaks (2026-07-25
        # feedback) -- see calculate_scores_and_mixite.
        offre_asporto = (
            sub_type in TAKEAWAY_FOOD_SUB_TYPES or
            shop == 'supermarket' or
            takeaway_tag == 'yes'
        )

        # OSM's own "element/id" reference (idx is an (element_type, osmid)
        # MultiIndex tuple from osmnx's features_from_polygon, e.g.
        # ('node', 13990384642) -> 'node/13990384642'). This is the same
        # format the circoscrizione dataset's own new `osm_id` column now
        # uses (2026-07-26 feedback), so deduplicate_and_merge below can
        # match local <-> OSM records by exact element identity instead of
        # (or ahead of) fuzzy name/distance matching.
        osm_id = f'{idx[0]}/{idx[1]}' if isinstance(idx, tuple) else ''

        rec_meta = {
            'id': str(idx[1]) if isinstance(idx, tuple) else str(idx),
            'osm_id': osm_id,
            'name': name,
            'category': category,
            'sub_type': sub_type,
            'osm_tag': osm_tag,
            'icon_name': icon_name,
            'amenity_type': amenity_type,
            'social_function': SOCIAL_FUNCTION_BY_CATEGORY[category],
            'image_url': DEFAULT_IMAGE_BY_SUB_TYPE.get(sub_type, ''),
            'indirizzo': indirizzo,
            'orari_apertura': normalize_opening_hours(opening_hours),
            'contatti': '',
            'sito_web': website,
            'accessibilita_disabili': '',
            'source': 'osm',
            'wikidata_id': wikidata if wikidata != 'nan' else '',
            'wikipedia_title': wikipedia if wikipedia != 'nan' else '',
            'accesso_pubblico': accesso_pubblico,
            'offre_asporto': offre_asporto,
            'solo_riferimento': solo_riferimento
        }

        rec_utm = rec_meta.copy()
        rec_utm['geometry'] = pt_utm
        poi_records_utm.append(rec_utm)

        rec_wgs84 = rec_meta.copy()
        rec_wgs84['geometry'] = pt_wgs84
        poi_records_wgs84.append(rec_wgs84)

    gdf_pois_utm = gpd.GeoDataFrame(poi_records_utm, crs=TARGET_CRS)
    gdf_pois_wgs84 = gpd.GeoDataFrame(poi_records_wgs84, crs=WGS84_CRS)

    counts = gdf_pois_utm['category'].value_counts().to_dict()
    print(f"    Features dropped entirely for access=private: {n_private_access_dropped}")
    print(f"    Individual recycling bins/containers dropped (kept only recycling_type=centre): {n_recycling_dropped}")
    print(f"    Trail signage (tourism=information) kept as reference-only, not on a named route: {n_signage_reference_only}")
    print(f"    Parking features kept as reference-only (also feed the distance-to-parking indicator): {n_parking_reference_only}")
    print("    OSM POIs categorized:", counts)
    return gdf_pois_utm, gdf_pois_wgs84


# --- Address formatting (indirizzo) ------------------------------------------
# The whole study area sits inside a single CAP/comune (Povo is a frazione of
# Trento), so those two components are never read from source data -- they're
# fixed constants, only `via`/civico ever varies.
CAP_TRENTO = '38123'
COMUNE_TRENTO = 'Trento'


def format_indirizzo(via, civico=''):
    """
    Build the pipeline's standard address string 'Via X, 12, 38123 Trento'
    from a street name + house number. CAP/comune are always the fixed
    constants above, never taken from the source (OSM's addr:postcode/
    addr:city occasionally disagree -- e.g. 38121 for a feature right on the
    boundary -- but the whole circoscrizione is administratively Trento).
    Returns '' if there's no street to anchor the address to.
    """
    via = (via or '').strip().rstrip(',').strip(' -')
    civico = (civico or '').strip()
    if not via:
        return ''
    parts = [via]
    if civico:
        parts.append(civico)
    parts.append(f'{CAP_TRENTO} {COMUNE_TRENTO}')
    return ', '.join(parts)


# Matches an Italian street-type word (via/piazza/...) anywhere in the local
# dataset's free-text `indirizzo` field -- not just at the start, since some
# entries prefix the real street with a locality/frazione aside ("Località
# Ponte Alto Via alla Cascata 27 – Loc.Povo", "Povo - Piazzale C. Merler, 1")
# that should be discarded rather than kept as part of the via name. A bare
# place description with no street-type word at all, like "Parco di
# Oltrecastello", has no street/civico to extract and is left untouched by
# normalize_local_indirizzo below rather than forced into a fake address.
_INDIRIZZO_PREFIX_RE = re.compile(
    r'\b(via|piazza|piazzale|largo|vicolo|viale|corso|strada|passo)\b\.?\s*', re.IGNORECASE
)
# A house-number token: 1-4 digits, optionally followed by a single attached
# letter ("27A") or a slash + 1-2 alphanumeric chars ("9/A", "22/1") -- but
# NOT a bare dash suffix, which in this dataset's free text usually separates
# an unrelated trailing clause instead (e.g. "...2 - Piazzale C. Merler").
_INDIRIZZO_NUM_RE = re.compile(r'(\d{1,4}(?:[A-Za-z](?!\w)|\s*/\s*[A-Za-z0-9]{1,2})?)')


def normalize_local_indirizzo(raw):
    """
    Reformat the circoscrizione dataset's free-text `indirizzo` (wildly
    inconsistent -- "Via Pantè 1", "Piazza G. Manci n. 6", "via della Selva,
    27A - 38123 - Trento (TN) - ITALIA", ...) into the same standard form OSM
    addresses use. Only attempts it when the text starts with a recognizable
    street-type word; anything else (blank, "-", a bare place/park name) is
    returned unchanged rather than risking a mangled fake address.
    """
    text = _clean(raw)
    if not text:
        return ''
    prefix_m = _INDIRIZZO_PREFIX_RE.search(text)
    if not prefix_m:
        return text
    prefix = text[prefix_m.start():prefix_m.end()].strip()
    rest = text[prefix_m.end():]
    num_m = _INDIRIZZO_NUM_RE.search(rest)
    if not num_m:
        return format_indirizzo(text, '')
    via_name = rest[:num_m.start()]
    via_name = re.sub(r'\bn\.?\s*$', '', via_name, flags=re.IGNORECASE).strip(' ,.-')
    civico = re.sub(r'\s+', '', num_m.group(1))
    return format_indirizzo(f'{prefix} {via_name}'.strip(), civico)


# --- Local dataset (Circoscrizione di Povo) ---------------------------------

DAY_COLUMNS = ['lunedi', 'martedi', 'mercoledi', 'giovedi', 'venerdi', 'sabato', 'domenica']
DAY_LABELS = {
    'lunedi': 'Lun', 'martedi': 'Mar', 'mercoledi': 'Mer', 'giovedi': 'Gio',
    'venerdi': 'Ven', 'sabato': 'Sab', 'domenica': 'Dom'
}

# (substring found in the POI name, lowercased) -> (sociological category,
# icon_name). Checked before the per-`servizio`-bucket default below. The
# icon is needed because a local-only entry (no matching OSM feature to
# adopt icon_name from -- see deduplicate_and_merge) would otherwise stay on
# the generic 'marker' pin forever (2026-07-26 feedback: "mancano ancora
# icone sui PoI" -- bookcrossing/casa sociale/cabina fototessere/mercato
# settimanale etc. are exactly the local-only entries this fixes).
LOCAL_CATEGORY_KEYWORDS = [
    ('fontana', 'cross_civic', 'drinking_water'),
    ('bookcrossing', 'cross_civic', 'library'),
    ('mercat', 'cross_civic', 'market'),  # mercato, mercatino
    ('associazion', 'cross_civic', 'association'),
    ('centro civico', 'cross_civic', 'community_centre'),
    ('casa sociale', 'cross_civic', 'community_centre'),
    ('sala multiuso', 'cross_civic', 'community_centre'),
    ('copisteria', 'pendolari', 'copyshop'),
    ('cartocopisteria', 'pendolari', 'copyshop'),
    ('biblioteca', 'pendolari', 'library'),
    ('scuola', 'residenti', 'school'),
    ('farmacia', 'residenti', 'pharmacy'),
    ('ufficio postale', 'residenti', 'post_office'),
    ('banca', 'residenti', 'bank'),
    ('cooperativa', 'residenti', 'supermarket'),
    ('officina', 'residenti', 'workshop'),
    ('estetic', 'residenti', 'beauty'),
    ('prelievi', 'residenti', 'clinic'),
    ('fototessere', 'residenti', 'photo_booth'),
    ('vigili del fuoco', 'residenti', 'fire_station'),
    ('pane', 'residenti', 'bakery'),
    ('agritur', 'occasionali', 'hotel'),
    ('bar ', 'occasionali', 'cafe'),
    ('pizzeria', 'occasionali', 'pizza'),
    ('pizza ', 'occasionali', 'pizza'),
    ('gelateria', 'occasionali', 'gelateria'),
    ('anfiteatro', 'occasionali', 'theater'),
    ('sala video', 'occasionali', 'theater'),
    ('monumento', 'occasionali', 'monument'),
    ('lapide', 'occasionali', 'monument'),
    ('forte ', 'occasionali', 'castle'),
]

# Fallback when no keyword above matches the POI name, keyed by the source's
# own `servizio` bucket -- (category, icon_name). 'Servizi e attività
# economiche' is left on 'marker': it's a catch-all bucket (banks, workshops,
# hairdressers, ...) too heterogeneous for one representative icon, and most
# of its real entries already match a more specific keyword above.
SERVIZIO_DEFAULT_CATEGORY = {
    'Servizi e attività economiche': ('residenti', 'marker'),
    'Ristorazione e agriturismi': ('occasionali', 'restaurant'),
    'Cultura e tempo libero': ('cross_civic', 'community_centre'),
    'Luoghi/monumenti di interesse storico/artistico e fontane': ('occasionali', 'monument'),
    'Associazioni e gruppi': ('cross_civic', 'association'),
}


def classify_local_poi(servizio, nome):
    """Returns (category, icon_name) for a local circoscrizione POI, by keyword first, then servizio bucket."""
    nome_low = (nome or '').lower()
    for keyword, category, icon in LOCAL_CATEGORY_KEYWORDS:
        if keyword in nome_low:
            return category, icon
    return SERVIZIO_DEFAULT_CATEGORY.get(servizio, ('residenti', 'marker'))


# Manual corrections applied to specific local-dataset entries before
# classification/dedup (2026-07-25 feedback). "Bar Al Canton" (local) and
# OSM's "Bar Osteria Can Ton" are the same physical bar (identical
# coordinates) but only 62.5% name-similar -- below DEDUP_NAME_THRESHOLD, so
# they showed up as two separate PoIs. Renaming the local side to match OSM's
# name exactly (100% similarity) lets the normal dedup path fuse them.
LOCAL_NOME_OVERRIDES = {
    'Bar Al Canton': 'Bar Osteria Can Ton',
}

# APSP Margherita Grazioli runs three distinct local-dataset entries (Centro
# Servizi, Casa Melograno, Punto Prelievi) that all shared the same generic
# `attore` value as their displayed "Tipo di Servizio" -- renamed to a proper
# Italian category, with the operator's name folded into the PoI's own name
# instead (2026-07-25 feedback).
LOCAL_ATTORE_AMENITY_OVERRIDES = {
    'APSP Margherita Grazioli': 'Servizi alla Persona',
}

# Icon fallback for the same APSP-run entries, applied only when name-keyword
# matching (LOCAL_CATEGORY_KEYWORDS) didn't already find something more
# specific -- "Punto Prelievi" already matches the 'prelievi' keyword (its own
# dedicated 'clinic' icon), but "Centro Servizi"/"Casa Melograno" are generic
# names an APSP (a nursing-home institution -- "casa per anziani", 2026-07-26
# feedback) uses that no keyword can catch on their own.
LOCAL_ATTORE_ICON_OVERRIDES = {
    'APSP Margherita Grazioli': 'nursing_home',
}


def normalize_attore(attore):
    """
    Case/synonym-fold the local dataset's `attore` field: 'privato',
    'Privato' and 'Soggetto privato' all mean the same thing (an unnamed
    private individual/operator) but showed up as distinct values in the
    "Tipo di Servizio" filter (2026-07-25 feedback) -- everything else in
    this field (org names, institution names, etc.) is left untouched.
    """
    key = (attore or '').strip().lower()
    if key in ('privato', 'soggetto privato'):
        return 'Privato'
    return attore


def _clean(value):
    """Normalize a raw local-dataset cell: strip, treat '-' / None / NaN as empty."""
    text = '' if value is None else str(value).strip()
    return '' if text in ('-', 'nan', 'None') else text


def parse_local_date(value):
    """The local dataset's 'd/m/yyyy' dates -> ISO 'yyyy-mm-dd' ('' if absent/unparseable)."""
    m = re.match(r'^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$', _clean(value))
    return f'{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}' if m else ''


def build_orari_apertura(row):
    """Build a human-readable weekly schedule string from the day-of-week columns."""
    periodo = _clean(row.get('periodo_apertura', ''))
    day_parts = []
    for day in DAY_COLUMNS:
        val = _clean(row.get(day, ''))
        if val:
            day_parts.append(f"{DAY_LABELS[day]}: {val}")

    if day_parts:
        return ' · '.join(day_parts)
    if periodo:
        return periodo
    return _clean(row.get('accesso_temporale', ''))


def load_local_dataset(path):
    """
    Load the Circoscrizione di Povo's hyper-local POI dataset, drop the exact
    duplicate features present in the source export, and map its Italian schema
    onto snake_case fields uniform with the rest of the pipeline.
    """
    print("--> Loading local circoscrizione dataset from", path)
    empty_stats = {'n_raw': 0, 'n_deduped_internal': 0, 'n_final': 0}
    if not os.path.exists(path):
        print("    Local dataset not found, skipping.")
        empty = gpd.GeoDataFrame(columns=['id', 'name', 'category', 'geometry'], crs=WGS84_CRS)
        return empty.to_crs(TARGET_CRS), empty, empty_stats

    gdf_raw = gpd.read_file(path)
    if gdf_raw.crs is None:
        gdf_raw.set_crs(WGS84_CRS, inplace=True)
    n_raw = len(gdf_raw)

    # The source export contains exact duplicate features (same nome+indirizzo,
    # identical properties) -- keep only the first occurrence of each.
    dedup_key = gdf_raw['nome'].astype(str) + '||' + gdf_raw['indirizzo'].astype(str)
    gdf_dedup = gdf_raw.loc[~dedup_key.duplicated(keep='first')].reset_index(drop=True)
    n_deduped_internal = n_raw - len(gdf_dedup)

    records_wgs84 = []
    n_missing_geom = 0
    for idx, row in gdf_dedup.iterrows():
        geom = row.geometry
        if geom is None or geom.is_empty:
            n_missing_geom += 1
            continue

        nome = _clean(row.get('nome', ''))
        nome = LOCAL_NOME_OVERRIDES.get(nome, nome)
        servizio = _clean(row.get('servizio', ''))
        category, local_icon_name = classify_local_poi(servizio, nome)

        referente = _clean(row.get('referente', ''))
        contatti_raw = _clean(row.get('contatti', ''))
        contatti = ' · '.join(p for p in (referente, contatti_raw) if p)

        attore = _clean(row.get('attore', ''))
        if attore in LOCAL_ATTORE_AMENITY_OVERRIDES:
            nome = f'{nome} - {attore}'
            amenity_type = LOCAL_ATTORE_AMENITY_OVERRIDES[attore]
            if local_icon_name == 'marker':
                local_icon_name = LOCAL_ATTORE_ICON_OVERRIDES.get(attore, local_icon_name)
        elif servizio in GRUPPI_SERVIZIO:
            # `attore` is the operator ("Dedem SPA", "Volontarie + Circoscrizione
            # di Povo", ...), not a service type -- using it here flooded the
            # "Tipo di Servizio" filter with one-off values (2026-10-09 feedback).
            amenity_type = classify_mappatura_poi(nome, servizio)[3]
        else:
            amenity_type = normalize_attore(attore)

        # Authoritative link to the matching OSM feature, e.g. 'node/13990384642'
        # or 'way/79387122' (2026-07-26 feedback: the circoscrizione dataset now
        # carries this itself) -- lets deduplicate_and_merge fuse local <-> OSM
        # records by exact element identity instead of relying only on
        # fuzzy name/distance matching, which can miss or misfire.
        osm_id = _clean(row.get('osm_id', ''))

        records_wgs84.append({
            'id': f'locale_{idx}',
            'osm_id': osm_id,
            'name': nome,
            'category': category,
            'sub_type': servizio,
            'osm_tag': f'locale={servizio}',
            'icon_name': local_icon_name,  # overridden by the OSM feature's own icon if fused (deduplicate_and_merge)
            'amenity_type': amenity_type,
            'social_function': SOCIAL_FUNCTION_BY_CATEGORY[category],
            'image_url': _clean(row.get('foto', '')),
            'data_fonte_locale': parse_local_date(row.get('data_aggiornamento', '')),
            'indirizzo': normalize_local_indirizzo(row.get('indirizzo', '')),
            'orari_apertura': build_orari_apertura(row),
            'contatti': contatti,
            'sito_web': _clean(row.get('url', '')),
            'accessibilita_disabili': _clean(row.get('disabili', '')),
            'source': 'locale',
            'wikidata_id': '',
            'wikipedia_title': '',
            # The circoscrizione dataset carries no access-restriction field --
            # default to public, same rule as an OSM POI with no `access` tag.
            'accesso_pubblico': True,
            # Best-effort inference from the source's own "servizio" bucket --
            # its "Ristorazione e agriturismi" entries are exactly the kind of
            # place that hands out ready-to-eat food (2026-07-25 feedback).
            'offre_asporto': servizio == 'Ristorazione e agriturismi',
            # The circoscrizione dataset never carries a reference-only PoI
            # (parking / off-route trail signage) -- those are OSM-only.
            'solo_riferimento': False,
            'geometry': geom
        })

    gdf_wgs84 = gpd.GeoDataFrame(records_wgs84, crs=WGS84_CRS)
    gdf_utm = gdf_wgs84.to_crs(TARGET_CRS)

    counts = gdf_wgs84['category'].value_counts().to_dict() if len(gdf_wgs84) else {}
    print(f"    Local dataset: {n_raw} raw features -> {len(gdf_dedup)} after removing "
          f"{n_deduped_internal} exact duplicates ({n_missing_geom} dropped for missing geometry).")
    print("    Local POIs categorized:", counts)

    stats = {
        'n_raw': n_raw,
        'n_deduped_internal': n_deduped_internal,
        'n_missing_geom': n_missing_geom,
        'n_final': len(gdf_wgs84)
    }
    return gdf_utm, gdf_wgs84, stats


def deduplicate_and_merge(gdf_local_utm, gdf_local_wgs84, gdf_osm_utm, gdf_osm_wgs84):
    """
    Match local circoscrizione POIs against OSM-derived POIs, preferring an
    exact `osm_id` match ('<element>/<id>', e.g. 'node/13990384642' or
    'way/79387122' -- present on both sides, see load_local_dataset and
    classify_and_transform_pois) whenever the local dataset supplies one
    (2026-07-26 feedback: this is the authoritative identity link, avoids
    fuzzy-match misses/false-positives). Falls back to RapidFuzz name
    similarity (>80%) within 25m otherwise. Matched pairs are fused (local
    hyper-local fields win, OSM geometry/tags/icon are adopted); unmatched
    records on either side are kept standalone.
    """
    print("--> Deduplicating and merging local dataset with OSM POIs...")

    osm_used = set()
    merged_utm, merged_wgs84 = [], []
    n_matched = 0
    n_matched_by_osm_id = 0

    osm_sindex = gdf_osm_utm.sindex if len(gdf_osm_utm) > 0 else None

    # osm_id -> positional index in gdf_osm_utm, for the exact-match path.
    osm_id_to_pos = {}
    if 'osm_id' in gdf_osm_utm.columns:
        for pos, val in enumerate(gdf_osm_utm['osm_id']):
            if val:
                osm_id_to_pos[val] = pos

    for i in range(len(gdf_local_utm)):
        local_row_utm = gdf_local_utm.iloc[i]
        local_row_wgs84 = gdf_local_wgs84.iloc[i]
        local_geom = local_row_utm.geometry
        local_osm_id = local_row_utm.get('osm_id', '')

        best_idx, best_score, matched_by_osm_id = None, 0, False
        if local_osm_id and osm_id_to_pos.get(local_osm_id) is not None and osm_id_to_pos[local_osm_id] not in osm_used:
            best_idx = osm_id_to_pos[local_osm_id]
            matched_by_osm_id = True
        elif osm_sindex is not None and local_geom is not None and not local_geom.is_empty:
            candidate_idx = list(osm_sindex.intersection(local_geom.buffer(DEDUP_RADIUS_M).bounds))
            for j in candidate_idx:
                if j in osm_used:
                    continue
                osm_geom = gdf_osm_utm.iloc[j].geometry
                if local_geom.distance(osm_geom) > DEDUP_RADIUS_M:
                    continue
                score = fuzz.token_sort_ratio(str(local_row_utm['name']).lower(), str(gdf_osm_utm.iloc[j]['name']).lower())
                if score > DEDUP_NAME_THRESHOLD and score > best_score:
                    best_score, best_idx = score, j

        if best_idx is not None:
            osm_used.add(best_idx)
            n_matched += 1
            if matched_by_osm_id:
                n_matched_by_osm_id += 1
            osm_utm_row = gdf_osm_utm.iloc[best_idx]
            osm_wgs84_row = gdf_osm_wgs84.iloc[best_idx]

            fused_utm = local_row_utm.to_dict()
            fused_wgs84 = local_row_wgs84.to_dict()
            for fused, osm_row in ((fused_utm, osm_utm_row), (fused_wgs84, osm_wgs84_row)):
                fused['geometry'] = osm_row.geometry
                fused['osm_tag'] = osm_row['osm_tag']
                fused['icon_name'] = osm_row['icon_name']
                if osm_row.get('amenity_type') and fused.get('amenity_type') not in LOCAL_ATTORE_AMENITY_OVERRIDES.values():
                    fused['amenity_type'] = osm_row['amenity_type']
                fused['source'] = 'locale+osm'
                # OSM carries the real `access` tag; the local dataset only ever
                # defaults to True, so OSM's value is the more informative one.
                fused['accesso_pubblico'] = osm_row.get('accesso_pubblico', True)
                # OR-combine: either side inferring "yes" is enough to count.
                fused['offre_asporto'] = bool(osm_row.get('offre_asporto', False)) or bool(fused.get('offre_asporto', False))
                fused['solo_riferimento'] = bool(osm_row.get('solo_riferimento', False)) or bool(fused.get('solo_riferimento', False))
                for field in ('image_url', 'orari_apertura', 'wikidata_id', 'wikipedia_title', 'indirizzo'):
                    if not fused.get(field):
                        fused[field] = osm_row.get(field, '')

            merged_utm.append(fused_utm)
            merged_wgs84.append(fused_wgs84)
        else:
            merged_utm.append(local_row_utm.to_dict())
            merged_wgs84.append(local_row_wgs84.to_dict())

    n_osm_standalone = 0
    for j in range(len(gdf_osm_utm)):
        if j not in osm_used:
            merged_utm.append(gdf_osm_utm.iloc[j].to_dict())
            merged_wgs84.append(gdf_osm_wgs84.iloc[j].to_dict())
            n_osm_standalone += 1

    gdf_merged_utm = gpd.GeoDataFrame(merged_utm, crs=TARGET_CRS)
    gdf_merged_wgs84 = gpd.GeoDataFrame(merged_wgs84, crs=WGS84_CRS)

    stats = {
        'n_local': len(gdf_local_utm),
        'n_osm': len(gdf_osm_utm),
        'n_matched': n_matched,
        'n_matched_by_osm_id': n_matched_by_osm_id,
        'n_local_standalone': len(gdf_local_utm) - n_matched,
        'n_osm_standalone': n_osm_standalone,
        'n_final': len(gdf_merged_utm)
    }
    print(f"    Matched {n_matched} local POIs to OSM features "
          f"({n_matched_by_osm_id} by exact osm_id, "
          f"{n_matched - n_matched_by_osm_id} by <= {DEDUP_RADIUS_M}m + name similarity > {DEDUP_NAME_THRESHOLD}%).")
    print(f"    Merged dataset (pre-manual): {stats['n_final']} POIs "
          f"({stats['n_local_standalone']} local-only, {n_osm_standalone} OSM-only, {n_matched} fused).")
    return gdf_merged_utm, gdf_merged_wgs84, stats


# --- Manually curated territorial POIs --------------------------------------

# Key territorial POIs with no OSM presence AND no equivalent in the local
# circoscrizione dataset. NOTE: the market in Piazza Manci previously injected
# here by hand ("Mercato Zonale del Martedì") has been dropped -- the
# circoscrizione dataset now supplies a more accurate, authoritative
# "Mercato Settimanale" entry (correct Tue/Wed/Sat schedule) that supersedes it.
# 2026-10-09: the hand-placed "Stoi del Chegul (Ricoveri Militari)" entry
# that lived here was 1.5 km off -- the circoscrizione's My Maps now supplies
# the Stoi (and its bocce field) via raw_data/mappatura_povo.csv instead.
MANUAL_POIS = []


def build_manual_pois():
    """Build UTM/WGS84 GeoDataFrames for the hand-curated MANUAL_POIS entries."""
    print("--> Injecting manually curated territorial POIs...")
    records_wgs84 = []
    for poi in MANUAL_POIS:
        meta = {k: v for k, v in poi.items() if k not in ('lon', 'lat')}
        meta['geometry'] = Point(poi['lon'], poi['lat'])
        records_wgs84.append(meta)

    gdf_wgs84 = gpd.GeoDataFrame(records_wgs84, geometry=[r['geometry'] for r in records_wgs84], crs=WGS84_CRS)
    gdf_utm = gdf_wgs84.to_crs(TARGET_CRS)
    print(f"    Manual POIs injected: {len(gdf_wgs84)}")
    return gdf_utm, gdf_wgs84


# Field patches for specific, already-existing OSM features that are missing
# one piece of data OSM itself doesn't carry (2026-07-28 feedback: "trovi
# anche la foto" for Teatro Concordia) -- keyed by `osm_id` ('<element>/<id>',
# same identity format `classify_and_transform_pois` assigns), unlike
# MANUAL_POIS (used for territory with NO OSM presence at all, which would
# duplicate this node on the map if used here instead).
OSM_FIELD_OVERRIDES = {
    # Teatro Concordia / "Teatro parrocchiale Concordia" (amenity=theatre,
    # already carries its own `website` tag, picked up automatically -- see
    # the `website` extraction in classify_and_transform_pois). OSM has no
    # image tag for it; this is the photo from the same comune.trento.it page
    # the website links to.
    'node/1999372436': {
        'image_url': (
            'https://spazicomuni.comune.trento.it/var/comunetn/storage/images/comune/'
            'organi-politici/circoscrizioni/circoscrizione-n.-07-povo/sale-della-circoscrizione/'
            'teatro-parrocchiale-concordia/5902639-9-ita-IT/Teatro-parrocchiale-Concordia_imagefull.jpg'
        )
    }
}


def apply_osm_field_overrides(gdf_utm, gdf_wgs84):
    """Patch specific fields (see OSM_FIELD_OVERRIDES) onto matching osm_id rows."""
    n_patched = 0
    for osm_id, fields in OSM_FIELD_OVERRIDES.items():
        mask = gdf_utm['osm_id'] == osm_id
        if not mask.any():
            continue
        for col, value in fields.items():
            gdf_utm.loc[mask, col] = value
            gdf_wgs84.loc[mask, col] = value
        n_patched += 1
    print(f"--> Applied hand-curated field overrides to {n_patched}/{len(OSM_FIELD_OVERRIDES)} known OSM features.")
    return gdf_utm, gdf_wgs84


# --- Mappatura servizi (PDF circoscrizione + Google My Maps) ------------------

# 2026-10-09 feedback: the circoscrizione's own "Mappatura servizi" table (PDF)
# is the authority for WHICH places exist and how they're named/grouped; their
# Google My Maps supplies coordinates, descriptions and photos; OSM stays the
# alignment target (osm_id). raw_data/mappatura_povo.csv is the hand-curated
# crosswalk between the three: one row per PDF entry, with the exact My Maps
# placemark name ('mymaps', a " #2" suffix picks the second placemark sharing
# that name), an optional pinned `osm_id` (or MAPPATURA_FORCE_NEW to never
# attach the row to an existing PoI), and optional manual lat/lon for
# entries that exist in neither (taken from OSM by hand).
MAPPATURA_INPUT = "../raw_data/mappatura_povo.csv"
# `coordinate` column value: take the position from the pinned `osm_id`
# element instead of the My Maps pin (2026-10-09 feedback: "le coordinate
# devono venire da OSM"). Elements outside the circoscrizione boundary (never
# fetched by fetch_osm_graph_and_pois -- e.g. Ponte Alto, on the border) are
# looked up by id (fetch_osm_elements).
MAPPATURA_COORD_OSM = 'osm'
OSM_ELEMENTS_CACHE = "cache/mappatura_osm_elements.json"
# overpass-api.de refuses connections from the FBK network (2026-11-24), so
# the pipeline's own Overpass queries try these instances in order (osmnx
# keeps its default endpoint and cache, see pick_overpass_url).
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
OVERPASS_URL = OVERPASS_URLS[0]


def pick_overpass_url():
    """First Overpass instance that answers a trivial query; used by the pipeline's own queries (not osmnx)."""
    global OVERPASS_URL
    for url in OVERPASS_URLS:
        try:
            r = requests.post(url, data={'data': '[out:json][timeout:10];node(1);out ids;'},
                              headers=WIKIDATA_HEADERS, timeout=45)
            if r.status_code == 200:
                OVERPASS_URL = url
                # osmnx is deliberately NOT pointed at the mirror: its disk
                # cache is keyed on the endpoint URL, and on 2026-11-24 a
                # switch to maps.mail.ru bypassed the cache and got back zero
                # PoIs (dataset dropped from 381 to 140). osmnx keeps the
                # default endpoint + cache; update_data.sh's fresh fetch needs
                # overpass-api.de reachable (run it from another network).
                print("--> Using Overpass instance:", url)
                return url
        except requests.RequestException:
            pass
        print("    Overpass instance not usable:", url)
    print("    Warning: no Overpass instance answered; keeping", OVERPASS_URL)
    return OVERPASS_URL

# `osm_id` value marking a sub-space of a bigger place ("Palestra presso APSP")
# that must stay its own PoI instead of renaming the place it sits in.
MAPPATURA_FORCE_NEW = 'nuovo'
MYMAPS_KML_URL = "https://www.google.com/maps/d/kml?mid=10BNIKSGkILXHrjd5Ibp_b7DaS6TQnK4&forcekml=1"
# Under cache/ on purpose: update_data.sh wipes it, so every data update
# re-downloads the current My Maps; plain re-runs reuse the copy.
MYMAPS_KML_CACHE = "cache/mymaps_povo.kml"
# My Maps photos are re-hosted (downsized JPEG) rather than hot-linked: the
# mymaps.usercontent.google.com URLs are long-lived but undocumented, and the
# originals are ~1MB PNGs.
FOTO_OUTPUT_DIR = "../public/data/foto"
FOTO_PUBLIC_PREFIX = "./data/foto/"
FOTO_MAX_PX = 800
# My Maps pins are hand-placed, OSM features are centroids -- looser than
# DEDUP_RADIUS_M/DEDUP_NAME_THRESHOLD, which compare two machine-placed points.
MAPPATURA_MATCH_RADIUS_M = 80
MAPPATURA_NAME_THRESHOLD = 70
# Two relaxations for real-world My Maps vs OSM pairs the name rule misses:
# an unnamed OSM feature (its `name` is just the translated tag, "Fontanella",
# "Area Fitness") of the same icon AND sub_type (OSM draws picnic sites with
# the park icon, so icon alone would fuse a picnic area into a park) within MAPPATURA_TYPE_RADIUS_M, and any
# candidate within MAPPATURA_CLOSE_RADIUS_M sharing a word ("Mercato di Piazza
# Manci..." vs the local "Mercato Settimanale", 7m apart).
MAPPATURA_TYPE_RADIUS_M = 40
MAPPATURA_CLOSE_RADIUS_M = 15
MAPPATURA_CLOSE_NAME_THRESHOLD = 50

# PDF group label -> (gruppo_servizio key, default category, default icon).
# The key is what the frontend filters on (src/config/mapConfig.js GRUPPI_SERVIZIO).
GRUPPI_SERVIZIO = {
    'Cultura e tempo libero': ('cultura', 'cross_civic', 'community_centre'),
    'Aree sportive': ('sport', 'occasionali', 'sport'),
    'Ristorazione e agriturismi': ('ristorazione', 'occasionali', 'restaurant'),
    'Servizi e attività economiche': ('servizi', 'residenti', 'marker'),
    'Luoghi di culto': ('culto', 'residenti', 'place_of_worship'),
    'Associazioni e gruppi': ('associazioni', 'cross_civic', 'association'),
    'Parchi e aree picnic': ('parchi', 'occasionali', 'park'),
    'Percorsi escursionistici': ('percorsi', 'occasionali', 'information'),
    'Luoghi di interesse storico/artistico/naturalistico e fontane': ('monumenti', 'occasionali', 'monument'),
    # The local dataset's own (older, shorter) spelling of the same bucket.
    'Luoghi/monumenti di interesse storico/artistico e fontane': ('monumenti', 'occasionali', 'monument'),
    'Mobilità': ('mobilita', 'pendolari', 'bus'),
}

# Every PoI NOT listed in the mappatura still gets a gruppo_servizio from its
# OSM sub_type, so the map filter covers the whole dataset. Anything unlisted
# (benches, info boards, university buildings, ...) lands in 'altro'.
GRUPPO_BY_SUB_TYPE = {
    'cultura': ['library', 'theatre', 'community_centre', 'public_bookcase', 'arts_centre', 'amphitheatre', 'museum'],
    'sport': ['pitch', 'sports_hall', 'sports_centre', 'climbing', 'fitness_station', 'table_tennis'],
    'ristorazione': ['restaurant', 'bar', 'cafe', 'pub', 'fast_food', 'canteen', 'guest_house'],
    'servizi': [
        'pharmacy', 'post_office', 'bank', 'atm', 'supermarket', 'bakery', 'convenience', 'butcher',
        'greengrocer', 'chemist', 'books', 'copyshop', 'beauty', 'hairdresser', 'deli', 'school',
        'kindergarten', 'social_facility', 'clinic', 'doctors', 'fire_station', 'recycling',
        'marketplace', 'townhall'
    ],
    'culto': ['place_of_worship'],
    'associazioni': ['association', 'ngo'],
    'parchi': ['park', 'garden', 'playground', 'picnic_site', 'bbq'],
    'monumenti': [
        'drinking_water', 'memorial', 'monument', 'castle', 'fort', 'ruins', 'archaeological_site',
        'attraction', 'trench', 'historic', 'nature_reserve', 'artwork'
    ],
    'mobilita': ['platform', 'bus_stop', 'station', 'halt', 'parking'],
}
GRUPPO_BY_SUB_TYPE = {sub: gruppo for gruppo, subs in GRUPPO_BY_SUB_TYPE.items() for sub in subs}

# For mappatura entries with no existing PoI to attach to: (substring of the
# lowercased PDF name) -> (category, icon_name, sub_type, amenity_type).
# sub_type matters beyond display -- it drives POI_WEIGHT, the
# place_of_worship indicator exclusion and PUBLIC_INTEREST_SUB_TYPES.
# Checked in order; first hit wins.
MAPPATURA_KEYWORDS = [
    ('chies', 'residenti', 'place_of_worship', 'place_of_worship', 'Luogo di Culto'),
    ('cappella', 'residenti', 'place_of_worship', 'place_of_worship', 'Luogo di Culto'),
    ('cimitero', 'residenti', 'place_of_worship', 'place_of_worship', 'Cimitero'),
    ('ping pong', 'occasionali', 'table_tennis', 'table_tennis', 'Campo da ping pong'),
    ('basket', 'occasionali', 'basketball_court', 'pitch', 'Campo da basket'),
    ('volley', 'occasionali', 'volleyball_court', 'pitch', 'Campo da pallavolo'),
    ('calisthenics', 'occasionali', 'fitness_station', 'fitness_station', 'Area Fitness'),
    ('monte ', 'occasionali', 'peak', 'peak', 'Vetta'),
    ('falesi', 'occasionali', 'climbing', 'climbing', "Falesia d'Arrampicata"),
    ('piscina', 'occasionali', 'sport', 'sports_centre', 'Piscina'),
    ('palestra', 'occasionali', 'sports_hall', 'sports_hall', 'Palestra'),
    ('centro sportivo', 'occasionali', 'sport', 'sports_centre', 'Centro Sportivo'),
    ('bocce', 'occasionali', 'bocce', 'pitch', 'Campo da bocce'),
    ('campo', 'occasionali', 'sport', 'pitch', 'Campo da calcio'),
    ('parco giochi', 'occasionali', 'playground', 'playground', 'Parco Giochi'),
    ('area giochi', 'occasionali', 'playground', 'playground', 'Parco Giochi'),
    ('altalene', 'occasionali', 'playground', 'playground', 'Parco Giochi'),
    ('grill', 'occasionali', 'bbq', 'bbq', 'Area Barbecue'),
    ('grigliate', 'occasionali', 'bbq', 'bbq', 'Area Barbecue'),
    ('picnic', 'occasionali', 'park', 'picnic_site', 'Area Picnic'),
    ('panchine', 'occasionali', 'park', 'picnic_site', 'Area Picnic'),
    ('sala ', 'cross_civic', 'community_centre', 'community_centre', 'Sala Pubblica'),
    ('salone', 'cross_civic', 'community_centre', 'community_centre', 'Sala Pubblica'),
    ('patto di collaborazione', 'cross_civic', 'community_centre', 'community_centre', 'Spazio Comunitario'),
    ('teatro', 'cross_civic', 'theater', 'theatre', 'Teatro'),
    ('fontana', 'cross_civic', 'drinking_water', 'drinking_water', 'Fontana'),
    ('fonte', 'cross_civic', 'drinking_water', 'drinking_water', 'Fontana'),
    ('dae', 'residenti', 'clinic', 'defibrillator', 'Defibrillatore (DAE)'),
    ('crm', 'residenti', 'recycling', 'recycling', 'Centro Raccolta Materiali'),
    ('frutta', 'residenti', 'greengrocer', 'greengrocer', 'Fruttivendolo'),
    ('colonnina', 'pendolari', 'parking', 'charging_station', 'Colonnina di Ricarica'),
    ('stazione', 'pendolari', 'bus', 'station', 'Stazione'),
    ('sentiero', 'occasionali', 'information', 'hiking_start', 'Percorso Escursionistico'),
    ('passeggiata', 'occasionali', 'information', 'hiking_start', 'Percorso Escursionistico'),
    ('passo ', 'occasionali', 'information', 'hiking_start', 'Percorso Escursionistico'),
    ('gallerie', 'occasionali', 'ruins', 'ruins', 'Sito Storico'),
    ('orrido', 'occasionali', 'nature_reserve', 'nature_reserve', 'Sito Naturalistico'),
    ('masso', 'occasionali', 'nature_reserve', 'nature_reserve', 'Sito Naturalistico'),
    ('albero', 'occasionali', 'nature_reserve', 'nature_reserve', 'Albero Monumentale'),
    ('giardino', 'occasionali', 'park', 'garden', 'Giardino Pubblico'),
    # Trailing space: a whole word, so "Villazzano" (ANA Povo-Villazzano)
    # no longer turns an association into a historic building (2026-11-24).
    ('villa ', 'occasionali', 'villa', 'villa', 'Edificio Storico'),
    ('agritur', 'occasionali', 'hotel', 'guest_house', 'Agriturismo'),
    ('bookcrossing', 'cross_civic', 'library', 'public_bookcase', 'Bookcrossing'),
    ('biblioteca', 'pendolari', 'library', 'library', 'Biblioteca'),
    ('anfiteatro', 'occasionali', 'theater', 'amphitheatre', 'Anfiteatro'),
    ('centro civico', 'cross_civic', 'community_centre', 'community_centre', 'Centro Civico'),
    ('casa sociale', 'cross_civic', 'community_centre', 'community_centre', 'Sala Pubblica'),
    ('pizz', 'occasionali', 'pizza', 'restaurant', 'Pizzeria'),
    ('gelateria', 'occasionali', 'gelateria', 'cafe', 'Gelateria'),
    ('ristorante', 'occasionali', 'restaurant', 'restaurant', 'Ristorante'),
    ('gastronomia', 'occasionali', 'deli', 'deli', 'Gastronomia'),
    ('drink', 'occasionali', 'cafe', 'bar', 'Bar'),
    ('bar ', 'occasionali', 'cafe', 'bar', 'Bar'),
    ('pane', 'residenti', 'bakery', 'bakery', 'Panificio'),
    ('mercat', 'cross_civic', 'market', 'marketplace', 'Mercato'),
    ("scuola dell", 'residenti', 'kindergarten', 'kindergarten', "Scuola dell'Infanzia"),
    ('scuola', 'residenti', 'school', 'school', 'Scuola'),
    ('farmacia', 'residenti', 'pharmacy', 'pharmacy', 'Farmacia'),
    ('postale', 'residenti', 'post_office', 'post_office', 'Ufficio Postale'),
    ('poste ', 'residenti', 'post_office', 'post_office', 'Ufficio Postale'),
    ('banca', 'residenti', 'bank', 'bank', 'Banca'),
    ('cooperativa', 'residenti', 'supermarket', 'supermarket', 'Supermercato'),
    ('officina', 'residenti', 'workshop', 'car_repair', 'Officina'),
    ('autodelta', 'residenti', 'workshop', 'car_repair', 'Officina'),
    ('estetic', 'residenti', 'beauty', 'beauty', 'Centro Estetico'),
    ('prelievi', 'residenti', 'clinic', 'clinic', 'Punto Prelievi'),
    ('fototessere', 'residenti', 'photo_booth', 'photo_booth', 'Cabina Fototessere'),
    ('vigili del fuoco', 'residenti', 'fire_station', 'fire_station', 'Vigili del Fuoco'),
    ('a.p.s.p', 'residenti', 'nursing_home', 'social_facility', 'Servizi alla Persona'),
    ('copisteria', 'pendolari', 'copyshop', 'copyshop', 'Copisteria'),
    ('monumento', 'occasionali', 'monument', 'memorial', 'Monumento'),
    ('lapide', 'occasionali', 'monument', 'memorial', 'Lapide Commemorativa'),
    ('forte ', 'occasionali', 'castle', 'fort', 'Forte'),
    # Last: "Bar al Salè - Panificio Tabacchi" is a bar first.
    ('tabacc', 'residenti', 'convenience', 'convenience', 'Tabaccheria'),
]

_NAME_STOPWORDS = {'di', 'da', 'del', 'della', 'dei', 'al', 'alla', 'il', 'la', 'le', 'lo', 'e', 'ed', 'presso', 'c', 'o'}


def _norm_name(name):
    tokens = re.sub(r"[^\w]+", ' ', str(name or '').lower()).split()
    return ' '.join(t for t in tokens if t not in _NAME_STOPWORDS)


def _kml_description_text(html):
    """My Maps description (HTML with the photo <img>s inlined) -> plain text."""
    text = re.sub(r'<img[^>]*>', '', html or '')
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    # Draft descriptions ("n. ... / mail ....") are kept as they are
    # (2026-10-14 feedback: "vanno bene le descrizioni in bozza").
    return text


def load_mymaps_placemarks():
    """
    Fetch (or reuse the cached) My Maps KML and return
    {placemark name: {'folder', 'lon', 'lat', 'descrizione', 'foto': [urls]}}.
    A repeated name gets a " #2", " #3", ... suffix in KML order.
    """
    import xml.etree.ElementTree as ET

    if not os.path.exists(MYMAPS_KML_CACHE):
        print("    Downloading Google My Maps KML...")
        try:
            resp = requests.get(MYMAPS_KML_URL, headers=WIKIDATA_HEADERS, timeout=30)
            resp.raise_for_status()
            os.makedirs(os.path.dirname(MYMAPS_KML_CACHE), exist_ok=True)
            with open(MYMAPS_KML_CACHE, 'wb') as f:
                f.write(resp.content)
        except Exception as e:
            print("    Warning: My Maps KML unavailable, mappatura uses only OSM/manual positions:", e)
            return {}

    ns = '{http://www.opengis.net/kml/2.2}'
    root = ET.parse(MYMAPS_KML_CACHE).getroot()
    placemarks = {}
    for folder in root.iter(ns + 'Folder'):
        folder_name = (folder.findtext(ns + 'name') or '').strip()
        for pm in folder.findall(ns + 'Placemark'):
            coords = pm.findtext('.//' + ns + 'Point/' + ns + 'coordinates')
            if not coords:
                continue
            lon, lat = (float(v) for v in coords.strip().split(',')[:2])
            foto = []
            for data in pm.iter(ns + 'Data'):
                if data.get('name') == 'gx_media_links':
                    foto = (data.findtext(ns + 'value') or '').split()
            name = (pm.findtext(ns + 'name') or '').strip()
            key, n = name, 1
            while key in placemarks:
                n += 1
                key = f'{name} #{n}'
            placemarks[key] = {
                'folder': folder_name,
                'lon': lon,
                'lat': lat,
                'descrizione': _kml_description_text(pm.findtext(ns + 'description')),
                'foto': foto,
            }
    print(f"    My Maps: {len(placemarks)} placemarks.")
    return placemarks


def fetch_osm_elements(osm_ids):
    """
    {'node/1': {'c': (lon, lat), 't': {tags}}, ...} for the given OSM element
    ids (centroid for ways/relations), cached on disk. The tags carry the
    element's `wikidata`, so linked-by-id PoIs get a photo from
    enrich_missing_data like any other OSM PoI.
    """
    import json
    import time

    cache = {}
    if os.path.exists(OSM_ELEMENTS_CACHE):
        with open(OSM_ELEMENTS_CACHE) as f:
            cache = json.load(f)
    missing = sorted({i for i in osm_ids if i not in cache})
    if missing:
        by_type = {'node': [], 'way': [], 'relation': []}
        for osm_id in missing:
            kind, num = osm_id.split('/')
            by_type[kind].append(num)
        query = '[out:json][timeout:60];(' + ''.join(
            f'{kind}(id:{",".join(nums)});' for kind, nums in by_type.items() if nums
        ) + ');out center tags;'
        for attempt in range(4):
            try:
                resp = requests.post(OVERPASS_URL, data={'data': query}, headers=WIKIDATA_HEADERS, timeout=90)
                resp.raise_for_status()
                for el in resp.json()['elements']:
                    c = el.get('center', el)
                    cache[f"{el['type']}/{el['id']}"] = {'c': (c['lon'], c['lat']), 't': el.get('tags', {})}
                break
            except Exception as e:
                print(f"    Overpass id lookup failed (attempt {attempt + 1}):", e)
                if isinstance(e, requests.ConnectionError):
                    break  # host unreachable from this network: retrying won't help
                time.sleep(15)
        # Fallback: the main OSM API (2026-11-24: overpass-api.de refuses
        # connections from the FBK network while api.openstreetmap.org works).
        for osm_id in missing:
            if osm_id in cache:
                continue
            kind, num = osm_id.split('/')
            try:
                url = f"{OSM_API}/{kind}/{num}{'/full' if kind != 'node' else ''}.json"
                resp = requests.get(url, headers=WIKIDATA_HEADERS, timeout=30)
                resp.raise_for_status()
                els = resp.json()['elements']
                main = next(el for el in els if el['type'] == kind and str(el['id']) == num)
                nodes = [el for el in els if el['type'] == 'node' and 'lat' in el]
                if kind != 'node':
                    # Centroid of the member nodes: good enough for a PoI pin.
                    nodes = [el for el in nodes if el['id'] in set(main.get('nodes', []))] or nodes
                lon = sum(n['lon'] for n in nodes) / len(nodes)
                lat = sum(n['lat'] for n in nodes) / len(nodes)
                cache[osm_id] = {'c': (lon, lat), 't': main.get('tags', {})}
            except Exception as e:
                print(f"    OSM API lookup failed for {osm_id}:", e)
        os.makedirs(os.path.dirname(OSM_ELEMENTS_CACHE), exist_ok=True)
        with open(OSM_ELEMENTS_CACHE, 'w') as f:
            json.dump(cache, f)
    return {i: cache[i] for i in osm_ids if i in cache}


# --- Data di creazione (2026-10-14 feedback) -----------------------------------
# "Data di origine della fonte": for OSM-linked PoIs the timestamp of the
# element's FIRST version; otherwise the local dataset's own compilation date
# (`data_aggiornamento`). My Maps-only PoIs have none (the KML carries no
# dates). A v1 timestamp never changes, so the cache lives in raw_data/ and,
# unlike cache/, survives update_data.sh -- only new elements are fetched.
OSM_CREATION_DATES = "../raw_data/osm_date_creazione.json"
OSM_API = "https://api.openstreetmap.org/api/0.6"
OSM_API_CHUNK = 100


def fetch_osm_creation_dates(osm_ids):
    """{'node/1': '2009-05-08', ...}: date of each element's version 1 (OSM API multi-fetch)."""
    import json

    cache = {}
    if os.path.exists(OSM_CREATION_DATES):
        with open(OSM_CREATION_DATES) as f:
            cache = json.load(f)
    missing = sorted({i for i in osm_ids if i not in cache})
    by_type = {}
    for osm_id in missing:
        kind, num = osm_id.split('/')
        by_type.setdefault(kind, []).append(num)

    def fetch(kind, nums):
        url = f"{OSM_API}/{kind}s.json?{kind}s=" + ','.join(f'{n}v1' for n in nums)
        resp = requests.get(url, headers=WIKIDATA_HEADERS, timeout=60)
        resp.raise_for_status()
        return {f"{el['type']}/{el['id']}": el['timestamp'][:10] for el in resp.json()['elements']}

    for kind, nums in by_type.items():
        for i in range(0, len(nums), OSM_API_CHUNK):
            chunk = nums[i:i + OSM_API_CHUNK]
            try:
                cache.update(fetch(kind, chunk))
            except Exception:
                # One redacted/unavailable v1 fails the whole batch: retry one by one.
                for num in chunk:
                    try:
                        cache.update(fetch(kind, [num]))
                    except Exception as e:
                        print(f"    No creation date for {kind}/{num}:", e)
    if missing:
        with open(OSM_CREATION_DATES, 'w') as f:
            json.dump(dict(sorted(cache.items())), f, indent=0)
    return {i: cache[i] for i in osm_ids if i in cache}


def add_creation_dates(gdf_utm, gdf_wgs84):
    """Fill `data_creazione` (ISO date) and `data_creazione_fonte` for every PoI."""
    print("--> Adding source creation dates (OSM first version / local dataset)...")
    osm_ids = {i for i in gdf_wgs84['osm_id'] if isinstance(i, str) and re.match(r'^(node|way|relation)/\d+$', i)}
    osm_dates = fetch_osm_creation_dates(osm_ids)
    local_dates = gdf_wgs84['data_fonte_locale'] if 'data_fonte_locale' in gdf_wgs84.columns else pd.Series('', index=gdf_wgs84.index)

    dates, sources = [], []
    for idx in gdf_wgs84.index:
        osm_id = gdf_wgs84.at[idx, 'osm_id']
        local = local_dates.at[idx]
        if osm_id in osm_dates:
            dates.append(osm_dates[osm_id]); sources.append('OpenStreetMap')
        elif isinstance(local, str) and local:
            dates.append(local); sources.append('Dataset Circoscrizione')
        else:
            dates.append(''); sources.append('')
    for gdf in (gdf_utm, gdf_wgs84):
        gdf['data_creazione'] = dates
        gdf['data_creazione_fonte'] = sources
        if 'data_fonte_locale' in gdf.columns:
            gdf.drop(columns=['data_fonte_locale'], inplace=True)
    n_osm = sources.count('OpenStreetMap'); n_local = sources.count('Dataset Circoscrizione')
    print(f"    Creation dates: {n_osm} from OSM, {n_local} from the local dataset, {len(sources) - n_osm - n_local} without.")
    return gdf_utm, gdf_wgs84


def download_mymaps_photo(url):
    """Download + downsize one My Maps photo into FOTO_OUTPUT_DIR; returns its public path or ''."""
    import hashlib
    from io import BytesIO
    from PIL import Image

    # The KML's own URL asks for the 16383px original (`fife=s16383`).
    fname = 'mymaps_' + hashlib.sha1(url.encode()).hexdigest()[:16] + '.jpg'
    out_path = os.path.join(FOTO_OUTPUT_DIR, fname)
    if not os.path.exists(out_path):
        try:
            resp = requests.get(re.sub(r'fife=s\d+', f'fife=s{FOTO_MAX_PX}', url), headers=WIKIDATA_HEADERS, timeout=30)
            resp.raise_for_status()
            img = Image.open(BytesIO(resp.content)).convert('RGB')
            img.thumbnail((FOTO_MAX_PX, FOTO_MAX_PX))
            os.makedirs(FOTO_OUTPUT_DIR, exist_ok=True)
            img.save(out_path, 'JPEG', quality=82, optimize=True)
        except Exception as e:
            print("    Warning: photo download failed:", e)
            return ''
    return FOTO_PUBLIC_PREFIX + fname


def classify_mappatura_poi(nome, gruppo_label):
    """(category, icon_name, sub_type, amenity_type) for a mappatura entry with no existing PoI."""
    nome_low = (nome or '').lower() + ' '
    for keyword, category, icon, sub_type, amenity_type in MAPPATURA_KEYWORDS:
        if keyword in nome_low:
            return category, icon, sub_type, amenity_type
    for keyword, category, icon in LOCAL_CATEGORY_KEYWORDS:
        if keyword in nome_low:
            return category, icon, icon, format_amenity_type(icon)
    _, category, icon = GRUPPI_SERVIZIO[gruppo_label]
    return category, icon, icon, gruppo_label


def assign_gruppo_servizio(row):
    """Fallback gruppo for PoIs the mappatura doesn't list: local `servizio` bucket, then OSM sub_type."""
    sub_type = row.get('sub_type', '')
    if sub_type in GRUPPI_SERVIZIO:
        return GRUPPI_SERVIZIO[sub_type][0]
    return GRUPPO_BY_SUB_TYPE.get(sub_type, 'altro')


def apply_mappatura(gdf_utm, gdf_wgs84):
    """
    Overlay the circoscrizione's mappatura onto the merged OSM+local PoIs.
    Each CSV row is attached to an existing PoI (pinned osm_id first, else best
    name match within MAPPATURA_MATCH_RADIUS_M of its position) or, failing
    that, added as a new PoI. Matched/new PoIs take the PDF name, the PDF
    group, the My Maps position, description and photo. Rows with no position
    at all are only reported. Every other PoI gets a gruppo_servizio from its
    sub_type (assign_gruppo_servizio).
    """
    print("--> Applying circoscrizione mappatura (PDF + Google My Maps)...")
    gdf_utm = gdf_utm.copy()
    gdf_wgs84 = gdf_wgs84.copy()
    gdf_utm['gruppo_servizio'] = gdf_utm.apply(assign_gruppo_servizio, axis=1)
    gdf_utm['mappatura_n'] = None
    gdf_utm['descrizione'] = ''
    stats = {'n_rows': 0, 'n_matched': 0, 'n_new': 0, 'n_photos': 0, 'rows': [], 'unused_placemarks': []}

    if not os.path.exists(MAPPATURA_INPUT):
        print("    Mappatura CSV not found, skipping.")
        for col in ('gruppo_servizio', 'mappatura_n', 'descrizione'):
            gdf_wgs84[col] = gdf_utm[col].values
        return gdf_utm, gdf_wgs84, stats

    mappatura = pd.read_csv(MAPPATURA_INPUT, dtype=str).fillna('')
    if 'coordinate' not in mappatura.columns:
        mappatura['coordinate'] = ''
    placemarks = load_mymaps_placemarks()
    used_placemarks = set()

    # Reference-only PoIs (parking, off-route signage) are never a mappatura target.
    candidates = gdf_utm[~gdf_utm['solo_riferimento'].map(lambda v: isinstance(v, (bool, np.bool_)) and bool(v))]

    # Every pinned OSM element: the already-loaded PoI when it's inside the
    # boundary, an id lookup otherwise (position for `coordinate == osm` rows,
    # tags -- wikidata -- for the new PoIs created from them).
    osm_wanted = set(mappatura['osm_id']) - {'', MAPPATURA_FORCE_NEW}
    osm_positions = {}
    for osm_id in osm_wanted:
        hits = gdf_wgs84.index[gdf_wgs84['osm_id'] == osm_id]
        if len(hits):
            geom = gdf_wgs84.at[hits[0], 'geometry']
            osm_positions[osm_id] = (geom.x, geom.y)
    osm_elements = fetch_osm_elements(osm_wanted - set(osm_positions))
    osm_positions.update({i: tuple(el['c']) for i, el in osm_elements.items()})

    # Pass 1: resolve each row's position (OSM, My Maps or manual) and pinned osm_id.
    resolved = []
    pos_src = {}
    for _, row in mappatura.iterrows():
        # "A | B": two My Maps placemarks for the same place (2026-10-14:
        # "Punto grigliate" = "Area picnic strada per Maranza"). The first
        # gives position and photo; descriptions are joined.
        pm = None
        for name in (n.strip() for n in row['mymaps'].split(' | ') if n.strip()):
            found = placemarks.get(name)
            if found is None:
                print(f"    Warning: My Maps placemark not found: {name!r}")
                continue
            used_placemarks.add(name)
            if pm is None:
                pm = dict(found)
            else:
                pm['descrizione'] = '\n\n'.join(d for d in (pm['descrizione'], found['descrizione']) if d)
                pm['foto'] = pm['foto'] or found['foto']
        if row['coordinate'] == MAPPATURA_COORD_OSM and row['osm_id'] in osm_positions:
            (lon, lat), src = osm_positions[row['osm_id']], 'OSM'
        else:
            if row['coordinate'] == MAPPATURA_COORD_OSM:
                print(f"    Warning: no OSM position for {row['nome']!r} ({row['osm_id']}), falling back")
            if pm is not None:
                (lon, lat), src = (pm['lon'], pm['lat']), 'My Maps'
            elif row['lat'] and row['lon']:
                (lon, lat), src = (float(row['lon']), float(row['lat'])), 'manuale'
            else:
                lon = lat = None
                src = ''
        pos_src[len(resolved)] = src
        resolved.append((row, pm, lon, lat))

    claimed = set()
    match = {}  # resolved position -> (candidate index, how)
    for r, (row, pm, lon, lat) in enumerate(resolved):
        if row['osm_id'] == MAPPATURA_FORCE_NEW:
            continue
        if row['osm_id']:
            hits = [i for i in candidates.index[candidates['osm_id'] == row['osm_id']] if i not in claimed]
            if hits:
                match[r] = (hits[0], 'osm_id')
                claimed.add(hits[0])

    # Pass 2: name matching around the position, assigned globally best-score
    # first so a generic row ("Area picnic Forte Roncogno") can't grab the PoI
    # a more specific later row ("Forte Sella di Roncogno") is the real match
    # for. A candidate must sit in the same gruppo (or the catch-all 'altro'):
    # bus stops are named after the place they serve ("Povo / Piazza Manci",
    # "Spré / Santa Lucia"), which otherwise out-scores everything nearby.
    # A pinned osm_id that isn't among the PoIs (e.g. a defibrillator, a tag
    # this pipeline doesn't fetch) is authoritative: no name fallback.
    generic_names = set(AMENITY_TYPE_LABELS_IT.values())
    pairs = []
    for r, (row, pm, lon, lat) in enumerate(resolved):
        if r in match or row['osm_id'] or lon is None:
            continue
        gruppo_key = GRUPPI_SERVIZIO[row['gruppo']][0]
        _, row_icon, row_sub_type, _ = classify_mappatura_poi(row['nome'], row['gruppo'])
        pt = gpd.GeoSeries([Point(lon, lat)], crs=WGS84_CRS).to_crs(TARGET_CRS).iloc[0]
        dists = candidates.geometry.distance(pt)
        for i in dists.index[dists <= MAPPATURA_MATCH_RADIUS_M]:
            cand = candidates.loc[i]
            if i in claimed or cand['gruppo_servizio'] not in (gruppo_key, 'altro'):
                continue
            score = fuzz.token_set_ratio(_norm_name(row['nome']), _norm_name(cand['name']))
            if pm is not None:
                score = max(score, fuzz.token_set_ratio(_norm_name(row['mymaps']), _norm_name(cand['name'])))
            unnamed = cand['name'] == cand['amenity_type'] or cand['name'] in generic_names
            if score >= MAPPATURA_NAME_THRESHOLD:
                pairs.append((score, r, i, f'nome {score:.0f}%'))
            elif dists[i] <= MAPPATURA_TYPE_RADIUS_M and unnamed and (cand['icon_name'], cand['sub_type']) == (row_icon, row_sub_type):
                pairs.append((MAPPATURA_NAME_THRESHOLD, r, i, f'stesso tipo, {dists[i]:.0f}m'))
            elif (dists[i] <= MAPPATURA_CLOSE_RADIUS_M and score >= MAPPATURA_CLOSE_NAME_THRESHOLD
                  and cand['gruppo_servizio'] == gruppo_key):
                pairs.append((score, r, i, f'nome {score:.0f}% a {dists[i]:.0f}m'))
    for score, r, i, how in sorted(pairs, key=lambda t: -t[0]):
        if r in match or i in claimed:
            continue
        match[r] = (i, how)
        claimed.add(i)

    new_records = []
    for r, (row, pm, lon, lat) in enumerate(resolved):
        gruppo_label = row['gruppo']
        gruppo_key = GRUPPI_SERVIZIO[gruppo_label][0]
        nome = row['nome']
        stats['n_rows'] += 1
        match_idx, how = match.get(r, (None, ''))

        if lon is None and match_idx is not None:
            lon, lat = gdf_wgs84.at[match_idx, 'geometry'].x, gdf_wgs84.at[match_idx, 'geometry'].y

        foto_url = ''
        if pm is not None and pm['foto']:
            foto_url = download_mymaps_photo(pm['foto'][0])
            if foto_url:
                stats['n_photos'] += 1
        descrizione = pm['descrizione'] if pm is not None else ''

        report_row = {'gruppo': gruppo_label, 'n': row['n'], 'nome': nome,
                      'posizione': pos_src[r] or ('OSM' if lon is not None else ''),
                      'osm_id': '', 'esito': '', 'note': row['note']}

        if lon is None:
            report_row['esito'] = 'non localizzato'
            stats['rows'].append(report_row)
            continue

        geom_wgs84 = Point(lon, lat)
        if match_idx is not None:
            stats['n_matched'] += 1
            for gdf in (gdf_utm, gdf_wgs84):
                gdf.at[match_idx, 'name'] = nome
                gdf.at[match_idx, 'gruppo_servizio'] = gruppo_key
                gdf.at[match_idx, 'mappatura_n'] = int(row['n'])
                if descrizione:
                    gdf.at[match_idx, 'descrizione'] = descrizione
                # Circoscrizione-curated photo wins over OSM/Wikidata stock ones.
                if foto_url:
                    gdf.at[match_idx, 'image_url'] = foto_url
            if pos_src[r] in ('My Maps', 'OSM'):
                gdf_wgs84.at[match_idx, 'geometry'] = geom_wgs84
                gdf_utm.at[match_idx, 'geometry'] = gpd.GeoSeries([geom_wgs84], crs=WGS84_CRS).to_crs(TARGET_CRS).iloc[0]
            report_row['osm_id'] = gdf_utm.at[match_idx, 'osm_id'] or ''
            report_row['esito'] = f"unito a PoI esistente ({how})"
        else:
            category, icon, sub_type, amenity_type = classify_mappatura_poi(nome, gruppo_label)
            new_records.append({
                'id': f'mappatura_{gruppo_key}_{row["n"]}',
                'osm_id': '' if row['osm_id'] == MAPPATURA_FORCE_NEW else row['osm_id'],
                'name': nome,
                'category': category,
                'sub_type': sub_type,
                'osm_tag': f'mappatura={gruppo_key}',
                'icon_name': icon,
                'amenity_type': amenity_type,
                'social_function': SOCIAL_FUNCTION_BY_CATEGORY[category],
                'image_url': foto_url,
                'indirizzo': '',
                'orari_apertura': '',
                'contatti': '',
                'sito_web': '',
                'accessibilita_disabili': '',
                'source': 'mappatura',
                'wikidata_id': osm_elements.get(row['osm_id'], {}).get('t', {}).get('wikidata', ''),
                'wikipedia_title': '',
                'accesso_pubblico': True,
                'offre_asporto': gruppo_key == 'ristorazione',
                'solo_riferimento': False,
                'gruppo_servizio': gruppo_key,
                'mappatura_n': int(row['n']),
                'descrizione': descrizione,
                'geometry': geom_wgs84,
            })
            stats['n_new'] += 1
            has_osm = row['osm_id'] and row['osm_id'] != MAPPATURA_FORCE_NEW
            report_row['osm_id'] = row['osm_id'] if has_osm else ''
            report_row['esito'] = 'nuovo PoI' + ('' if has_osm else ' (assente in OSM)')
        stats['rows'].append(report_row)

    stats['unused_placemarks'] = [
        (pm['folder'], name) for name, pm in placemarks.items() if name not in used_placemarks
    ]

    for col in ('gruppo_servizio', 'mappatura_n', 'descrizione'):
        gdf_wgs84[col] = gdf_utm[col].values
    if new_records:
        new_wgs84 = gpd.GeoDataFrame(new_records, crs=WGS84_CRS)
        new_utm = new_wgs84.to_crs(TARGET_CRS)
        gdf_utm = gpd.GeoDataFrame(pd.concat([gdf_utm, new_utm], ignore_index=True), geometry='geometry', crs=TARGET_CRS)
        gdf_wgs84 = gpd.GeoDataFrame(pd.concat([gdf_wgs84, new_wgs84], ignore_index=True), geometry='geometry', crs=WGS84_CRS)

    n_unlocated = sum(1 for r in stats['rows'] if r['esito'] == 'non localizzato')
    print(f"    Mappatura: {stats['n_rows']} rows -> {stats['n_matched']} attached to existing PoIs, "
          f"{stats['n_new']} new PoIs, {n_unlocated} without a position; {stats['n_photos']} photos; "
          f"{len(stats['unused_placemarks'])} My Maps placemarks not referenced.")
    return gdf_utm, gdf_wgs84, stats


# --- Wikidata enrichment -----------------------------------------------------

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
# Wikimedia's API etiquette rejects requests without a descriptive User-Agent
# (returns 403) -- see https://meta.wikimedia.org/wiki/User-Agent_policy.
WIKIDATA_HEADERS = {
    'User-Agent': 'PovoCivicHub/1.0 (https://github.com/povocivichub; data pipeline for build_data.py)'
}


def fetch_wikidata_enrichment(qid):
    """Fetch P18 (image) and P856 (official website) claims for a Wikidata QID."""
    try:
        resp = requests.get(WIKIDATA_API, params={
            'action': 'wbgetentities', 'ids': qid, 'props': 'claims', 'format': 'json'
        }, headers=WIKIDATA_HEADERS, timeout=6)
        resp.raise_for_status()
        claims = resp.json()['entities'].get(qid, {}).get('claims', {})

        image_url = ''
        if 'P18' in claims:
            filename = claims['P18'][0]['mainsnak']['datavalue']['value']
            image_url = f"https://commons.wikimedia.org/wiki/Special:FilePath/{filename.replace(' ', '_')}"

        website = ''
        if 'P856' in claims:
            website = claims['P856'][0]['mainsnak']['datavalue']['value']

        return image_url, website
    except Exception:
        return '', ''


def enrich_missing_data(gdf_utm, gdf_wgs84):
    """
    For POIs carrying an OSM `wikidata` tag with still-missing photo/website,
    query Wikidata. Scoped to tagged features only -- a full geographic-
    proximity Commons/Wikidata search across every POI would be slow and
    unreliable to run as part of a repeatable build.
    """
    print("--> Enriching missing photo/website data via Wikidata (wikidata-tagged POIs only)...")
    n_candidates, n_photo, n_website = 0, 0, 0
    cache = {}

    for idx in gdf_utm.index:
        qid = gdf_utm.at[idx, 'wikidata_id']
        if not qid:
            continue
        needs_photo = not gdf_utm.at[idx, 'image_url']
        needs_website = not gdf_utm.at[idx, 'sito_web']
        if not (needs_photo or needs_website):
            continue

        n_candidates += 1
        if qid not in cache:
            cache[qid] = fetch_wikidata_enrichment(qid)
        image_url, website = cache[qid]

        if needs_photo and image_url:
            gdf_utm.at[idx, 'image_url'] = image_url
            gdf_wgs84.at[idx, 'image_url'] = image_url
            n_photo += 1
        if needs_website and website:
            gdf_utm.at[idx, 'sito_web'] = website
            gdf_wgs84.at[idx, 'sito_web'] = website
            n_website += 1

    print(f"    Wikidata candidates checked: {n_candidates} -> {n_photo} photos, {n_website} websites enriched.")
    return gdf_utm, gdf_wgs84, {'n_candidates': n_candidates, 'n_photo': n_photo, 'n_website': n_website}


IMAGE_CHECK_HEADERS = {'User-Agent': WIKIDATA_HEADERS['User-Agent']}


def _image_url_is_reachable(url):
    """HEAD-check an image URL (falling back to a ranged GET if HEAD isn't allowed)."""
    import time

    if url.startswith('./'):
        # Re-hosted photo (see download_mymaps_photo), served from public/.
        return os.path.exists(os.path.join('../public', url[2:]))
    try:
        # Wikimedia Commons rate-limits bursts of checks with HTTP 429
        # (2026-10-14: valid Commons photos were being cleared as "broken").
        # Back off and retry; if it's still throttling, the link can't be
        # judged, so keep it rather than drop a probably-fine photo.
        for wait in (2, 5, 10, None):
            resp = requests.head(url, headers=IMAGE_CHECK_HEADERS, timeout=6, allow_redirects=True)
            if resp.status_code in (403, 405):
                # Some hosts (e.g. Wikimedia Commons' Special:FilePath redirects)
                # reject HEAD; a small ranged GET avoids downloading the full image.
                resp = requests.get(url, headers=IMAGE_CHECK_HEADERS, timeout=6,
                                    stream=True, allow_redirects=True)
            if resp.status_code != 429:
                return resp.status_code == 200
            if wait is None:
                return True
            time.sleep(wait)
    except (requests.ConnectionError, requests.Timeout):
        # Host unreachable from *this* network (2026-11-24: i.postimg.cc and
        # gis.comune.trento.it don't route from the FBK network). That says
        # nothing about the link itself, so keep it, as with the 429 case.
        print("    Warning: could not reach", url, "- keeping it")
        return True
    except Exception:
        return False


def verify_image_urls(gdf_utm, gdf_wgs84):
    """
    Verify every PoI's `image_url` actually resolves (2026-07-25 feedback).
    Broken links are cleared to '' -- the frontend then falls back to a drawn
    placeholder (colored badge + icon emoji) instead of a dead <img>.
    """
    print("--> Verifying PoI image URLs are reachable...")
    n_checked, n_broken = 0, 0
    cache = {}

    for idx in gdf_utm.index:
        url = gdf_utm.at[idx, 'image_url']
        if not url:
            continue

        n_checked += 1
        if url not in cache:
            cache[url] = _image_url_is_reachable(url)
        if not cache[url]:
            gdf_utm.at[idx, 'image_url'] = ''
            gdf_wgs84.at[idx, 'image_url'] = ''
            n_broken += 1

    print(f"    Image URLs checked: {n_checked} -> {n_broken} broken (cleared, frontend uses a placeholder).")
    return gdf_utm, gdf_wgs84, {'n_checked': n_checked, 'n_broken': n_broken}


# Tobler's hiking function (1993), offset by +0.05 the same way the edge-weight
# loop below applies it -- factored out so the "flat ground" baseline used for
# the per-PoI fatica index (see calculate_accessibility_distances) is provably
# the same formula, evaluated at grade=0, rather than a separately-hardcoded
# number that could drift out of sync.
# Circoscrizione review (Ilaria & Ornella, autumn 2026). The Google Sheet
# "Dati PovoCivicHub" is a row-per-PoI review of the map; its tab "Abbinamento
# mappa" links each row number (n) to our PoI id. raw_data/revisione_
# circoscrizione.csv is a snapshot of both joined. Rows whose name/ICC/vocazione
# were identical (mostly benches) can't be told apart, but within every such
# group the reviewers gave the same decision, so any assignment is equivalent.
# Photos live in raw_data/foto_circoscrizione/ named
#   N-K-ANNO-FONTE.ext      (current photo K of row N)
#   N-K-S-ANNO-FONTE.ext    (historical photo; ANNO may be "ANNI 60", "XXXX")
# with N the sheet row number ("133 bis" = an extra entry with no row yet).
REVISIONE_INPUT = "../raw_data/revisione_circoscrizione.csv"
REVISIONE_FOTO_DIR = "../raw_data/foto_circoscrizione"
REVISIONE_FOTO_MAX_PX = 1200
_REVISIONE_FOTO_RE = re.compile(
    # Separators: "-" as agreed, but "_" and "." also turn up ("455.1.2026-...").
    r'^(?P<n>\d+(?: bis)?)[-_.](?P<k>\d+)[-_.](?:(?P<s>S)[-_.])?(?P<anno>[^-_.]+(?: \d+)?)[-_]+(?P<fonte>.+)$'
)


def _parse_revisione_foto(filename):
    stem, ext = os.path.splitext(filename)
    m = _REVISIONE_FOTO_RE.match(stem)
    if not m or ext.lower() not in ('.jpg', '.jpeg', '.png', '.webp'):
        return None
    fonte = re.sub(r'^https?[_:/]+', '', m['fonte']).strip(' _-')
    k, anno = m['k'], m['anno'].strip()
    # Tolerate the swapped form N-ANNO-K ("458-2026-1-Circoscrizione", 2026-11-28).
    if len(k) == 4 and anno.isdigit() and len(anno) <= 2:
        k, anno = anno, k
    n_num, _, n_bis = m['n'].partition(' ')
    return {
        'n': str(int(n_num)) + (' ' + n_bis if n_bis else ''), 'k': int(k), 'storica': bool(m['s']),
        'anno': '' if set(anno.upper()) <= {'X'} else anno.replace('?', '').strip(),
        'fonte': fonte, 'file': filename,
    }


# Sources as they appear in file names -> how they're credited on the photo.
FOTO_FONTE_ESTESA = {
    'Circoscrizione': 'Circoscrizione di Povo',
    'Sito Comune TN': 'Comune di Trento',
}
# Photos the local dataset (dati_circoscrizione.geojson) hot-linked on
# i.postimg.cc, saved into raw_data/foto_locali/<postimg id>.<ext> so the site
# doesn't depend on that host (2026-11-24: it's unreachable from some networks).
FOTO_LOCALI_DIR = "../raw_data/foto_locali"
FOTO_LOCALI_CREDIT = 'Circoscrizione di Povo'


def _watermark(img, text):
    """Burn a small '© text' credit into the bottom-right corner (white on a dark band)."""
    from PIL import ImageDraw, ImageFont

    w, h = img.size
    size = max(12, round(min(w, h) * 0.035))
    try:
        font = ImageFont.truetype('DejaVuSans.ttf', size)
    except OSError:
        try:
            font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', size)
        except OSError:
            font = ImageFont.load_default(size=size)
    draw = ImageDraw.Draw(img, 'RGBA')
    l, t, r, b = draw.textbbox((0, 0), text, font=font)
    pad = round(size * 0.4)
    x, y = w - (r - l) - 2 * pad, h - (b - t) - 2 * pad
    draw.rectangle([x, y, w, h], fill=(0, 0, 0, 140))
    draw.text((x + pad - l, y + pad - t), text, font=font, fill=(255, 255, 255, 235))
    return img


def _rehost_photo(src_path, fname, credit):
    """Downsize + watermark one photo into public/data/foto/; returns its public path or ''."""
    from PIL import Image

    out_path = os.path.join(FOTO_OUTPUT_DIR, fname)
    # Rebuilt every run: cheap (~40 files) and keeps the credit in sync with the file name.
    try:
        img = Image.open(src_path).convert('RGB')
        img.thumbnail((REVISIONE_FOTO_MAX_PX, REVISIONE_FOTO_MAX_PX))
        if credit:
            img = _watermark(img, '© ' + credit)
        os.makedirs(FOTO_OUTPUT_DIR, exist_ok=True)
        img.save(out_path, 'JPEG', quality=82, optimize=True)
    except Exception as e:
        print(f"    Warning: photo {src_path} could not be converted: {e}")
        return ''
    return FOTO_PUBLIC_PREFIX + fname


def _foto_credit(foto):
    """'© Circoscrizione di Povo, 23/08/2025' / '© archivio Claudia Bonvecchio, 1955'."""
    fonte = FOTO_FONTE_ESTESA.get(foto['fonte'], foto['fonte'])
    quando = foto.get('data_scatto') or (foto['anno'].lower() if foto['anno'].isupper() else foto['anno'])
    return ', '.join(p for p in (fonte, quando) if p)


def _exif_date(path):
    """EXIF capture date as dd/mm/yyyy, or '' (no EXIF, or unreadable)."""
    from PIL import Image

    try:
        ex = Image.open(path).getexif()
        raw = ex.get_ifd(0x8769).get(36867) or ex.get_ifd(0x8769).get(36868) or ex.get(306)
        m = re.match(r'(\d{4}):(\d{2}):(\d{2})', str(raw or ''))
        return f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m and m.group(1) != '0000' else ''
    except Exception:
        return ''


def _dedupe_and_date_fotos(fotos, stats):
    """
    (2026-11-28) Identical files uploaded under two names (533/534 Cimirlo):
    only the most recently modified one is kept. Current photos get their
    EXIF capture date ("data_scatto"), which wins over the year typed in the
    file name; historical photos keep the name's year, since their EXIF is
    the scan date (531-2-S says 2017). Name/EXIF year mismatches are listed
    in the report so the file names can be fixed.
    """
    import hashlib

    by_hash = {}
    for foto in fotos:
        path = os.path.join(REVISIONE_FOTO_DIR, foto['file'])
        with open(path, 'rb') as fh:
            by_hash.setdefault(hashlib.md5(fh.read()).hexdigest(), []).append(foto)
    kept = []
    for group in by_hash.values():
        group.sort(key=lambda f: os.path.getmtime(os.path.join(REVISIONE_FOTO_DIR, f['file'])))
        kept.append(group[-1])
        for dup in group[:-1]:
            stats.setdefault('foto_doppie', []).append(f"{dup['file']} = {group[-1]['file']} (tenuta la più recente)")
    for foto in kept:
        if foto['storica']:
            continue
        data = _exif_date(os.path.join(REVISIONE_FOTO_DIR, foto['file']))
        if not data:
            continue
        foto['data_scatto'] = data
        if foto['anno'].isdigit() and foto['anno'] != data[-4:]:
            stats.setdefault('foto_anno_diverso', []).append(
                f"{foto['file']}: nel nome {foto['anno']}, scattata il {data}")
        foto['anno'] = data[-4:]
    return sorted(kept, key=lambda f: f['file'])


def _rehost_revisione_foto(foto):
    n_slug = foto['n'].replace(' ', '')
    fname = f"circ_{n_slug}-{foto['k']}{'-S' if foto['storica'] else ''}.jpg"
    return _rehost_photo(os.path.join(REVISIONE_FOTO_DIR, foto['file']), fname, _foto_credit(foto))


def rehost_postimg_photos(gdf_utm, gdf_wgs84):
    """Replace i.postimg.cc image_url with the local copy in raw_data/foto_locali/, when present."""
    n = 0
    if not os.path.isdir(FOTO_LOCALI_DIR):
        return 0
    local = {os.path.splitext(f)[0]: f for f in os.listdir(FOTO_LOCALI_DIR)}
    for idx, url in gdf_utm['image_url'].items():
        m = re.match(r'https?://i\.postimg\.cc/([^/]+)/', str(url))
        if not m or m.group(1) not in local:
            continue
        public = _rehost_photo(os.path.join(FOTO_LOCALI_DIR, local[m.group(1)]),
                               f"locale_{m.group(1)}.jpg", FOTO_LOCALI_CREDIT)
        if public:
            for g in (gdf_utm, gdf_wgs84):
                g.at[idx, 'image_url'] = public
                g.at[idx, 'image_credit'] = FOTO_LOCALI_CREDIT
            n += 1
    return n


def _foto_caption(foto):
    return _foto_credit(foto)


def apply_revisione_circoscrizione(gdf_utm, gdf_wgs84):
    """
    Apply the Circoscrizione review: drop every bench and every row marked
    escludere=Sì, let their descriptions win over OSM/mappatura ones, and attach
    their photos (current -> image_url, historical -> image_storica_url).
    """
    print("--> Applying the Circoscrizione review (exclusions, descriptions, photos)...")
    stats = {'benches_removed': 0, 'excluded': 0, 'descrizioni': 0, 'link_approfondimento': 0,
             'foto_attuali': 0, 'foto_storiche': 0, 'foto_senza_punto': [], 'righe_senza_punto': []}
    gdf_utm = gdf_utm.copy()
    gdf_wgs84 = gdf_wgs84.copy()
    for col in ('approfondimento_url', 'image_credit', 'image_storica_url', 'image_storica_credit'):
        gdf_utm[col] = ''
        gdf_wgs84[col] = ''

    # 1. Benches go entirely (2026-11-24 decision), whatever their review row says.
    bench_mask = gdf_utm['sub_type'] == 'bench'
    stats['benches_removed'] = int(bench_mask.sum())

    if not os.path.exists(REVISIONE_INPUT):
        print(f"    {REVISIONE_INPUT} not found: only benches removed.")
        rows = []
    else:
        with open(REVISIONE_INPUT, encoding='utf-8') as fh:
            rows = list(csv.DictReader(fh))

    ids = gdf_utm['id'].astype(str)
    id_to_idx = {i: idx for idx, i in zip(gdf_utm.index, ids)}
    vocazioni_fisse = {}
    stats['vocazioni_fisse'] = vocazioni_fisse
    n_to_idx = {}
    excluded_ids = set()
    for row in rows:
        pid = (row.get('id') or '').strip()
        if not pid or pid not in id_to_idx:
            if pid or (row.get('escludere') or '').strip() == 'da inserire':
                stats['righe_senza_punto'].append(f"{row['n']} {row['nome']}")
            continue
        idx = id_to_idx[pid]
        n_to_idx[row['n'].strip()] = idx
        if (row.get('escludere') or '').strip() == 'Sì':
            excluded_ids.add(pid)
            continue
        # Moves requested by the Circoscrizione, placed on their stated
        # address via the Comune's house numbers (2026-11-24).
        lat, lon = (row.get('lat') or '').strip(), (row.get('lon') or '').strip()
        if lat and lon:
            pt_wgs = Point(float(lon), float(lat))
            pt_utm = gpd.GeoSeries([pt_wgs], crs=WGS84_CRS).to_crs(TARGET_CRS).iloc[0]
            gdf_wgs84.at[idx, 'geometry'] = pt_wgs
            gdf_utm.at[idx, 'geometry'] = pt_utm
            geouri = f'geo:{float(lat):.6f},{float(lon):.6f}'
            gdf_utm.at[idx, 'geouri'] = geouri
            gdf_wgs84.at[idx, 'geouri'] = geouri
            stats['spostati'] = stats.get('spostati', 0) + 1
        for field, col in (('indirizzo_nuovo', 'indirizzo'), ('tipo_servizio', 'amenity_type')):
            val = (row.get(field) or '').strip()
            if val:
                gdf_utm.at[idx, col] = val
                gdf_wgs84.at[idx, col] = val
        voc = (row.get('vocazione_secondaria') or '').strip()
        if voc:
            vocazioni_fisse[pid] = voc
        nome_nuovo = (row.get('nome_nuovo') or '').strip()
        if nome_nuovo:
            # Renames requested by the Circoscrizione (orange cells in the
            # sheet, approved 2026-11-24).
            gdf_utm.at[idx, 'name'] = nome_nuovo
            gdf_wgs84.at[idx, 'name'] = nome_nuovo
            stats['rinominati'] = stats.get('rinominati', 0) + 1
        descr = (row.get('descrizione') or '').strip()
        if descr.lower() in ('', 'da inserire'):
            continue
        if re.fullmatch(r'https?://\S+', descr):
            # A bare link (e.g. the parish centenary PDF): shown as "Approfondisci".
            gdf_utm.at[idx, 'approfondimento_url'] = descr
            gdf_wgs84.at[idx, 'approfondimento_url'] = descr
            stats['link_approfondimento'] += 1
        else:
            # Their text wins over OSM / mappatura descriptions (2026-11-24).
            gdf_utm.at[idx, 'descrizione'] = descr
            gdf_wgs84.at[idx, 'descrizione'] = descr
            stats['descrizioni'] += 1

    stats['foto_locali'] = rehost_postimg_photos(gdf_utm, gdf_wgs84)

    # 2. Photos, keyed on the sheet row number.
    fotos = []
    if os.path.isdir(REVISIONE_FOTO_DIR):
        for f in sorted(os.listdir(REVISIONE_FOTO_DIR)):
            foto = _parse_revisione_foto(f)
            if foto is None:
                if not f.startswith('.'):
                    stats['foto_senza_punto'].append(f + ' (nome non riconosciuto)')
                continue
            fotos.append(foto)
    fotos = _dedupe_and_date_fotos(fotos, stats)
    # Photos are grouped per "view": row N and its variants "N bis", "N ter"
    # are the same place shot from different viewpoints (2026-11-24). Each
    # view's first historical + first current photo form a comparison pair
    # for the popup's allora/oggi slider; a place can have several pairs,
    # switched with buttons. Pairs are ordered newest current photo first.
    views = {}
    for foto in sorted(fotos, key=lambda x: (x['n'], x['storica'], x['k'])):
        base = foto['n'].split(' ')[0]
        idx = n_to_idx.get(base)
        if idx is None:
            stats['foto_senza_punto'].append(foto['file'])
            continue
        public = _rehost_revisione_foto(foto)
        if not public:
            continue
        view = views.setdefault((idx, foto['n']), {})
        key = 'old' if foto['storica'] else 'new'
        if key not in view:  # first current / first historical photo per view
            view[key] = {'url': public, 'credit': _foto_caption(foto),
                         'anno': foto['anno'].lower() if foto['anno'].isupper() else foto['anno']}
            stats['foto_storiche' if foto['storica'] else 'foto_attuali'] += 1

    def _year(v):
        def y(key):
            m = re.search(r'\d{4}', v.get(key, {}).get('anno', ''))
            return int(m.group()) if m else 0
        # Newest current photo first; on a tie, the newest historical one
        # (Piazza Manci: 1955 <-> 2026 before fine 800 <-> 2026).
        return (y('new'), y('old'))

    gdf_utm['foto_coppie'] = ''
    gdf_wgs84['foto_coppie'] = ''
    by_poi = {}
    for (idx, _n), view in views.items():
        by_poi.setdefault(idx, []).append(view)
    for idx, vlist in by_poi.items():
        vlist.sort(key=_year, reverse=True)
        pairs = [v for v in vlist if 'old' in v and 'new' in v]
        new_only = next((v['new'] for v in vlist if 'new' in v), None)
        old_only = next((v['old'] for v in vlist if 'old' in v), None)
        main_new = pairs[0]['new'] if pairs else new_only
        main_old = pairs[0]['old'] if pairs else old_only
        for g in (gdf_utm, gdf_wgs84):
            # A review photo replaces any OSM/Wikidata/My Maps one.
            if main_new:
                g.at[idx, 'image_url'] = main_new['url']
                g.at[idx, 'image_credit'] = main_new['credit']
            if main_old:
                g.at[idx, 'image_storica_url'] = main_old['url']
                g.at[idx, 'image_storica_credit'] = main_old['credit']
            if pairs:
                # JSON string: GeoJSON/MapLibre properties can't carry nested arrays.
                g.at[idx, 'foto_coppie'] = json.dumps([
                    {'old': v['old']['url'], 'old_credit': v['old']['credit'],
                     'new': v['new']['url'], 'new_credit': v['new']['credit'],
                     'label': f"{v['old']['anno'] or 'allora'} ↔ {v['new']['anno'] or 'oggi'}"}
                    for v in pairs
                ], ensure_ascii=False)
        stats['coppie'] = stats.get('coppie', 0) + len(pairs)

    drop_mask = bench_mask | ids.isin(excluded_ids)
    stats['excluded'] = int((ids.isin(excluded_ids) & ~bench_mask).sum())
    gdf_utm = gdf_utm.loc[~drop_mask].reset_index(drop=True)
    gdf_wgs84 = gdf_wgs84.loc[~drop_mask.values].reset_index(drop=True)
    print(f"    Removed {stats['benches_removed']} benches and {stats['excluded']} other excluded PoIs; "
          f"{stats['descrizioni']} descriptions, {stats['link_approfondimento']} links, "
          f"{stats['foto_attuali']} current + {stats['foto_storiche']} historical photos applied, "
          f"{stats.get('coppie', 0)} allora/oggi pairs, {stats.get('rinominati', 0)} renamed, {stats.get('spostati', 0)} moved.")
    if stats['righe_senza_punto']:
        print("    Review rows with no PoI on the map:", ', '.join(stats['righe_senza_punto']))
    if stats['foto_senza_punto']:
        print("    Photos not attached:", ', '.join(stats['foto_senza_punto']))
    for line in stats.get('foto_doppie', []) + stats.get('foto_anno_diverso', []):
        print("      foto:", line)
    return gdf_utm, gdf_wgs84, stats


# --- Eventi di TuttaPovo (2026-11-24): logic in eventi.py, shared with the
# lightweight weekly updater update_eventi.py (GitHub Action).
def attach_eventi_tuttapovo(gdf_utm, gdf_wgs84):
    from eventi import link_eventi

    print("--> Linking TuttaPovo events to PoIs...")
    gdf_utm = gdf_utm.copy()
    gdf_wgs84 = gdf_wgs84.copy()
    for g in (gdf_utm, gdf_wgs84):
        g['eventi_n'] = 0
        g['eventi'] = ''
    per_poi, stats = link_eventi(set(gdf_utm['id'].astype(str)))
    id_to_idx = {str(i): idx for idx, i in zip(gdf_utm.index, gdf_utm['id'])}
    for pid, (n, shown) in per_poi.items():
        idx = id_to_idx[pid]
        for g in (gdf_utm, gdf_wgs84):
            g.at[idx, 'eventi_n'] = n
            g.at[idx, 'eventi'] = json.dumps(shown, ensure_ascii=False)
    return gdf_utm, gdf_wgs84, stats


def tobler_speed_kmh(grade):
    return 6.0 * math.exp(-3.5 * abs(grade + 0.05))


FLAT_WALK_SPEED_MS = tobler_speed_kmh(0.0) / 3.6


def _sample_raster_at_points(src, dtm_arr, nodata, xs, ys):
    """Nearest-pixel DTM lookup for a batch of UTM (x, y) points, 0.0 if out of bounds/nodata."""
    values = []
    for x, y in zip(xs, ys):
        try:
            row, col = src.index(x, y)
            if 0 <= row < src.height and 0 <= col < src.width:
                val = dtm_arr[row, col]
                if nodata is not None and val == nodata:
                    val = 0.0
            else:
                val = 0.0
        except Exception:
            val = 0.0
        values.append(float(val))
    return values


def integrate_dtm_and_tobler(G_utm, dtm_path, gdf_pois_utm=None):
    """
    Integrate DTM raster, compute Tobler travel times on pedestrian edges, and
    (if gdf_pois_utm is given) sample each PoI's own altitude directly from the
    raster -- reuses the single rasterio.open() rather than opening the file
    twice.
    """
    print(f"--> Integrating DTM raster ({dtm_path}) and computing Tobler travel times...")
    with rasterio.open(dtm_path) as src:
        dtm_arr = src.read(1)
        nodata = src.nodata

        node_elevations = {}
        for node, data in G_utm.nodes(data=True):
            x, y = data['x'], data['y']
            try:
                row, col = src.index(x, y)
                if 0 <= row < src.height and 0 <= col < src.width:
                    val = dtm_arr[row, col]
                    if nodata is not None and val == nodata:
                        val = 0.0
                else:
                    val = 0.0
            except Exception:
                val = 0.0
            node_elevations[node] = float(val)

        nx.set_node_attributes(G_utm, node_elevations, 'elevation')

        for u, v, k, data in G_utm.edges(keys=True, data=True):
            length = max(float(data.get('length', 1.0)), 0.1)
            z_u = node_elevations.get(u, 0.0)
            z_v = node_elevations.get(v, 0.0)
            grade = (z_v - z_u) / length
            speed_kmh = tobler_speed_kmh(grade)
            travel_time = length / max(speed_kmh / 3.6, 0.001)

            data['grade'] = grade
            data['travel_time'] = travel_time

        if gdf_pois_utm is not None and len(gdf_pois_utm) > 0:
            poi_xs = [g.x for g in gdf_pois_utm.geometry]
            poi_ys = [g.y for g in gdf_pois_utm.geometry]
            gdf_pois_utm['altitudine_m'] = np.round(
                _sample_raster_at_points(src, dtm_arr, nodata, poi_xs, poi_ys), 1
            )

    print("    DTM integration and Tobler travel time calculations complete.")
    return G_utm, gdf_pois_utm


def parse_gtfs_time(time_str):
    try:
        parts = str(time_str).strip().split(':')
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except Exception:
        return -1


def process_gtfs_feeds(gdf_utm):
    """Process GTFS feeds for peak and off-peak transit passages within Povo + 300m."""
    print("--> Processing GTFS feeds (Urban & Extraurban)...")
    buffer_poly = gdf_utm.geometry.union_all().buffer(300)

    gtfs_feeds = [
        ('urbano', GTFS_URBANO_INPUT),
        ('extraurbano', GTFS_EXTRAURBANO_INPUT)
    ]

    combined_stops_list = []

    for prefix, feed_path in gtfs_feeds:
        if not os.path.exists(feed_path):
            continue

        with zipfile.ZipFile(feed_path) as z:
            stops = pd.read_csv(z.open('stops.txt'))
            trips = pd.read_csv(z.open('trips.txt'))
            stop_times = pd.read_csv(z.open('stop_times.txt'))
            cal = pd.read_csv(z.open('calendar.txt')) if 'calendar.txt' in z.namelist() else pd.DataFrame()

            stops['unique_stop_id'] = prefix + '_' + stops['stop_id'].astype(str)
            stop_times['unique_stop_id'] = prefix + '_' + stop_times['stop_id'].astype(str)
            trips['unique_trip_id'] = prefix + '_' + trips['trip_id'].astype(str)
            stop_times['unique_trip_id'] = prefix + '_' + stop_times['trip_id'].astype(str)

            gdf_stops = gpd.GeoDataFrame(
                stops,
                geometry=gpd.points_from_xy(stops.stop_lon, stops.stop_lat),
                crs=WGS84_CRS
            ).to_crs(TARGET_CRS)

            filtered_stops = gdf_stops[gdf_stops.geometry.within(buffer_poly)].copy()
            if len(filtered_stops) == 0:
                continue

            target_stop_ids = set(filtered_stops['unique_stop_id'])
            st = stop_times[stop_times['unique_stop_id'].isin(target_stop_ids)].copy()
            st = st.merge(trips[['unique_trip_id', 'service_id']], on='unique_trip_id', how='left')

            if not cal.empty:
                st = st.merge(cal, on='service_id', how='left')

            st['sec'] = st['departure_time'].apply(parse_gtfs_time)

            is_weekday = (st.get('monday', 1) == 1) | (st.get('tuesday', 1) == 1) | (st.get('wednesday', 1) == 1) | (st.get('thursday', 1) == 1) | (st.get('friday', 1) == 1)
            is_peak_time = (st['sec'] >= 7 * 3600) & (st['sec'] <= 9 * 3600)
            is_evening_time = (st['sec'] >= 18 * 3600) & (st['sec'] <= 23 * 3600)
            is_weekend = (st.get('saturday', 0) == 1) | (st.get('sunday', 0) == 1)

            is_peak = is_weekday & is_peak_time
            is_offpeak = is_evening_time | is_weekend

            peak_counts = st[is_peak].groupby('unique_stop_id').size().to_dict()
            offpeak_counts = st[is_offpeak].groupby('unique_stop_id').size().to_dict()

            filtered_stops['peak_passages'] = filtered_stops['unique_stop_id'].map(lambda x: peak_counts.get(x, 0))
            filtered_stops['offpeak_passages'] = filtered_stops['unique_stop_id'].map(lambda x: offpeak_counts.get(x, 0))
            filtered_stops['feed'] = prefix

            combined_stops_list.append(filtered_stops)

    if combined_stops_list:
        combined_gtfs_stops = pd.concat(combined_stops_list, ignore_index=True)
    else:
        combined_gtfs_stops = gpd.GeoDataFrame(columns=['stop_id', 'stop_name', 'peak_passages', 'offpeak_passages', 'geometry'], crs=TARGET_CRS)

    print(f"    GTFS Processing complete: {len(combined_gtfs_stops)} stops in Povo+300m buffer.")
    return combined_gtfs_stops


def generate_h3_grid(gdf_wgs84, gdf_utm, res=9):
    """Generate Uber H3 resolution 9 hexagon grid clipped to Povo boundary."""
    print(f"--> Generating Uber H3 grid (resolution {res})...")
    poly_wgs84 = gdf_wgs84.geometry.union_all()

    geom_json = shapely.geometry.mapping(poly_wgs84)
    h3_shape = h3.geo_to_h3shape(geom_json)
    cells = h3.h3shape_to_cells(h3_shape, res=res)

    features = []
    for cell in cells:
        boundary = h3.cell_to_boundary(cell)
        poly = Polygon([(lng, lat) for lat, lng in boundary])
        features.append({'h3_id': cell, 'geometry': poly})

    gdf_hex = gpd.GeoDataFrame(features, crs=WGS84_CRS)
    gdf_hex_utm = gdf_hex.to_crs(TARGET_CRS)

    povo_poly_utm = gdf_utm.geometry.union_all()
    gdf_clipped = gpd.clip(gdf_hex_utm, povo_poly_utm).copy()
    gdf_clipped = gdf_clipped[~gdf_clipped.is_empty].reset_index(drop=True)

    print(f"    Generated {len(gdf_clipped)} H3 resolution {res} hexagons inside Povo boundary.")
    return gdf_clipped


def calculate_gtfs_accessibility(gdf_hex_utm, G_utm, gtfs_stops):
    """Connect GTFS stops to pedestrian network and compute Tobler walking travel time access."""
    if len(gtfs_stops) == 0:
        zeros = np.zeros(len(gdf_hex_utm))
        return zeros, zeros

    stop_xs = [pt.x for pt in gtfs_stops.geometry]
    stop_ys = [pt.y for pt in gtfs_stops.geometry]
    stop_nodes = ox.distance.nearest_nodes(G_utm, stop_xs, stop_ys)

    node_peak_supply = {node: 0.0 for node in G_utm.nodes()}
    node_offpeak_supply = {node: 0.0 for node in G_utm.nodes()}

    for stop_node, (_, stop_row) in zip(stop_nodes, gtfs_stops.iterrows()):
        peak_passages = float(stop_row['peak_passages'])
        offpeak_passages = float(stop_row['offpeak_passages'])

        if peak_passages <= 0 and offpeak_passages <= 0:
            continue

        lengths = nx.single_source_dijkstra_path_length(G_utm, stop_node, weight='travel_time')

        for target_node, walk_time_sec in lengths.items():
            decay = math.exp(-walk_time_sec / 300.0)
            if peak_passages > 0:
                node_peak_supply[target_node] += peak_passages * decay
            if offpeak_passages > 0:
                node_offpeak_supply[target_node] += offpeak_passages * decay

    hex_centroids_x = [row.geometry.centroid.x for _, row in gdf_hex_utm.iterrows()]
    hex_centroids_y = [row.geometry.centroid.y for _, row in gdf_hex_utm.iterrows()]
    hex_nodes = ox.distance.nearest_nodes(G_utm, hex_centroids_x, hex_centroids_y)

    peak_access = np.array([node_peak_supply.get(n, 0.0) for n in hex_nodes])
    offpeak_access = np.array([node_offpeak_supply.get(n, 0.0) for n in hex_nodes])

    return peak_access, offpeak_access


def calculate_accessibility_distances(gdf_pois_utm, G_utm, raw_pois_utm):
    """
    Compute, for every POI, the shortest pedestrian-network distance (metres) to
    the nearest bus/rail stop (d_bus_m) and to the nearest parking lot
    (d_parking_m). Reuses the pedestrian graph already fetched for the boundary
    area (no redundant second ox.graph_from_place download) and treats it as
    undirected, since one-way tagging on footways doesn't meaningfully restrict
    where a pedestrian can walk.
    NOTE: d_parking_m is a distance indicator only (2026-07-25 feedback: fetch
    parking for accessibility-distance purposes, but never score/display it as
    a PoI) -- it does not feed W_cat/ICC or any social/mix indicator, exactly
    like the old P_park term that was dropped entirely from those formulas.
    """
    print("--> Calculating network accessibility distances to bus stops and parking...")
    G_undirected = G_utm.to_undirected()

    def nodes_for(mask):
        if not isinstance(mask, pd.Series) or not mask.any():
            return []
        subset = raw_pois_utm[mask]
        xs = [g.centroid.x for g in subset.geometry]
        ys = [g.centroid.y for g in subset.geometry]
        return list(ox.distance.nearest_nodes(G_utm, xs, ys))

    highway_col = raw_pois_utm['highway'] if 'highway' in raw_pois_utm.columns else None
    railway_col = raw_pois_utm['railway'] if 'railway' in raw_pois_utm.columns else None
    pt_col = raw_pois_utm['public_transport'] if 'public_transport' in raw_pois_utm.columns else None
    amenity_col = raw_pois_utm['amenity'] if 'amenity' in raw_pois_utm.columns else None

    bus_mask = pd.Series(False, index=raw_pois_utm.index)
    if highway_col is not None:
        bus_mask |= (highway_col == 'bus_stop')
    if railway_col is not None:
        bus_mask |= railway_col.isin(['station', 'halt'])
    if pt_col is not None:
        bus_mask |= (pt_col == 'platform')

    parking_mask = pd.Series(False, index=raw_pois_utm.index)
    if amenity_col is not None:
        parking_mask |= (amenity_col == 'parking')

    bus_nodes = set(nodes_for(bus_mask))
    parking_nodes = set(nodes_for(parking_mask))
    print(f"    Accessibility sources: {len(bus_nodes)} bus/rail stop nodes, {len(parking_nodes)} parking-lot nodes.")

    dist_to_bus = nx.multi_source_dijkstra_path_length(G_undirected, bus_nodes, weight='length') if bus_nodes else {}
    dist_to_parking = nx.multi_source_dijkstra_path_length(G_undirected, parking_nodes, weight='length') if parking_nodes else {}

    # Tobler-weighted (slope-aware) walking TIME to the same sources, reusing
    # the 'travel_time' edge attribute computed in integrate_dtm_and_tobler --
    # this is what the per-PoI "fatica" (effort) index below is derived from,
    # alongside the flat-distance d_bus_m/d_parking_m above.
    time_to_bus = (nx.multi_source_dijkstra_path_length(G_undirected, bus_nodes, weight='travel_time')
                   if bus_nodes else {})
    time_to_parking = (nx.multi_source_dijkstra_path_length(G_undirected, parking_nodes, weight='travel_time')
                        if parking_nodes else {})

    poi_xs = [g.x for g in gdf_pois_utm.geometry]
    poi_ys = [g.y for g in gdf_pois_utm.geometry]
    poi_nodes = ox.distance.nearest_nodes(G_utm, poi_xs, poi_ys)

    FAR = 5000.0  # metres: fallback when unreachable within the extracted graph
    FAR_TIME = FAR / FLAT_WALK_SPEED_MS  # matching time fallback, same FAR distance at flat pace
    d_bus = np.array([dist_to_bus.get(n, FAR) for n in poi_nodes])
    d_parking = np.array([dist_to_parking.get(n, FAR) for n in poi_nodes])
    t_bus = np.array([time_to_bus.get(n, FAR_TIME) for n in poi_nodes])
    t_parking = np.array([time_to_parking.get(n, FAR_TIME) for n in poi_nodes])

    gdf_pois_utm['d_bus_m'] = np.round(d_bus, 1)
    gdf_pois_utm['d_parking_m'] = np.round(d_parking, 1)
    gdf_pois_utm['t_bus_min'] = np.round(t_bus / 60.0, 1)
    gdf_pois_utm['t_parking_min'] = np.round(t_parking / 60.0, 1)

    # "Fatica" (effort) index: how much longer the real, slope-aware walk
    # takes versus a flat-ground walk covering the same network distance, as a
    # percentage. 0% means effectively flat; clipped at 0 on the (occasional,
    # short-downhill) side where Tobler's function briefly outpaces the flat
    # baseline, since a negative "effort" percentage would read as a confusing
    # double-negative to a lay user rather than "easier than flat".
    flat_time_bus = np.maximum(d_bus / FLAT_WALK_SPEED_MS, 0.001)
    flat_time_parking = np.maximum(d_parking / FLAT_WALK_SPEED_MS, 0.001)
    gdf_pois_utm['fatica_bus_pct'] = np.round(np.clip((t_bus / flat_time_bus - 1.0) * 100, 0, None), 0)
    gdf_pois_utm['fatica_parking_pct'] = np.round(np.clip((t_parking / flat_time_parking - 1.0) * 100, 0, None), 0)
    return gdf_pois_utm


# --- Indirizzo dal civico più vicino (Comune di Trento, 2026-11-24) -----------
# Numeri civici from the Comune's GIS (toponomastica/civici_web, CC0),
# clipped to Povo + 150 m in raw_data/comune/civici_povo.geojson. Used only
# for PoIs that still have no address after the local dataset and OSM. A
# civico is a candidate within CIVICO_MAX_M straight-line; among candidates the
# one closest along the pedestrian graph wins, and it's rejected when the walk
# is much longer than the straight line (a civico across a wall/river/railway
# isn't "the" address of the PoI). The result is marked "(civico più vicino)".
CIVICI_INPUT = "../raw_data/comune/civici_povo.geojson"
CIVICO_MAX_M = 15
CIVICO_MAX_DETOUR_M = 30  # walk may exceed the straight line by at most this
CIVICO_SUFFIX = ' (civico più vicino)'
_LOWER_WORDS = {'di', 'del', 'della', 'delle', 'dei', 'degli', 'da', 'dal', 'alla', 'alle', 'al', 'ai',
                'allo', 'agli', 'e', 'in', 'sul', 'sulla', 'per'}


def _format_desvia(desvia):
    """'VIA SALE'' -> 'Via Salè', 'LOCALITA' PASSO CIMIRLO' -> 'Località Passo Cimirlo'."""
    accent = {'A': 'à', 'E': 'è', 'I': 'ì', 'O': 'ò', 'U': 'ù'}
    words = []
    for k, w in enumerate(desvia.strip().split()):
        if len(w) > 1 and w.endswith("'") and w[-2].upper() in accent:
            w = w[:-2] + accent[w[-2].upper()]
        low = w.lower()
        words.append(low if k and low in _LOWER_WORDS else low[:1].upper() + low[1:])
    return ' '.join(words)


def fill_indirizzo_from_civici(gdf_utm, gdf_wgs84, G_utm):
    print("--> Filling missing addresses from the Comune's house numbers (civico più vicino)...")
    stats = {'senza_indirizzo': 0, 'assegnati': 0, 'scartati_grafo': 0}
    if not os.path.exists(CIVICI_INPUT):
        print(f"    {CIVICI_INPUT} not found, skipped.")
        return gdf_utm, gdf_wgs84, stats
    civ = gpd.read_file(CIVICI_INPUT).to_crs(TARGET_CRS).reset_index(drop=True)
    G_und = G_utm.to_undirected()
    gdf_utm = gdf_utm.copy()
    gdf_wgs84 = gdf_wgs84.copy()
    missing = gdf_utm.index[gdf_utm['indirizzo'].fillna('').astype(str).str.strip() == '']
    stats['senza_indirizzo'] = len(missing)
    if len(missing) == 0:
        return gdf_utm, gdf_wgs84, stats
    sindex = civ.sindex
    civ_nodes = ox.distance.nearest_nodes(G_und, civ.geometry.x.values, civ.geometry.y.values)
    civ_snap = [civ.geometry.iloc[k].distance(Point(G_und.nodes[n]['x'], G_und.nodes[n]['y']))
                for k, n in enumerate(civ_nodes)]
    for idx in missing:
        pt = gdf_utm.geometry.loc[idx]
        if pt is None or pt.is_empty:
            continue
        pt = pt.centroid
        cand = [k for k in sindex.query(pt.buffer(CIVICO_MAX_M)) if civ.geometry.iloc[k].distance(pt) <= CIVICO_MAX_M]
        if not cand:
            continue
        p_node = ox.distance.nearest_nodes(G_und, pt.x, pt.y)
        p_snap = pt.distance(Point(G_und.nodes[p_node]['x'], G_und.nodes[p_node]['y']))
        lengths = nx.single_source_dijkstra_path_length(G_und, p_node, cutoff=CIVICO_MAX_M + CIVICO_MAX_DETOUR_M + 200,
                                                        weight='length')
        best, best_walk = None, None
        for k in cand:
            if civ_nodes[k] not in lengths:
                continue
            walk = p_snap + lengths[civ_nodes[k]] + civ_snap[k]
            # Same node / adjacent nodes: the walk is just the two snaps, which
            # over-states it; never let it be shorter than the straight line.
            walk = max(walk if civ_nodes[k] != p_node else civ.geometry.iloc[k].distance(pt), 0)
            if walk - civ.geometry.iloc[k].distance(pt) > CIVICO_MAX_DETOUR_M:
                continue
            if best_walk is None or walk < best_walk:
                best, best_walk = k, walk
        if best is None:
            stats['scartati_grafo'] += 1
            k = min(cand, key=lambda k: civ.geometry.iloc[k].distance(pt))
            walk = (p_snap + lengths[civ_nodes[k]] + civ_snap[k]) if civ_nodes[k] in lengths else None
            stats.setdefault('scartati', []).append(
                f"{gdf_utm.at[idx, 'name']} / {_format_desvia(civ.iloc[k]["desvia"])} {civ.iloc[k]['civico_alf']}: "
                f"{civ.geometry.iloc[k].distance(pt):.0f} m in linea d'aria, "
                + (f"{walk:.0f} m a piedi" if walk is not None else "non raggiungibile"))
            continue
        c = civ.iloc[best]
        addr = format_indirizzo(_format_desvia(c['desvia']), str(c['civico_alf'] or '').strip()) + CIVICO_SUFFIX
        gdf_utm.at[idx, 'indirizzo'] = addr
        gdf_wgs84.at[idx, 'indirizzo'] = addr
        stats['assegnati'] += 1
    print(f"    {stats['assegnati']} of {stats['senza_indirizzo']} PoIs without address got the nearest civico "
          f"(<= {CIVICO_MAX_M} m, reachable on foot); {stats['scartati_grafo']} rejected as not reachable.")
    for line in stats.get('scartati', []):
        print("      scartato:", line)
    return gdf_utm, gdf_wgs84, stats


# Aggregation-point sub_types used to decide whether a bench functions as
# neighbourhood social seating or isolated trail/street furniture (see
# reclassify_benches_by_proximity below, 2026-08-02 feedback: "farei
# riferimento a dove queste si trovano ... vicino a punti di interesse
# aggregativi ... parchi? supermercati? bar? ristoranti? scuole?
# università? ... o se lontane, in questo caso sono per occasionali").
BENCH_AGGREGATION_SUB_TYPES = {
    'park', 'garden', 'square', 'supermarket', 'bar', 'restaurant', 'cafe',
    'pub', 'fast_food', 'school', 'kindergarten', 'university', 'playground'
}
BENCH_AGGREGATION_WALK_M = 400.0  # ~5 minutes at a standard ~80 m/min walking pace


def reclassify_benches_by_proximity(gdf_pois_utm, G_utm):
    """
    A bench (amenity=bench) isn't a neighbourhood service in its own right --
    unlike every other sub_type, its social role depends entirely on where it
    sits, not on being a bench (2026-08-02 feedback). classify_and_transform_pois
    defaults every bench to 'residenti' like any other unclassified amenity;
    this overrides that using real network-walk proximity: a bench within a
    ~5-minute walk of an aggregation point (BENCH_AGGREGATION_SUB_TYPES)
    counts as neighbourhood social seating ('residenti'), everything farther
    away serves passers-by/hikers more than residents ('occasionali'). Runs
    before calculate_icc so the ICC's W_cat component sees the same final
    category as everything downstream.
    """
    bench_mask = gdf_pois_utm['sub_type'] == 'bench'
    n_benches = int(bench_mask.sum())
    if n_benches == 0:
        return gdf_pois_utm

    aggregation_pois = gdf_pois_utm[gdf_pois_utm['sub_type'].isin(BENCH_AGGREGATION_SUB_TYPES)]
    near_ids = set()
    if len(aggregation_pois) > 0:
        G_undirected = G_utm.to_undirected()
        aggregation_nodes = set(ox.distance.nearest_nodes(
            G_utm, [g.x for g in aggregation_pois.geometry], [g.y for g in aggregation_pois.geometry]
        ))
        dist_to_aggregation = nx.multi_source_dijkstra_path_length(G_undirected, aggregation_nodes, weight='length')

        bench_pois = gdf_pois_utm[bench_mask]
        bench_nodes = ox.distance.nearest_nodes(
            G_utm, [g.x for g in bench_pois.geometry], [g.y for g in bench_pois.geometry]
        )
        for poi_id, node in zip(bench_pois.index, bench_nodes):
            if dist_to_aggregation.get(node, math.inf) <= BENCH_AGGREGATION_WALK_M:
                near_ids.add(poi_id)

    gdf_pois_utm.loc[bench_mask, 'category'] = 'occasionali'
    gdf_pois_utm.loc[gdf_pois_utm.index.isin(near_ids), 'category'] = 'residenti'
    gdf_pois_utm.loc[bench_mask, 'social_function'] = (
        gdf_pois_utm.loc[bench_mask, 'category'].map(SOCIAL_FUNCTION_BY_CATEGORY)
    )

    print(f"    Panchine (amenity=bench) vicine (<= {BENCH_AGGREGATION_WALK_M:.0f}m) a punti aggregativi "
          f"-> residenti: {len(near_ids)} / {n_benches}; le restanti -> occasionali.")
    return gdf_pois_utm


def calculate_icc(gdf_pois_utm):
    """
    Compute the Indice di Classe Civica (ICC) per POI on a 0-100 scale.
    Original formula was 0.40*W_cat + 0.25*A_bus + 0.15*P_park + 0.20*Q_data;
    the P_park term was dropped entirely (2026-07-25: parking isn't mapped or
    scored anymore), and so was Q_data (2026-11-24: how complete a PoI's card
    is -- hours, contacts, photo -- measures mapping effort, not civic role;
    adding the review photos alone moved ICC by ~6 points). Remaining weights
    renormalized to sum to 1:
    ICC = (0.6154*W_cat + 0.3846*A_bus) * 100
    q_data is still computed and exported as a separate card-completeness
    indicator, it just doesn't enter ICC.
    """
    print("--> Calculating Indice di Classe Civica (ICC)...")

    remaining = 0.40 + 0.25  # = 0.65, the original weights minus P_park's 0.15 and Q_data's 0.20
    w_cat_weight = 0.40 / remaining
    a_bus_weight = 0.25 / remaining

    w_cat = gdf_pois_utm['category'].map(W_CAT).fillna(0.5)
    a_bus = (1 - gdf_pois_utm['d_bus_m'] / 800.0).clip(lower=0, upper=1)

    def field_filled(val):
        s = str(val).strip()
        return s not in ('', 'nan', '-', 'None')

    q_data = gdf_pois_utm.apply(
        lambda row: sum(field_filled(row.get(f, '')) for f in ICC_QUALITY_FIELDS) / len(ICC_QUALITY_FIELDS),
        axis=1
    )

    icc = (w_cat_weight * w_cat + a_bus_weight * a_bus) * 100

    gdf_pois_utm['w_cat'] = np.round(w_cat, 3)
    gdf_pois_utm['a_bus'] = np.round(a_bus, 3)
    gdf_pois_utm['q_data'] = np.round(q_data, 3)
    gdf_pois_utm['icc_score'] = np.round(icc, 1)

    print("    ICC medio per categoria:")
    print(gdf_pois_utm.groupby('category')['icc_score'].mean().round(1).to_string())
    return gdf_pois_utm


def calculate_scores_and_mixite(gdf_hex_utm, G_utm, gdf_pois_utm, gtfs_stops):
    """
    Compute res_score, comm_score, occa_score weighted with massive POIs & GTFS frequency,
    and compute Shannon Entropy mix_index per hexagon.
    """
    print("--> Calculating weighted hexagon scores and Mixité Index with massive POIs...")

    # Places of worship, anything not openly accessible (access=private/no/
    # customers), and unnamed generic shelters don't represent a neighbourhood
    # service available to the general population, so they're excluded from
    # the indicator calculation entirely (2026-07-25 feedback) -- they still
    # show up on the map/table, just don't count toward
    # res_score/comm_score/occa_score/mix_index. An unnamed "Rifugio /
    # Pensilina" (amenity=shelter) is ambiguous clutter unless it's actually a
    # bus-stop shelter -- but those were already reclassified to
    # category='pendolari' in classify_and_transform_pois, so checking
    # category=='cross_civic' here only catches the non-bus-shelter ones.
    # `solo_riferimento` (parking, off-route trail signage -- see
    # classify_and_transform_pois) is the same kind of "shown but not
    # counted" PoI as the other three conditions here: real, queryable map
    # markers that don't represent a neighbourhood service in their own right.
    excluded_mask = (
        (gdf_pois_utm['sub_type'] == 'place_of_worship') |
        (gdf_pois_utm['accesso_pubblico'] == False) |  # noqa: E712
        ((gdf_pois_utm['sub_type'] == 'shelter') & (gdf_pois_utm['category'] == 'cross_civic') & (gdf_pois_utm['name'] == '')) |
        (gdf_pois_utm['solo_riferimento'] == True)  # noqa: E712
    )
    gdf_indic = gdf_pois_utm[~excluded_mask]
    print(f"    PoI esclusi dal calcolo indicatori (luoghi di culto, accesso non pubblico, "
          f"rifugi/pensiline senza nome, o PoI di solo riferimento): {excluded_mask.sum()}")

    # Filter POIs by category
    gdf_res = gdf_indic[gdf_indic['category'] == 'residenti']
    gdf_comm = gdf_indic[gdf_indic['category'] == 'pendolari']
    gdf_occa = gdf_indic[gdf_indic['category'] == 'occasionali']

    # Shared/third-place PoIs (see PUBLIC_INTEREST_SUB_TYPES) cross-feed every
    # axis they don't already belong to at a reduced weight -- a category
    # alone doesn't capture that e.g. a public football pitch (residenti)
    # also interests pendolari/occasionali, so this dimension is layered on
    # top of, not instead of, the category split above.
    gdf_shared = gdf_indic[gdf_indic['sub_type'].isin(PUBLIC_INTEREST_SUB_TYPES)]
    gdf_shared_for_res = gdf_shared[gdf_shared['category'] != 'residenti']
    gdf_shared_for_occa = gdf_shared[gdf_shared['category'] != 'occasionali']

    # Picnic areas (and, since 2026-07-28, amenity=bbq barbecue spots -- same
    # outdoor-lunch-spot role) only make sense as a pendolari lunch-break draw
    # if there's actually takeaway food nearby, within a ~5-minute walk
    # (2026-07-25 feedback) -- unlike every other PUBLIC_INTEREST_SUB_TYPES
    # entry, these two sub_types' contribution to comm_score specifically is
    # gated on this proximity check (they still freely cross-feed res_score,
    # and occa_score is their own home axis, unaffected).
    OUTDOOR_LUNCH_SUB_TYPES = {'picnic_site', 'bbq'}
    WALK_5MIN_M = 400.0  # ~5 minutes at a standard ~80 m/min walking pace
    takeaway_pois = gdf_indic[gdf_indic['offre_asporto'] == True]  # noqa: E712
    picnic_mask = gdf_shared['sub_type'].isin(OUTDOOR_LUNCH_SUB_TYPES)
    picnic_near_takeaway_ids = set()
    if picnic_mask.any() and len(takeaway_pois) > 0:
        G_undirected_food = G_utm.to_undirected()
        takeaway_nodes = set(ox.distance.nearest_nodes(
            G_utm, [g.x for g in takeaway_pois.geometry], [g.y for g in takeaway_pois.geometry]
        ))
        dist_to_takeaway = nx.multi_source_dijkstra_path_length(G_undirected_food, takeaway_nodes, weight='length')

        picnic_pois = gdf_shared[picnic_mask]
        picnic_nodes = ox.distance.nearest_nodes(
            G_utm, [g.x for g in picnic_pois.geometry], [g.y for g in picnic_pois.geometry]
        )
        for poi_id, node in zip(picnic_pois.index, picnic_nodes):
            if dist_to_takeaway.get(node, math.inf) <= WALK_5MIN_M:
                picnic_near_takeaway_ids.add(poi_id)
    print(f"    Aree picnic/bbq vicine (<= {WALK_5MIN_M:.0f}m) a cibo d'asporto, rilevanti anche per pendolari: "
          f"{len(picnic_near_takeaway_ids)} / {picnic_mask.sum()}")

    picnic_eligible_for_comm = ~picnic_mask | gdf_shared.index.isin(picnic_near_takeaway_ids)
    gdf_shared_for_comm = gdf_shared[(gdf_shared['category'] != 'pendolari') & picnic_eligible_for_comm]

    def compute_raw_poi_score(hex_geom, pois_gdf):
        if len(pois_gdf) == 0:
            return 0.0
        centroid = hex_geom.centroid
        spatial_index = pois_gdf.sindex
        possible_matches_index = list(spatial_index.intersection(hex_geom.bounds))
        possible_matches = pois_gdf.iloc[possible_matches_index]
        exact_matches = possible_matches[possible_matches.intersects(hex_geom)]
        # Each PoI inside the hex contributes its POI_WEIGHT instead of a flat
        # 1.0 -- a university counts for more than a drinking fountain.
        weighted_count_inside = exact_matches['sub_type'].map(POI_WEIGHT).fillna(1.0).sum()

        distances = pois_gdf.distance(centroid)
        min_dist = distances.min() if len(distances) > 0 else 1000.0
        proximity = math.exp(-min_dist / 250.0)

        return (weighted_count_inside * 2.0) + proximity

    raw_res_poi = np.array([compute_raw_poi_score(r.geometry, gdf_res) for _, r in gdf_hex_utm.iterrows()])
    raw_comm_poi = np.array([compute_raw_poi_score(r.geometry, gdf_comm) for _, r in gdf_hex_utm.iterrows()])
    raw_occa_poi = np.array([compute_raw_poi_score(r.geometry, gdf_occa) for _, r in gdf_hex_utm.iterrows()])
    raw_shared_res = np.array([compute_raw_poi_score(r.geometry, gdf_shared_for_res) for _, r in gdf_hex_utm.iterrows()])
    raw_shared_comm = np.array([compute_raw_poi_score(r.geometry, gdf_shared_for_comm) for _, r in gdf_hex_utm.iterrows()])
    raw_shared_occa = np.array([compute_raw_poi_score(r.geometry, gdf_shared_for_occa) for _, r in gdf_hex_utm.iterrows()])

    # GTFS walking accessibility
    peak_transit, offpeak_transit = calculate_gtfs_accessibility(gdf_hex_utm, G_utm, gtfs_stops)

    # Combine scores: each axis's own-category PoIs count fully, plus a
    # reduced (0.5x) contribution from every shared/third-place PoI that
    # belongs to a *different* category -- see PUBLIC_INTEREST_SUB_TYPES.
    res_combined = raw_res_poi + (0.5 * raw_shared_res) + offpeak_transit
    comm_combined = raw_comm_poi + (0.5 * raw_shared_comm) + peak_transit
    occa_combined = raw_occa_poi + (0.5 * raw_shared_occa) + offpeak_transit

    def normalize(arr):
        min_val, max_val = arr.min(), arr.max()
        if max_val > min_val:
            return (arr - min_val) / (max_val - min_val)
        return np.zeros_like(arr)

    norm_res = normalize(res_combined)
    norm_comm = normalize(comm_combined)
    norm_occa = normalize(occa_combined)

    mix_index = []
    max_entropy = math.log(3.0)
    # Below this combined-score floor there isn't enough real signal (POIs
    # inside/near the hex) to call the area "mixed" -- with res/comm/occa all
    # near-zero, their *relative* proportions can look artificially balanced
    # (Shannon entropy maxes out on near-empty countryside just as readily as
    # on a genuinely lively square), which would otherwise flag most of a fine
    # H3 res-10 grid as "mixed" (2026-07-25: this happened in practice, ~76%
    # of hexagons). Below the floor, treat the hex as having no clear
    # vocation yet rather than a false-positive mixed one.
    SIGNAL_FLOOR = 0.15

    for r, c, o in zip(norm_res, norm_comm, norm_occa):
        total = r + c + o
        if total <= SIGNAL_FLOOR:
            mix_index.append(0.0)
        else:
            p_r = r / total
            p_c = c / total
            p_o = o / total

            h_val = 0.0
            for p in [p_r, p_c, p_o]:
                if p > 0:
                    h_val -= p * math.log(p)

            mix_index.append(max(0.0, min(1.0, h_val / max_entropy)))

    gdf_hex_utm['res_score'] = np.round(norm_res, 4)
    gdf_hex_utm['comm_score'] = np.round(norm_comm, 4)
    gdf_hex_utm['occa_score'] = np.round(norm_occa, 4)
    gdf_hex_utm['mix_index'] = np.round(mix_index, 4)

    # Make the cross-feed above an explicit, queryable per-PoI attribute
    # instead of just an internal scoring detail (2026-07-25 feedback:
    # "dobbiamo mettere categoria principale ed una secondaria che indica per
    # quale altra categoria [conta]"). A PoI's `categoria_secondaria` lists
    # every OTHER category its own axis-membership above actually feeds into
    # -- empty for anything not in PUBLIC_INTEREST_SUB_TYPES (or a picnic
    # site too far from takeaway food to count for pendolari), and excluded
    # PoIs (place_of_worship/private) also end up empty since they were never
    # part of gdf_shared in the first place.
    secondary_res_ids = set(gdf_shared_for_res.index)
    secondary_comm_ids = set(gdf_shared_for_comm.index)
    secondary_occa_ids = set(gdf_shared_for_occa.index)

    def compute_secondary_categories(idx):
        cats = []
        if idx in secondary_res_ids:
            cats.append('residenti')
        if idx in secondary_comm_ids:
            cats.append('pendolari')
        if idx in secondary_occa_ids:
            cats.append('occasionali')
        # Comma-joined string, not a list -- GeoJSON/OGR property serialization
        # doesn't handle list-typed columns cleanly, and a plain string is
        # just as easy for the frontend to split on ',' when non-empty.
        return ','.join(cats)

    gdf_pois_utm['categoria_secondaria'] = gdf_pois_utm.index.map(compute_secondary_categories)

    print("    Score calculations and Mixité Index complete.")
    return gdf_hex_utm, gdf_pois_utm


def export_results(gdf_hex_utm, gdf_boundary_utm, gdf_pois_wgs84):
    """Reproject to EPSG:4326 and export GeoJSON files to public/data/."""
    print("--> Exporting results to public/data/ (EPSG:4326)...")
    gdf_hex_wgs84 = gdf_hex_utm.to_crs(WGS84_CRS)
    gdf_boundary_wgs84 = gdf_boundary_utm.to_crs(WGS84_CRS)

    os.makedirs("public/data", exist_ok=True)

    print("--> Exporting", GRID_OUTPUT)
    gdf_hex_wgs84.to_file(GRID_OUTPUT, driver="GeoJSON")

    print("--> Exporting", BOUNDARY_OUTPUT)
    gdf_boundary_wgs84.to_file(BOUNDARY_OUTPUT, driver="GeoJSON")

    print("--> Exporting", POIS_OUTPUT)
    # A concat with an empty frame (e.g. no MANUAL_POIS) turns these bool
    # columns into dtype object, which the GeoJSON writer serializes as the
    # strings "True"/"False" -- and "False" is truthy in the frontend
    # (2026-10-14: every PoI popup showed "Solo riferimento").
    gdf_pois_wgs84 = gdf_pois_wgs84.copy()
    for col in ('solo_riferimento', 'accesso_pubblico', 'offre_asporto'):
        if col in gdf_pois_wgs84.columns:
            gdf_pois_wgs84[col] = gdf_pois_wgs84[col].map(lambda v: str(v).strip().lower() == 'true').astype(bool)
    gdf_pois_wgs84.to_file(POIS_OUTPUT, driver="GeoJSON")

    print("--> All exports completed successfully!")


def write_report(path, stats, gdf_pois_wgs84):
    """Write a Markdown processing report: coverage, enrichment, ICC, anomalies."""
    print("--> Writing processing report to", path)
    local_stats = stats['local']
    dedup_stats = stats['dedup']
    enrich_stats = stats['enrich']
    image_check_stats = stats['image_check']
    manual_count = stats['manual_count']
    n_private_sport_removed = stats['n_private_sport_removed']
    mappatura_stats = stats['mappatura']
    total_final = len(gdf_pois_wgs84)

    lines = []
    lines.append("# Report di Elaborazione — Povo Civic Hub")
    lines.append("")
    lines.append("_Generato automaticamente da `python_pipeline/build_data.py`._")
    lines.append("")

    lines.append("## 1. Copertura dei PoI")
    lines.append("")
    lines.append(f"- PoI grezzi nel file locale (Circoscrizione di Povo): **{local_stats['n_raw']}**")
    lines.append(f"- Duplicati esatti rimossi dal dataset locale: **{local_stats['n_deduped_internal']}**")
    lines.append(f"- PoI locali dopo la deduplica interna: **{local_stats['n_final']}**")
    lines.append(f"- PoI estratti da OpenStreetMap: **{dedup_stats['n_osm']}**")
    lines.append(
        f"- Corrispondenze locale ↔ OSM fuse: **{dedup_stats['n_matched']}** "
        f"(di cui **{dedup_stats['n_matched_by_osm_id']}** per `osm_id` esatto, "
        f"**{dedup_stats['n_matched'] - dedup_stats['n_matched_by_osm_id']}** per prossimità "
        f"<= {DEDUP_RADIUS_M}m + similarità nome > {DEDUP_NAME_THRESHOLD}%)"
    )
    lines.append(f"- PoI solo locali (nessun corrispondente OSM): **{dedup_stats['n_local_standalone']}**")
    lines.append(f"- PoI solo OSM (nessun corrispondente locale): **{dedup_stats['n_osm_standalone']}**")
    lines.append(f"- PoI iniettati manualmente (assenti da OSM e dal dataset locale): **{manual_count}**")
    lines.append(
        f"- Impianti sportivi ad accesso privato rimossi (non solo esclusi dagli indicatori, "
        f"eliminati dal dataset): **{n_private_sport_removed}**"
    )
    lines.append(f"- **Totale PoI finali nel dataset unificato: {total_final}**")
    lines.append("")

    evs = stats.get('eventi')
    if evs:
        lines.append("## 1d. Eventi di TuttaPovo")
        lines.append("")
        lines.append(f"- Eventi letti: **{evs['eventi']}**, collegati a un punto della mappa: **{evs['abbinati']}**")
        lines.append(f"- Miniature delle locandine: **{evs['locandine']}**")
        if evs['non_abbinati']:
            lines.append("- Eventi senza un luogo riconosciuto (fuori Povo, generici o non luoghi; "
                         "per collegarli aggiungere una regola in raw_data/eventi_luoghi.csv):")
            for loc in sorted(set(evs['non_abbinati'])):
                lines.append(f"  - {loc}")
        lines.append("")

    civ = stats.get('civici')
    if civ:
        lines.append("## 1c. Indirizzi dal civico più vicino (Comune di Trento)")
        lines.append("")
        lines.append(f"- PoI senza indirizzo prima di questo passaggio: **{civ['senza_indirizzo']}**")
        lines.append(f"- Indirizzo assegnato dal civico più vicino (<= {CIVICO_MAX_M} m, raggiungibile a piedi): **{civ['assegnati']}**")
        lines.append(f"- Civici vicini scartati perché non raggiungibili sul grafo pedonale: **{civ['scartati_grafo']}** "
                     "(da verificare a mano: nelle piazze e nei cortili il grafo OSM non ha i passaggi interni)")
        for line in civ.get('scartati', []):
            lines.append(f"  - {line}")
        lines.append("")

    rev = stats.get('revisione')
    if rev:
        lines.append("## 1a. Revisione della Circoscrizione (foglio \"Dati PovoCivicHub\")")
        lines.append("")
        lines.append(f"- Panchine eliminate: **{rev['benches_removed']}**")
        lines.append(f"- Altri PoI eliminati (escludere = Sì): **{rev['excluded']}**")
        lines.append(f"- Descrizioni della Circoscrizione applicate: **{rev['descrizioni']}** (+ {rev['link_approfondimento']} link \"Approfondisci\")")
        lines.append(f"- Foto attuali: **{rev['foto_attuali']}**, foto storiche: **{rev['foto_storiche']}**")
        for label, items in (("Righe senza punto sulla mappa", rev['righe_senza_punto']),
                             ("Foto non collegate", rev['foto_senza_punto']),
                             ("Foto doppie (file identici)", rev.get('foto_doppie', [])),
                             ("Anno nel nome diverso dalla data di scatto (EXIF)", rev.get('foto_anno_diverso', []))):
            if items:
                lines.append(f"- {label}: " + ', '.join(items))
        lines.append("")

    lines.append("## 1b. Mappatura servizi della Circoscrizione (PDF + Google My Maps)")
    lines.append("")
    lines.append(
        f"- Voci in `raw_data/mappatura_povo.csv`: **{mappatura_stats['n_rows']}** -> "
        f"**{mappatura_stats['n_matched']}** unite a PoI esistenti, **{mappatura_stats['n_new']}** nuovi PoI, "
        f"**{sum(1 for r in mappatura_stats['rows'] if r['esito'] == 'non localizzato')}** senza posizione"
    )
    lines.append(f"- Foto importate dalla My Maps: **{mappatura_stats['n_photos']}**")
    lines.append("- Allineamento OSM: le voci con `osm_id` vuoto non hanno (ancora) un corrispondente in OpenStreetMap.")
    lines.append("")
    lines.append("| Gruppo | N. | Nome | Posizione | osm_id | Esito | Note |")
    lines.append("|---|---|---|---|---|---|---|")
    for r in mappatura_stats['rows']:
        lines.append(f"| {r['gruppo']} | {r['n']} | {r['nome']} | {r['posizione']} | {r['osm_id']} | {r['esito']} | {r['note']} |")
    lines.append("")
    if mappatura_stats['unused_placemarks']:
        lines.append("Segnaposto della My Maps non presenti nella tabella PDF (da valutare):")
        lines.append("")
        for folder, name in mappatura_stats['unused_placemarks']:
            lines.append(f"- {folder}: {name}")
        lines.append("")

    lines.append("## 2. Arricchimento Dati (Wikidata)")
    lines.append("")
    lines.append(f"- PoI con tag `wikidata` verificati: **{enrich_stats['n_candidates']}**")
    lines.append(f"- Foto recuperate automaticamente: **{enrich_stats['n_photo']}**")
    lines.append(f"- Siti web recuperati automaticamente: **{enrich_stats['n_website']}**")
    lines.append(
        "- _Nota: l'arricchimento è limitato ai PoI con tag `wikidata` OSM espliciti. "
        "Una ricerca per prossimità geografica su Wikidata/Commons per tutti i PoI non è "
        "stata implementata: sarebbe troppo lenta e poco affidabile (falsi positivi) per "
        "una pipeline eseguita ripetutamente._"
    )
    lines.append("")

    lines.append("## 2b. Verifica Immagini")
    lines.append("")
    lines.append(f"- PoI con `image_url` verificati: **{image_check_stats['n_checked']}**")
    lines.append(f"- Link non raggiungibili (ripuliti, il frontend mostra un placeholder): **{image_check_stats['n_broken']}**")
    lines.append("")

    lines.append("## 3. Qualità del Dato")
    lines.append("")
    for field in KEY_QUALITY_FIELDS:
        filled = gdf_pois_wgs84[field].apply(lambda v: str(v).strip() not in ('', 'nan', '-', 'None')).sum()
        lines.append(f"- `{field}` compilato: **{filled} / {len(gdf_pois_wgs84)}**")
    lines.append("")

    lines.append("## 4. Indice di Classe Civica (ICC) medio per categoria")
    lines.append("")
    lines.append("| Categoria | W_cat | ICC medio | N. PoI |")
    lines.append("|---|---|---|---|")
    for cat, w in W_CAT.items():
        subset = gdf_pois_wgs84[gdf_pois_wgs84['category'] == cat]
        mean_icc = subset['icc_score'].mean() if len(subset) else 0.0
        lines.append(f"| {cat} | {w:.1f} | {mean_icc:.1f} | {len(subset)} |")
    lines.append("")

    lines.append("## 5. Anomalie Rilevate")
    lines.append("")
    no_geom = gdf_pois_wgs84[gdf_pois_wgs84.geometry.isna() | gdf_pois_wgs84.geometry.is_empty]
    if len(no_geom) > 0:
        lines.append(f"- **{len(no_geom)} PoI privi di coordinate valide** (esclusi dal dataset finale).")
    else:
        lines.append("- Nessun PoI privo di coordinate valide.")
    lines.append(
        f"- Il file locale conteneva {local_stats['n_raw']} feature per sole "
        f"{local_stats['n_final']} entità reali (ogni PoI era duplicato esattamente 2 volte "
        "nell'export sorgente, con proprietà identiche); tra i duplicati, alcuni presentavano "
        "coordinate leggermente diverse tra le due copie (fino a ~400m in un caso, 'Pizza Rio') "
        "— è stata mantenuta la prima occorrenza."
    )
    lines.append(
        "- Il PoI manuale \"Mercato Zonale del Martedì\" (iniettato a mano in una versione "
        "precedente della pipeline) è stato rimosso: il dataset locale fornisce ora un "
        "\"Mercato Settimanale\" più accurato e autorevole (martedì/mercoledì/sabato mattina)."
    )
    lines.append("")

    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))
    print("    Report written.")


def add_geouri(gdf_pois_utm, gdf_pois_wgs84):
    """
    Add a `geo:` URI (RFC 5870, e.g. 'geo:46.062345,11.178234') built from
    each PoI's final WGS84 point -- lets a client open the PoI directly in a
    native maps app. Computed here (after the local<->OSM merge and manual
    POIs are appended, so geometry is final) rather than per-source at
    extraction time, since a fused local+OSM record adopts OSM's more
    precise geometry (see deduplicate_and_merge) -- computing it earlier
    would bake in the wrong coordinates for every fused PoI.
    """
    geouri = gdf_pois_wgs84.geometry.apply(
        lambda p: f'geo:{p.y:.6f},{p.x:.6f}' if p is not None and not p.is_empty else ''
    )
    gdf_pois_utm = gdf_pois_utm.copy()
    gdf_pois_wgs84 = gdf_pois_wgs84.copy()
    gdf_pois_utm['geouri'] = geouri.values
    gdf_pois_wgs84['geouri'] = geouri.values
    return gdf_pois_utm, gdf_pois_wgs84


def drop_private_sport_facilities(gdf_pois_utm, gdf_pois_wgs84):
    """
    Fully remove sport facilities (pitches, courts, sports centres -- see
    SPORT_FACILITY_ICONS) whose OSM `access` tag marks them non-public. Unlike
    the broader accesso_pubblico exclusion in calculate_scores_and_mixite
    (which keeps private PoIs visible on the map/table but drops them from the
    indicator calculation), these are dropped from the dataset entirely
    (2026-07-26 feedback): a private sport facility isn't just "not a
    neighbourhood service," it's stricter than even a residenti-only one --
    only the owner's own guests can use it, so it has no place being shown as
    a usable community amenity at all.
    """
    mask = gdf_pois_utm['icon_name'].isin(SPORT_FACILITY_ICONS) & (gdf_pois_utm['accesso_pubblico'] == False)  # noqa: E712
    n_removed = int(mask.sum())
    print(f"--> Removing private-access sport facilities entirely (not just from indicators): {n_removed}")
    gdf_pois_utm = gdf_pois_utm.loc[~mask].reset_index(drop=True)
    gdf_pois_wgs84 = gdf_pois_wgs84.loc[~mask.values].reset_index(drop=True)
    return gdf_pois_utm, gdf_pois_wgs84, n_removed


def main():
    print("=== POVO CIVIC HUB - GEOGRAPHIC DATA ANALYSIS PIPELINE (ICC EDITION) ===")
    gdf_wgs84, gdf_utm = load_boundary()
    pick_overpass_url()
    G_utm, raw_pois_utm = fetch_osm_graph_and_pois(gdf_wgs84)
    if raw_pois_utm is None or len(raw_pois_utm) < 100:
        # Sanity guard: a truncated/empty Overpass answer must never overwrite
        # the published dataset (2026-11-24: an empty mirror response produced
        # a 140-PoI map). Normal runs fetch ~1000 raw OSM features.
        raise SystemExit(f"Only {0 if raw_pois_utm is None else len(raw_pois_utm)} OSM features fetched: "
                         "Overpass answer looks incomplete, aborting without writing outputs.")
    named_routes_buffer = fetch_named_hiking_routes(gdf_wgs84)
    gdf_osm_utm, gdf_osm_wgs84 = classify_and_transform_pois(raw_pois_utm, named_routes_buffer)
    gdf_osm_utm, gdf_osm_wgs84 = apply_osm_field_overrides(gdf_osm_utm, gdf_osm_wgs84)

    gdf_local_utm, gdf_local_wgs84, local_stats = load_local_dataset(LOCAL_DATASET_INPUT)

    gdf_pois_utm, gdf_pois_wgs84, dedup_stats = deduplicate_and_merge(
        gdf_local_utm, gdf_local_wgs84, gdf_osm_utm, gdf_osm_wgs84
    )

    manual_utm, manual_wgs84 = build_manual_pois()
    gdf_pois_utm = gpd.GeoDataFrame(
        pd.concat([gdf_pois_utm, manual_utm], ignore_index=True), geometry='geometry', crs=TARGET_CRS
    )
    gdf_pois_wgs84 = gpd.GeoDataFrame(
        pd.concat([gdf_pois_wgs84, manual_wgs84], ignore_index=True), geometry='geometry', crs=WGS84_CRS
    )

    gdf_pois_utm, gdf_pois_wgs84, mappatura_stats = apply_mappatura(gdf_pois_utm, gdf_pois_wgs84)

    gdf_pois_utm, gdf_pois_wgs84 = add_geouri(gdf_pois_utm, gdf_pois_wgs84)
    gdf_pois_utm, gdf_pois_wgs84 = add_creation_dates(gdf_pois_utm, gdf_pois_wgs84)

    gdf_pois_utm, gdf_pois_wgs84, n_private_sport_removed = drop_private_sport_facilities(gdf_pois_utm, gdf_pois_wgs84)

    gdf_pois_utm, gdf_pois_wgs84, enrich_stats = enrich_missing_data(gdf_pois_utm, gdf_pois_wgs84)
    gdf_pois_utm, gdf_pois_wgs84, image_check_stats = verify_image_urls(gdf_pois_utm, gdf_pois_wgs84)
    gdf_pois_utm, gdf_pois_wgs84, revisione_stats = apply_revisione_circoscrizione(gdf_pois_utm, gdf_pois_wgs84)
    gdf_pois_utm, gdf_pois_wgs84, eventi_stats = attach_eventi_tuttapovo(gdf_pois_utm, gdf_pois_wgs84)

    G_utm, gdf_pois_utm = integrate_dtm_and_tobler(G_utm, DTM_INPUT, gdf_pois_utm)
    gdf_pois_wgs84['altitudine_m'] = gdf_pois_utm['altitudine_m'].values
    gtfs_stops = process_gtfs_feeds(gdf_utm)

    gdf_pois_utm = calculate_accessibility_distances(gdf_pois_utm, G_utm, raw_pois_utm)
    for col in ['d_bus_m', 'd_parking_m', 't_bus_min', 't_parking_min', 'fatica_bus_pct', 'fatica_parking_pct']:
        gdf_pois_wgs84[col] = gdf_pois_utm[col].values

    gdf_pois_utm, gdf_pois_wgs84, civici_stats = fill_indirizzo_from_civici(gdf_pois_utm, gdf_pois_wgs84, G_utm)

    gdf_pois_utm = reclassify_benches_by_proximity(gdf_pois_utm, G_utm)
    for col in ['category', 'social_function']:
        gdf_pois_wgs84[col] = gdf_pois_utm[col].values

    gdf_pois_utm = calculate_icc(gdf_pois_utm)
    for col in ['w_cat', 'a_bus', 'q_data', 'icc_score']:
        gdf_pois_wgs84[col] = gdf_pois_utm[col].values

    gdf_hex_utm = generate_h3_grid(gdf_wgs84, gdf_utm, res=10)
    gdf_hex_scored, gdf_pois_utm = calculate_scores_and_mixite(gdf_hex_utm, G_utm, gdf_pois_utm, gtfs_stops)
    gdf_pois_wgs84['categoria_secondaria'] = gdf_pois_utm['categoria_secondaria'].values
    # Secondary vocations fixed by the Circoscrizione win over the computed ones.
    fisse = revisione_stats.get('vocazioni_fisse', {})
    if fisse:
        mask = gdf_pois_wgs84['id'].astype(str).isin(fisse)
        vals = gdf_pois_wgs84.loc[mask, 'id'].astype(str).map(fisse).values
        gdf_pois_wgs84.loc[mask, 'categoria_secondaria'] = vals
        gdf_pois_utm.loc[mask.values, 'categoria_secondaria'] = vals
        print(f"--> Secondary vocation fixed by the Circoscrizione on {int(mask.sum())} PoIs.")

    export_results(gdf_hex_scored, gdf_utm, gdf_pois_wgs84)

    write_report(REPORT_OUTPUT, {
        'local': local_stats,
        'dedup': dedup_stats,
        'enrich': enrich_stats,
        'image_check': image_check_stats,
        'manual_count': len(manual_utm),
        'mappatura': mappatura_stats,
        'n_private_sport_removed': n_private_sport_removed,
        'revisione': revisione_stats,
        'civici': civici_stats,
        'eventi': eventi_stats
    }, gdf_pois_wgs84)

    print("=== PIPELINE EXECUTED SUCCESSFULLY ===")


if __name__ == "__main__":
    main()
