
# Qualité de service dans l'IoT

### Priorisation du trafic, prédiction des congestions par IA et résilience du réseau

**Projet académique — Polytech Dijon**

- Formation : 5e année, Sécurité et Qualité des Réseaux (SQR)
- Module : Niveau de service dans les réseaux
- Année universitaire : 2026–2027
- Réalisé par : Meriem BAHRINI et Stephanie FARES-EID
- Encadrant : M. Nader MBAREK

---

## Présentation du projet

Ce projet étudie la qualité de service (QoS) dans un bâtiment connecté, où plusieurs équipements IoT partagent une bande passante limitée.

L'objectif est de protéger les communications critiques, d'anticiper les congestions à l'aide de l'intelligence artificielle et d'étudier l'adaptation dynamique du trafic.

Les expérimentations ont été réalisées sous Mininet.

## Architecture réseau

Le bâtiment simulé comprend :

- Une alarme connectée
- Un système de contrôle d'accès
- Un capteur IoT
- Deux caméras de surveillance
- Un poste de sauvegarde
- Un serveur et un hôte de supervision

Deux commutateurs sont reliés par un lien limité à **10 Mbit/s**, avec un délai configuré de 5 ms.

Les services utilisent MQTT, UDP et TCP.

## 1. Qualité de service statique

Une politique de QoS basée sur HTB (Hierarchical Token Bucket) a été mise en place pour différencier les flux.

| Classe | Débit garanti | Priorité |
|---|---:|---|
| CRITIQUE | 0,8 Mbit/s | 0 |
| STREAMING | 5 Mbit/s | 1 |
| DATA | 4 Mbit/s | 2 |
| DEFAULT | 0,2 Mbit/s | 3 |

Les classes peuvent emprunter la bande passante disponible selon la configuration HTB.

Dans un essai comparatif sous congestion, les pertes ICMP sont passées de 35 % sans QoS à 0 % avec QoS statique.

## 2. Prédiction des congestions par IA

Un modèle Random Forest a été entraîné à partir de mesures collectées sur le réseau.

- 1 603 observations issues de 19 expériences
- Horizon de prédiction : 5 secondes
- Validation croisée regroupée par expérience
- Comparaison avec des règles simples
- Évaluation en mode SHADOW

Le modèle a anticipé deux épisodes de congestion avec 4,22 s et 4,05 s d'avance lors de l'essai R26.

Cependant, les fausses alertes observées montrent que sa fiabilité doit encore être améliorée.

En mode SHADOW, les prédictions sont enregistrées sans modification automatique des débits.

## 3. Résilience et adaptation dynamique

Une approche réactive a également été expérimentée pour :

1. Surveiller les pertes et les files d'attente.
2. Détecter les situations de congestion.
3. Réduire temporairement les débits vidéo.
4. Rétablir progressivement les débits.
5. Annuler une augmentation lorsque la congestion réapparaît.

Cette approche permet d'étudier un compromis entre la protection des services critiques et la qualité des flux vidéo.

## Technologies utilisées

- Linux / Ubuntu
- Python 3
- Mininet et Open vSwitch
- Traffic Control (`tc`) et HTB
- iperf3
- MQTT / Eclipse Mosquitto
- scikit-learn / Random Forest
- Pandas et outils d'analyse des résultats

## Organisation du dépôt

```text
QoS-IOT/
├── iot/          # Applications des objets connectés
├── mininet/      # Topologie et scénarios réseau
├── qos/          # Configuration de la QoS
├── ml/           # Collecte, entraînement et prédiction IA
└── README.md
```

Le contrôleur de résilience et les données nécessaires à la reproduction complète de tous les résultats doivent être ajoutés séparément s'ils ne figurent pas encore dans le dépôt.

## Installation

Le projet nécessite un environnement Linux disposant de Mininet, Python 3, Open vSwitch, iperf3 et Mosquitto.

Cloner le dépôt :

```bash
git clone https://github.com/meriembahrini/QoS-IOT.git
cd QoS-IOT
```

Les dépendances Python et les commandes de lancement dépendent du scénario utilisé.

Les journaux d'expérimentation sont conservés localement et ne sont pas tous versionnés sur GitHub.

## Perspectives

- Améliorer la fiabilité des prédictions IA.
- Réduire le nombre de fausses alertes.
- Associer la prédiction au contrôleur de résilience.
- Tester différentes politiques de QoS.
- Développer un jumeau numérique synchronisé avec un réseau physique.

---

**Polytech Dijon — Projet de 5e année SQR — 2026/2027**
