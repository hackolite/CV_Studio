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

Agent « Système 1 » piloté par **[Laya](https://github.com/NandhaKishorM/laya)**
(Convai Innovations, Apache 2.0), un **modèle de décision local**. Laya n'est
pas un LLM : c'est un encodeur (ModernBERT / mmBERT) surmonté d'une tête de
décision, non autorégressif. Il ne génère ni texte ni JSON ; il répond en une
seule passe (~35 ms GPU, 200–450 ms CPU) à des **questions typées** posées sur
un **état**, avec des probabilités. Aucun fournisseur cloud, aucune clé API,
aucune règle ni seuil codé en dur.

### Installation

```bash
pip install laya          # tire torch, transformers, safetensors, huggingface_hub
export USE_TF=0           # évite un blocage connu quand TensorFlow est installé
```

Le nœud positionne lui-même `USE_TF=0` avant l'import. Si le paquet est absent,
le Status affiche `laya not installed — pip install laya` et rien ne plante.
Les poids (`convaiinnovations/laya`) sont téléchargés depuis Hugging Face au
premier **Load**, puis mis en cache (disque par `huggingface_hub`, mémoire au
niveau du module : **Reload** ne recharge pas un checkpoint déjà résident).

### Contrôles

| Contrôle        | Rôle                                                                 |
|-----------------|----------------------------------------------------------------------|
| Policy          | `laya` (seule policy pour l'instant)                                  |
| Checkpoint      | `laya` (anglais), `laya-typed-decisions`, `laya-multilingual`         |
| Load / Reload / Unload | Charge le modèle dans un thread ; agent inactif tant que rien n'est chargé |
| Threshold       | Seuil de décision 0–1 (défaut 0.5) : un rôle est notifié si P(true) ≥ seuil |
| Cooldown (s)    | Intervalle minimum entre deux inférences (≥ 1 s)                      |
| - / + Input     | Ajoute ou retire une entrée JSON (nœuds Demo ou autres capteurs)      |
| Actions         | Rôles des nœuds Ntfy branchés en sortie, découverts automatiquement   |
| Status          | Chargement, erreurs, latence de la dernière inférence                 |
| JsonInput / Decision | Entrées agrégées ; probabilités par rôle et priorité choisie     |

Les trois checkpoints sont des alias du SDK (`laya.load('laya-typed-decisions')`
résout lui-même le sous-dossier `typed-decisions` du dépôt HF). L'état
« chargé » est persisté dans les settings : au rechargement du projet le nœud
relance un Load automatiquement.

### Fonctionnement : State → Questions → Probabilités → Seuil

1. **State** — le JSON brut des nœuds Input branchés, complété par variable
   avec la valeur précédente (dernière inférence) et la variation
   (`previous`, `change`, `trend`), car un encodeur lit mal un nombre isolé.
   Les entrées sont validées en amont (champs présents, valeurs numériques) :
   Laya ne signale pas les entrées illisibles.
2. **Questions** — générées dynamiquement à partir des nœuds d'action
   branchés, sans rien de spécifique à un domaine :
   - une question `noul` par rôle Ntfy (champ **Role**, ou `tool_name` si vide)
     — *Should <role> be notified given these readings?* ;
   - une question `choice` pour la priorité ntfy (`low` / `default` / `high` /
     `urgent`, chacune décrite) ;
   - une question `score` de gravité globale (grille ordinale à 4 niveaux).
3. **Inférence** — à chaque Cooldown, dans un thread, et seulement si les
   valeurs ont changé depuis la dernière inférence :
   `result = agent.predict(state, questions)`, puis lecture de
   `result["answers"][id]["noul" | "choice" | "score"]`, des `probabilities`
   et de la `confidence`.
4. **Décision** — un rôle est retenu si `P(true) ≥ Threshold`. La priorité est
   l'argmax du `choice`. Le message est un texte court construit à partir des
   variables et des probabilités (aucune génération). Si aucun rôle ne passe
   le seuil, `actions` est vide et `BOOL` vaut `false` : rien n'est envoyé.

Exemple de sortie (Super JSON, inchangé pour le nœud Ntfy) :

```json
{"agent": {"type": "SystemOneAgent", "policy": "laya", "checkpoint": "laya"},
 "decision": {"notify": true, "priority": "high",
              "priority_probabilities": {"low": 0.05, "default": 0.2, "high": 0.6, "urgent": 0.15},
              "severity": 2.1, "severity_probabilities": {"0": 0.05, "1": 0.15, "2": 0.45, "3": 0.35},
              "threshold": 0.5,
              "roles": {"mairie": 0.31, "pompiers": 0.82},
              "confidence": {"mairie": 0.62, "pompiers": 0.9}},
 "actions": {"pompiers": {"enabled": true, "type": "high", "title": "HIGH · pompiers",
                          "message": "temp1_celsius=17 | P=0.82 | severity 2.1/3",
                          "probability": 0.82}},
 "BOOL": true}
```

### Limites

- Laya **n'est pas un moteur zero-shot** : il a été entraîné sur des familles
  de décisions données ; sur des capteurs et des rôles qu'il n'a jamais vus,
  ses probabilités peuvent être arbitraires.
- La **calibration est imparfaite** : `P = 0.7` ne signifie pas « 70 % de
  chances ». Testez sur vos propres données (Demo permet de balayer les
  valeurs) et **réglez le Threshold** en conséquence ; `laya-multilingual`
  ou `laya-typed-decisions` peuvent se comporter différemment.
- Les questions sont formulées en anglais (checkpoint par défaut anglais).
- Ceci est une démonstration : **ne reliez pas cette chaîne à de vrais
  services d'urgence** (pompiers, police, SAMU…). Utilisez des topics ntfy
  privés et des destinataires consentants.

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
