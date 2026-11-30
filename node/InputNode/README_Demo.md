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

Agent « Système 1 » piloté par un **LLM local** (`laya`) : aucun fournisseur
cloud, aucune clé API, aucune règle ni seuil codé en dur. La combobox
**Policy** sélectionne la persona ; `laya` est la première disponible. Le
bouton **Load laya** charge réellement le modèle (dans un thread) ; tant qu'il
n'est pas chargé l'agent reste inactif, **Unload** le stoppe.

| Backend                          | Champ *Model*                                     | Load |
|----------------------------------|---------------------------------------------------|------|
| `local (transformers)` (défaut)  | dossier du modèle ou identifiant déjà présent sur disque (cache HF) | charge `AutoModelForCausalLM` + tokenizer (`local_files_only`), GPU si dispo |
| `server (Ollama / llama.cpp)`    | nom du modèle servi (ex. `laya`)                  | vérifie que *Server URL* (`http://localhost:11434/v1` par défaut, API compatible OpenAI) répond |

**Cooldown** fixe le délai minimum entre deux inférences (1 s minimum). Les
boutons **+ Add Input / - Remove Input** ajoutent ou retirent des entrées
JSON ; *JsonInput* et *Decision* affichent l'entrée agrégée et la réponse du
modèle. Le modèle chargé est mis en cache au niveau du module : un Reload ou
un second agent réutilise les mêmes poids.

### Comment `laya` devine

À chaque appel, le modèle reçoit uniquement :

- `sensor_data` : les JSON d'entrée bruts (`{"input_0": {"temp1_celsius": 70.0, ...}}`) ;
- `available_actions` : les nœuds d'action branchés sur la sortie, avec leur
  **clé** (le *Role* du nœud Ntfy s'il est renseigné, sinon le `tool_name`),
  leur description et leurs paramètres ;
- le schéma de réponse attendu.

La persona lui demande de **deviner**, à partir du nom et de la valeur de
chaque variable, ce qu'elle mesure (température, décibels, particules, lux,
CO/CO₂, indice de qualité de l'air, fréquentation…), si la situation est
normale, préoccupante ou dangereuse, et quel service prévenir — ou de ne
**rien** envoyer, ce qui est le cas attendu la plupart du temps. Le modèle ne
peut adresser que les clés d'action disponibles ; s'il n'y en a aucune, il
utilise le rôle qu'il aurait prévenu (pompiers, police, samu, mairie,
gestionnaire, prefecture). Le type de notification (`low`, `default`,
`high`, `urgent`) traduit l'urgence de réaction.

Exemples de ce qu'on attend de `laya` (ce sont des inférences du modèle, pas
des règles) :

| Capteurs (nœuds Demo)             | Nœuds Ntfy branchés (Role)            | Inférence attendue |
|-----------------------------------|---------------------------------------|--------------------|
| `temp1_celsius` = 12 → 17         | `pompiers`                            | rien : température ordinaire |
| `temp1_celsius` = 70              | `pompiers`                            | `urgent` pompiers : départ de feu probable |
| `noise_db` = 92 en soirée         | `police`, `mairie`                    | `default` police (tapage), éventuellement mairie |
| `noise_db` = 125                  | `police`, `pompiers`                  | `urgent` : détonation / explosion |
| `pm10` = 85, `aqi` = 160          | `prefecture`, `mairie`                | `high` préfecture (épisode de pollution), `default` mairie |
| `lux` = 2 sur une rue éclairée    | `mairie`                              | `low`/`default` mairie : éclairage public en panne |
| `lux` = 50 → 400 la nuit          | `police`                              | `high` police : lumière suspecte |
| `co_ppm` = 250                    | `pompiers`, `samu`, Text2Speech       | `urgent` pompiers + SAMU, annonce vocale « évacuer » |
| `co2_ppm` = 1800 dans un magasin  | `gestionnaire`                        | `low` gestionnaire : aérer |
| `footfall` = 0 en plein samedi    | `gestionnaire`                        | `default` gestionnaire : capteur ou magasin fermé ? |

Sortie (Super JSON) consommée par les nœuds d'action :

```json
{"agent": {"type": "SystemOneAgent", "policy": "laya"},
 "decision": {"assessment": "70 °C en intérieur : départ de feu probable",
              "rationale": "température incompatible avec un usage normal",
              "notify": true},
 "actions": {"pompiers": {"enabled": true, "type": "urgent", "title": "Départ de feu",
                          "message": "temp1_celsius = 70 °C, intervention immédiate"}},
 "BOOL": true}
```

`actions` est vide et `BOOL` vaut `false` quand `laya` décide de ne rien
envoyer. Les actions `enabled: false` ou mal formées sont ignorées, un `type`
inconnu devient `default`.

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
