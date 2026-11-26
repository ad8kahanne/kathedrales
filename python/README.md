# Atlas des lieux sacrés

Application Streamlit de recherche régionale des lieux de culte répertoriés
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

Les résultats sont mis en cache pendant six heures. L'application utilise
l'API Overpass d'OpenStreetMap; la disponibilité et la couverture dépendent
de ce service et des données contributives de chaque région.
