# Veille Art → Telegram (0 €)

Chaque **mercredi à 18h00** (heure de Londres), la lettre art de la semaine arrive sur Telegram :

- ⭐ **À ne pas manquer** : les 3 infos les plus importantes de la semaine
- 🇬🇧 **Londres** : Tate, National Gallery, Royal Academy, Courtauld, V&A…
- 🇫🇷 **Paris** : Orsay, Orangerie, Marmottan, Fondation Louis Vuitton, Grand Palais…
- 🔨 **Ventes** : les plus grosses adjudications, avec prix, œuvre et provenance
- 🌍 **Ailleurs** : le reste du monde, si ça concerne ses artistes
- 🖼 **L'œuvre de la semaine** : un tableau impressionniste (Art Institute of Chicago), avec son image et un commentaire

Les autres jours, le bot collecte en silence. Il ne fait jamais de spam.

**Coût : 0 €.** Le bot tourne sur GitHub Actions (gratuit) et lit des flux RSS publics,
Google News et l'API ouverte de l'Art Institute of Chicago.

Le récap tient en **un seul message**, sans liens : les articles sont **résumés** par
Gemini (gratuit), qui vérifie les faits avec la recherche Google. Sans clé Gemini, le bot
envoie une version simple avec les titres.

Pour laisser un avis, il suffit de **répondre au bot** : les messages sont enregistrés
dans `state/feedback.json` à la collecte suivante.

## Comment il choisit les articles

Chaque article reçoit un score :

| Critère | Points |
|---|---|
| Artiste favori (Monet, Van Gogh, Manet, Gauguin, Degas…) | +6 (+2 de plus s'il est dans le titre) |
| Autre artiste suivi (Turner, Klimt, Matisse…) | +3 |
| Mot « exposition », « rétrospective », « billetterie »… | +3 |
| Musée de Londres ou de Paris | +3 (+1 pour la simple mention de la ville) |
| Vente aux enchères | +2 |
| Sujet repris par plusieurs médias | jusqu'à +3 |
| NFT, crypto, foot… | −6 |

Seuls les articles à **5 points ou plus** entrent dans le récap. Les articles qui
parlent de la même chose sont regroupés en une seule ligne.

## Installation (≈ 10 min, une seule fois)

### 1. Créer le bot Telegram
1. Dans Telegram, ouvre **@BotFather**, envoie `/newbot`, puis choisis un nom
   (ex. « Veille Art ») et un identifiant qui finit par `bot`.
2. Garde le **token** qu'il te donne (format `123456:ABC...`).

### 2. Ajouter ta copine (et toi)
1. Chacun ouvre le bot (lien `t.me/<identifiant_du_bot>`) et appuie sur **Démarrer**.
2. Ouvre `https://api.telegram.org/bot<TOKEN>/getUpdates` dans un navigateur.
3. Note chaque nombre qui suit `"chat":{"id":`. Il y en a un par personne.

> Le bot n'écrit **qu'aux chat IDs que tu mets dans les secrets**. Si un inconnu
> trouve le bot et appuie sur Démarrer, il ne reçoit rien.

### 3. GitHub
1. Pousse ce dossier dans un **repo privé**.
2. Va dans **Settings → Secrets and variables → Actions → New repository secret**
   et ajoute :
   - `TELEGRAM_BOT_TOKEN` : le token du bot
   - `TELEGRAM_CHAT_ID` : les chat IDs séparés par une virgule, ex. `12345678,87654321`
   - `GEMINI_API_KEY` : clé gratuite créée sur aistudio.google.com/apikey (pour les résumés)
3. Dans l'onglet **Actions**, choisis **Veille Art → Run workflow** :
   - `check` : teste toutes les sources, n'envoie rien (à faire en premier)
   - `digest` : envoie un récap tout de suite (pour voir le résultat)

## Personnaliser (`config.toml`)

Tout se règle dans `config.toml`, sans toucher au code :

- **Artistes** : ajouter ou retirer des noms dans `favoris` et `autres`
- **Musées** : listes `londres` et `paris`
- **Sources** : ajouter un bloc `[[flux]]` (un flux RSS) ou `[[google_news]]` (une recherche)
- **Volume** : `min_score` (plus haut = plus sélectif) et `max_par_rubrique`

## Envoi à l'heure pile : cron-job.org

GitHub déclenche ses tâches planifiées avec parfois **des heures de retard**. Pour un
envoi à 18h00 pile, c'est le service gratuit **cron-job.org** qui lance le bot chaque
mercredi à 17h50 : le bot prépare la lettre, puis l'envoie à 18h00. Une planification
GitHub du mercredi reste en filet de sécurité ; elle n'envoie rien si la lettre de la
semaine est déjà partie.

**1. Jeton GitHub** : github.com → Settings → Developer settings → Personal access tokens
→ **Fine-grained tokens** → Generate new token.
- Repository access : *Only select repositories* → `art-veille`
- Permissions → Repository permissions → **Actions : Read and write**
- Copie le jeton (`github_pat_...`).

**2. cron-job.org** : crée un compte gratuit, puis **Create cronjob** :
- URL : `https://api.github.com/repos/TillAlexanderHani/art-veille/actions/workflows/veille-art.yml/dispatches`
- Planification : *Custom* → tous les **mercredis à 17:50**, fuseau **Europe/London**
- Onglet **Advanced** :
  - Request method : **POST**
  - Headers :
    - `Authorization` : `Bearer github_pat_...` (ton jeton)
    - `Accept` : `application/vnd.github+json`
    - `Content-Type` : `application/json`
  - Request body : `{"ref":"main","inputs":{"mode":"digest-18h"}}`
- Pour tester sans rien envoyer : mets d'abord le body
  `{"ref":"main","inputs":{"mode":"check"}}`, clique sur **Test run** : la réponse doit
  être **204** et un passage « check » apparaît dans l'onglet Actions. Remets ensuite
  `digest-18h` et enregistre. (Un test en `digest-18h` enverrait une vraie lettre tout de
  suite et bloquerait celle du mercredi suivant.)

Pour changer le jour ou l'heure : modifie la planification sur cron-job.org, et
l'heure `--send-at` dans `.github/workflows/veille-art.yml`.

## Débogage

```bash
python veille_art.py check                          # état de chaque source
python veille_art.py digest --dry-run --no-state    # affiche le récap sans l'envoyer
python veille_art.py digest --dry-run --no-state --from-file tests/sample_feed.xml
```
