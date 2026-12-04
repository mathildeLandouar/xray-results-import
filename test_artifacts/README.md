# test_artifacts/

Dépose ici les **APK, packages, ou tout autre binaire** que les tests d'installation vont utiliser.

## Convention

- Le contenu de ce dossier est **gitignoré** (sauf ce README). Rien n'est partagé via GitHub.
- Un test qui a besoin d'un artefact référence le nom du fichier dans son entrée catalogue :

  ```json
  {
    "key": "TOTEX-2897",
    "name": "[SoftwareUpdater] Use case",
    "type": "auto",
    "check": "check_apk_install",
    "params": { "apk": "monapp_v1.2.3.apk" }
  }
  ```

- Le check Python résout `params.apk` en chemin absolu via `Path("test_artifacts") / apk` et refuse de tourner si le fichier n'existe pas — pour t'éviter les faux FAILED silencieux quand tu as oublié de déposer l'APK.

## Nommer les fichiers

Recommandation : `<nom_app>_v<version>.apk` — plus lisible dans les logs qu'un hash.

Exemples :
- `paymentapp_v2.5.1.apk`
- `maintenance_v3.0.0-rc2.apk`

## Partager les artefacts entre testeurs

Le dossier n'étant pas versionné, chacun doit obtenir ses APK par ses propres moyens (share réseau Flowbird, drive équipe, mail...). Si l'équipe grandit ou si le besoin de reproductibilité devient critique, on migrera vers GitHub Releases ou un stockage interne (voir README principal, section future work).
