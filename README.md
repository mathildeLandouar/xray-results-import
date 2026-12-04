# XRay Results Importer

Pipeline d'automatisation des tests de non-régression pour équipements Parkeon (Axio4, Axio2, OPR, OPR2, Sunmi, C-One², infigo), avec import direct des résultats dans Jira/XRay Cloud.

## Ce que fait l'outil

1. Lance des **tests automatiques** (ADB shell + API HTTP 8200) et des **tests manuels** (prompts au testeur) sur un device donné.
2. Génère un **fichier JSON XRay** conforme au format d'import.
3. Le JSON est **uploadable manuellement** via l'UI Jira/XRay (More → Import Execution Results → Xray JSON) sur une Test Execution existante, ou pour en créer une nouvelle.
4. Cible en priorité la **campagne Axio4 hardware** (TOTEX-2xxx : GPIO, boot, RTC, Dallas, USB, brightness, ignition, etc.).

## Prérequis

- **Python 3.8+** (script `stdlib only`, aucune dépendance pip)
- **Tkinter** pour l'interface graphique
  ```bash
  sudo apt install python3-tk
  ```
- **`adb`** dans le PATH pour les tests ADB
  ```bash
  sudo apt install android-tools-adb
  ```
- **Credentials Atlassian** (voir Configuration ci-dessous) pour la sélection auto de tests depuis une TestRun XRay
- Un accès réseau au device Parkeon à tester

## Installation

```bash
git clone https://github.com/mathildeLandouar/xray-results-import.git
cd xray-results-import
```

### Configuration du fichier `.env`

Crée un fichier `.env` à la racine du projet avec :

```
JIRA_BASE_URL=https://flowbird.atlassian.net
ATLASSIAN_EMAIL=ton.email@arrive.com
ATLASSIAN_API_TOKEN=<ton token — génère-le sur id.atlassian.com/manage-profile/security/api-tokens>

# Optionnel — seulement si tu veux utiliser upload_xray.py (upload direct via API XRay)
XRAY_CLIENT_ID=
XRAY_CLIENT_SECRET=
```

⚠️ **`.env` est gitignoré**, ne le commit jamais. Le token Atlassian donne accès à ton compte Jira complet.

### Installer le launcher (optionnel)

Pour avoir "XRay Results Importer" dans le menu des applications :

```bash
cp xray-gui.desktop ~/.local/share/applications/
update-desktop-database ~/.local/share/applications/
```

Ensuite : touche Super → tape "XRay" → Enter.

⚠️ Le fichier `.desktop` contient un chemin absolu (`/home/mathilde.landouar/xray-results-import/`). Si tu clones le repo ailleurs, édite `Exec=` et `Path=` dans le `.desktop` avant de l'installer.

## Utilisation — Interface graphique

Lance :

```bash
python3 xray_gui.py
```

Ou via le launcher (menu applications).

### Workflow classique

1. **En haut : "Lien TestRun XRay"** — colle une clé (`TOTEX-XXXXX`) ou une URL Jira complète, click "Load → auto-cocher". Les tests du catalogue présents dans cette TestRun se cochent automatiquement dans la liste.

2. **Catalogue** — auto-chargé au démarrage depuis `examples/catalog.json`. Bouton "Browse..." pour en charger un autre.

3. **Device** (bloc droit) — dropdown pour le type d'équipement, champ IP à saisir manuellement, ports ADB (5555) et API (8200) éditables. La liste de tests à gauche se filtre par `applies_to`.

4. **Sélection des tests** (bloc gauche) — Treeview avec cases à cocher, groupé par tag. Boutons rapides "Select all", "Only auto", etc.

5. **Valider sélection** — pré-flight ping + `adb connect`. Le bouton "Run tests" s'active si OK.

6. **Run tests** — modal qui parcourt chaque test. Pour les auto : exécution + verdict automatique. Pour les manuels : instructions affichées, testeur clique PASSED/FAILED/TODO/Skip.

7. **Génération du JSON** — Bouton "Generate JSON" écrit le fichier au chemin spécifié. Champ `testExecutionKey` ajouté automatiquement si un lien TestRun a été chargé (→ update de la TE existante), sinon création d'une nouvelle Test Execution à l'import.

8. **Upload manuel dans Jira** — ouvre la TestRun (bouton "Open TestRun in browser"), More → Import Execution Results → Xray JSON → uploader le fichier généré.

### Tags spéciaux

- `slow` — Le test prend plusieurs minutes et/ou reboote le device. Popup de confirmation avant le lancement de la campagne.
- `reboot` — Le test reboote le device (implique `slow`).

## Utilisation — CLI

### `run_tests.py` — runner en ligne de commande

```bash
python3 run_tests.py --catalog examples/catalog.json --device axio4 --out results.json
```

Options utiles :
- `--device <key>` — device à cibler (clé dans `catalog.devices`)
- `--filter TOTEX-2587,TOTEX-2866` — ne lancer que ces tests
- `--test-execution-key TOTEX-36145` — cibler une Test Execution existante (mode update)
- `--junit <fichier.xml>` — importer les résultats depuis un JUnit XML au lieu de les prompter
- `--no-connection-check` — sauter le pré-flight ping+ADB

### `merge_results.py` — conversion CSV/JUnit → XRay JSON

```bash
python3 merge_results.py --csv resultats.csv --test-execution-key TOTEX-36145 --out xray.json
```

Format CSV attendu :
```
Test Key,Status,Comment,Started,Finished
TOTEX-2587,PASSED,boot OK,2026-07-08T10:00:00+0000,2026-07-08T10:01:00+0000
```

Statuts acceptés : `PASSED`, `FAILED`, `TODO`, `EXECUTING`, `ABORTED`. Les valeurs Server-style `PASS`/`FAIL` sont auto-converties.

### `upload_xray.py` — upload direct via API XRay (avancé)

Nécessite `XRAY_CLIENT_ID` et `XRAY_CLIENT_SECRET` dans `.env` (générés depuis Jira → Apps → Xray → API Keys — droits admin XRay requis).

```bash
python3 upload_xray.py results.json
```

## Rapports de test autonomes (sans Jira / XRay)

Chaque campagne produit son propre compte-rendu, sans aucun accès à Jira :

```bash
python3 run_tests.py --catalog examples/catalog.json --device axio2
# -> reports/<horodatage>_axio2/report.pdf   (format principal, à envoyer tel quel)
#                              report.html  (même rapport, autonome, hors-ligne)
#                              report.md     (à coller dans un ticket / wiki)
#                              results.json  (données complètes : device, versions, verdicts, durées)
#                              results.csv   (tableur)
```

- Le **PDF** est le format de référence (généré via Chrome/Chromium headless ; sans navigateur installé, seul le HTML est produit).
- La **GUI** génère le même rapport automatiquement en fin de campagne.
- Le code retour de `run_tests.py` est `1` si au moins un test est `FAILED` (utilisable en CI).
- Le JSON XRay n'est plus produit que si on le demande : `--out xray.json`.
- `--report-dir <dossier>` change l'emplacement, `--no-report` désactive le rapport. `reports/` est gitignoré.
- Le rapport relève l'identité du device (modèle, Android, kernel, build, n° de série) au moment du run.

## Catalogues

| Fichier | Contenu |
|---|---|
| `examples/catalog.json` | Catalogue principal, **automatique uniquement** (Axio4, Axio2, BSP Linux). `xray_ref` rappelle le ticket manuel dont un test automatise la partie automatisable. |
| `tests/kernel66_axio4.json` | Campagne kernel 6.6 (Axio4, Android 8) |
| `tests/kernel54_axio2.json` | Campagne kernel 5.4 (Axio2, Android 5) |
| `manual_tests/catalog_manual.json` | Tests nécessitant un humain — **non exécutables pour l'instant** (voir `manual_tests/README.md`) |

## Ajouter un nouveau test au catalogue

### Test automatique

1. Ajouter une fonction Python dans `device_checks.py` :
   ```python
   def check_ma_verification(device: AndroidDevice) -> tuple[str, str]:
       """Description courte."""
       rc, out, err = device.adb_shell("ma_commande")
       if rc == 0 and out.strip() == "OK":
           return "PASSED", f"tout va bien: {out.strip()}"
       return "FAILED", f"unexpected: rc={rc} out={out!r}"
   ```

2. Enregistrer la fonction dans le dict `CHECKS` en bas du même fichier :
   ```python
   CHECKS = {
       ...
       "check_ma_verification": check_ma_verification,
   }
   ```

3. Ajouter l'entrée dans `examples/catalog.json` :
   ```json
   {
     "key": "TOTEX-XXXX",
     "name": "Nom lisible du test",
     "tags": ["non-reg", "hardware"],
     "type": "auto",
     "check": "check_ma_verification",
     "applies_to": ["axio4"]
   }
   ```

Champs :
- `key` — clé Jira TOTEX (doit exister dans Jira)
- `tags` — liste libre, le **premier tag** est utilisé pour le regroupement dans la GUI
- `check` — nom de la fonction dans `CHECKS`
- `applies_to` — devices auxquels ce test s'applique. **Omettre** ce champ = applicable à tous les devices.

### Test manuel

Même format mais `type: "manual"` et `instructions` au lieu de `check` :

```json
{
  "key": "TOTEX-XXXX",
  "name": "Test manuel",
  "tags": ["non-reg", "visual"],
  "type": "manual",
  "instructions": "1. Ouvrir X\n2. Vérifier que Y\n3. Cliquer sur Z"
}
```

## Ajouter un nouveau device au catalogue

Dans `examples/catalog.json`, section `devices` :

```json
"mon_nouveau_device": {
  "label": "Nom affiché",
  "type": "android",
  "model": "modele",
  "host": "10.42.0.100",
  "adb_port": 5555,
  "api_port": 8200
}
```

`type: android` est le seul supporté pour l'instant (ADB + API HTTP 8200). Pour un device SSH-only (Linux), il faudrait étendre `device.py`.

## Structure du projet

```
xray-results-import/
├── xray_gui.py              # Interface graphique Tkinter (entry point)
├── run_tests.py             # Runner CLI interactif
├── merge_results.py         # CSV / JUnit → XRay JSON
├── upload_xray.py           # Upload direct via API XRay (optionnel)
├── device.py                # Abstraction AndroidDevice (ADB + API 8200)
├── device_checks.py         # Fonctions check_* (Python ports des scripts bash)
├── report.py                # Rapports autonomes HTML / Markdown / JSON / CSV
├── manual_tests/            # Tests manuels (non exécutables) + README
├── tests/                   # Tests unitaires hors-ligne + campagnes kernel
├── examples/
│   ├── catalog.json         # Catalogue des tests et devices — modifie-le pour ajouter
│   ├── manual_results.csv   # Exemple de CSV manuel
│   └── ...
├── templates/               # Squelettes pour repartir de zéro
├── legacy_scripts/          # Scripts bash historiques (référence, non exécutés)
├── test_artifacts/          # APK/packages pour tests d'install (gitignoré)
├── xray-gui.desktop         # Launcher pour le menu applications
├── specs.odt                # Doc de spécifications initiale
└── .env                     # (gitignoré) — credentials Atlassian/XRay
```

## Troubleshooting

### Le dropdown "Device" est vide au démarrage
Le catalogue n'a pas pu être chargé. Vérifie que `examples/catalog.json` existe et est un JSON valide.

### "Valider sélection" échoue avec "device not pingable"
- Vérifie que le device est bien allumé et sur le même réseau
- Vérifie l'IP dans le champ "IP" (peut différer de la valeur par défaut du catalogue)
- Vérifie qu'`adb` est installé sur ta machine et dans le PATH

### Un test auto passe silencieusement en FAILED sans info claire
- Regarde la colonne "Result" du tableau (contient le message d'erreur)
- Consulte le panneau "Log" en bas
- Si le message est cryptique, lance le check directement en CLI pour voir la sortie complète :
  ```bash
  python3 device_checks.py check_xxx <ip_device>
  ```

### Upload manuel Jira accepté silencieusement mais rien ne change dans la TestRun
Cause connue : **XRay Cloud attend `PASSED`/`FAILED` et rejette silencieusement les statuts `PASS`/`FAIL`** (convention Server/DC). `merge_results.py` normalise automatiquement, mais si tu produis le JSON à la main, veille à utiliser la bonne convention.

### Le check du reboot (TOTEX-2869) fige la GUI plusieurs minutes
Comportement attendu — le check bloque le thread UI pendant qu'il attend le retour du device (5-8 min). La barre de progression reste visible mais la fenêtre paraît figée. À terme on threadera ces long-running checks.

## Workflow git rapide (rappel)

```bash
# Voir les changements
git status

# Commiter
git add <fichiers>
git commit -m "message descriptif"

# Envoyer sur GitHub
git push
```

Ne commit **jamais** `.env` (déjà gitignoré) ni les fichiers `*.real.*` (résultats de tests réels — peuvent contenir des données Flowbird).

## Contribution — ajouter de nouveaux tests

Le workflow recommandé (validé avec Claude, cf. sessions précédentes) est :
1. Choisir un test dans XRay/Jira (`TOTEX-XXXX`)
2. Identifier comment le device expose l'information à vérifier (fichier `pkn` ? endpoint API 8200 ? logcat ?)
3. Écrire un `check_*` dans `device_checks.py`
4. Ajouter l'entrée catalog
5. Tester sur un vrai device
6. Commiter

## Contact

Projet interne Flowbird. Repo privé — pour toute question, contacter la propriétaire du repo GitHub.
