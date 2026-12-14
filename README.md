# Mises à jour

Gestionnaire de mises à jour **pour CachyOS / Arch**, avec icône dans la zone de notification.
Une vraie application GTK, entièrement graphique — **aucun terminal**, **aucun mot de passe**
pendant les mises à jour (comme WildOS).

![icône](assets/icon.png)

## Fonctions

- **Un seul bouton : « Rechercher des mises à jour ».** Il détecte les mises à jour des
  **dépôts officiels** (`checkupdates`) et de l'**AUR** (`paru` / `yay`), puis les **installe
  automatiquement**.
- Résolution automatique des dépendances : `pacman -Syu --needed` ou `paru -Syu --needed`.
- **Le cache est nettoyé tout seul** : pendant chaque mise à jour, et aussi dès qu'il
  dépasse **2 Go**, même quand il n'y a rien à mettre à jour (`paccache -rk0` + suppression
  des paquets désinstallés). Les paquets installés ne sont jamais touchés.
- Les paquets **AUR** sont inclus automatiquement (aucun réglage) : compilés et installés
  directement dans l'application, sans terminal.
- **Aucun mot de passe** : une règle sudoers limitée à `pacman` et `paccache` est installée
  pour le groupe `wheel` (configurable à l'installation, voir ci-dessous).
- **Icône de notification** avec compteur et menu : ouvrir, rechercher, quitter.
- Vérification au démarrage puis **toutes les 6 heures** ; les mises à jour trouvées sont
  installées automatiquement, avec notification.
- La fenêtre se ferme dans la zone de notification ; « Quitter » dans le menu de l'icône.
- Thème clair/sombre selon le thème GTK.
- Garde-fous : pas d'exécution en root, blocage si pacman est déjà occupé.

## Installation

```bash
cd ~/Documents/"Projet par défaut"
chmod +x install.sh
./install.sh
```

L'installation demande **une dernière fois** le mot de passe système (via la fenêtre Polkit)
pour installer la règle sudoers. Ensuite, les mises à jour ne demandent plus rien.

L'icône apparaît dans le **menu applications** (« Mises à jour ») et dans la
**zone de notification** (en haut à droite sous KDE Plasma).

Désinstallation (retire aussi la règle sudoers) :

```bash
./install.sh --uninstall
```

## Test rapide sans interface

```bash
python3 app.py --self-test
```

Affiche le nombre de mises à jour dépôts/AUR détectées.

## Dépendances (déjà présentes sur CachyOS)

`python-gobject`, `gtk3`, `libayatana-appindicator`, `polkit`, `sudo`,
`pacman-contrib`, `libnotify`, et `paru` (ou `yay`) pour l'AUR.
`ksshaskpass` ou `zenity` ne servent que de secours si la règle sudoers n'est pas installée.

## Mises à jour sans mot de passe

Le fichier `system/mises-a-jour.sudoers` contient :

```
%wheel ALL=(ALL) NOPASSWD: /usr/bin/pacman, /usr/bin/paccache
```

Il est validé par `visudo` puis installé dans `/etc/sudoers.d/mises-a-jour`.
Cela permet à l'application de mettre à jour le système et l'AUR sans aucune demande
d'authentification. **C'est équivalent à un accès root pour les membres de `wheel`.**
Pour revenir en arrière : `sudo rm /etc/sudoers.d/mises-a-jour`.

## Notes

- `paccache -rk0` vide le cache des paquets téléchargés (aucune copie conservée) ;
  `paccache -ruk0` supprime celles des paquets désinstallés.
- Rien d'autre n'est supprimé : ni les fichiers de configuration, ni les paquets installés.
- Si la règle sudoers est absente, l'application retombe sur une demande de mot de passe
  graphique (Polkit / ksshaskpass) — jamais de terminal.
