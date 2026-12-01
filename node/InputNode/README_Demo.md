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

`laya` figure aussi dans `requirements.txt`. Le nœud positionne lui-même
`USE_TF=0` avant l'import.

- **Depuis les sources** : si `laya` manque, le bouton Load lance lui-même
  `python -m pip install laya` avec l'interpréteur qui exécute CV_Studio
  (progression dans le Status), puis charge le modèle. En cas d'échec de pip,
  le Status affiche la dernière ligne d'erreur (`pip install laya failed: …`).
- **Exécutable (`CV_Studio.exe`)** : pip n'est pas possible dans un build
  figé. `laya` et la pile Hugging Face (`transformers`, `safetensors`,
  `huggingface_hub`, `tokenizers`, `vegaml`) sont désormais embarqués par
  `CV_Studio.spec` / `build_exe.py` ; un exe construit avant ce changement
  affiche `laya is not bundled in this CV_Studio executable — rebuild it …`.
  Il faut reconstruire l'exe (`pip install -r requirements.txt` puis
  `python build_exe.py`). Rien ne plante.
- **`operator torchvision::nms does not exist`** : torch et torchvision ne
  proviennent pas de la même release (ou les ops C++ de torchvision ne se
  chargent pas dans l'exe). Laya n'a pas besoin de torchvision : le nœud le
  détecte au Load, le masque et continue (message dans le Status). Pour
  corriger à la racine : `pip install --upgrade torch torchvision` dans le même
  environnement, puis reconstruire l'exe ; le workflow `build-exe.yml` vérifie
  désormais ce couple avant de construire.
Les poids (`convaiinnovations/laya`) sont téléchargés depuis Hugging Face au
premier **Load**, puis mis en cache (disque par `huggingface_hub`, mémoire au
niveau du module : **Reload** ne recharge pas un checkpoint déjà résident).

### Contrôles

| Contrôle        | Rôle                                                                 |
|-----------------|----------------------------------------------------------------------|
| Policy          | `laya` (seule policy pour l'instant)                                  |
| Checkpoint      | `laya` (anglais), `laya-typed-decisions`, `laya-multilingual`         |
| Load / Reload / Unload | Charge le modèle dans un thread ; agent inactif tant que rien n'est chargé |
| Method          | Design des questions : `A: noul + choice` (défaut), `B: noul per role`, `C: choice only` |
| Threshold       | Seuil 0–1 (défaut 0.5) sur P(agir) : en dessous, rien n'est envoyé   |
| Min role confidence | 0–1 (défaut 0.0) : rien n'est envoyé si le rôle le plus probable est sous cette valeur |
| Second role threshold | 0–1 (défaut 1.0 = désactivé) : le deuxième rôle est aussi notifié si sa probabilité atteint cette valeur |
| Cooldown (s)    | Intervalle minimum entre deux inférences (≥ 1 s)                      |
| - / + Input     | Ajoute ou retire une entrée JSON (nœuds Demo ou autres capteurs)      |
| Status          | Chargement, erreurs, latence de la dernière inférence                 |
| JsonInput / Decision | Entrées agrégées ; `act 0.85 \| pompiers 0.70, police 0.20, mairie 0.10 -> pompiers` |

Les trois checkpoints sont des alias du SDK (`laya.load('laya-typed-decisions')`
résout lui-même le sous-dossier `typed-decisions` du dépôt HF). L'état
« chargé » est persisté dans les settings : au rechargement du projet le nœud
relance un Load automatiquement.

### Les trois méthodes (combobox Method)

| Méthode | Questions posées | Destinataires |
|---------|------------------|---------------|
| **A. noul + choice** | un `noul` global (agir ?) + un `choice` de rôle (qui ?), posé si ≥ 2 rôles | un seul (deux avec *Second role threshold*) |
| **B. noul per role** | un `noul` par nœud Ntfy branché : *should "pompiers" be notified?* | plusieurs : chaque rôle dont P(true) ≥ Threshold |
| **C. choice only** | un `choice` avec les rôles **plus une option `nothing`** ; act = 1 − P(nothing) | un seul (deux avec *Second role threshold*) |

Changer de méthode ne modifie rien d'autre (State, Load, Cooldown, Ntfy) et
relance une inférence au prochain tick. *Min role confidence* et *Second
role threshold* ne s'appliquent qu'aux méthodes à `choice` (A, C). La
méthode est persistée dans les settings ; `decision.method` la rappelle.

### Fonctionnement (méthode A) : State → noul (agir ?) → choice (qui ?) → Ntfy

1. **State** — le JSON brut des nœuds Input branchés, complété par variable
   avec la valeur précédente (dernière inférence) et la variation
   (`previous`, `change`, `trend`), car un encodeur lit mal un nombre isolé.
   Les entrées sont validées en amont (champs présents, valeurs numériques) :
   Laya ne signale pas les entrées illisibles.
2. **Questions** — générées dynamiquement, sans rien de spécifique à un
   domaine (aucun seuil, aucun nom de variable codé en dur) :
   - **noul = agir ou non.** Une seule question globale — *Does this sensor
     data describe a situation that requires notifying someone?* — qui
     renvoie P(true) ;
   - **choice = qui prévenir.** Une seule question dont les options sont les
     rôles des nœuds Ntfy branchés (champ **Role**, ou `tool_name` si vide),
     chacune décrite à partir du nom du rôle. Posée seulement s'il y a au
     moins deux rôles distincts ; avec un seul rôle il est le destinataire ;
     sans aucun rôle, rien n'est envoyé et le Status affiche
     `no action node connected`.
3. **Inférence** — à chaque Cooldown, dans un thread, et seulement si les
   valeurs ont changé depuis la dernière inférence :
   `result = agent.predict(state, questions)`, puis lecture de
   `answers["act"]["noul"]` et `answers["role"]["probabilities"]`.
4. **Décision** — si `P(agir) ≥ Threshold`, le rôle le plus probable est
   notifié, à condition que sa probabilité atteigne **Min role confidence** ;
   le deuxième rôle l'est aussi si sa probabilité atteint **Second role
   threshold**. Sinon `actions` est vide et `BOOL` vaut `false`.
5. **Priorité** — elle n'est **pas devinée** : l'agent n'émet pas de `type`,
   le nœud Ntfy applique le **Type** configuré dans ses propres contrôles.
   Le message reste un texte court construit à partir des variables et des
   probabilités (aucune génération).

Exemple de sortie (Super JSON, inchangé pour le nœud Ntfy) :

```json
{"agent": {"type": "SystemOneAgent", "policy": "laya", "checkpoint": "laya"},
 "decision": {"act": 0.85, "threshold": 0.5,
              "roles": {"pompiers": 0.7, "police": 0.2, "mairie": 0.1},
              "notified": ["pompiers"],
              "min_role_confidence": 0.0, "second_role_threshold": 1.0,
              "confidence": {"act": 0.85, "role": 0.7}},
 "actions": {"pompiers": {"enabled": true, "title": "pompiers",
                          "message": "temp1_celsius=17 | act P=0.85 | role P=0.70",
                          "probability": 0.7}},
 "BOOL": true}
```

### Limites

- **Un seul destinataire principal (A, C)** : un `choice` répartit une
  probabilité totale de 1 entre les rôles, il ne désigne qu'un gagnant. Un
  cas « pompiers **et** police » n'est possible qu'avec le slider **Second
  role threshold** (ex. 0.3) ou avec la méthode **B** (un noul par rôle),
  qui en contrepartie ne compare pas les rôles entre eux.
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
vide) et n'envoie une notification que lorsque son contenu change. La
priorité envoyée est le **Type** du nœud (SystemOneAgent n'en impose pas ;
un `type` présent dans l'action, venant d'un autre agent, serait appliqué).
Il accepte aussi un JSON `{"BOOL": true}` d'un nœud trigger (envoi sur front
montant avec le type et le titre du nœud). Quand le nœud est activé, sa barre
de titre **clignote en blanc** (au moins 3 s, comme les nœuds trigger).
