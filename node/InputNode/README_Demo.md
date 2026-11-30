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

La politique `laya` garde une ligne de base glissante par variable numérique
et compare l'écart relatif `|v - base| / max(|base|, 1)` à la **Sensitivity** :

| Écart relatif (s = sensibilité) | Notification |
|---------------------------------|--------------|
| `< s`                           | aucune       |
| `< 2.5 s`                       | `low`        |
| `< 5 s`                         | `default`    |
| `< 10 s`                        | `high`       |
| au-delà                         | `urgent`     |

Avec la sensibilité par défaut (10 %), passer de 12 à 13 °C n'envoie rien,
passer de 12 à 17 °C envoie une notification `default`. Le **Cooldown** évite
d'envoyer deux notifications de même sévérité trop rapprochées ; une sévérité
supérieure passe outre. La ligne de base s'adapte : une valeur stable redevient
« normale » et ne déclenche plus rien.

Sortie (Super JSON) consommée par le nœud Ntfy :

```json
{"agent": {"type": "SystemOneAgent", "policy": "laya"},
 "decision": {"notify": true, "selected": "temp1_celsius", "type": "default", "...": "..."},
 "actions": {"Ntfy": {"enabled": true, "type": "default", "title": "temp1_celsius",
                      "message": "temp1_celsius rose to 17.0 (+42% vs 12.0)"}}}
```

`actions` est vide quand l'agent décide de ne rien envoyer.

## Action › Ntfy

Envoie une notification push via [ntfy](https://ntfy.sh) (application Android /
iOS « ntfy » abonnée au topic).

| Contrôle | Rôle                                                              |
|----------|-------------------------------------------------------------------|
| Type     | Priorité ntfy par défaut : `min`, `low`, `default`, `high`, `urgent` |
| URL      | Adresse du topic, ex. `https://ntfy.sh/mon_topic`                 |
| Title    | Titre par défaut de la notification                               |

Le nœud lit `actions.Ntfy` du Super JSON (le `type` choisi par l'agent prime
sur celui du nœud) et n'envoie une notification que lorsque son contenu change.
Il accepte aussi un JSON `{"BOOL": true}` d'un nœud trigger (envoi sur front
montant avec le type et le titre du nœud).
