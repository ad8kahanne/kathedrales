# Atlas des lieux sacrés

Application Streamlit de recherche des lieux répertoriés dans OpenStreetMap.
Choisissez un département, une commune et une ou plusieurs des six familles
(édifices chrétiens, autres traditions, patrimoine dévotionnel, lieux funéraires,
sites archéologiques et sites naturels sacrés).

## Lancer l'application

```bash
cd python
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cd ..
streamlit run python/app.py
```

## Fonctionnement des recherches

L'application récupère l'extrait OSM `.pbf` du département depuis l'index
OpenStreetMap France. Elle repère les communes limitrophes à partir des
frontières administratives OSM, récupère leurs contours officiels, puis garde
uniquement les lieux situés dans la commune choisie et ses voisines. Les
catégories sont filtrées localement; aucune requête de recherche n'est envoyée à
Overpass.

Les extraits et les contours sont mis en cache pendant 24 heures. Le premier
téléchargement doit néanmoins récupérer l'extrait du département entier; les
recherches ultérieures dans ce département réutilisent les données en cache.
L'interface indique la progression du téléchargement et des étapes d'analyse.

Les téléchargements sont limités à 150 Mio et ont un délai de lecture maximal de
90 secondes. Si le département n'a pas d'extrait publié ou si le téléchargement
échoue, l'application affiche un message explicite sans interrompre Streamlit.
La disponibilité varie selon les départements; certains territoires
d'outre-mer peuvent ne pas être couverts par les extraits publiés.

La liste des départements est fournie par `geo.api.gouv.fr`. Les données
OpenStreetMap sont collaboratives et leur couverture varie selon les territoires.
