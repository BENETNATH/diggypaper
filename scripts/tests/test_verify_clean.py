# managed: harness
"""§11 : verify_clean.sh — mesure sur copie propre (worktree git), JSON, nettoyage.

Dépôt factice avec mini suite pytest ; la commande de test passe par le
`scripts/verify.sh` DU DÉPÔT (MD-6) : c'est l'interpréteur qui fait tourner
la suite (il a pytest), pas le python3 système.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def find_scripts() -> Path:
    """Localise le scripts/ du harness (template ou installé)."""
    p = Path(__file__).resolve().parent
    for _ in range(5):
        if (p / "pre-commit").exists():
            return p
        if (p / "scripts" / "pre-commit").exists():
            return p / "scripts"
        p = p.parent
    raise RuntimeError("scripts/ du harness introuvable")


SCRIPTS = find_scripts()


def git(cwd, *args, check=False):
    r = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    if check:
        assert r.returncode == 0, r.stderr
    return r


def run_verify(repo):
    return subprocess.run(
        ["sh", "scripts/verify_clean.sh"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def latest_json(repo):
    path = repo / ".git" / "harness-verify-latest.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    dst = r / "scripts"
    shutil.copytree(SCRIPTS, dst, ignore=shutil.ignore_patterns("__pycache__"))
    for f in dst.iterdir():
        f.chmod(0o755)
    git(r, "init", "-q", check=True)
    git(r, "config", "user.email", "t@t.t", check=True)
    git(r, "config", "user.name", "t", check=True)
    (r / "tests").mkdir()
    (r / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    # MD-6 : commande de test du dépôt — ici l'interpréteur de la suite
    # courante, scopé à tests/ : une pytest non scopé collecterait aussi
    # scripts/tests/ (la suite du harnais) et relancerait verify_clean
    # depuis ces tests — récursion infinie.
    (r / "scripts" / "verify.sh").write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -m pytest -q tests "$@"\n'
    )
    git(r, "add", "-A", check=True)
    git(r, "commit", "-q", "--no-verify", "-m", "chore: base", check=True)
    return r


def test_json_correct_and_worktree_cleaned(repo):
    """JSON mesuré : ts, head_sha, tree_sha, compteurs ; worktree toujours supprimé."""
    res = run_verify(repo)
    assert res.returncode == 0, res.stderr
    data = latest_json(repo)
    assert data["head_sha"] == git(repo, "rev-parse", "HEAD").stdout.strip()
    assert data["tree_sha"] == git(repo, "write-tree").stdout.strip()
    assert data["ok"] is True
    assert data["tests"] == {"passed": 1, "skipped": 0, "failed": 0}
    assert data["files"]["tracked"] >= 1
    wl = git(repo, "worktree", "list", "--porcelain").stdout
    assert wl.count("worktree ") == 1, f"worktree temporaire laissé : {wl}"


def test_uncommitted_files_out_of_scope(repo):
    """Fichiers non commités hors jeu par construction : le broken n'est pas testé."""
    (repo / "tests" / "test_broken.py").write_text("def test_casse(::\n")
    res = run_verify(repo)
    assert res.returncode == 0, res.stderr
    assert latest_json(repo)["tests"]["passed"] == 1


def test_index_used_when_staged(repo):
    """index ≠ HEAD : le test porte sur ce qui va être commité (stash create)."""
    (repo / "tests" / "test_staged.py").write_text(
        "def test_staged():\n    assert False\n"
    )
    git(repo, "add", "-A", check=True)
    res = run_verify(repo)
    assert res.returncode != 0
    data = latest_json(repo)
    assert data["ok"] is False
    assert data["tests"]["failed"] == 1


def test_reuse_fresh_json(repo):
    """Mesure fraîche + tree concordant + ok → réutilisée, JSON non réécrit."""
    res1 = run_verify(repo)
    assert res1.returncode == 0, res1.stderr
    ts1 = latest_json(repo)["ts"]
    res2 = run_verify(repo)
    assert res2.returncode == 0, res2.stderr
    assert "réutilisée" in res2.stdout
    assert latest_json(repo)["ts"] == ts1


def test_failed_json_not_reused(repo):
    """JSON frais mais ok=false → re-run : une mesure KO ne fait pas passer un push."""
    (repo / "tests" / "test_ko.py").write_text("def test_ko():\n    assert False\n")
    git(repo, "add", "-A", check=True)
    git(repo, "commit", "-q", "--no-verify", "-m", "test: ko", check=True)
    res1 = run_verify(repo)
    assert res1.returncode != 0
    assert latest_json(repo)["ok"] is False
    # même arbre : pas de réutilisation du JSON KO → re-run → même échec
    res2 = run_verify(repo)
    assert res2.returncode != 0
    assert "réutilisée" not in res2.stdout


def test_default_pytest_path(repo, tmp_path):
    """Sans scripts/verify.sh : pytest par défaut (tests/) — chemin le plus
    courant des dépôts harnassés (le câblage verify.sh par dépôt est phase C).
    Un shim python3 pointe vers l'interpréteur de la suite (pytest disponible).
    """
    (repo / "scripts" / "verify.sh").unlink()
    git(repo, "add", "-A", check=True)
    git(repo, "commit", "-q", "--no-verify", "-m", "chore: sans verify.sh", check=True)
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (shim / "python3").chmod(0o755)
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}"}
    res = subprocess.run(
        ["sh", "scripts/verify_clean.sh"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert res.returncode == 0, res.stderr
    data = latest_json(repo)
    assert data["tests"] == {"passed": 1, "skipped": 0, "failed": 0}


def test_no_tests_dir_documented(repo):
    """Ni tests/ ni scripts/verify.sh : pas d'échec, absence documentée dans le JSON."""
    shutil.rmtree(repo / "tests")
    (repo / "scripts" / "verify.sh").unlink()
    git(repo, "add", "-A", check=True)
    git(repo, "commit", "-q", "--no-verify", "-m", "chore: sans tests", check=True)
    res = run_verify(repo)
    assert res.returncode == 0, res.stderr
    data = latest_json(repo)
    assert data["tests"] is None
    assert data["note"]


def test_verify_sh_replaces_full_suite(repo):
    """Lot H (S1) — contrat « suite complète réservée au mainteneur » : un
    scripts/verify.sh du dépôt REMPLACE entièrement le repli pytest tests/.
    La « suite complète » (ici un test sentinelle qui échouerait) n'est jamais
    lancée ; seul le sous-ensemble déclaré (tests/smoke) est mesuré."""
    (repo / "tests" / "test_full_suite.py").write_text(
        "def test_reserve_au_mainteneur():\n    assert False, 'suite complète lancée'\n"
    )
    (repo / "tests" / "smoke").mkdir()
    (repo / "tests" / "smoke" / "test_smoke.py").write_text(
        "def test_smoke():\n    assert True\n"
    )
    (repo / "scripts" / "verify.sh").write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -m pytest -q tests/smoke "$@"\n'
    )
    git(repo, "add", "-A", check=True)
    git(repo, "commit", "-q", "--no-verify", "-m", "test: smoke", check=True)
    res = run_verify(repo)
    assert res.returncode == 0, res.stderr
    data = latest_json(repo)
    assert data["ok"] is True
    assert data["tests"] == {"passed": 1, "skipped": 0, "failed": 0}


def fake_ruff(path, rc, log):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\necho "$0 $*" >> "{log}"\nexit {rc}\n')
    path.chmod(0o755)


def test_lint_prefers_main_checkout_venv_ruff(repo, tmp_path):
    """Run 2 lot H : le ruff du .venv du checkout principal (version épinglée
    par le dépôt) passe avant celui du PATH — un ruff d'une autre version ne
    doit pas produire de faux échec bloquant (cas preclinilab 0.17.7/0.17.3)."""
    (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    git(repo, "add", "-A", check=True)
    git(repo, "commit", "-q", "--no-verify", "-m", "chore: pyproject", check=True)
    log = tmp_path / "ruff.log"
    fake_ruff(repo / ".venv" / "bin" / "ruff", 0, log)  # épinglé : propre
    fake_ruff(tmp_path / "bin" / "ruff", 1, log)  # PATH : autre version, refuse
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    res = subprocess.run(
        ["sh", "scripts/verify_clean.sh"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert res.returncode == 0, res.stderr
    data = latest_json(repo)
    assert data["lint"] == "pass"
    calls = log.read_text()
    assert str(repo / ".venv" / "bin" / "ruff") in calls
    assert str(tmp_path / "bin" / "ruff") not in calls
