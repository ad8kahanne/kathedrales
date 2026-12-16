import html
import re
import threading
import time
import unicodedata
from urllib.parse import quote
import pandas as pd
import requests
import streamlit as st
import folium
from streamlit_folium import st_folium
from streamlit_searchbox import st_searchbox

try:
    from streamlit.runtime.scriptrunner import add_script_run_ctx
except ImportError:  # anciennes versions de Streamlit
    def add_script_run_ctx(thread, ctx=None):
        return thread

# --- Configuration & Constantes ---

GEO_API_URL = "https://geo.api.gouv.fr"
OVERPASS_URL = "https://overpass.private.coffee/api/interpreter"
OVERPASS_FALLBACK_URLS = (
    "https://maps.vk.com/osm/tools/overpass/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
)
OVERPASS_SERVERS = (OVERPASS_URL, *OVERPASS_FALLBACK_URLS)
OVERPASS_HEADERS = {
    "User-Agent": "AtlasLieuxSacres/2.0 (https://github.com/votre-repo; contact@exemple.fr) Streamlit-App",
    "Referer": "https://atlas-lieux-sacres.streamlit.app",
}
# Nombre d'instructions Overpass par requête : de petites requêtes passent
# beaucoup mieux sur les serveurs publics qu'une seule requête géante.
OVERPASS_CHUNK_SIZE = 8
# Temps maximal passé à essayer les serveurs pour UNE requête (en secondes).
OVERPASS_MAX_SECONDS = 150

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
    "christian": {
        "label": "Grands édifices et ensembles chrétiens",
        "description": (
            "Cathédrales, basiliques, églises, collégiales, chapelles, abbayes, "
            "prieurés, monastères, couvents, chartreuses et ermitages."
        ),
        "filters": (
            (("amenity", "place_of_worship"), ("religion", "christian")),
            # Lieux de culte sans religion précisée (très fréquent en France)
            (("amenity", "place_of_worship"), ("religion", ABSENT)),
            (("amenity", "monastery"),),
            (("denomination", None),),
            *one_of(
                "building",
                (
                    "basilica",
                    "bell_tower",
                    "cathedral",
                    "chapel",
                    "church",
                    "collegiate_church",
                    "convent",
                    "monastery",
                    "religious",
                ),
            ),
            *one_of(
                "historic",
                (
                    "abbey",
                    "basilica",
                    "cathedral",
                    "chapel",
                    "charterhouse",
                    "church",
                    "convent",
                    "hermitage",
                    "monastery",
                    "priory",
                ),
            ),
        ),
    },
    "other-faiths": {
        "label": "Lieux de culte des autres traditions",
        "description": (
            "Temples, mosquées, synagogues, pagodes, stupas et sanctuaires."
        ),
        "filters": (
            (("amenity", "place_of_worship"), ("religion", "!christian")),
            *one_of(
                "building",
                (
                    "mosque",
                    "pagoda",
                    "shrine",
                    "stupa",
                    "synagogue",
                    "temple",
                ),
            ),
            (("historic", "shrine"),),
        ),
    },
    "devotional": {
        "label": "Petit patrimoine religieux et itinéraires de dévotion",
        "description": (
            "Oratoires, calvaires, croix de chemin, grottes mariales et chemins "
            "de pèlerinage."
        ),
        "filters": (
            *one_of(
                "historic",
                (
                    "calvary",
                    "cross",
                    "shrine",
                    "wayside_chapel",
                    "wayside_cross",
                    "wayside_shrine",
                ),
            ),
            *one_of("man_made", ("cross", "wayside_cross")),
            (("amenity", "shrine"),),
            (("building", "shrine"),),
            (("natural", "cave_entrance"), ("religion", None)),
            (("natural", "cave_entrance"), ("sacred", None)),
            (("route", "pilgrimage"),),
        ),
    },
    "funerary": {
        "label": "Espaces funéraires et mémoriels",
        "description": (
            "Cimetières, nécropoles, mausolées, tombeaux, mémoriaux, "
            "monuments aux morts et ossuaires."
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
                    "burial",
                    "cemetery",
                    "grave",
                    "memorial",
                    "mausoleum",
                    "monument",
                    "necropolis",
                    "ossuary",
                    "tomb",
                ),
            ),
            *one_of("building", ("mausoleum", "ossuary", "tomb")),
        ),
    },
    "archaeological": {
        "label": "Sites archéologiques et cultuels anciens",
        "description": (
            "Sites mégalithiques (menhirs, dolmens, cromlechs), tertres "
            "funéraires, pierres dressées et vestiges antiques."
        ),
        "filters": (
            *one_of(
                "historic",
                (
                    "archaeological_site",
                    "burial_mound",
                    "megalith",
                    "rune_stone",
                    "stone",
                    "tumulus",
                ),
            ),
            (("archaeological_site", None),),
            (("megalith_type", None),),
            (("historic:civilization", None),),
            (("site_type", None),),
        ),
    },
    "sacred-nature": {
        "label": "Sites naturels sacrés et aménagements liés à la nature",
        "description": (
            "Sources miraculeuses, fontaines votives, bois sacrés, monts "
            "vénérés, sanctuaires rupestres et sites naturels explicitement "
            "signalés comme sacrés."
        ),
        "filters": (
            (("sacred", None),),
            (("natural", None), ("religion", None)),
            (("amenity", "fountain"), ("religion", None)),
            (("man_made", "water_well"), ("religion", None)),
        ),
    },
    "castles": {
        "label": "Châteaux, forts, remparts, tours et ruines",
        "description": (
            "Châteaux, forteresses, manoirs, fortifications, remparts, portes "
            "de ville, tours, donjons et toutes les ruines (de château, "
            "d'église, d'abbaye, de bâtiment...)."
        ),
        "filters": (
            *one_of(
                "historic",
                (
                    "castle",
                    "city_gate",
                    "citywalls",
                    "fort",
                    "fortification",
                    "manor",
                    "ruins",
                    "tower",
                ),
            ),
            *one_of("building", ("castle", "ruins")),
            (("ruins", None),),
            (("castle_type", None),),
            (("tower:type", "defensive"),),
            (("barrier", "city_wall"),),
        ),
    },
    "heritage": {
        "label": "Patrimoine protégé et autres éléments historiques",
        "description": (
            "Filet de sécurité : tout objet marqué comme historique ou "
            "patrimonial dans OpenStreetMap (monuments historiques, "
            "obélisques, moulins, lavoirs, bâtiments remarquables, etc.)."
        ),
        "filters": (
            (("historic", None),),
            (("heritage", None),),
            (("ref:mhs", None),),
            (("man_made", "obelisk"),),
            (("building", "ruins"),),
        ),
    },
}

st.set_page_config(
    page_title="Atlas des lieux sacrés",
    page_icon="🕊️",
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
    return any(
        matches_selector(tags, selector)
        for selector in definition["filters"]
    )


def selector_to_overpass(key, expected):
    if expected is None:
        return f'["{key}"]'
    if expected == ABSENT:
        return f'[!"{key}"]'
    if expected.startswith("!"):
        return f'["{key}"]["{key}"!="{expected[1:]}"]'
    return f'["{key}"="{expected}"]'


def build_overpass_statements(category_ids=None):
    """Construit la liste des instructions Overpass à partir des filtres des
    catégories demandées (toutes par défaut), pour que ce qui est cherché soit
    forcément récupéré, et rien d'autre (une instruction = une ligne)."""
    if category_ids is None:
        category_ids = list(CATEGORY_DEFINITIONS)
    presence_keys = set()
    single_values = {}
    compound_selectors = []

    for category_id in category_ids:
        definition = CATEGORY_DEFINITIONS[category_id]
        for selector in definition["filters"]:
            if len(selector) == 1:
                key, expected = selector[0]
                if expected is None:
                    presence_keys.add(key)
                    continue
                if expected != ABSENT and not expected.startswith("!"):
                    single_values.setdefault(key, set()).add(expected)
                    continue
            if selector not in compound_selectors:
                compound_selectors.append(selector)

    lines = []
    for key in sorted(presence_keys):
        lines.append(f'nwr(area.search_areas)["{key}"];')
    for key, values in sorted(single_values.items()):
        if key in presence_keys:
            continue
        pattern = "|".join(sorted(values))
        lines.append(f'nwr(area.search_areas)["{key}"~"^({pattern})$"];')
    for selector in compound_selectors:
        conditions = "".join(
            selector_to_overpass(key, expected) for key, expected in selector
        )
        lines.append(f"nwr(area.search_areas){conditions};")
    return lines


def build_overpass_chunks(category_ids):
    """Découpe les instructions des catégories choisies en petits lots."""
    statements = tuple(build_overpass_statements(category_ids))
    return tuple(
        statements[i:i + OVERPASS_CHUNK_SIZE]
        for i in range(0, len(statements), OVERPASS_CHUNK_SIZE)
    )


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


def overpass_request(query, read_timeout=75):
    """Envoie une requête à Overpass en essayant tous les serveurs (deux tours
    maximum). Renvoie le JSON, ou lève une erreur avec des diagnostics clairs
    (y compris le début de la réponse du serveur quand elle est inattendue)."""
    errors = []
    started = time.monotonic()
    for position, url in enumerate(OVERPASS_SERVERS * 2):
        if time.monotonic() - started > OVERPASS_MAX_SECONDS:
            errors.append("délai maximal dépassé")
            break
        if position == len(OVERPASS_SERVERS):
            time.sleep(3)  # courte pause avant le deuxième tour
        try:
            response = requests.post(
                url,
                data={"data": query},
                headers=OVERPASS_HEADERS,
                timeout=(10, read_timeout),
            )
        except requests.exceptions.RequestException as exc:
            errors.append(f"{url} : {str(exc)[:150]}")
            continue

        excerpt = " ".join(response.text[:200].split())
        if response.status_code == 400:
            raise RuntimeError(
                f"Requête Overpass invalide ({url}) : {excerpt}"
            )
        if response.status_code != 200:
            errors.append(f"{url} : statut HTTP {response.status_code}")
            continue
        try:
            payload = response.json()
        except ValueError:
            errors.append(f"{url} : réponse non JSON ({excerpt})")
            continue
        if not isinstance(payload, dict):
            errors.append(f"{url} : réponse JSON inattendue")
            continue
        if payload.get("remark"):
            errors.append(f"{url} : {str(payload['remark'])[:200]}")
            continue
        return payload

    raise RuntimeError(
        "Aucun serveur Overpass n'a répondu correctement. "
        f"Détails : {' | '.join(errors[-6:])}"
    )


def insee_area_clause(commune_code):
    """Zone de recherche = aire de la commune, trouvée via l'index des aires
    d'Overpass (beaucoup plus rapide qu'une recherche de relation par tag)."""
    return f'area["ref:INSEE"="{commune_code}"]["admin_level"="8"]->.search_areas;'


@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def fetch_neighbor_areas(commune_code):
    """Trouve la commune ET ses voisines directes ; renvoie leurs zones."""
    query = f"""
    [out:json][timeout:60];
    area["ref:INSEE"="{commune_code}"]["admin_level"="8"]->.a;
    rel(pivot.a)->.target;
    way(r.target)->.borders;
    rel(bw.borders)["admin_level"="8"]->.neighbors;
    (.target; .neighbors;)->.all_communes;
    .all_communes out tags;
    """
    data = overpass_request(query)

    area_ids = set()
    names = set()
    for element in data.get("elements", []):
        tags = element.get("tags", {})
        if element.get("type") == "relation" and tags.get("admin_level") == "8":
            area_ids.add(3600000000 + element["id"])
            if tags.get("name"):
                names.add(tags["name"])

    if not area_ids:
        raise RuntimeError(
            f"Limite administrative introuvable dans OpenStreetMap "
            f"pour le code INSEE {commune_code}."
        )
    return {"area_ids": tuple(sorted(area_ids)), "communes": sorted(names)}


@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def check_commune_exists(commune_code):
    """Vérifie que la commune existe dans OSM (utilisé seulement quand une
    recherche ne renvoie rien, pour distinguer « rien trouvé » de « zone
    introuvable »)."""
    query = f"""
    [out:json][timeout:30];
    area["ref:INSEE"="{commune_code}"]["admin_level"="8"];
    out tags;
    """
    data = overpass_request(query)
    if not data.get("elements"):
        raise RuntimeError(
            f"Limite administrative introuvable dans OpenStreetMap "
            f"pour le code INSEE {commune_code}."
        )
    return True


@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def fetch_overpass_chunk(area_clause, statements):
    """Récupère les éléments correspondant à un petit lot d'instructions."""
    body = "\n      ".join(statements)
    query = f"""
    [out:json][timeout:60];
    {area_clause}
    (
      {body}
    );
    out center tags;
    """
    data = overpass_request(query)
    return data.get("elements", [])


def fetch_all_sites(
    commune_code,
    commune_name,
    category_ids,
    include_neighbors=False,
    progress_callback=None,
):
    chunks = build_overpass_chunks(category_ids)
    total = len(chunks)

    if include_neighbors:
        scope = fetch_neighbor_areas(commune_code)
        area_list = ",".join(str(area_id) for area_id in scope["area_ids"])
        area_clause = f"area(id:{area_list})->.search_areas;"
        communes = scope["communes"]
    else:
        area_clause = insee_area_clause(commune_code)
        communes = [commune_name]

    if progress_callback:
        progress_callback(0, total)

    merged = {}
    failures = []
    for done, statements in enumerate(chunks, start=1):
        try:
            elements = fetch_overpass_chunk(area_clause, statements)
        except Exception as exc:  # une requête ratée ne doit pas tout bloquer
            failures.append(str(exc))
        else:
            for element in elements:
                merged[(element.get("type"), element.get("id"))] = element
        if progress_callback:
            progress_callback(done, total)

    if len(failures) == total:
        raise RuntimeError(failures[0])

    if not merged and not failures and not include_neighbors:
        check_commune_exists(commune_code)

    return {
        "elements": list(merged.values()),
        "searched_communes": communes,
        "failed_requests": len(failures),
        "total_requests": total,
    }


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


# --- Barre de progression ---

PROGRESS_STEPS = ("Localisation", "Interrogation d'OpenStreetMap", "Analyse des résultats")
PROGRESS_LOCATE_END = 10.0   # % atteint à la fin de la localisation
PROGRESS_FETCH_END = 94.0    # % atteint à la fin des requêtes Overpass
PROGRESS_TAU = 10.0          # secondes : durée typique estimée d'une requête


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
        return 1.0 + (PROGRESS_LOCATE_END - 1.0) * 0.95 * _creep(elapsed, 4.0)
    share = (PROGRESS_FETCH_END - PROGRESS_LOCATE_END) / total
    elapsed = now - state["chunk_started"]
    within = 0.97 * _creep(elapsed, PROGRESS_TAU)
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
    category_ids,
    include_neighbors,
    tick=0.08,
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
                category_ids,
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
        now = time.monotonic()
        finished = state["finished"]
        target = compute_progress_target(state, now)
        gap = target - shown
        if gap > 0:
            shown += min(gap, max(gap * 0.15, 0.5 if finished else 0.12), 2.0)
        step = progress_step_index(shown, finished)
        total = state["total"]
        if step == 0:
            label = "Localisation de la commune…"
            detail = ""
        elif step == 1:
            label = "Interrogation d'OpenStreetMap…"
            detail = f"requête {min(state['done'] + 1, total)}/{total}" if total else ""
        else:
            label = "Analyse des résultats…"
            detail = ""
        render_progress(placeholder, shown, label, step, now - started, detail)
        if finished and shown >= PROGRESS_FETCH_END - 0.05:
            break
        time.sleep(tick)

    thread.join()
    if state["error"] is not None:
        raise state["error"]
    return state["result"]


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

    /* ============ Bandeau d'en-tête ============ */
    @keyframes heroFlow {
        0%   { background-position: 0% 50%; }
        50%  { background-position: 100% 50%; }
        100% { background-position: 0% 50%; }
    }
    @keyframes heroShine {
        0%   { transform: translateX(-120%) skewX(-20deg); }
        60%, 100% { transform: translateX(260%) skewX(-20deg); }
    }
    @keyframes floaty {
        0%, 100% { transform: translateY(0); }
        50%      { transform: translateY(-6px); }
    }
    .hero {
        position: relative;
        overflow: hidden;
        padding: 2rem 2.2rem;
        margin: 0.3rem 0 1.6rem;
        border-radius: 24px;
        border: 1px solid rgba(124, 200, 255, 0.35);
        background: linear-gradient(120deg, #061a33, #0f3a73, #1560c4, #0b2545);
        background-size: 300% 300%;
        animation: heroFlow 14s ease infinite;
        color: #fff;
        box-shadow:
            0 20px 45px rgba(6, 26, 51, 0.28),
            inset 0 1px 0 rgba(255, 255, 255, 0.18);
    }
    .hero::before {
        content: "";
        position: absolute;
        top: -40%; left: 0;
        width: 28%; height: 180%;
        background: linear-gradient(90deg, transparent, rgba(255,255,255,0.22), transparent);
        animation: heroShine 6s ease-in-out infinite;
        pointer-events: none;
    }
    .hero::after {
        content: "";
        position: absolute;
        right: -60px; top: -60px;
        width: 240px; height: 240px;
        border-radius: 50%;
        background: radial-gradient(circle, rgba(124,200,255,0.45), transparent 70%);
        pointer-events: none;
    }
    .hero h1 {
        color: #fff;
        margin: 0 0 .4rem;
        font-weight: 800;
        text-shadow: 0 2px 18px rgba(124, 200, 255, 0.45);
    }
    .hero h1 .dove { display: inline-block; animation: floaty 3.5s ease-in-out infinite; }
    .hero p { color: #d6ecff; margin: 0; font-size: 1.08rem; position: relative; z-index: 1; }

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
    iframe[title="streamlit_folium.st_folium"] {
        border-radius: 20px;
        border: 1px solid var(--sky-300);
        box-shadow: 0 18px 42px rgba(6, 26, 51, 0.20);
    }
    iframe[title*="searchbox"] { border-radius: 14px; }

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

st.markdown(
    """
<section class="hero">
    <h1><span class="dove">🕊️</span> Atlas des lieux sacrés</h1>
    <p>Explorez les lieux sacrés, châteaux, ruines et patrimoine d’une commune et de ses voisines directes.</p>
</section>
""",
    unsafe_allow_html=True,
)

if "selected_category_ids" not in st.session_state:
    st.session_state["selected_category_ids"] = [next(iter(CATEGORY_DEFINITIONS))]
if "include_neighbors" not in st.session_state:
    st.session_state["include_neighbors"] = False

selected_commune = st_searchbox(
    search_commune_options,
    label="Rechercher une commune",
    placeholder="Tapez le début du nom (ex. Vézelay, Chartres...)",
    key="commune_search",
    debounce=250,
    edit_after_submit="option",
)

if selected_commune:
    st.caption(f"Commune sélectionnée : {selected_commune['nom']}")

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
            f"🚀 Recherche dans {search_scope} : {selected_commune['nom']}...",
            expanded=True,
        ) as status:
            progress_box = st.empty()
            try:
                search_started = time.monotonic()
                results = run_search_with_progress(
                    progress_box,
                    selected_commune["code"],
                    selected_commune["nom"],
                    selected_category_ids,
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

                render_progress(
                    progress_box,
                    100,
                    f"Terminé : {len(elements)} éléments analysés",
                    2,
                    time.monotonic() - search_started,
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
                if category_results:
                    df = merge_category_results(category_results)
                    st.session_state["sites"] = df
                    status.update(label="✅ Recherche terminée !", state="complete", expanded=False)
                else:
                    st.session_state["sites"] = pd.DataFrame()
                    status.update(label="ℹ️ Aucun lieu trouvé.", state="complete", expanded=False)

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

        # Carte
        avg_lat, avg_lon = df["Latitude"].mean(), df["Longitude"].mean()
        site_map = folium.Map(
            location=[avg_lat, avg_lon],
            zoom_start=12,
            max_zoom=22,
            control_scale=True,
            tiles=None,
        )
        folium.TileLayer(
            tiles=(
                "https://server.arcgisonline.com/ArcGIS/rest/services/"
                "World_Street_Map/MapServer/tile/{z}/{y}/{x}"
            ),
            attr=(
                "Tiles &copy; Esri, HERE, Garmin, "
                "(c) OpenStreetMap contributors, and the GIS user community"
            ),
            name="Plan",
            overlay=False,
            show=True,
            max_zoom=22,
            max_native_zoom=19,
        ).add_to(site_map)
        folium.TileLayer(
            tiles=(
                "https://server.arcgisonline.com/ArcGIS/rest/services/"
                "World_Imagery/MapServer/tile/{z}/{y}/{x}"
            ),
            attr=(
                "Source: Esri, Maxar, Earthstar Geographics, "
                "and the GIS User Community"
            ),
            name="Satellite",
            overlay=False,
            show=False,
            max_zoom=22,
            max_native_zoom=18,
        ).add_to(site_map)

        for _, row in df.iterrows():
            site_name = row["Nom"]
            site_type = row["Type"]
            display_name = html.escape(site_name or site_type)
            type_detail = (
                f"<p style=\"margin:0 0 6px 0; color:#1560c4;\"><b>{html.escape(site_type)}</b></p>"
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
            popup_html = f"""
            <div style="font-family: 'Segoe UI', sans-serif; min-width: 230px;">
                <h4 style="margin:0 0 6px 0; color:#0b2545;">{display_name}</h4>
                {type_detail}
                <p style="margin:0; font-size: 0.9em; color: #3d5a80;">{html.escape(row['Catégories'])}</p>
                <hr style="margin: 8px 0; border:none; height:2px; background:linear-gradient(90deg,#7cc8ff,#2b7de9);">
                <a href="{gmaps_url}" target="_blank" rel="noopener"
                   style="display:block; text-align:center; padding:9px 12px; border-radius:12px;
                          background:linear-gradient(135deg,#0b2545,#1560c4 60%,#4a9bff); color:#ffffff;
                          text-decoration:none; font-weight:700; font-size:0.9em;
                          box-shadow:0 6px 16px rgba(21,96,196,0.35);">
                   ⭐ Avis et photos sur Google Maps ↗
                </a>
                <a href="{row['OpenStreetMap']}" target="_blank" rel="noopener"
                   style="display:block; text-align:center; margin-top:6px; padding:5px 10px;
                          border-radius:10px; border:1.5px solid #7cc8ff; color:#0b2545;
                          text-decoration:none; font-weight:600; font-size:0.8em;">
                   Voir sur OpenStreetMap ↗
                </a>
            </div>
            """
            folium.Marker(
                [row["Latitude"], row["Longitude"]],
                popup=folium.Popup(popup_html, max_width=300),
                tooltip=site_name or site_type,
                icon=folium.Icon(color="darkblue", icon_color="#7cc8ff", icon="plus-sign")
            ).add_to(site_map)

        folium.LayerControl(
            position="topright",
            collapsed=False,
        ).add_to(site_map)
        st_folium(site_map, use_container_width=True, height=600)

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