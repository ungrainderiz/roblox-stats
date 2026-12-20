# Stats Elemix

Tableau de bord public : voir l'onglet **Settings → Pages** pour l'adresse.

- Un releve des chiffres publics (joueurs en ligne, visites, favoris, votes) est fait
  toutes les 15 minutes par GitHub Actions (`.github/workflows/collect.yml`).
- L'historique est dans `data/snapshots.csv`, le site dans `docs/`.
- Jeux suivis : `config.json` (modifiable directement sur GitHub). `"hidden": true` = releve mais pas affiche.
- Lancer un releve a la main : onglet **Actions → Releve des stats → Run workflow**.
