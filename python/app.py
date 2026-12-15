import html
import json
import re

import folium
import pandas as pd
import requests
import streamlit as st
from folium.plugins import MarkerCluster
from streamlit_folium import st_folium


OVERPASS_URL = "https://overpass-api.de/api/interpreter"
DEPARTMENTS_URL = "https://geo.api.gouv.fr/departements"
DEPARTMENT_CODE_PATTERN = re.compile(r"(?:\d{2,3}|2[AB])")

st.set_page_config(
    page_title="Atlas des lieux sacrés",
    page_icon="🕊️",
    layout="wide",
)


def build_overpass_query(department_code):
    department_code = json.dumps(department_code, ensure_ascii=False)
    return f"""
[out:json][timeout:60];
area["boundary"="administrative"]["admin_level"="6"]["ref:INSEE"={department_code}]->.department;
(
  nwr["amenity"="place_of_worship"](area.department);
  nwr["building"~"^(cathedral|chapel|church|mosque|shrine|synagogue|temple)$"](area.department);
  nwr["historic"~"^(monastery|wayside_shrine|wayside_cross|church)$"](area.department);
  nwr["natural"="cave_entrance"]["religion"](area.department);
  nwr["natural"="cave_entrance"]["sacred"](area.department);
  nwr["historic"="archaeological_site"]["religion"](area.department);
  nwr["historic"="archaeological_site"]["sacred"](area.department);
);
out center tags;
"""


def classify_site(tags):
    if tags.get("historic") == "monastery":
        return "Abbaye / monastère"
    if tags.get("natural") == "cave_entrance":
        return "Grotte ou entrée sacrée"
    if tags.get("historic") == "archaeological_site":
        return "Site archéologique sacré"
    if tags.get("historic") == "wayside_shrine" or tags.get("building") == "shrine":
        return "Oratoire / sanctuaire"
    if tags.get("historic") == "wayside_cross":
        return "Croix / calvaire"

    building = tags.get("building")
    building_labels = {
        "cathedral": "Cathédrale",
        "chapel": "Chapelle",
        "church": "Église",
        "mosque": "Mosquée",
        "synagogue": "Synagogue",
        "temple": "Temple",
    }
    if building in building_labels:
        return building_labels[building]

    religion_labels = {
        "buddhist": "Temple bouddhiste",
        "christian": "Lieu de culte chrétien",
        "hindu": "Temple hindou",
        "jewish": "Synagogue",
        "muslim": "Mosquée",
        "shinto": "Sanctuaire shinto",
        "taoist": "Temple taoïste",
    }
    return religion_labels.get(tags.get("religion"), "Lieu de culte")


@st.cache_data(ttl=24 * 60 * 60, show_spinner=False)
def fetch_departments():
    response = requests.get(
        DEPARTMENTS_URL,
        params={"fields": "nom,code", "format": "json"},
        timeout=(5, 10),
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("La liste des départements reçue est invalide.")

    departments = [
        (item["nom"], item["code"])
        for item in payload
        if isinstance(item, dict)
        and isinstance(item.get("nom"), str)
        and isinstance(item.get("code"), str)
    ]
    if not departments:
        raise ValueError("Aucun département n'a été reçu.")
    return sorted(departments, key=lambda department: department[0].casefold())


@st.cache_data(ttl=6 * 60 * 60, show_spinner=False)
def fetch_religious_sites(department_code):
    response = requests.post(
        OVERPASS_URL,
        data={"data": build_overpass_query(department_code)},
        timeout=(10, 75),
        headers={"User-Agent": "AtlasLieuxSacres/1.0 (Streamlit)"},
    )
    response.raise_for_status()
    payload = response.json()
    elements = payload.get("elements") if isinstance(payload, dict) else None
    if not isinstance(elements, list):
        raise ValueError("La réponse OpenStreetMap ne contient pas de liste de lieux.")

    sites = []
    seen = set()
    for element in elements:
        if not isinstance(element, dict):
            continue
        site_id = (element.get("type"), element.get("id"))
        if site_id in seen:
            continue
        seen.add(site_id)

        tags = element.get("tags", {})
        if not isinstance(tags, dict):
            tags = {}
        center = element.get("center", {})
        if not isinstance(center, dict):
            center = {}
        latitude = element.get("lat", center.get("lat"))
        longitude = element.get("lon", center.get("lon"))
        if not isinstance(latitude, (int, float)) or not isinstance(
            longitude, (int, float)
        ):
            continue

        name = tags.get("name") or tags.get("name:fr") or "Lieu sans nom"
        sites.append(
            {
                "Nom": name,
                "Type": classify_site(tags),
                "Religion": tags.get("religion", ""),
                "Commune": tags.get("addr:city", ""),
                "Latitude": latitude,
                "Longitude": longitude,
                "OpenStreetMap": (
                    f"https://www.openstreetmap.org/{site_id[0]}/{site_id[1]}"
                    if site_id[0] in {"node", "way", "relation"}
                    and isinstance(site_id[1], int)
                    else ""
                ),
            }
        )
    return pd.DataFrame(sites)


st.markdown(
    """
<style>
    :root {
        --navy: #102a43;
        --blue: #2684c7;
        --sky: #e7f4ff;
    }
    .stApp {
        background: linear-gradient(180deg, #f3f9ff 0%, #ffffff 42%);
    }
    h1, h2, h3 { color: #102a43; }
    .hero {
        padding: 1.4rem 1.7rem;
        margin: 0.3rem 0 1.3rem;
        border: 1px solid #d5e9f8;
        border-radius: 20px;
        background: linear-gradient(115deg, #102a43, #176b9b);
        color: white;
        box-shadow: 0 12px 30px rgba(16, 42, 67, 0.13);
    }
    .hero h1 { color: white; margin: 0 0 .35rem; }
    .hero p { color: #e5f4ff; margin: 0; font-size: 1.05rem; }
    div[data-testid="stForm"] {
        padding: 1rem 1.1rem;
        border: 1px solid #d5e9f8;
        border-radius: 16px;
        background: white;
    }
    div[data-testid="stForm"] button {
        min-height: 2.8rem;
        border: 0;
        border-radius: 10px;
        background: #176b9b;
        color: white;
        font-weight: 700;
    }
    div[data-testid="stForm"] button:hover { background: #102a43; color: white; }
    div[data-testid="stMetric"] {
        padding: .8rem 1rem;
        border: 1px solid #d5e9f8;
        border-radius: 14px;
        background: white;
    }
</style>
""",
    unsafe_allow_html=True,
)

st.markdown(
    """
<section class="hero">
    <h1>🕊️ Atlas des lieux sacrés</h1>
    <p>Explorez les édifices et lieux de culte répertoriés, département par département.</p>
</section>
""",
    unsafe_allow_html=True,
)

st.write(
    "Cathédrales, églises, chapelles, abbayes, lieux de culte et sites naturels "
    "explicitement signalés comme sacrés sur OpenStreetMap."
)

try:
    departments = fetch_departments()
except (requests.exceptions.RequestException, ValueError):
    departments = []

with st.form("department-search"):
    if departments:
        department_name, department_code = st.selectbox(
            "Département à explorer",
            departments,
            index=next(
                (
                    index
                    for index, (_, code) in enumerate(departments)
                    if code == "75"
                ),
                0,
            ),
            format_func=lambda department: (
                f"{department[0]} ({department[1]})"
            ),
        )
    else:
        st.info(
            "La liste des départements est momentanément indisponible. "
            "Vous pouvez saisir directement un code."
        )
        department_code = st.text_input(
            "Code du département",
            placeholder="Ex. 75, 2A, 971",
        ).strip().upper()
        department_name = ""
    submitted = st.form_submit_button(
        "🔎 Explorer le département",
        use_container_width=True,
    )

if submitted:
    if not DEPARTMENT_CODE_PATTERN.fullmatch(department_code):
        st.error("Code invalide. Saisissez un code comme 75, 2A ou 971.")
    else:
        try:
            with st.spinner(
                f"Recherche des lieux répertoriés dans le département "
                f"{department_name or department_code}…"
            ):
                st.session_state["sites"] = fetch_religious_sites(department_code)
                st.session_state["sites_department"] = (
                    department_name,
                    department_code,
                )
        except requests.exceptions.Timeout:
            st.error(
                "Le service OpenStreetMap met trop de temps à répondre pour ce "
                "département. Réessayez dans quelques instants; les résultats "
                "déjà affichés sont conservés."
            )
        except requests.exceptions.RequestException as exc:
            status_code = (
                f" (HTTP {exc.response.status_code})"
                if exc.response is not None
                else ""
            )
            st.error(
                "Le service OpenStreetMap est momentanément indisponible"
                f"{status_code}. Réessayez dans quelques instants; les résultats "
                "déjà affichés sont conservés."
            )
        except ValueError as exc:
            st.error(f"Réponse invalide du service OpenStreetMap : {exc}")

sites = st.session_state.get("sites")
sites_department = st.session_state.get("sites_department")
if isinstance(sites, pd.DataFrame) and sites_department:
    department_name, department_code = sites_department
    department_label = (
        f"{department_name} ({department_code})"
        if department_name
        else f"Département {department_code}"
    )
    st.subheader(department_label)
    metric, detail = st.columns([1, 3])
    with metric:
        st.metric("Lieux trouvés", f"{len(sites):,}".replace(",", " "))
    with detail:
        if sites.empty:
            st.info(
                "Aucun lieu correspondant n'a été trouvé dans les données "
                "OpenStreetMap pour ce département."
            )
        else:
            st.caption(
                "Les résultats proviennent de la cartographie collaborative "
                "OpenStreetMap; leur couverture varie selon les territoires."
            )

    if not sites.empty:
        counts = sites["Type"].value_counts()
        st.caption(" · ".join(f"{kind} : {count}" for kind, count in counts.items()))

        map_center = [sites["Latitude"].mean(), sites["Longitude"].mean()]
        site_map = folium.Map(
            location=map_center,
            zoom_start=7,
            tiles="OpenStreetMap",
            control_scale=True,
        )
        markers = MarkerCluster(name="Lieux sacrés").add_to(site_map)
        for site in sites.to_dict("records"):
            name = html.escape(str(site["Nom"]))
            kind = html.escape(str(site["Type"]))
            commune = html.escape(str(site["Commune"]))
            osm_link = html.escape(str(site["OpenStreetMap"]), quote=True)
            location = f"<br>{commune}" if commune else ""
            link = (
                f'<br><a href="{osm_link}" target="_blank" rel="noopener">'
                "Voir sur OpenStreetMap</a>"
                if osm_link
                else ""
            )
            popup = folium.Popup(
                f"<strong>{name}</strong><br>{kind}{location}{link}",
                max_width=260,
            )
            folium.Marker(
                [site["Latitude"], site["Longitude"]],
                tooltip=html.escape(f"{site['Nom']} · {site['Type']}"),
                popup=popup,
                icon=folium.Icon(color="blue", icon="plus-sign", prefix="glyphicon"),
            ).add_to(markers)
        folium.LayerControl(collapsed=True).add_to(site_map)
        st_folium(site_map, width=1200, height=650, key="religious-sites-map")

        csv = sites.to_csv(index=False).encode("utf-8-sig")
        st.download_button(
            "📥 Télécharger les résultats (CSV)",
            data=csv,
            file_name="lieux_sacres.csv",
            mime="text/csv",
        )

st.divider()
st.caption(
    "Source : OpenStreetMap contributors · Données sous licence ODbL. "
    "Les grottes et sites naturels ne sont inclus que lorsqu’ils sont explicitement "
    "étiquetés comme religieux ou sacrés dans OpenStreetMap."
)
