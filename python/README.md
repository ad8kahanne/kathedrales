# Atlas des lieux sacrés

Application Streamlit de recherche par département des lieux de culte répertoriés
publiquement dans OpenStreetMap : cathédrales, églises, chapelles, abbayes, autres
lieux de culte et sites naturels uniquement s'ils sont explicitement marqués comme
religieux ou sacrés.

## Lancer l'application

```bash
cd python
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

La liste des départements est mise en cache pendant 24 heures et les résultats
pendant six heures. L'application utilise l'API geo.api.gouv.fr pour la liste des
départements et l'API Overpass d'OpenStreetMap pour les lieux. Si la liste des
départements est indisponible, vous pouvez saisir le code manuellement. La
disponibilité et la couverture dépendent de ces services et des données
contributives de chaque département.
