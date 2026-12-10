# managed: harness
"""§10 : commande opencode /audit — frontmatter et interdictions de contexte.

Propriétés vérifiées (spec 2026-12-10-cadrage-opus §10) :
- présence du fichier + frontmatter (description, model) ;
- le modèle du relecteur n'est PAS le modèle auteur par défaut (MD-1) ;
- le prompt porte les interdictions de contexte (raisonnement de l'auteur,
  rapports de session) et la mission adverse explicite.
"""

from pathlib import Path

import pytest


def find_audit() -> Path:
    """Localise opencode/commands/audit.md (repo harness) ; sinon skip.

    Dans un repo harnissé sans opencode/ (commande posée globalement par
    install-opencode.sh), le test n'a rien à vérifier : skip assumé.
    """
    p = Path(__file__).resolve().parent
    for _ in range(5):
        cand = p / "opencode" / "commands" / "audit.md"
        if cand.exists():
            return cand
        p = p.parent
    pytest.skip(
        "opencode/commands/audit.md introuvable (repo harnessed sans opencode/)"
    )


def frontmatter(text: str) -> dict:
    """Clés/valeurs du bloc frontmatter (les lignes de commentaire YAML sont ignorées)."""
    lines = text.splitlines()
    assert lines and lines[0].strip() == "---", "frontmatter absent"
    end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
    fm = {}
    for line in lines[1:end]:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and ":" in stripped:
            key, value = stripped.split(":", 1)
            fm[key.strip()] = value.strip()
    return fm


def test_frontmatter_model_is_adverse_reader():
    """MD-1 : le relecteur adverse ne tourne pas sur le modèle auteur par défaut."""
    fm = frontmatter(find_audit().read_text(encoding="utf-8"))
    assert fm.get("description"), "frontmatter sans description"
    model = fm.get("model", "")
    assert model, "frontmatter sans model:"
    assert model != "devllm/kimi-k3", (
        "le relecteur adverse ne peut pas être le modèle auteur par défaut"
    )


def test_prompt_forbids_author_context():
    """Le relecteur ne reçoit NI le raisonnement de l'auteur NI les rapports de session."""
    text = find_audit().read_text(encoding="utf-8")
    assert "raisonnement de l'auteur" in text
    assert "rapports de session" in text
    # mission adverse explicite (spec §10)
    for mot in ("DoS", "protection voisine", "fuite de périmètre"):
        assert mot in text, f"mission adverse absente : {mot}"
    # sortie : constats localisés, classement, section « Non vérifié » obligatoire
    assert "fichier:ligne" in text
    assert "Je n'ai pas vérifié" in text
