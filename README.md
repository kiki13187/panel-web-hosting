# Bot Panel (style Pterodactyl) — VPS Setup

Panel web pour créer/démarrer/arrêter des bots Discord **Python** (discord.py), avec une interface type Pterodactyl.
Exécution des bots via **PM2** (par défaut) ou **Docker** (optionnel).

## Fonctionnalités

- **Console live** (PM2 ou Docker logs)
- **Gestionnaire de fichiers** par bot (liste/éditeur/upload/download)
- **Multi-clients** (users) avec rôles `admin` / `user`
- **Quota clients**: 3 bots max par défaut (configurable via `CLIENT_BOT_QUOTA`)
- **Organisation**: nom + tagline (menu Paramètres, admin)
- **Branding**: logo organisation (upload, page login + navbar)
- **Limites bot**: RAM/CPU/Disque configurables dans le panel (admin uniquement)
- **Inscription clients** optionnelle (admin: Paramètres → Inscription clients)

## Prérequis VPS

- Debian 12 / Ubuntu 22.04+ (root ou sudo)
- Un port libre (par défaut `8080`)

## Installation (VPS)

1) Copier ce dépôt sur le VPS (ou `git clone`), puis :

```bash
chmod +x setup.sh
PANEL_PORT=8080
sudo ./setup.sh install
```

2) Ouvrir le panel :

- `http://IP_DU_VPS:8080` (redirige vers `/login`)

Identifiants:
- `admin`
- mot de passe affiché à la fin de `setup.sh install` (et stocké dans `/opt/bot-panel/app/.env`)

Création clients:
- Connecte-toi en admin puis onglet **Clients**.

Panels séparés:
- Admin: `/admin` (voit l’onglet Clients)
- Client: `/panel` (pas d’onglet Clients, quota bots)

Limites ressources:
- Les clients ne peuvent pas changer CPU/RAM/Disque; seul l’admin peut via la fiche bot.

Mode nuit:
- Configurable dans **Paramètres** (admin) ou via DB settings.
- Par défaut: stop bots à `22:00` et start à `09:00` (timezone `Europe/Paris`).

## Commandes utiles

- Status service: `systemctl status bot-panel`
- Logs panel: `journalctl -u bot-panel -f`
- Liste PM2 (bots): `sudo -u botpanel pm2 ls`
- Fichiers bots: `/opt/bot-panel/app/botdata/<port>/`

## Reverse-proxy Nginx (optionnel)

- Exemple de config: `deploy/nginx-bot-panel.conf` (adapter le port si besoin)

## AI (Mistral)

- Config admin: **Paramètres** → **AI (Mistral)** (model + API key)
- Génération fichiers bot: ouvrir un bot → onglet **AI** → écrire une instruction → **Générer**
- Les fichiers sont écrits dans `ai_generated/` (par défaut)

Note: je ne mets pas de clé API “en dur” dans le code. Elle est stockée chiffrée dans la base (settings).

## Pterodactyl Eggs

- Egg Python generic: `deploy/pterodactyl/python-generic.json`

## Bots Python

- Templates: `discord-py-basic`, `discord-py-slash`, `discord-py-moderation`, `discord-py-economy`
- Création bot: crée `main.py` + `requirements.txt` dans `botdata/<port>/`.
- Pour installer les dépendances: ouvrir le bot → **Paramètres** → `Préparer Python (venv + pip)`

## Docker (optionnel)

- Dans `/opt/bot-panel/app/.env`:
  - `BOT_EXECUTOR=docker`
  - `BOT_DOCKER_IMAGE=python:3.11-slim` (ou autre image)
- Le panel utilisera `docker run` pour les bots et la console lira `docker logs`.

## Sécurité (important)

- Le panel est exposé par défaut en HTTP (pas de TLS).
- Mettez un reverse-proxy TLS (Let’s Encrypt) avant d’exposer au public.
- Les tokens Discord sont chiffrés en base **et** le bot utilise `.env` dans le dossier du bot (permissions restreintes).
- Restreignez via firewall (UFW / Security Group) aux IPs autorisées.
