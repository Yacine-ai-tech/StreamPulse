# Contrôles antifraude et assurance des revenus

Démonstration sur des données **entièrement fictives**. Elle n'utilise aucune donnée ni aucun
seuil d'un opérateur.

## Ce qui est contrôlé

| Contrôle | Règle | Seuil par défaut |
|---|---|---|
| `duplicate_id` | un identifiant de transaction reçu deux fois | — |
| `duplicate_payment` | même émetteur, destinataire et montant à court intervalle | 60 secondes |
| `velocity` | trop de transactions d'un même compte | plus de 5 en 10 minutes |
| `amount_limit` | montant unitaire au-dessus du plafond | 1 000 000 |
| `structuring` | plusieurs montants juste sous le plafond (fractionnement) | 3 en 1 heure, à moins de 10 % |
| `missing_in_ledger` | connu du partenaire, absent du grand livre | — |
| `missing_at_partner` | réussi dans le grand livre, inconnu du partenaire | — |
| `amount_mismatch`, `status_mismatch` | montants ou statuts différents | — |

## Essayer

Dans l'interface web, la page **Fraud Controls** affiche les alertes sur le jeu fictif, permet de
modifier les seuils et de charger votre propre fichier JSON.

```bash
curl http://localhost:8004/assurance/demo
```

`POST /assurance/analyze` accepte `{"ledger": [...], "partner": [...]}` ; `partner` est
facultatif, comme `limits` pour changer les seuils. `GET /assurance/sample` renvoie le jeu fictif. Rien n'est enregistré.

## Limites

- Les règles sont déterministes et lisibles, mais les seuils restent à calibrer avec les
  équipes métier sur des données réelles.
- L'analyse porte sur le lot envoyé : il n'y a pas encore d'état conservé entre deux appels.
- Aucune mesure de précision n'est annoncée, faute de cas réels étiquetés.
