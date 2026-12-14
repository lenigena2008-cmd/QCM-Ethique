# Éthique QCM — application Windows

Application de bureau Windows qui transforme un PDF de QCM en examen interactif.
Le corrigé est proposé par trois modèles d'IA via OpenRouter : aucun corrigé officiel n'est nécessaire.

## Fonctionnalités

- Import d'un PDF d'examen et, facultativement, du cours en PDF.
- Extraction du texte du PDF (texte sélectionnable requis dans cette version).
- Analyse indépendante par trois modèles IA, puis comparaison des réponses.
- Corrigé proposé avec explications, confiance et signalement des désaccords.
- Possibilité de modifier/valider le corrigé avant de commencer.
- QCM une question à la fois, avec correction immédiate.
- Barème demandé :
  - au moins une mauvaise réponse cochée = 0 ;
  - sinon, points = bonnes réponses cochées / bonnes réponses attendues ;
  - question laissée vide = 0.
- Sauvegarde locale de la configuration et de l'historique de session.

## Utilisation — version compilée

1. Télécharge `Ethique-QCM-windows.zip` depuis l'onglet **Releases** de GitHub.
2. Décompresse tout le ZIP dans un dossier.
3. Lance `Ethique-QCM.exe`.
4. Dans **Paramètres IA**, colle ta clé API OpenRouter et vérifie les trois identifiants de modèles.
5. Importe le PDF, puis clique sur **Analyser le QCM**.
6. Vérifie le corrigé proposé par les IA et ajuste les réponses si nécessaire.
7. Lance l'examen.

La clé API est enregistrée localement dans `%APPDATA%/EthiqueQCM/config.json`.
Ne partage jamais ce fichier ni ta clé API. Les appels aux modèles sont payants selon ton compte OpenRouter.

## Compilation automatique avec GitHub Actions

1. Crée un dépôt GitHub vide.
2. Envoie **tout le contenu** de ce dossier dans le dépôt (le dossier `.github` doit être inclus).
3. Dans GitHub, ouvre **Actions** et active les workflows si GitHub le demande.
4. Ouvre l'onglet **Actions**, sélectionne `Build Windows ZIP`, puis `Run workflow`.
5. À la fin, télécharge l'artefact `Ethique-QCM-windows` dans le résumé du workflow.

### Publier une Release automatiquement

Depuis ton dépôt, crée un tag `v1.0.0` et pousse-le :

```bash
git tag v1.0.0
git push origin v1.0.0
```

Le workflow compile l'application et joint `Ethique-QCM-windows.zip` à la Release GitHub.

## Modèles IA

Les trois modèles sont configurables dans l'application. Les valeurs par défaut sont des identifiants OpenRouter courants au moment de la création, mais le catalogue évolue : vérifie les identifiants actifs dans https://openrouter.ai/models.

- `openai/gpt-4.1`
- `anthropic/claude-sonnet-4.5`
- `google/gemini-2.5-pro`

Chaque modèle analyse indépendamment les questions et propose les réponses correctes. L'application compare ensuite les résultats. Un accord entre modèles ne garantit pas la vérité : le corrigé doit être vérifié, idéalement avec le cours.

## Limites importantes

- Cette version extrait le texte des PDF. Les PDF scannés (pages qui sont uniquement des images) ne sont pas pris en charge automatiquement.
- L'IA peut se tromper, même lorsque les trois modèles sont d'accord. Le mode de validation du corrigé est donc volontaire.
- Les modèles doivent renvoyer les questions et propositions dans un format structuré. Les questions mal extraites peuvent être corrigées dans l'écran de validation.
- Connexion Internet et clé OpenRouter avec crédits nécessaires.
- L'application n'envoie que le texte extrait des documents aux fournisseurs IA. N'importe pas de documents contenant des données confidentielles.

## Développement local

Python 3.11+ recommandé.

```bash
python -m venv .venv
# Windows :
.venv\Scripts\activate
pip install -r requirements.txt
python main.py
```
