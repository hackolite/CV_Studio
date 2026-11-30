# Demo → SystemOneAgent (laya) → Ntfy

Chaîne de démonstration permettant de tester un agent et des notifications
téléphone sans capteur réel.

## Input › Demo

Simule un capteur et émet un JSON à intervalle régulier.

| Contrôle     | Rôle                                                        |
|--------------|-------------------------------------------------------------|
| Period (s)   | Rythme d'émission du JSON (slider, 0.1 – 60 s)              |
| Randomness   | Amplitude du bruit aléatoire ajouté à la valeur (± slider)  |
| Variable     | Nom de la variable dans le JSON, ex. `temp1_celsius`        |
| Value (-/+)  | Valeur de base, ex. `12` pour 12 °C                         |

Exemple de sortie (Value = 12, Randomness = 2, Period = 1) :

```json
{"temp1_celsius": 12.73, "variable": "temp1_celsius", "value": 12.73,
 "base": 12.0, "timestamp": 1700000000.0}
```

## Agent › SystemOneAgent

Agent réactif (sans LLM). La combobox **Policy** sélectionne la stratégie ;
`laya` est la première disponible. Le bouton **Load laya** charge la politique
(ligne de base remise à zéro) ; tant qu'elle n'est pas chargée l'agent reste
inactif, et un nouvel appui (**Reload**) repart d'une ligne de base vierge. Les boutons **+ Add Input / - Remove
Input** ajoutent ou retirent des entrées JSON.

L'agent est **agnostique** vis-à-vis des actions : il découvre les nœuds
d'action branchés sur sa sortie (`get_tool_template()`), lit leur **rôle**
(champ *Role* du nœud Ntfy : pompiers, police, samu, mairie, gestionnaire,
prefecture…) et n'adresse chaque alerte qu'aux nœuds concernés. Un nœud sans
rôle reçoit l'alerte la plus sévère ; un nœud Text2Speech reçoit le texte ; le
champ global `BOOL` permet de piloter un Buzzer. La ligne *Actions:* du nœud
liste ce qui est branché.

### Règles de la politique `laya`

Le nom de la variable détermine le domaine (regex), la valeur la sévérité et
les destinataires. Première règle vraie de haut en bas.

| Domaine (variable)                         | Valeur            | Type      | Destinataires        | Motif |
|--------------------------------------------|-------------------|-----------|----------------------|-------|
| **Température** `temp*`, `*celsius`        | ≥ 60 °C           | `urgent`  | pompiers             | départ de feu probable |
|                                            | ≥ 45 °C           | `high`    | pompiers, mairie     | chaleur extrême / risque incendie |
|                                            | ≥ 35 °C           | `default` | mairie, samu         | vigilance canicule |
|                                            | ≤ −5 °C           | `high`    | mairie, samu         | grand froid |
|                                            | ≤ 2 °C            | `low`     | mairie               | risque de gel |
| **Décibels** `*_db`, `noise*`, `bruit*`    | ≥ 120 dB          | `urgent`  | pompiers, police     | détonation / explosion |
|                                            | ≥ 100 dB          | `high`    | police               | tapage / nuisance grave |
|                                            | ≥ 85 dB           | `default` | police, mairie       | seuil OMS exposition prolongée |
|                                            | ≥ 70 dB           | `low`     | mairie               | bruit ambiant élevé |
| **Pollution particules** `pm10`, `pm2_5`   | ≥ 250 µg/m³       | `urgent`  | pompiers, prefecture | pic majeur (fumées ?) |
|                                            | ≥ 80 µg/m³        | `high`    | prefecture, mairie   | seuil d'alerte PM10 |
|                                            | ≥ 50 µg/m³        | `default` | mairie               | seuil d'information PM10 |
|                                            | ≥ 15 µg/m³        | `low`     | mairie               | ligne directrice OMS PM2.5 (24 h) |
| **Luminosité** `lux`, `lumin*`             | +300 % soudain    | `high`    | police               | projecteur / intrusion |
|                                            | ≤ 1 lux           | `default` | mairie               | zone plongée dans le noir |
|                                            | ≤ 10 lux          | `low`     | mairie               | éclairage public insuffisant |
| **Monoxyde de carbone** `co`, `co_ppm`     | ≥ 200 ppm         | `urgent`  | pompiers, samu       | évacuer |
|                                            | ≥ 50 ppm          | `high`    | pompiers             | CO élevé |
|                                            | ≥ 35 ppm          | `default` | gestionnaire         | limite NIOSH 1 h |
|                                            | ≥ 9 ppm           | `low`     | gestionnaire         | vérifier la ventilation |
| **CO₂** `co2`                              | ≥ 5000 ppm        | `urgent`  | pompiers, gestionnaire | évacuer |
|                                            | ≥ 2000 ppm        | `high`    | gestionnaire         | ventilation insuffisante |
|                                            | ≥ 1000 ppm        | `low`     | gestionnaire         | aérer |
| **Qualité de l'air** `aqi`, `atmo`         | ≥ 300             | `urgent`  | samu, prefecture     | air dangereux |
|                                            | ≥ 200             | `high`    | prefecture, mairie   | très mauvais |
|                                            | ≥ 150             | `default` | mairie               | mauvais |
|                                            | ≥ 100             | `low`     | mairie               | personnes sensibles |
| **Gaz / fumée** `gas*`, `smoke*`           | ≥ 1000 ppm        | `urgent`  | pompiers             | fuite / fumée |
|                                            | ≥ 300 ppm         | `high`    | pompiers, gestionnaire | gaz anormal |
|                                            | ≥ 100 ppm         | `low`     | gestionnaire         | traces |
| **Autre variable** (inconnue)              | écart vs ligne de base ≥ sensibilité | `low`→`urgent` | tous | voir ci-dessous |

Pour une variable sans règle, `laya` garde une ligne de base glissante et
compare l'écart relatif `|v - base| / max(|base|, 1)` à la **Sensitivity**
(`< s` rien, `< 2.5 s` low, `< 5 s` default, `< 10 s` high, sinon urgent).
Le **Cooldown** évite deux alertes de même sévérité trop rapprochées sur une
même variable ; une sévérité supérieure passe outre. Sources des seuils :
Météo-France (canicule / grand froid), OMS (bruit 85 dB, PM2.5 15 µg/m³),
seuils UE PM10 information 50 / alerte 80, NIOSH (CO), ASHRAE (CO₂).

### Exemples de montage

| Capteurs (nœuds Demo)                      | Nœuds Ntfy (Role → URL)                                        | Résultat |
|--------------------------------------------|----------------------------------------------------------------|----------|
| `temp1_celsius` = 12 → 70                  | `pompiers` → `https://ntfy.sh/caserne_12`                      | 12/17 °C : rien ; 70 °C : `urgent` aux pompiers |
| `noise_db` = 92                            | `police` → `https://ntfy.sh/commissariat`, `mairie` → …        | `default` police + mairie (tapage > 85 dB) |
| `pm10` = 85, `aqi` = 160                   | `prefecture`, `mairie`                                          | `high` préfecture + mairie (PM10), `default` mairie (AQI) |
| `lux` = 50 → 400 la nuit                   | `police`                                                        | `high` police (variation brutale) |
| `co_ppm` = 250                             | `pompiers`, `samu`, Text2Speech                                 | `urgent` pompiers + SAMU, annonce vocale « évacuer » |
| n'importe quoi                              | Ntfy sans rôle                                                  | reçoit l'alerte la plus sévère |

Sortie (Super JSON) consommée par les nœuds d'action :

```json
{"agent": {"type": "SystemOneAgent", "policy": "laya"},
 "decision": {"notify": true, "selected": "temp1_celsius", "type": "urgent",
              "roles": ["pompiers"], "observations": ["..."]},
 "alerts": [{"variable": "temp1_celsius", "value": 70.0, "domain": "temperature",
             "type": "urgent", "roles": ["pompiers"], "reason": "départ de feu probable",
             "message": "temp1_celsius = 70.0 °C — départ de feu probable"}],
 "actions": {"pompiers": {"enabled": true, "type": "urgent", "title": "URGENT · temp1_celsius",
                          "message": "temp1_celsius = 70.0 °C — départ de feu probable",
                          "text": "...", "roles": ["pompiers"]},
             "Ntfy": {"...": "même alerte pour un nœud sans rôle"}},
 "BOOL": true}
```

`actions` est vide et `BOOL` vaut `false` quand l'agent décide de ne rien envoyer.

## Action › Ntfy

Envoie une notification push via [ntfy](https://ntfy.sh) (application Android /
iOS « ntfy » abonnée au topic).

| Contrôle | Rôle                                                              |
|----------|-------------------------------------------------------------------|
| Role     | Destinataire servi par ce nœud (`pompiers`, `police`, `samu`, `mairie`, `gestionnaire`, `prefecture`, ou vide = tout) |
| Type     | Priorité ntfy par défaut : `min`, `low`, `default`, `high`, `urgent` |
| URL      | Adresse du topic, ex. `https://ntfy.sh/mon_topic`                 |
| Title    | Titre par défaut de la notification                               |

Le nœud lit `actions.<role>` du Super JSON (`actions.Ntfy` si le rôle est
vide ; le `type` choisi par l'agent prime sur celui du nœud) et n'envoie une notification que lorsque son contenu change.
Il accepte aussi un JSON `{"BOOL": true}` d'un nœud trigger (envoi sur front
montant avec le type et le titre du nœud).
