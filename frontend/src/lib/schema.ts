/** Nettoyage des options saisies en virgule-séparé (bug options corrompues 2026-12-01) :
 * trim + repli des séquences d'espaces en un espace, suppression des vides et des
 * doublons exacts (casse conservée). Les mots collés ne sont PAS « devinés » —
 * c'est à l'utilisateur de les séparer. Le backend (check_fields) applique la même
 * règle au PATCH ; ici on évite de les stocker sales avant l'envoi. */
export function cleanOptions(text: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of text.split(",")) {
    const option = raw.replace(/\s+/g, " ").trim();
    if (option && !seen.has(option)) {
      seen.add(option);
      out.push(option);
    }
  }
  return out;
}
