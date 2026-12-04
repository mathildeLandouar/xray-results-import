# Tests manuels (non exécutables pour l'instant)

Ces tests nécessitent une **observation ou une intervention humaine** (brancher un câble, couper l'ignition, regarder une LED, écouter un son…).
Ils sont conservés ici, avec leurs instructions, mais **l'outil ne peut pas les lancer** : `run_tests.py` et la GUI refusent le catalogue (`"runnable": false`).

- Catalogue : `catalog_manual.json` (mêmes champs que le catalogue automatique + `why_manual` et `automated_partially_by`).
- `automated_partially_by` : tests **automatiques** (dans `examples/catalog.json`) qui couvrent la partie automatisable de ce test. La partie humaine reste à faire à la main.

| Ticket (réf. XRay) | Test | Pourquoi manuel | Partie automatisée |
|---|---|---|---|
| TOTEX-2872 | [Picocom] Serial debug connection | observation ou action humaine requise (voir instructions) | AUTO-A4-SER-01, AUTO-SER-01 |
| TOTEX-2877 | USB port export | observation ou action humaine requise (voir instructions) | AUTO-USB-01 |
| TOTEX-2878 | [RTC] RTC wake up | extinction physique du device | — |
| TOTEX-2879 | [RTC] Date & Time restoration | observation ou action humaine requise (voir instructions) | AUTO-A4-RTC-01, AUTO-RTC-01 |
| TOTEX-2881 | [Maintenance] Touchscreen | observation ou action humaine requise (voir instructions) | AUTO-TS-01 |
| TOTEX-2882 | [Maintenance] Sound | observation ou action humaine requise (voir instructions) | AUTO-A4-AUD-01, AUTO-AUD-01 |
| TOTEX-2883 | [Maintenance] Card detection | observation ou action humaine requise (voir instructions) | AUTO-NFC-01 |
| TOTEX-35005 | [BSP] Enable ignition | configuration + observation des logs en shell BSP | — |
| TOTEX-35006 | [BSP] check ignition shutdown and powerup | coupure physique de l'ignition | — |
| TOTEX-35138 | [BSP] Serial debug connection | observation ou action humaine requise (voir instructions) | AUTO-A4-SER-01, AUTO-SER-01 |
| TOTEX-35140 | [BSP] Installation from scratch | carte SD à créer, installation physique | — |
| TOTEX-35141 | [BSP] Touchscreen tests | observation ou action humaine requise (voir instructions) | AUTO-TS-01 |
| TOTEX-35142 | [BSP] LEDs tests | observation ou action humaine requise (voir instructions) | AUTO-A4-LED-01, AUTO-LED-01 |
| TOTEX-35143 | [BSP] NFC target / card detection | observation ou action humaine requise (voir instructions) | AUTO-NFC-01 |
| TOTEX-35144 | [BSP] Dallas writing and reading | observation ou action humaine requise (voir instructions) | AUTO-A4-DAL-01, AUTO-DAL-01 |
| TOTEX-35147 | [BSP] Supercap status on power failure | observation ou action humaine requise (voir instructions) | AUTO-A4-PWR-01, AUTO-PWR-01 |
| TOTEX-35148 | [BSP] Screen backlight brightness | observation ou action humaine requise (voir instructions) | AUTO-A4-DISP-01, AUTO-DISP-01 |
| TOTEX-35151 | [BSP] Bsp upgrade from version to snapshot | installation BSP et observation | — |
| TOTEX-35152 | [BSP] Installation of an application | installation d'application sur Linux BSP | — |
| TOTEX-37319 | [Ignition] Detecting ignition signal state changes (hardware level) | signal d'ignition physique | — |
| TOTEX-37320 | [Ignition] Enabling ignition monitoring at the software level | ignition + observation | — |
| TOTEX-37321 | [Ignition] Delayed shutdown triggered by loss of the ignition signal | coupure de l'ignition | — |
| TOTEX-37322 | [Ignition] Shutdown cancelled if ignition returns during the delay | coupure/retour de l'ignition | — |
| TOTEX-37323 | [Ignition] Ignition disabled: signal ignored by the application | signal d'ignition physique | — |

## Pour les rendre exécutables plus tard

Déplacer un test vers `examples/catalog.json` avec `type: auto` et un `check` (voir le README principal) dès qu'une façon de le vérifier sans humain existe (banc avec relais d'ignition, câble série en boucle, caméra pour les LEDs…).
