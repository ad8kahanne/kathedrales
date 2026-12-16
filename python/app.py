import base64
import html
import json
import os
import queue
import threading
import time
import unicodedata
from urllib.parse import quote
import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components
from streamlit_searchbox import st_searchbox

try:
    from streamlit.runtime.scriptrunner import add_script_run_ctx
except ImportError:  # anciennes versions de Streamlit
    def add_script_run_ctx(thread, ctx=None):
        return thread

# --- Configuration & Constantes ---

GEO_API_URL = "https://geo.api.gouv.fr"
OVERPASS_SERVERS = (
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
)
# Mettez ici votre vraie adresse de contact : les serveurs publics Overpass
# demandent que chaque application soit identifiable.
OVERPASS_HEADERS = {
    "User-Agent": "AtlasLieuxSacres/2.0 (https://github.com/votre-repo; contact@exemple.fr) Streamlit-App",
    "Referer": "https://atlas-lieux-sacres.streamlit.app",
}
# Si un serveur n'a pas répondu après ce délai, on en interroge un second en
# parallèle : la première réponse valable l'emporte.
OVERPASS_HEDGE_DELAY = 4.0
OVERPASS_MAX_PARALLEL = 3
# Temps maximal passé à essayer les serveurs pour UNE requête (en secondes).
OVERPASS_MAX_SECONDS = 120
OVERPASS_SERVER_TIMEOUT = 60

SITE_TAGS_TO_KEEP = {
    "addr:city",
    "amenity",
    "archaeological_site",
    "building",
    "historic",
    "landuse",
    "man_made",
    "memorial",
    "name",
    "name:fr",
    "natural",
    "religion",
    "route",
    "sacred",
    "site_type",
}

# Marqueur spécial : la clé doit être ABSENTE de l'objet OSM.
ABSENT = "__absent__"

# Syntaxe des filtres (chaque filtre = une liste de conditions qui doivent toutes être vraies) :
#   ("clé", "valeur")   -> la clé a exactement cette valeur
#   ("clé", None)       -> la clé existe, quelle que soit sa valeur
#   ("clé", ABSENT)     -> la clé n'existe pas
#   ("clé", "!valeur")  -> la clé existe et sa valeur est différente


def one_of(key, values):
    """Génère un filtre simple pour chaque valeur d'une même clé."""
    return tuple(((key, value),) for value in values)


CATEGORY_DEFINITIONS = {
    "worship": {
        "label": "Églises, abbayes et lieux de culte",
        "description": (
            "Cathédrales, basiliques, églises, chapelles, abbayes, monastères, "
            "couvents, mais aussi temples, mosquées, synagogues et pagodes."
        ),
        "filters": (
            (("amenity", "place_of_worship"),),
            (("amenity", "monastery"),),
            (("denomination", None),),
            *one_of(
                "building",
                (
                    "basilica", "bell_tower", "cathedral", "chapel", "church",
                    "collegiate_church", "convent", "monastery", "religious",
                    "mosque", "pagoda", "stupa", "synagogue", "temple",
                ),
            ),
            *one_of(
                "historic",
                (
                    "abbey", "basilica", "cathedral", "chapel", "charterhouse",
                    "church", "convent", "hermitage", "monastery", "priory",
                ),
            ),
        ),
    },
    "sacred": {
        "label": "Croix, calvaires, oratoires et sites sacrés",
        "description": (
            "Calvaires, croix de chemin, oratoires, sanctuaires, grottes, "
            "sources et fontaines sacrées, sites naturels vénérés et chemins "
            "de pèlerinage."
        ),
        "filters": (
            *one_of(
                "historic",
                (
                    "calvary", "cross", "shrine", "wayside_chapel",
                    "wayside_cross", "wayside_shrine",
                ),
            ),
            *one_of("man_made", ("cross", "wayside_cross")),
            (("amenity", "shrine"),),
            (("building", "shrine"),),
            (("route", "pilgrimage"),),
            (("sacred", None),),
            (("natural", None), ("religion", None)),
            (("amenity", "fountain"), ("religion", None)),
            (("man_made", "water_well"), ("religion", None)),
        ),
    },
    "castles": {
        "label": "Châteaux, fortifications et ruines",
        "description": (
            "Châteaux, forts, manoirs, remparts, portes de ville, tours, "
            "donjons et toutes les ruines."
        ),
        "filters": (
            *one_of(
                "historic",
                (
                    "castle", "city_gate", "citywalls", "fort",
                    "fortification", "manor", "ruins", "tower",
                ),
            ),
            *one_of("building", ("castle", "ruins")),
            (("ruins", None),),
            (("castle_type", None),),
            (("tower:type", "defensive"),),
            (("barrier", "city_wall"),),
        ),
    },
    "funerary": {
        "label": "Cimetières, tombeaux et mémoriaux",
        "description": (
            "Cimetières, nécropoles, mausolées, tombeaux, ossuaires, mémoriaux "
            "et monuments aux morts."
        ),
        "filters": (
            (("landuse", "cemetery"),),
            (("amenity", "grave_yard"),),
            (("amenity", "crematorium"),),
            (("memorial", None),),
            (("tomb", None),),
            (("cemetery", None),),
            *one_of(
                "historic",
                (
                    "burial", "cemetery", "grave", "memorial", "mausoleum",
                    "necropolis", "ossuary", "tomb",
                ),
            ),
            *one_of("building", ("mausoleum", "ossuary", "tomb")),
        ),
    },
    "archaeological": {
        "label": "Sites archéologiques et mégalithes",
        "description": (
            "Menhirs, dolmens, cromlechs, tumulus, pierres dressées et "
            "vestiges antiques."
        ),
        "filters": (
            *one_of(
                "historic",
                (
                    "archaeological_site", "burial_mound", "megalith",
                    "rune_stone", "stone", "tumulus",
                ),
            ),
            (("archaeological_site", None),),
            (("megalith_type", None),),
            (("historic:civilization", None),),
            (("site_type", None),),
        ),
    },
    "monuments": {
        "label": "Monuments et autre patrimoine historique",
        "description": (
            "Monuments, obélisques, moulins, lavoirs et bâtiments protégés qui "
            "n'entrent dans aucune des cinq autres catégories."
        ),
        # Catégorie « reste » : jamais de doublon avec les cinq autres.
        "only_unclassified": True,
        "filters": (
            (("historic", None),),
            (("heritage", None),),
            (("ref:mhs", None),),
            (("man_made", "obelisk"),),
        ),
    },
}

st.set_page_config(
    page_title="Atlas des lieux sacrés",
    page_icon="🏛️",
    layout="wide",
)


# --- Fonctions de Filtrage et Classification ---

def matches_selector(tags, selector):
    for key, expected in selector:
        if expected is None:
            if key not in tags:
                return False
        elif expected == ABSENT:
            if key in tags:
                return False
        elif expected.startswith("!"):
            if key not in tags or tags[key] == expected[1:]:
                return False
        elif tags.get(key) != expected:
            return False
    return True


def matches_category(tags, category_id):
    definition = CATEGORY_DEFINITIONS.get(category_id)
    if definition is None:
        raise ValueError("Catégorie de recherche inconnue.")
    if not any(matches_selector(tags, f) for f in definition["filters"]):
        return False
    if definition.get("only_unclassified"):
        return not any(
            matches_category(tags, other_id)
            for other_id, other in CATEGORY_DEFINITIONS.items()
            if not other.get("only_unclassified")
        )
    return True


def selector_to_overpass(key, expected):
    if expected is None:
        return f'["{key}"]'
    if expected == ABSENT:
        return f'[!"{key}"]'
    if expected.startswith("!"):
        return f'["{key}"]["{key}"!="{expected[1:]}"]'
    return f'["{key}"="{expected}"]'


def condition_implies(condition, other):
    """Vrai si tout objet respectant `condition` respecte aussi `other`."""
    key, expected = condition
    other_key, other_expected = other
    if key != other_key:
        return False
    if other_expected is None:
        return expected != ABSENT
    return expected == other_expected


def selector_is_covered(selector, broader):
    """Vrai si `broader` ramène déjà tout ce que ramènerait `selector`."""
    return all(
        any(condition_implies(condition, wanted) for condition in selector)
        for wanted in broader
    )


def build_overpass_statements(category_ids=None):
    """Construit les instructions Overpass à partir des filtres des catégories,
    en supprimant celles qui sont déjà couvertes par une instruction plus large
    (moins d'instructions = serveur plus rapide, mêmes résultats)."""
    if category_ids is None:
        category_ids = list(CATEGORY_DEFINITIONS)
    selectors = list(dict.fromkeys(
        selector
        for category_id in category_ids
        for selector in CATEGORY_DEFINITIONS[category_id]["filters"]
    ))
    useful = [
        selector for selector in selectors
        if not any(
            other != selector and selector_is_covered(selector, other)
            for other in selectors
        )
    ]

    presence_keys = set()
    single_values = {}
    compound_selectors = []
    for selector in useful:
        if len(selector) == 1:
            key, expected = selector[0]
            if expected is None:
                presence_keys.add(key)
                continue
            if expected != ABSENT and not expected.startswith("!"):
                single_values.setdefault(key, set()).add(expected)
                continue
        compound_selectors.append(selector)

    lines = []
    for key in sorted(presence_keys):
        lines.append(f'nwr(area.search_areas)["{key}"];')
    for key, values in sorted(single_values.items()):
        pattern = "|".join(sorted(values))
        lines.append(f'nwr(area.search_areas)["{key}"~"^({pattern})$"];')
    for selector in compound_selectors:
        conditions = "".join(
            selector_to_overpass(key, expected) for key, expected in selector
        )
        lines.append(f"nwr(area.search_areas){conditions};")
    return lines


def build_overpass_query(area_clause, statements, bbox=None):
    """Assemble la requête. Le rectangle englobant (bbox) permet au serveur de
    ne regarder que les objets du secteur ; la limite exacte de la commune
    reste appliquée par la zone."""
    if bbox:
        box = "({:.5f},{:.5f},{:.5f},{:.5f})".format(*bbox)
        statements = [f"{line[:-1]}{box};" for line in statements]
    body = "\n      ".join(statements)
    return f"""
    [out:json][timeout:{OVERPASS_SERVER_TIMEOUT}];
    {area_clause}
    .search_areas out ids;
    (
      {body}
    );
    out center tags qt;
    """


RUINS_QUALIFIERS = {
    "abbey": "d'abbaye",
    "building": "de bâtiment",
    "castle": "de château",
    "cathedral": "de cathédrale",
    "chapel": "de chapelle",
    "church": "d'église",
    "city_gate": "de porte de ville",
    "citywalls": "de remparts",
    "convent": "de couvent",
    "farm": "de ferme",
    "fort": "de fort",
    "fortification": "de fortification",
    "house": "de maison",
    "manor": "de manoir",
    "mill": "de moulin",
    "monastery": "de monastère",
    "priory": "de prieuré",
    "temple": "de temple",
    "tower": "de tour",
    "villa": "de villa",
    "watermill": "de moulin à eau",
    "windmill": "de moulin à vent",
}

HISTORIC_LABELS = {
    "basilica": "Basilique",
    "calvary": "Calvaire",
    "castle": "Château",
    "cathedral": "Cathédrale",
    "chapel": "Chapelle",
    "church": "Église",
    "city_gate": "Porte de ville",
    "citywalls": "Remparts",
    "cross": "Croix",
    "fort": "Fort",
    "fortification": "Fortification",
    "manor": "Manoir",
    "rune_stone": "Pierre runique",
    "stone": "Pierre / borne historique",
    "tower": "Tour historique",
    "wayside_chapel": "Chapelle de chemin",
}


def is_ruin(tags):
    return (
        tags.get("historic") == "ruins"
        or tags.get("building") == "ruins"
        or tags.get("ruins") not in (None, "no")
    )


def classify_ruin(tags):
    candidates = (
        tags.get("ruins"),
        tags.get("ruins:building"),
        tags.get("historic"),
        "castle" if tags.get("castle_type") else None,
        tags.get("building"),
        tags.get("man_made"),
    )
    for candidate in candidates:
        if candidate in RUINS_QUALIFIERS:
            return f"Ruines {RUINS_QUALIFIERS[candidate]}"
    if tags.get("amenity") == "place_of_worship" or tags.get("religion"):
        return "Ruines d'édifice religieux"
    return "Ruines"


def classify_site(tags):
    if tags.get("route") == "pilgrimage":
        return "Itinéraire de pèlerinage"
    if is_ruin(tags):
        return classify_ruin(tags)
    if (
        tags.get("landuse") == "cemetery"
        or tags.get("amenity") == "grave_yard"
        or tags.get("historic")
        in {"burial", "cemetery", "grave", "mausoleum", "necropolis", "ossuary", "tomb"}
    ):
        return "Espace funéraire"
    if tags.get("amenity") == "crematorium":
        return "Crématorium"
    if tags.get("historic") == "memorial" or tags.get("memorial"):
        return "Mémorial"
    if tags.get("historic") in {
        "abbey",
        "charterhouse",
        "convent",
        "hermitage",
        "monastery",
        "priory",
    }:
        return "Abbaye / monastère"
    if tags.get("historic") == "monument":
        return "Monument / mémorial"
    if tags.get("historic") in {
        "archaeological_site",
        "burial_mound",
        "megalith",
        "tumulus",
    } or tags.get("archaeological_site") or tags.get("megalith_type"):
        return "Site archéologique"
    if tags.get("historic") in HISTORIC_LABELS:
        return HISTORIC_LABELS[tags["historic"]]
    if tags.get("natural") == "cave_entrance":
        return "Grotte ou entrée sacrée"
    natural_type = tags.get("natural")
    if natural_type and (tags.get("sacred") or tags.get("religion")):
        return "Site naturel sacré"
    if tags.get("amenity") == "fountain":
        return "Fontaine votive"
    if tags.get("natural") in {
        "cliff",
        "peak",
        "spring",
        "water",
        "wood",
    }:
        return "Site naturel"
    if tags.get("historic") in {"shrine", "wayside_shrine"} or tags.get(
        "building"
    ) == "shrine" or tags.get("amenity") == "shrine":
        return "Oratoire / sanctuaire"
    if (
        tags.get("historic") == "wayside_cross"
        or tags.get("man_made") in {"wayside_cross", "cross"}
    ):
        return "Croix / calvaire"
    if tags.get("castle_type"):
        return "Château"
    if tags.get("barrier") == "city_wall":
        return "Remparts"
    if tags.get("man_made") == "obelisk":
        return "Obélisque"

    building = tags.get("building")
    building_labels = {
        "basilica": "Basilique",
        "bell_tower": "Clocher",
        "castle": "Château",
        "cathedral": "Cathédrale",
        "chapel": "Chapelle",
        "church": "Église",
        "collegiate_church": "Collégiale",
        "convent": "Couvent",
        "mausoleum": "Mausolée",
        "monastery": "Abbaye / monastère",
        "mosque": "Mosquée",
        "ossuary": "Ossuaire",
        "pagoda": "Pagode",
        "religious": "Édifice religieux",
        "shrine": "Sanctuaire",
        "stupa": "Stupa",
        "synagogue": "Synagogue",
        "temple": "Temple",
        "tomb": "Tombeau",
    }
    if building in building_labels:
        return building_labels[building]
    if tags.get("amenity") == "monastery":
        return "Monastère"
    if tags.get("sacred"):
        return "Site sacré"

    religion_labels = {
        "buddhist": "Temple bouddhiste",
        "christian": "Lieu de culte chrétien",
        "hindu": "Temple hindou",
        "jewish": "Synagogue",
        "muslim": "Mosquée",
        "shinto": "Sanctuaire shinto",
        "taoist": "Temple taoïste",
    }
    if tags.get("amenity") == "place_of_worship" or tags.get("religion"):
        return religion_labels.get(tags.get("religion"), "Lieu de culte")
    if tags.get("historic"):
        return "Patrimoine historique"
    if tags.get("heritage") or tags.get("ref:mhs"):
        return "Monument protégé"
    return "Lieu patrimonial"


def google_maps_url(name, lat, lon, commune=""):
    """Lien Google Maps : recherche du nom du lieu centrée sur ses coordonnées
    (pour tomber sur la bonne fiche, avec avis et photos) ; sans nom, simple
    épingle à l'emplacement exact."""
    name = (name or "").strip()
    if not name:
        return f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"
    query = f"{name} {commune}".strip() if commune else name
    return f"https://www.google.com/maps/search/{quote(query, safe='')}/@{lat},{lon},18z"


# --- Récupération des données (APIs) ---

@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def search_communes(query):
    if not query or len(query) < 2:
        return []
    response = requests.get(
        f"{GEO_API_URL}/communes",
        params={
            "nom": query,
            "fields": "nom,code,codesPostaux,codeDepartement",
            "boost": "population",
            "limit": 50,
        },
        timeout=(5, 10),
    )
    response.raise_for_status()
    return response.json()


def normalize_commune_name(name):
    normalized = unicodedata.normalize("NFD", name.casefold())
    return "".join(char for char in normalized if unicodedata.category(char) != "Mn")


def search_commune_options(query):
    query = query.strip()
    if len(query) < 2:
        return []

    query_prefix = normalize_commune_name(query)
    matches = search_communes(query)
    suggestions = []
    for commune in matches:
        if not normalize_commune_name(commune["nom"]).startswith(query_prefix):
            continue
        postal_codes = ", ".join(commune.get("codesPostaux", []))
        label = f"{commune['nom']} ({commune['codeDepartement']})"
        if postal_codes:
            label += f" · {postal_codes}"
        suggestions.append((label, commune))
        if len(suggestions) == 10:
            break
    return suggestions


def toggle_category(category_id):
    selected = st.session_state["selected_category_ids"]
    if category_id in selected:
        selected.remove(category_id)
    else:
        selected.append(category_id)


def toggle_all_categories():
    all_ids = list(CATEGORY_DEFINITIONS)
    if len(st.session_state["selected_category_ids"]) == len(all_ids):
        st.session_state["selected_category_ids"] = []
    else:
        st.session_state["selected_category_ids"] = all_ids


def toggle_neighbor_search():
    st.session_state["include_neighbors"] = not st.session_state["include_neighbors"]


@st.cache_resource
def server_memory():
    """Se souvient du dernier serveur qui a bien répondu."""
    return {"preferred": None}


class InvalidQuery(RuntimeError):
    pass


def post_overpass(url, query, is_valid):
    """Interroge UN serveur ; lève une erreur si la réponse est inutilisable."""
    response = requests.post(
        url,
        data={"data": query},
        headers=OVERPASS_HEADERS,
        timeout=(5, OVERPASS_SERVER_TIMEOUT + 5),
    )
    excerpt = " ".join(response.text[:200].split())
    if response.status_code == 400:
        raise InvalidQuery(f"Requête Overpass invalide ({url}) : {excerpt}")
    if response.status_code != 200:
        raise RuntimeError(f"statut HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError:
        raise RuntimeError(f"réponse non JSON ({excerpt})")
    if not isinstance(payload, dict):
        raise RuntimeError("réponse JSON inattendue")
    if payload.get("remark"):
        raise RuntimeError(str(payload["remark"])[:200])
    if not is_valid(payload.get("elements", [])):
        raise RuntimeError("limite administrative introuvable sur ce serveur")
    return payload


def overpass_request(query, is_valid):
    """Interroge les serveurs Overpass « en course » : on commence par le
    meilleur, et s'il tarde ou échoue on en lance un autre sans attendre.
    La première réponse valable est renvoyée."""
    memory = server_memory()
    order = sorted(OVERPASS_SERVERS, key=lambda url: url != memory["preferred"])
    candidates = order * 2  # deux tours maximum
    answers = queue.Queue()
    active = set()
    errors = []
    started = time.monotonic()
    next_launch = started

    def attempt(url):
        try:
            answers.put((url, post_overpass(url, query, is_valid), None))
        except Exception as exc:
            answers.put((url, None, exc))

    while time.monotonic() - started < OVERPASS_MAX_SECONDS:
        now = time.monotonic()
        if len(active) < OVERPASS_MAX_PARALLEL and now >= next_launch:
            url = next((u for u in candidates if u not in active), None)
            if url:
                candidates.remove(url)
                active.add(url)
                threading.Thread(target=attempt, args=(url,), daemon=True).start()
                next_launch = now + OVERPASS_HEDGE_DELAY
        if not active and not candidates:
            break
        try:
            url, payload, error = answers.get(timeout=0.05)
        except queue.Empty:
            continue
        active.discard(url)
        if error is None:
            memory["preferred"] = url
            return payload
        if isinstance(error, InvalidQuery):
            raise error
        errors.append(f"{url} : {str(error)[:200]}")
        # Échec : serveur suivant tout de suite (petite pause au 2e tour).
        pause = 2.0 if len(candidates) <= len(order) else 0.0
        next_launch = time.monotonic() + pause

    raise RuntimeError(
        "Aucun serveur Overpass n'a répondu correctement. "
        f"Détails : {' | '.join(errors[-6:]) or 'délai maximal dépassé'}"
    )


def has_area(elements):
    return any(element.get("type") == "area" for element in elements)


def has_commune_boundary(elements):
    return any(element.get("type") == "relation" for element in elements)


def insee_area_clause(commune_code):
    """Zone de recherche = aire de la commune, trouvée via l'index des aires
    d'Overpass (beaucoup plus rapide qu'une recherche de relation par tag)."""
    return f'area["ref:INSEE"="{commune_code}"]["admin_level"="8"]->.search_areas;'


def pad_bbox(south, west, north, east, margin=0.01):
    return (south - margin, west - margin, north + margin, east + margin)


@st.cache_data(ttl=7 * 24 * 60 * 60, show_spinner=False)
def fetch_commune_bbox(commune_code):
    """Rectangle englobant de la commune (API Géo, très rapide)."""
    response = requests.get(
        f"{GEO_API_URL}/communes/{commune_code}",
        params={"format": "geojson", "geometry": "bbox", "fields": "code"},
        timeout=(3, 5),
    )
    response.raise_for_status()
    points = []

    def collect(node):
        if isinstance(node[0], (int, float)):
            points.append(node)
        else:
            for child in node:
                collect(child)

    collect(response.json()["geometry"]["coordinates"])
    lons = [point[0] for point in points]
    lats = [point[1] for point in points]
    return pad_bbox(min(lats), min(lons), max(lats), max(lons))


def commune_bbox(commune_code):
    """Le rectangle n'est qu'un accélérateur : sans lui, la recherche marche."""
    try:
        return fetch_commune_bbox(commune_code)
    except Exception:
        return None


@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def fetch_neighbor_areas(commune_code):
    """Trouve la commune ET ses voisines directes ; renvoie leurs zones."""
    query = f"""
    [out:json][timeout:{OVERPASS_SERVER_TIMEOUT}];
    area["ref:INSEE"="{commune_code}"]["admin_level"="8"]->.a;
    rel(pivot.a)->.target;
    way(r.target)->.borders;
    rel(bw.borders)["admin_level"="8"]->.neighbors;
    (.target; .neighbors;)->.all_communes;
    .all_communes out tags bb;
    """
    data = overpass_request(query, has_commune_boundary)

    area_ids = set()
    names = set()
    bounds = []
    for element in data.get("elements", []):
        tags = element.get("tags", {})
        if element.get("type") == "relation" and tags.get("admin_level") == "8":
            area_ids.add(3600000000 + element["id"])
            bounds.append(element.get("bounds"))
            if tags.get("name"):
                names.add(tags["name"])

    if not area_ids:
        raise RuntimeError(
            f"Limite administrative introuvable dans OpenStreetMap "
            f"pour le code INSEE {commune_code}."
        )
    bbox = None
    if all(bounds):
        bbox = pad_bbox(
            min(b["minlat"] for b in bounds),
            min(b["minlon"] for b in bounds),
            max(b["maxlat"] for b in bounds),
            max(b["maxlon"] for b in bounds),
        )
    return {
        "area_ids": tuple(sorted(area_ids)),
        "communes": sorted(names),
        "bbox": bbox,
    }


@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def fetch_overpass_elements(query):
    """Exécute une requête de lieux (les échecs ne sont pas mis en cache)."""
    data = overpass_request(query, has_area)
    return [e for e in data.get("elements", []) if e.get("type") != "area"]


def fetch_all_sites(
    commune_code,
    commune_name,
    include_neighbors=False,
    progress_callback=None,
):
    """Récupère en une seule requête les lieux de TOUTES les catégories : le
    filtrage se fait ensuite ici, donc changer de catégorie est instantané."""
    if include_neighbors:
        scope = fetch_neighbor_areas(commune_code)
        area_list = ",".join(str(area_id) for area_id in scope["area_ids"])
        area_clause = f"area(id:{area_list})->.search_areas;"
        communes = scope["communes"]
        bbox = scope["bbox"]
    else:
        area_clause = insee_area_clause(commune_code)
        communes = [commune_name]
        bbox = commune_bbox(commune_code)

    statements = build_overpass_statements()
    total = 1
    if progress_callback:
        progress_callback(0, total)

    failures = []
    try:
        elements = fetch_overpass_elements(
            build_overpass_query(area_clause, statements, bbox)
        )
        if progress_callback:
            progress_callback(1, total)
    except Exception:
        # Grande zone (voisines) : on retente en deux moitiés, pour obtenir au
        # moins une partie des résultats si les serveurs sont surchargés.
        if not include_neighbors:
            raise
        total = 2
        merged = {}
        for done, half in enumerate((statements[::2], statements[1::2]), start=1):
            if progress_callback:
                progress_callback(done - 1, total)
            try:
                for element in fetch_overpass_elements(
                    build_overpass_query(area_clause, half, bbox)
                ):
                    merged[(element.get("type"), element.get("id"))] = element
            except Exception as exc:
                failures.append(str(exc))
        if len(failures) == total:
            raise RuntimeError(failures[0])
        elements = list(merged.values())

    return {
        "elements": elements,
        "searched_communes": communes,
        "failed_requests": len(failures),
        "total_requests": total,
    }


def prefetch_sites(commune_code, commune_name, include_neighbors):
    """Commence la recherche dès que la commune est choisie : au clic sur
    « Lancer la recherche », les données sont souvent déjà là."""
    done = st.session_state.setdefault("prefetched", set())
    key = (commune_code, include_neighbors)
    if key in done:
        return
    done.add(key)

    def worker():
        try:
            fetch_all_sites(commune_code, commune_name, include_neighbors)
        except Exception:
            pass  # l'erreur sera affichée au moment de la vraie recherche

    thread = threading.Thread(target=worker, daemon=True)
    add_script_run_ctx(thread)
    thread.start()


def parse_religious_sites(elements, category_id):
    sites = []
    seen = set()
    for element in elements:
        tags = element.get("tags", {})
        if not matches_category(tags, category_id):
            continue

        site_id = (element.get("type"), element.get("id"))
        if site_id in seen:
            continue
        seen.add(site_id)

        # Overpass 'out center' met les coordonnées dans 'lat'/'lon' pour les nodes,
        # et dans 'center': {'lat': ..., 'lon': ...} pour les ways/relations.
        lat = element.get("lat")
        lon = element.get("lon")
        if lat is None or lon is None:
            center = element.get("center")
            if center:
                lat = center.get("lat")
                lon = center.get("lon")

        if lat is None or lon is None:
            continue

        name = (
            tags.get("name")
            or tags.get("name:fr")
            or tags.get("official_name")
            or tags.get("old_name")
            or tags.get("alt_name")
            or tags.get("loc_name")
            or ""
        )
        sites.append(
            {
                "Nom": name,
                "Catégorie": CATEGORY_DEFINITIONS[category_id]["label"],
                "Type": classify_site(tags),
                "Religion": tags.get("religion", ""),
                "Commune": tags.get("addr:city", ""),
                "Latitude": lat,
                "Longitude": lon,
                "OpenStreetMap": f"https://www.openstreetmap.org/{element['type']}/{element['id']}",
            }
        )
    return pd.DataFrame(sites)


def merge_category_results(category_results):
    columns = [
        "Nom",
        "Catégories",
        "Type",
        "Religion",
        "Commune",
        "Latitude",
        "Longitude",
        "OpenStreetMap",
    ]
    if not category_results:
        return pd.DataFrame(columns=columns)

    combined = pd.concat(category_results, ignore_index=True)
    if combined.empty:
        return pd.DataFrame(columns=columns)

    merged_sites = []
    # On groupe par URL OSM pour dédoublonner les lieux qui sont dans plusieurs catégories
    for _, group in combined.groupby("OpenStreetMap", sort=False):
        site = group.iloc[0].drop(labels=["Catégorie"]).to_dict()
        site["Catégories"] = " · ".join(dict.fromkeys(group["Catégorie"]))
        merged_sites.append(site)

    return pd.DataFrame(merged_sites, columns=columns)


# --- Pictogrammes de la carte ---

# Dessins au trait (grille 24 x 24), lisibles en petit dans un repère coloré.
GLYPHS = {
    "cathedral": "M3 21V9l3-5 3 5v12M15 21V9l3-5 3 5v12M9 12l3-3 3 3M10.500 21v-4a1.500 1.500 0 0 1 3 0v4M2 21h20",
    "church": "M12 2v6M10 4h4M7 21V12l5-4 5 4v9M3 21v-6l4-2M21 21v-6l-4-2M10.500 21v-4h3v4M2 21h20",
    "chapel": "M12 3v5M10 5h4M5 21V13l7-5 7 5v8M10 21v-4a2 2 0 0 1 4 0v4M3 21h18",
    "abbey": "M2 21V10h20v11M2 10l3-4h14l3 4M5 21v-4a2 2 0 0 1 4 0v4M10 21v-4a2 2 0 0 1 4 0v4M15 21v-4a2 2 0 0 1 4 0v4M12 6V2M10.500 3.500h3",
    "bell": "M12 2v3M6 17c2-2 1-10 6-12 5 2 4 10 6 12zM4 17h16M10.500 20a1.500 1.500 0 0 0 3 0",
    "castle": "M3 21V8h2v2h2V8h2v5h6V8h2v2h2V8h2v13zM10 21v-4a2 2 0 0 1 4 0v4M12 13V3l4 2-4 2",
    "fort": "M12 2l3 6 7 1-4 5 2 7-8-3-8 3 2-7-4-5 7-1zM10 12h4v3h-4z",
    "rampart": "M2 21V8h4v3h4V8h4v3h4V8h4v13zM2 16h20M8 16v5M16 16v5M12 11v5",
    "gate": "M3 21V6h3v2h3V6h6v2h3V6h3v15M8 21v-6a4 4 0 0 1 8 0v6M12 11v10M2 21h20",
    "tower": "M7 21l1-13h8l1 13zM6 8V3h3v2h2V3h2v2h2V3h3v5zM12 11v3M5 21h14",
    "manor": "M3 21V11l4-6 4 6h6l4 0v10zM7 9v2M10 21v-5h4v5M16 14h2M6 14h2M17 11V7h2v4",
    "cross": "M12 3v18M6 8h12M8 21h8",
    "calvary": "M12 2v15M8 6h8M5 9v9M3 12h4M19 9v9M17 12h4M2 21c4-4 16-4 20 0z",
    "oratory": "M6 21V9l6-6 6 6v12zM9 18v-5a3 3 0 0 1 6 0v5zM4 21h16",
    "cemetery": "M6 21V9a6 6 0 0 1 12 0v12M12 8v7M9.500 10.500h5M3 21h18",
    "mausoleum": "M3 9l9-6 9 6zM5 9v10M9.500 9v10M14.500 9v10M19 9v10M3 21h18",
    "memorial": "M5 21h14M7 21v-3h10v3M12 18a7 7 0 1 1 0-14 7 7 0 0 1 0 14M12 7.500l1.100 2.400 2.400.300-1.800 1.700.500 2.500-2.200-1.300-2.200 1.300.500-2.500-1.800-1.700 2.400-.300z",
    "obelisk": "M9 20l1.500-14L12 3l1.500 3L15 20zM6 21h12M7 20h10",
    "dolmen": "M2 9l3-3h14l3 3-2 2H4zM6 11l-1 10h4l-.500-10M16 11l-1 10h4l-1-10",
    "menhir": "M8 21c-1-7 0-17 4-18 4 2 5 10 4 18zM4 21h16M11 9l2 2-2 3",
    "cave": "M2 21C3 9 7 4 12 4s9 5 10 17zM8 21c0-6 2-8 4-8s4 2 4 8",
    "fountain": "M12 12V5M12 5C9 2 6 5 6 8M12 5c3-3 6 0 6 3M4 12h16c-1 4-4 5-8 5s-7-1-8-5M12 17v4M7 21h10",
    "nature": "M12 2l6 8h-3l5 7H4l5-7H6zM12 17v5",
    "mosque": "M5 21v-7c0-4 5-4 7-9 2 5 7 5 7 9v7zM12 5V2M10 21v-4a2 2 0 0 1 4 0v4M2 21V9M22 21V9",
    "synagogue": "M12 2l8.700 15H3.300zM12 22L3.300 7h17.400z",
    "temple": "M12 2v3M4 10c4-1 6-3 8-5 2 2 4 4 8 5zM3 16c3-1 4-2 5-4h8c1 2 2 3 5 4zM7 16v5M17 16v5M5 21h14",
    "torii": "M2 5c6 2 14 2 20 0M4 10h16M7 6v15M17 6v15M12 7v3",
    "route": "M6 21a3 3 0 0 1 0-6h10a3.500 3.500 0 0 0 0-7H9M6 6a2.500 2.500 0 1 0 0 .100M18 3l3 3-3 3",
    "monument": "M3 8l9-5 9 5zM6 11v7M10 11v7M14 11v7M18 11v7M4 21h16",
    "place": "M12 21s7-6 7-12a7 7 0 0 0-14 0c0 6 7 12 7 12zM12 11.500a2.500 2.500 0 1 0 0-5 2.500 2.500 0 0 0 0 5",
}

# Couleur par grande famille, pour repérer d'un coup d'œil.
FAMILY_COLORS = {
    "christian": "#1f4e9c",
    "devotion": "#7a3e9d",
    "military": "#9c2f2f",
    "funerary": "#3f4a5a",
    "ancient": "#8a5a1f",
    "nature": "#27704a",
    "faiths": "#0f7178",
    "heritage": "#6b5a2e",
}
RUIN_COLOR = "#77706a"

# Type de lieu (voir classify_site) -> (pictogramme, famille)
TYPE_PICTOGRAMS = {
    "Cathédrale": ("cathedral", "christian"),
    "Basilique": ("cathedral", "christian"),
    "Collégiale": ("church", "christian"),
    "Église": ("church", "christian"),
    "Lieu de culte chrétien": ("church", "christian"),
    "Édifice religieux": ("church", "christian"),
    "Lieu de culte": ("church", "christian"),
    "Chapelle": ("chapel", "christian"),
    "Chapelle de chemin": ("chapel", "christian"),
    "Clocher": ("bell", "christian"),
    "Abbaye / monastère": ("abbey", "christian"),
    "Monastère": ("abbey", "christian"),
    "Couvent": ("abbey", "christian"),
    "Calvaire": ("calvary", "devotion"),
    "Croix": ("cross", "devotion"),
    "Croix / calvaire": ("calvary", "devotion"),
    "Oratoire / sanctuaire": ("oratory", "devotion"),
    "Sanctuaire": ("oratory", "devotion"),
    "Site sacré": ("oratory", "devotion"),
    "Itinéraire de pèlerinage": ("route", "devotion"),
    "Château": ("castle", "military"),
    "Fort": ("fort", "military"),
    "Fortification": ("fort", "military"),
    "Remparts": ("rampart", "military"),
    "Porte de ville": ("gate", "military"),
    "Tour historique": ("tower", "military"),
    "Manoir": ("manor", "military"),
    "Espace funéraire": ("cemetery", "funerary"),
    "Crématorium": ("cemetery", "funerary"),
    "Ossuaire": ("cemetery", "funerary"),
    "Mausolée": ("mausoleum", "funerary"),
    "Tombeau": ("mausoleum", "funerary"),
    "Mémorial": ("memorial", "funerary"),
    "Monument / mémorial": ("memorial", "funerary"),
    "Site archéologique": ("dolmen", "ancient"),
    "Pierre runique": ("menhir", "ancient"),
    "Pierre / borne historique": ("menhir", "ancient"),
    "Grotte ou entrée sacrée": ("cave", "nature"),
    "Fontaine votive": ("fountain", "nature"),
    "Site naturel": ("nature", "nature"),
    "Site naturel sacré": ("nature", "nature"),
    "Mosquée": ("mosque", "faiths"),
    "Synagogue": ("synagogue", "faiths"),
    "Temple": ("temple", "faiths"),
    "Temple bouddhiste": ("temple", "faiths"),
    "Temple hindou": ("temple", "faiths"),
    "Temple taoïste": ("temple", "faiths"),
    "Pagode": ("temple", "faiths"),
    "Stupa": ("temple", "faiths"),
    "Sanctuaire shinto": ("torii", "faiths"),
    "Obélisque": ("obelisk", "heritage"),
    "Patrimoine historique": ("monument", "heritage"),
    "Monument protégé": ("monument", "heritage"),
}

# « Ruines de château » garde le dessin du château, en gris et pointillés.
RUIN_GLYPHS = {
    qualifier: glyph
    for qualifier, glyph in (
        ("d'abbaye", "abbey"), ("de monastère", "abbey"), ("de prieuré", "abbey"),
        ("de couvent", "abbey"), ("de cathédrale", "cathedral"),
        ("d'église", "church"), ("d'édifice religieux", "church"),
        ("de chapelle", "chapel"), ("de temple", "temple"),
        ("de château", "castle"), ("de fort", "fort"),
        ("de fortification", "fort"), ("de remparts", "rampart"),
        ("de porte de ville", "gate"), ("de tour", "tower"),
        ("de manoir", "manor"),
    )
}


def pictogram_for(site_type):
    """Renvoie (dessin, couleur, est_une_ruine) pour un type de lieu."""
    if site_type.startswith("Ruines"):
        qualifier = site_type[len("Ruines"):].strip()
        return RUIN_GLYPHS.get(qualifier, "rampart"), RUIN_COLOR, True
    glyph, family = TYPE_PICTOGRAMS.get(site_type, ("place", "heritage"))
    return glyph, FAMILY_COLORS[family], False


def badge_html(site_type, size):
    """Pastille ronde contenant le pictogramme (styles en ligne : la carte est
    dans un cadre séparé qui n'hérite pas du CSS de la page)."""
    glyph, color, ruin = pictogram_for(site_type)
    border = "dashed" if ruin else "solid"
    icon = round(size * 0.66)
    return (
        f'<span style="display:inline-flex;align-items:center;justify-content:center;'
        f'box-sizing:border-box;width:{size}px;height:{size}px;border-radius:50%;'
        f'background:{color};border:2px {border} #ffffff;'
        f'box-shadow:0 2px 6px rgba(0,0,0,.45);flex:none;">'
        f'<svg width="{icon}" height="{icon}" viewBox="0 0 24 24" fill="none" '
        f'stroke="#ffffff" stroke-width="1.7" stroke-linecap="round" '
        f'stroke-linejoin="round"><path d="{GLYPHS[glyph]}"/></svg></span>'
    )


# --- Carte interactive ---

IGN_SATELLITE_URL = (
    "https://data.geopf.fr/wmts?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0"
    "&LAYER=ORTHOIMAGERY.ORTHOPHOTOS&STYLE=normal&TILEMATRIXSET=PM"
    "&FORMAT=image/jpeg&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}"
)
PLAN_URL = (
    "https://server.arcgisonline.com/ArcGIS/rest/services/"
    "World_Street_Map/MapServer/tile/{z}/{y}/{x}"
)


def google_maps_api_key():
    """Clé lue dans .streamlit/secrets.toml ou dans l'environnement."""
    try:
        key = st.secrets.get("GOOGLE_MAPS_API_KEY", "")
    except Exception:  # aucun fichier de secrets
        key = ""
    return key or os.environ.get("GOOGLE_MAPS_API_KEY", "")


def popup_content(row, meta):
    site_name = row["Nom"]
    site_type = row["Type"]
    display_name = html.escape(site_name or site_type)
    type_detail = (
        f'<p style="margin:0 0 6px 0; color:#1560c4;"><b>{html.escape(site_type)}</b></p>'
        if site_name
        else ""
    )
    place_commune = row["Commune"] or (
        "" if meta.get("include_neighbors") else meta.get("commune", "")
    )
    gmaps_url = html.escape(
        google_maps_url(site_name, row["Latitude"], row["Longitude"], place_commune),
        quote=True,
    )
    return (
        '<div style="min-width:230px;">'
        '<div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;">'
        f'{badge_html(site_type, 34)}'
        f'<h4 style="margin:0;color:#0b2545;font-size:15px;">{display_name}</h4></div>'
        f'{type_detail}'
        f'<p style="margin:0;color:#3d5a80;">{html.escape(row["Catégories"])}</p>'
        f'<a class="pop-main" href="{gmaps_url}" target="_blank" rel="noopener">'
        '⭐ Avis et photos sur Google Maps ↗</a>'
        f'<a class="pop-alt" href="{html.escape(row["OpenStreetMap"], quote=True)}" '
        'target="_blank" rel="noopener">Voir sur OpenStreetMap ↗</a></div>'
    )


MAP_TEMPLATE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css">
<script src="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  body { margin:0; font-family:'Source Sans Pro','Segoe UI',sans-serif; color:#0b2545; }
  #map { height:600px; border:1px solid #9fb2cc; border-radius:8px; }
  .site-pin { background:transparent; border:none; }
  .pop-main, .pop-alt { display:block; text-align:center; text-decoration:none; border-radius:6px; }
  .leaflet-popup-content a.pop-main { margin-top:10px; padding:9px 12px; background:#0b2545; color:#fff; font-weight:700; }
  .leaflet-popup-content a.pop-alt { margin-top:6px; padding:5px 10px; border:1px solid #9fb2cc; color:#0b2545; }
  .bar { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin:12px 0 8px; }
  .bar .count { margin-right:auto; font-weight:600; }
  button { font:inherit; font-size:14px; color:#0b2545; background:#fff; border:1px solid #9fb2cc; cursor:pointer; }
  button:focus-visible { outline:3px solid #2b7de9; outline-offset:1px; }
  button:disabled { opacity:.4; cursor:default; }
  .action { border-radius:6px; padding:5px 12px; font-weight:600; }
  #legend { display:flex; flex-wrap:wrap; gap:8px; }
  .chip { display:inline-flex; align-items:center; gap:8px; border-radius:999px; padding:3px 12px 3px 4px; }
  .chip b { color:#6b7f9b; }
  .chip[aria-pressed="false"] { background:#eef1f5; color:#7b8798; border-style:dashed; text-decoration:line-through; }
  .chip[aria-pressed="false"] > span { filter:grayscale(1); opacity:.45; }
  #warning { display:none; margin-top:8px; color:#9c2f2f; }
</style></head><body>
<div id="map"></div>
<div id="warning">Google Maps a refusé la clé : les photos aériennes de l'IGN sont affichées à la place.</div>
<div class="bar">
  <span class="count" id="count" aria-live="polite"></span>
  <button class="action" id="all">Tout afficher</button>
  <button class="action" id="none">Tout masquer</button>
</div>
<div id="legend"></div>
<script>
const DATA = __DATA__;
const map = L.map('map', {maxZoom: 21}).setView(DATA.center, 12);
L.control.scale().addTo(map);
const plan = L.tileLayer(DATA.planUrl, {maxZoom: 21, maxNativeZoom: 19,
  attribution: 'Tiles &copy; Esri, HERE, Garmin, &copy; OpenStreetMap contributors'}).addTo(map);
const ign = L.tileLayer(DATA.ignUrl, {maxZoom: 21, maxNativeZoom: 19,
  attribution: 'Photos aériennes &copy; IGN, Géoplateforme'});
const satellite = L.layerGroup();
ign.addTo(satellite);
L.control.layers({'Plan': plan, 'Satellite': satellite}, null, {collapsed: false}).addTo(map);

// Images satellite Google via l'API Maps JavaScript (seulement si une clé existe).
function loadScript(src, onload) {
  const script = document.createElement('script');
  script.src = src; script.onload = onload; script.onerror = useIgn;
  document.head.appendChild(script);
}
function useIgn() {
  satellite.clearLayers(); ign.addTo(satellite);
  document.getElementById('warning').style.display = 'block';
}
if (DATA.googleKey) {
  window.gm_authFailure = useIgn;
  window.googleReady = () => loadScript(
    'https://cdn.jsdelivr.net/npm/leaflet.gridlayer.googlemutant@__MUTANT__/dist/Leaflet.GoogleMutant.js',
    () => { satellite.clearLayers();
            L.gridLayer.googleMutant({type: 'satellite', maxZoom: 21}).addTo(satellite); });
  loadScript('https://maps.googleapis.com/maps/api/js?loading=async&language=fr&region=FR&callback=googleReady&key='
    + encodeURIComponent(DATA.googleKey));
}

// Repères regroupés par type : un clic sur la légende masque ou affiche le groupe.
const groups = {}, chips = {}, hidden = new Set();
for (const t of DATA.types) groups[t.name] = L.layerGroup();
for (const s of DATA.sites) {
  L.marker([s.lat, s.lon], {icon: L.divIcon({html: DATA.pins[s.type], className: 'site-pin',
      iconSize: [36, 36], iconAnchor: [18, 18], popupAnchor: [0, -18]})})
    .bindPopup(s.popup, {maxWidth: 300}).bindTooltip(s.tooltip).addTo(groups[s.type]);
}
function refresh() {
  let shown = 0;
  for (const t of DATA.types) {
    const visible = !hidden.has(t.name);
    if (visible) { groups[t.name].addTo(map); shown += t.count; } else { map.removeLayer(groups[t.name]); }
    chips[t.name].setAttribute('aria-pressed', visible);
  }
  document.getElementById('count').textContent =
    shown + ' lieu(x) affiché(s) sur ' + DATA.sites.length + ' · cliquez sur un type pour le masquer';
}
for (const t of DATA.types) {
  const chip = document.createElement('button');
  chip.className = 'chip'; chip.innerHTML = t.html;
  chip.onclick = () => { hidden.has(t.name) ? hidden.delete(t.name) : hidden.add(t.name); refresh(); };
  chips[t.name] = chip; document.getElementById('legend').appendChild(chip);
}
function only(keep) {
  hidden.clear();
  for (const t of DATA.types) if (!keep(t.name)) hidden.add(t.name);
  refresh();
}
document.getElementById('all').onclick = () => only(() => true);
document.getElementById('none').onclick = () => only(() => false);
refresh();
</script></body></html>"""


def show_map(page, height):
    """Affiche la page de la carte, avec les anciennes et nouvelles versions."""
    if hasattr(st, "iframe"):
        st.iframe(page, height=height)
    else:
        components.html(page, height=height, scrolling=True)


def build_map_html(df, meta, google_key=""):
    """Page autonome (carte + filtres) : le filtrage se fait dans le
    navigateur, sans recharger l'application ni perdre le zoom."""
    counts = df["Type"].value_counts()
    data = {
        "center": [df["Latitude"].mean(), df["Longitude"].mean()],
        "planUrl": PLAN_URL,
        "ignUrl": IGN_SATELLITE_URL,
        "googleKey": google_key,
        "pins": {name: badge_html(name, 36) for name in counts.index},
        "types": [
            {
                "name": name,
                "count": int(count),
                "html": f"{badge_html(name, 30)}{html.escape(name)}<b>{count}</b>",
            }
            for name, count in counts.items()
        ],
        "sites": [
            {
                "lat": float(row["Latitude"]),
                "lon": float(row["Longitude"]),
                "type": row["Type"],
                "tooltip": html.escape(
                    f"{row['Type']} : {row['Nom']}" if row["Nom"] else row["Type"]
                ),
                "popup": popup_content(row, meta),
            }
            for _, row in df.iterrows()
        ],
    }
    # « < » est échappé pour qu'un nom de lieu ne puisse pas fermer le script.
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    return MAP_TEMPLATE.replace("__MUTANT__", "0.16.0").replace("__DATA__", payload)


# --- Barre de progression ---

PROGRESS_STEPS = ("Localisation", "Interrogation d'OpenStreetMap", "Analyse des résultats")
PROGRESS_LOCATE_END = 10.0   # % atteint à la fin de la localisation
PROGRESS_FETCH_END = 94.0    # % atteint à la fin des requêtes Overpass
PROGRESS_TAU = 4.0           # secondes : durée typique estimée d'une requête


def _creep(elapsed, tau):
    """Avance de 0 à 1 de plus en plus lentement, sans jamais s'arrêter."""
    return elapsed / (elapsed + tau)


def compute_progress_target(state, now):
    """Pourcentage visé : vrai avancement (requêtes terminées) + estimation
    continue pour la requête en cours, afin que la barre ne reste jamais figée."""
    if state["finished"]:
        return PROGRESS_FETCH_END
    total = state["total"]
    if not total:
        # Localisation de la commune (zone de recherche)
        elapsed = now - state["started"]
        return 1.0 + (PROGRESS_LOCATE_END - 1.0) * 0.95 * _creep(elapsed, 2.0)
    share = (PROGRESS_FETCH_END - PROGRESS_LOCATE_END) / total
    elapsed = now - state["chunk_started"]
    within = 0.97 * _creep(elapsed, PROGRESS_TAU) if state["done"] < total else 0.0
    return PROGRESS_LOCATE_END + share * (state["done"] + within)


def progress_step_index(pct, finished=False):
    if finished or pct >= PROGRESS_FETCH_END - 0.5:
        return 2
    return 0 if pct < PROGRESS_LOCATE_END else 1


def render_progress(placeholder, pct, label, step, elapsed, detail=""):
    pct = max(0.0, min(100.0, pct))
    steps_html = ""
    for index, name in enumerate(PROGRESS_STEPS):
        css = "done" if index < step else ("active" if index == step else "todo")
        if pct >= 100:
            css = "done"
        icon = "✓" if css == "done" else str(index + 1)
        steps_html += (
            f'<span class="pstep {css}"><b>{icon}</b>{html.escape(name)}</span>'
        )
    shimmer_delay = -(elapsed % 1.6)
    meta = f"⏱ {elapsed:.0f} s" + (f" · {detail}" if detail else "")
    # Pas d'indentation ni de ligne vide : sinon Markdown le prend pour du code.
    placeholder.markdown(
        '<div class="pbar-wrap">'
        f'<div class="pbar-head"><span class="pbar-label">{html.escape(label)}</span>'
        f'<span class="pbar-pct">{pct:.0f}<small>%</small></span></div>'
        '<div class="pbar-track">'
        f'<div class="pbar-fill" style="width:{pct:.2f}%;animation-delay:{shimmer_delay:.2f}s"></div>'
        '</div>'
        f'<div class="pbar-steps">{steps_html}</div>'
        f'<div class="pbar-meta">{html.escape(meta)}</div>'
        '</div>',
        unsafe_allow_html=True,
    )


def run_search_with_progress(
    placeholder,
    commune_code,
    commune_name,
    include_neighbors,
    tick=0.1,
):
    """Lance la recherche dans un thread et fait avancer la barre pendant
    l'attente (la page ne peut sinon rien afficher tant que la requête dure)."""
    started = time.monotonic()
    state = {
        "started": started,
        "chunk_started": started,
        "done": 0,
        "total": None,
        "finished": False,
        "result": None,
        "error": None,
    }

    def on_progress(done, total):
        state["done"] = done
        state["total"] = total
        state["chunk_started"] = time.monotonic()

    def worker():
        try:
            state["result"] = fetch_all_sites(
                commune_code,
                commune_name,
                include_neighbors=include_neighbors,
                progress_callback=on_progress,
            )
        except Exception as exc:
            state["error"] = exc
        finally:
            state["finished"] = True

    thread = threading.Thread(target=worker, daemon=True)
    add_script_run_ctx(thread)
    thread.start()

    shown = 0.0
    while True:
        # Dès que les données sont là, on sort : aucune attente d'animation.
        thread.join(timeout=tick)
        if state["finished"]:
            break
        now = time.monotonic()
        gap = compute_progress_target(state, now) - shown
        if gap > 0:
            shown += min(gap, max(gap * 0.3, 0.2), 8.0)
        step = progress_step_index(shown)
        total = state["total"]
        if step == 0:
            label = "Localisation de la commune…"
            detail = ""
        else:
            label = "Interrogation d'OpenStreetMap…"
            detail = (
                f"requête {min(state['done'] + 1, total)}/{total}"
                if total and total > 1
                else ""
            )
        render_progress(placeholder, shown, label, step, now - started, detail)

    if state["error"] is not None:
        raise state["error"]
    return state["result"]


# --- Bannière ---

# Illustration au trait : cathédrale, château, mégalithes et croix de chemin.
HERO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 520 240" fill="none"
 stroke="#d8b878" stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round">
<path d="M4 222H516"/>
<path d="M22 222v-34q0-9 9-9t9 9v34M50 222l3-52q8-8 16 0l3 52M80 222v-26q0-8 8-8t8 8v26"/>
<path d="M118 222v-62M106 174h24"/><path d="M108 222h20"/>
<path d="M156 222V92l22-52 22 52v130M178 40V18M171 26h14"/>
<path d="M168 112v-12q10-12 20 0v12zM168 150v-16q10-12 20 0v16z"/>
<path d="M200 130l50-36 50 36M200 130v92M300 130v92"/>
<circle cx="250" cy="140" r="18"/><path d="M250 122v36M232 140h36M237 127l26 26M263 127l-26 26"/>
<path d="M232 222v-30q18-24 36 0v30"/>
<path d="M300 92l22-52 22 52M300 92v38M344 92v130M322 40V18M315 26h14"/>
<path d="M312 112v-12q10-12 20 0v12zM312 172v-16q10-12 20 0v16z"/>
<path d="M376 222V128h8v10h9v-10h10v10h9v-10h8v94M376 148h44"/>
<path d="M420 222v-58h52v58M420 164v-8h9v8h12v-8h10v8h12v-8h9v8"/>
<path d="M472 222V112h8v10h9v-10h10v10h9v-10h8v110M472 132h44"/>
<path d="M436 222v-22q10-14 20 0v22M394 170v14M494 154v14"/>
</svg>"""


def render_hero():
    art = base64.b64encode(HERO_SVG.encode("utf-8")).decode("ascii")
    st.markdown(
        '<section class="hero">'
        '<div class="hero-main">'
        '<div class="hero-text">'
        '<div class="hero-eyebrow">Cartographie du patrimoine des communes de France</div>'
        '<h1>Atlas des lieux sacrés</h1>'
        '<p>Choisissez une commune et obtenez la carte de ses églises, abbayes, '
        'châteaux, ruines, mégalithes, cimetières et monuments.</p>'
        '</div>'
        f'<div class="hero-art" style="background-image:url(data:image/svg+xml;base64,{art})"></div>'
        '</div>'
        '<div class="hero-steps">'
        '<div><b>01</b><span>Choisir une commune<small>seule ou avec ses voisines</small></span></div>'
        '<div><b>02</b><span>Sélectionner les catégories<small>six familles de lieux</small></span></div>'
        '<div><b>03</b><span>Explorer et exporter<small>carte interactive et fichier CSV</small></span></div>'
        '</div>'
        '</section>',
        unsafe_allow_html=True,
    )


# --- Champ de recherche ---

# Le champ vit dans son propre cadre : il se stylise ici et non dans le CSS global.
SEARCH_ICON = (
    "url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='20' "
    "height='20' viewBox='0 0 24 24' fill='none' stroke='%230b2545' stroke-width='2' "
    "stroke-linecap='round'%3E%3Ccircle cx='11' cy='11' r='7'/%3E%3Cpath d='M20 20l-4-4'/%3E"
    "%3C/svg%3E\")"
)
SEARCHBOX_STYLE = {
    "wrapper": {"fontFamily": "'Source Sans Pro', 'Segoe UI', sans-serif"},
    "searchbox": {
        "control": {
            "minHeight": "58px",
            "backgroundColor": "#ffffff",
            "backgroundImage": SEARCH_ICON,
            "backgroundRepeat": "no-repeat",
            "backgroundPosition": "18px center",
            "paddingLeft": "44px",
            "border": "1px solid #9fb2cc",
            "borderRadius": "6px",
            "boxShadow": "0 6px 18px rgba(6, 26, 51, 0.08)",
        },
        "input": {"color": "#0b2545", "fontSize": "17px"},
        "placeholder": {"color": "#6b7f9b", "fontSize": "17px"},
        "singleValue": {"color": "#0b2545", "fontSize": "17px", "fontWeight": 600},
        "menuList": {
            "backgroundColor": "#ffffff",
            "border": "1px solid #9fb2cc",
            "borderRadius": "6px",
            "padding": "4px 0",
        },
        "option": {
            "color": "#0b2545",
            "backgroundColor": "#ffffff",
            "highlightColor": "#e8eef7",
        },
        "optionEmpty": "hidden",
    },
    "dropdown": {"width": 0, "height": 0},
}


# --- Interface Streamlit ---

st.markdown(
    """
<style>
    /* ============ Palette ============ */
    :root {
        --navy-900: #061a33;
        --navy-800: #0b2545;
        --navy-700: #102f5c;
        --blue-600: #1560c4;
        --blue-500: #2b7de9;
        --blue-400: #4a9bff;
        --sky-300: #7cc8ff;
        --sky-200: #b8e2ff;
        --sky-100: #e3f3ff;
        --sky-50:  #f4faff;
        --glow: rgba(74, 155, 255, 0.45);
        --gold: #d8b878;
    }

    /* ============ Fond global ============ */
    .stApp {
        background:
            radial-gradient(900px 500px at 8% -5%, rgba(124, 200, 255, 0.35), transparent 60%),
            radial-gradient(800px 500px at 100% 10%, rgba(43, 125, 233, 0.16), transparent 60%),
            linear-gradient(180deg, #eaf5ff 0%, #f8fbff 45%, #ffffff 100%);
        background-attachment: fixed;
        color: #0b2545;
    }
    h1, h2, h3, h4 { color: var(--navy-800); letter-spacing: -0.01em; }
    .stCaption, [data-testid="stCaptionContainer"] { color: #3d5a80 !important; }

    /* ============ Bannière ============ */
    .hero {
        margin: 0.3rem 0 1.8rem;
        border-radius: 6px;
        overflow: hidden;
        background: linear-gradient(105deg, #05142a 0%, #0b2545 60%, #12335f 100%);
        border-top: 4px solid var(--gold);
        box-shadow: 0 18px 40px rgba(6, 26, 51, 0.24);
    }
    .hero-main {
        display: flex; align-items: flex-end; gap: 2rem;
        padding: 2.6rem 2.8rem 0;
    }
    .hero-text { flex: 1 1 55%; padding-bottom: 2.2rem; }
    .hero-eyebrow {
        color: var(--gold); text-transform: uppercase; letter-spacing: 0.18em;
        font-size: 0.74rem; font-weight: 600; margin-bottom: 0.9rem;
    }
    .hero h1 {
        color: #ffffff !important; margin: 0 0 0.9rem; padding: 0;
        font-family: "Cormorant Garamond", "EB Garamond", Georgia, serif;
        font-weight: 600; font-size: clamp(2.2rem, 4.2vw, 3.5rem);
        line-height: 1.05; letter-spacing: 0;
    }
    .hero h1 a, .hero [data-testid="stHeaderActionElements"] { display: none; }
    .hero p {
        color: #c9d8ec; margin: 0; font-size: 1.06rem; line-height: 1.6;
        max-width: 34rem;
    }
    .hero-art {
        flex: 1 1 45%; min-height: 210px; align-self: stretch;
        background-repeat: no-repeat; background-position: bottom right;
        background-size: contain; opacity: 0.9;
    }
    .hero-steps {
        display: grid; grid-template-columns: repeat(3, 1fr);
        border-top: 1px solid rgba(216, 184, 120, 0.35);
        background: rgba(255, 255, 255, 0.04);
    }
    .hero-steps > div {
        display: flex; gap: 0.9rem; align-items: baseline;
        padding: 1rem 2.8rem 1.1rem;
        border-right: 1px solid rgba(216, 184, 120, 0.2);
    }
    .hero-steps > div:last-child { border-right: none; }
    .hero-steps b { color: var(--gold); font-family: Georgia, serif; font-size: 1.05rem; }
    .hero-steps span { color: #ffffff; font-weight: 600; font-size: 0.95rem; }
    .hero-steps small {
        display: block; color: #9fb4d0; font-weight: 400; font-size: 0.82rem;
    }
    @media (max-width: 800px) {
        .hero-main { flex-direction: column; align-items: stretch; padding: 1.6rem 1.4rem 0; gap: 0; }
        .hero-text { padding-bottom: 1rem; }
        .hero-art { flex: none; min-height: 130px; background-position: bottom center; }
        .hero-steps { grid-template-columns: 1fr; }
        .hero-steps > div { padding: 0.7rem 1.4rem; border-right: none; }
    }

    /* ============ Boutons : base ============ */
    div[data-testid="stButton"] > button {
        position: relative;
        overflow: hidden;
        min-height: 3.1rem;
        border-radius: 16px;
        font-weight: 700;
        letter-spacing: 0.01em;
        cursor: pointer;
        transition:
            transform .25s cubic-bezier(.2,.8,.2,1),
            box-shadow .25s ease,
            background .25s ease,
            border-color .25s ease,
            color .25s ease;
    }
    div[data-testid="stButton"] > button * { color: inherit !important; }

    /* Reflet qui traverse le bouton au survol */
    div[data-testid="stButton"] > button::after {
        content: "";
        position: absolute;
        top: 0; left: -80%;
        width: 55%; height: 100%;
        background: linear-gradient(100deg, transparent, rgba(255,255,255,0.55), transparent);
        transform: skewX(-20deg);
        transition: left .6s ease;
        pointer-events: none;
    }
    div[data-testid="stButton"] > button:hover::after { left: 130%; }

    /* ---- Secondaire (non sélectionné) : verre bleu ciel ---- */
    div[data-testid="stButton"] > button[kind="secondary"],
    div[data-testid="stButton"] > button[data-testid="stBaseButton-secondary"] {
        background: linear-gradient(180deg, rgba(255,255,255,0.95), rgba(227,243,255,0.9)) !important;
        color: var(--navy-800) !important;
        border: 1.5px solid var(--sky-300) !important;
        box-shadow: 0 4px 14px rgba(43, 125, 233, 0.10);
        backdrop-filter: blur(6px);
    }
    div[data-testid="stButton"] > button[kind="secondary"]:hover,
    div[data-testid="stButton"] > button[data-testid="stBaseButton-secondary"]:hover {
        background: linear-gradient(180deg, #ffffff, var(--sky-200)) !important;
        color: var(--navy-900) !important;
        border-color: var(--blue-500) !important;
        transform: translateY(-3px) scale(1.012);
        box-shadow:
            0 12px 26px rgba(43, 125, 233, 0.25),
            0 0 0 4px rgba(124, 200, 255, 0.28);
    }

    /* ---- Primaire (sélectionné) : dégradé marine → bleu vif ---- */
    div[data-testid="stButton"] > button[kind="primary"],
    div[data-testid="stButton"] > button[data-testid="stBaseButton-primary"] {
        background: linear-gradient(135deg, var(--navy-800) 0%, var(--blue-600) 55%, var(--blue-400) 100%) !important;
        color: #ffffff !important;
        border: 1.5px solid rgba(124, 200, 255, 0.55) !important;
        box-shadow:
            0 8px 22px rgba(21, 96, 196, 0.38),
            inset 0 1px 0 rgba(255,255,255,0.25);
    }
    div[data-testid="stButton"] > button[kind="primary"]:hover,
    div[data-testid="stButton"] > button[data-testid="stBaseButton-primary"]:hover {
        background: linear-gradient(135deg, var(--navy-700) 0%, var(--blue-500) 55%, var(--sky-300) 100%) !important;
        color: #ffffff !important;
        border-color: var(--sky-200) !important;
        transform: translateY(-3px) scale(1.012);
        box-shadow:
            0 16px 34px rgba(21, 96, 196, 0.45),
            0 0 0 4px rgba(124, 200, 255, 0.30);
    }

    div[data-testid="stButton"] > button:active {
        transform: translateY(1px) scale(0.985);
        box-shadow: 0 3px 8px rgba(21, 96, 196, 0.25);
    }
    div[data-testid="stButton"] > button:focus-visible {
        outline: 3px solid var(--sky-300);
        outline-offset: 3px;
    }

    /* ============ Bouton « Lancer la recherche » (CTA) ============ */
    @keyframes ctaPulse {
        0%   { box-shadow: 0 10px 28px rgba(43,125,233,0.45), 0 0 0 0 rgba(124,200,255,0.55); }
        70%  { box-shadow: 0 10px 28px rgba(43,125,233,0.45), 0 0 0 16px rgba(124,200,255,0); }
        100% { box-shadow: 0 10px 28px rgba(43,125,233,0.45), 0 0 0 0 rgba(124,200,255,0); }
    }
    @keyframes ctaFlow {
        0%   { background-position: 0% 50%; }
        100% { background-position: 200% 50%; }
    }
    .st-key-launch_search button,
    .st-key-launch_search div[data-testid="stButton"] > button {
        min-height: 3.7rem !important;
        font-size: 1.15rem !important;
        border-radius: 18px !important;
        color: #ffffff !important;
        border: 1.5px solid rgba(255,255,255,0.55) !important;
        background: linear-gradient(110deg, var(--blue-600), var(--blue-400), var(--sky-300), var(--blue-400), var(--blue-600)) !important;
        background-size: 200% 100% !important;
        animation: ctaFlow 5s linear infinite, ctaPulse 2.6s ease-out infinite;
        text-shadow: 0 1px 8px rgba(6, 26, 51, 0.35);
    }
    .st-key-launch_search button:hover {
        transform: translateY(-4px) scale(1.02) !important;
        color: #ffffff !important;
        border-color: #ffffff !important;
        box-shadow: 0 18px 40px rgba(21, 96, 196, 0.55), 0 0 0 5px rgba(124,200,255,0.35) !important;
    }

    /* ============ Boutons de téléchargement ============ */
    div[data-testid="stDownloadButton"] > button {
        position: relative;
        overflow: hidden;
        min-height: 3rem;
        border-radius: 16px;
        font-weight: 700;
        color: #ffffff !important;
        border: 1.5px solid rgba(124, 200, 255, 0.6) !important;
        background: linear-gradient(135deg, var(--navy-800), var(--blue-600), var(--blue-400)) !important;
        box-shadow: 0 8px 22px rgba(21, 96, 196, 0.35);
        transition: transform .25s cubic-bezier(.2,.8,.2,1), box-shadow .25s ease;
    }
    div[data-testid="stDownloadButton"] > button * { color: #ffffff !important; }
    div[data-testid="stDownloadButton"] > button:hover {
        transform: translateY(-3px) scale(1.02);
        box-shadow: 0 16px 34px rgba(21, 96, 196, 0.45), 0 0 0 4px rgba(124,200,255,0.3);
        border-color: var(--sky-200) !important;
    }

    /* ============ Alertes & statuts ============ */
    div[data-testid="stAlert"] {
        background: linear-gradient(135deg, #eaf6ff, #f7fbff) !important;
        border: 1px solid var(--sky-300) !important;
        border-left: 5px solid var(--blue-500) !important;
        border-radius: 14px !important;
        color: var(--navy-800) !important;
        box-shadow: 0 6px 18px rgba(43, 125, 233, 0.10);
    }
    div[data-testid="stAlert"] * { color: var(--navy-800) !important; }
    div[data-testid="stAlert"] svg { fill: var(--blue-600) !important; }

    div[data-testid="stStatusWidget"],
    div[data-testid="stExpander"],
    details[data-testid="stExpander"] {
        background: linear-gradient(135deg, #eaf6ff, #ffffff) !important;
        border: 1px solid var(--sky-300) !important;
        border-radius: 16px !important;
        color: var(--navy-800) !important;
        box-shadow: 0 8px 22px rgba(43, 125, 233, 0.10);
    }
    div[data-testid="stStatusWidget"] *,
    details[data-testid="stExpander"] * { color: var(--navy-800) !important; }
    div[data-testid="stStatusWidget"] svg { fill: var(--navy-800) !important; }

    /* ============ Barre de progression personnalisée ============ */
    @keyframes pbarShimmer {
        0%   { background-position: 0 0; }
        100% { background-position: 56px 0; }
    }
    .pbar-wrap { padding: .2rem 0 .1rem; }
    .pbar-head {
        display: flex; align-items: baseline; justify-content: space-between;
        margin-bottom: .55rem;
    }
    .pbar-label { font-weight: 700; color: var(--navy-800); font-size: 1.02rem; }
    .pbar-pct {
        font-weight: 800; font-size: 1.9rem; line-height: 1; letter-spacing: -0.02em;
        background: linear-gradient(135deg, var(--navy-800), var(--blue-500));
        -webkit-background-clip: text; background-clip: text; color: transparent;
        font-variant-numeric: tabular-nums;
    }
    .pbar-pct small { font-size: .95rem; font-weight: 700; margin-left: 2px; }
    .pbar-track {
        position: relative; height: 16px; border-radius: 999px; overflow: hidden;
        background: linear-gradient(180deg, #d5e8f8, #e6f2fc);
        box-shadow: inset 0 2px 5px rgba(6, 26, 51, 0.18);
    }
    .pbar-fill {
        height: 100%; border-radius: 999px; min-width: 16px;
        background:
            repeating-linear-gradient(115deg, rgba(255,255,255,0.28) 0 14px, rgba(255,255,255,0) 14px 28px),
            linear-gradient(90deg, var(--navy-800), var(--blue-600) 55%, var(--sky-300));
        background-size: 56px 100%, 100% 100%;
        animation: pbarShimmer 1.6s linear infinite;
        box-shadow: 0 0 14px rgba(74, 155, 255, 0.65);
    }
    .pbar-steps { display: flex; flex-wrap: wrap; gap: .5rem .9rem; margin-top: .85rem; }
    .pstep {
        display: inline-flex; align-items: center; gap: .4rem;
        font-size: .86rem; font-weight: 600; color: #7d93ad;
    }
    .pstep b {
        display: inline-flex; align-items: center; justify-content: center;
        width: 1.35rem; height: 1.35rem; border-radius: 50%;
        font-size: .75rem; background: #dbe9f6; color: #5d7794;
    }
    .pstep.active { color: var(--navy-800); }
    .pstep.active b { background: var(--blue-500); color: #fff; box-shadow: 0 0 0 4px rgba(74,155,255,.25); }
    .pstep.done { color: var(--blue-600); }
    .pstep.done b { background: var(--navy-800); color: #fff; }
    .pbar-meta { margin-top: .55rem; font-size: .8rem; color: #5d7794; font-variant-numeric: tabular-nums; }

    /* ============ Barre de progression (native) ============ */
    div[data-testid="stProgress"] > div > div > div > div {
        background: linear-gradient(90deg, var(--blue-600), var(--sky-300)) !important;
        border-radius: 999px;
    }

    /* ============ Métriques (cartes) ============ */
    div[data-testid="stMetric"] {
        background: linear-gradient(145deg, #ffffff, var(--sky-100));
        border: 1px solid var(--sky-300);
        border-radius: 18px;
        padding: 1rem 1.2rem;
        box-shadow: 0 10px 26px rgba(43, 125, 233, 0.14);
        transition: transform .25s ease, box-shadow .25s ease;
    }
    div[data-testid="stMetric"]:hover {
        transform: translateY(-3px);
        box-shadow: 0 16px 32px rgba(43, 125, 233, 0.22);
    }
    div[data-testid="stMetricValue"] { color: var(--blue-600) !important; font-weight: 800; }
    div[data-testid="stMetricLabel"] * { color: var(--navy-700) !important; font-weight: 600; }

    /* ============ Carte & composants ============ */
    /* ============ Recherche de commune ============ */
    .search-head { border-left: 4px solid var(--gold); padding-left: 1rem; margin-bottom: .2rem; }
    .search-head h2 {
        font-family: "Cormorant Garamond", "EB Garamond", Georgia, serif;
        font-size: 1.75rem; font-weight: 600; margin: 0; padding: 0; line-height: 1.2;
    }
    .search-head [data-testid="stHeaderActionElements"] { display: none; }
    .search-head p { margin: .15rem 0 0; color: #5d7089; font-size: .95rem; }
    .commune-card {
        display: flex; flex-wrap: wrap; align-items: center; gap: 1rem 2.4rem;
        background: #ffffff; border: 1px solid #d3deec; border-top: 3px solid var(--navy-800);
        border-radius: 6px; padding: .9rem 1.3rem; margin-bottom: .4rem;
    }
    .commune-card small {
        display: block; text-transform: uppercase; letter-spacing: .12em;
        font-size: .68rem; font-weight: 600; color: #6b7f9b;
    }
    .commune-card span { color: var(--navy-800); font-weight: 600; }
    .commune-card .commune-name { margin-right: auto; }
    .commune-card .commune-name span {
        font-family: Georgia, serif; font-size: 1.35rem;
    }

    /* ============ Séparateur ============ */
    hr {
        border: none !important;
        height: 2px !important;
        background: linear-gradient(90deg, transparent, var(--sky-300), var(--blue-500), var(--sky-300), transparent) !important;
        opacity: .8;
    }

    /* ============ Apparition douce ============ */
    @keyframes fadeUp {
        from { opacity: 0; transform: translateY(14px); }
        to   { opacity: 1; transform: translateY(0); }
    }
    div[data-testid="stVerticalBlock"] > div { animation: fadeUp .5s ease both; }

    /* ============ Barre de défilement ============ */
    ::-webkit-scrollbar { width: 10px; height: 10px; }
    ::-webkit-scrollbar-track { background: var(--sky-50); }
    ::-webkit-scrollbar-thumb {
        background: linear-gradient(180deg, var(--sky-300), var(--blue-500));
        border-radius: 999px;
    }
</style>
""",
    unsafe_allow_html=True,
)

render_hero()

if "selected_category_ids" not in st.session_state:
    st.session_state["selected_category_ids"] = [next(iter(CATEGORY_DEFINITIONS))]
if "include_neighbors" not in st.session_state:
    st.session_state["include_neighbors"] = False

st.markdown(
    '<div class="search-head">'
    '<h2>Rechercher une commune</h2>'
    '<p>Saisissez les premières lettres, puis choisissez la commune dans la liste.</p>'
    '</div>',
    unsafe_allow_html=True,
)
selected_commune = st_searchbox(
    search_commune_options,
    placeholder="Nom de la commune (ex. Vézelay, Chartres)",
    key="commune_search",
    debounce=250,
    edit_after_submit="option",
    style_overrides=SEARCHBOX_STYLE,
)

if selected_commune:
    postal_codes = selected_commune.get("codesPostaux", [])
    postal_text = ", ".join(postal_codes[:4]) + (" …" if len(postal_codes) > 4 else "")
    facts = (
        ("Département", selected_commune.get("codeDepartement", "")),
        ("Code postal", postal_text),
        ("Code INSEE", selected_commune.get("code", "")),
    )
    facts_html = "".join(
        f"<div><small>{label}</small><span>{html.escape(value)}</span></div>"
        for label, value in facts
        if value
    )
    st.markdown(
        '<div class="commune-card">'
        '<div class="commune-name"><small>Commune sélectionnée</small>'
        f'<span>{html.escape(selected_commune["nom"])}</span></div>'
        f'{facts_html}</div>',
        unsafe_allow_html=True,
    )

include_neighbors = st.session_state["include_neighbors"]
st.button(
    "✓ Communes voisines incluses"
    if include_neighbors
    else "＋ Étendre la recherche aux communes voisines",
    key="toggle_neighbor_search",
    type="primary" if include_neighbors else "secondary",
    on_click=toggle_neighbor_search,
    help="Désactivé par défaut pour accélérer la recherche.",
    use_container_width=True,
)
include_neighbors = st.session_state["include_neighbors"]

if selected_commune:
    prefetch_sites(
        selected_commune["code"], selected_commune["nom"], include_neighbors
    )

st.subheader("Que souhaitez-vous rechercher ?")
st.caption("Cliquez sur une catégorie pour l’activer ou la désactiver.")

all_selected = len(st.session_state["selected_category_ids"]) == len(CATEGORY_DEFINITIONS)
st.button(
    "✓ Toutes les catégories (cliquer pour tout désélectionner)"
    if all_selected
    else "＋ Tout sélectionner (recherche la plus complète)",
    key="toggle_all_categories",
    type="primary" if all_selected else "secondary",
    on_click=toggle_all_categories,
    use_container_width=True,
)

category_columns = st.columns(2)
for index, (category_id, definition) in enumerate(CATEGORY_DEFINITIONS.items()):
    selected = category_id in st.session_state["selected_category_ids"]
    label = f"{'✓ ' if selected else '＋ '}{definition['label']}"
    with category_columns[index % 2]:
        st.button(
            label,
            key=f"category_{category_id}",
            type="primary" if selected else "secondary",
            on_click=toggle_category,
            args=(category_id,),
            help=definition["description"],
            use_container_width=True,
        )

selected_category_ids = st.session_state["selected_category_ids"]
st.write("")
submitted = st.button(
    "🔎 Lancer la recherche",
    key="launch_search",
    use_container_width=True,
)

if submitted:
    if not selected_commune:
        st.error("Veuillez sélectionner une commune dans le menu déroulant.")
    elif not selected_category_ids:
        st.error("Sélectionnez au moins une catégorie.")
    else:
        search_scope = (
            "la commune et ses voisines"
            if include_neighbors
            else "la commune sélectionnée"
        )
        with st.status(
            f"Recherche dans {search_scope} : {selected_commune['nom']}...",
            expanded=True,
        ) as status:
            progress_box = st.empty()
            try:
                search_started = time.monotonic()
                results = run_search_with_progress(
                    progress_box,
                    selected_commune["code"],
                    selected_commune["nom"],
                    include_neighbors,
                )
                elements = results["elements"]
                communes_found = results["searched_communes"]
                failed_requests = results["failed_requests"]
                total_requests = results["total_requests"]
                status.write(f"📍 Zone de recherche : {', '.join(communes_found)}")
                if failed_requests:
                    status.write(
                        f"⚠️ {failed_requests} requête(s) sur {total_requests} "
                        "ont échoué (serveurs surchargés)."
                    )

                category_results = []
                for cid in selected_category_ids:
                    res = parse_religious_sites(elements, cid)
                    if not res.empty:
                        category_results.append(res)

                df = merge_category_results(category_results)
                elapsed = time.monotonic() - search_started
                render_progress(
                    progress_box,
                    100,
                    f"Terminé : {len(df)} lieu(x) trouvé(s)",
                    2,
                    elapsed,
                )

                st.session_state["search_metadata"] = {
                    "commune": selected_commune["nom"],
                    "neighbors": communes_found,
                    "include_neighbors": include_neighbors,
                    "failed_requests": failed_requests,
                    "total_requests": total_requests,
                    "categories": [
                        CATEGORY_DEFINITIONS[cid]["label"]
                        for cid in selected_category_ids
                    ],
                }
                st.session_state["sites"] = df
                status.update(
                    label=(
                        f"✅ Recherche terminée en {elapsed:.1f} s"
                        if len(df)
                        else "ℹ️ Aucun lieu trouvé."
                    ),
                    state="complete",
                    expanded=False,
                )

            except Exception as e:
                progress_box.empty()
                status.update(label="❌ Erreur lors de la recherche", state="error")
                st.error(f"Détail de l'erreur : {e}")

# Affichage des résultats
if "sites" in st.session_state:
    df = st.session_state["sites"]
    meta = st.session_state.get("search_metadata", {})

    if meta.get("failed_requests"):
        st.warning(
            f"⚠️ Résultats incomplets : {meta['failed_requests']} requête(s) sur "
            f"{meta['total_requests']} ont échoué (serveurs Overpass surchargés). "
            "Relancez la recherche : seules les parties manquantes seront redemandées."
        )

    if df.empty:
        st.info(
            f"Aucun lieu trouvé dans {meta.get('commune', 'la commune')} "
            "pour les catégories choisies."
        )
    else:
        st.subheader(f"Résultats pour {meta.get('commune')}")
        if meta.get("include_neighbors"):
            st.caption(
                f"Communes incluses : {', '.join(meta.get('neighbors', []))}"
            )
        else:
            st.caption("Recherche limitée à la commune sélectionnée.")

        m1, m2 = st.columns([1, 3])
        m1.metric("Lieux trouvés", len(df))

        with st.expander("📊 Répartition par type de lieu"):
            type_counts = (
                df["Type"]
                .value_counts()
                .rename_axis("Type")
                .reset_index(name="Nombre")
            )
            st.dataframe(type_counts, use_container_width=True, hide_index=True)

        # Carte et filtres par type
        legend_rows = min(4, (df["Type"].nunique() + 3) // 4)
        show_map(
            build_map_html(df, meta, google_maps_api_key()),
            height=690 + 44 * legend_rows,
        )

        # Download
        csv = df.to_csv(index=False).encode('utf-8-sig')
        st.download_button(
            "📥 Télécharger (CSV)",
            csv,
            "lieux_sacres.csv",
            "text/csv",
            use_container_width=True,
        )

st.divider()
st.caption("Données © OpenStreetMap contributors · API Géo Gouv · API Overpass")