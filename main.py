"""
Machine d'Outbound Programmatique
Analyse les sites prospects, choisit un angle d'approche et génère des emails via Groq.
"""

import json
import os
import re
import time
from urllib.parse import urlencode, urlparse

import requests
from apify_client import ApifyClient
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from groq import Groq

load_dotenv()

PAGESPEED_API = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
MOTS_CLES_RECRUTEMENT = ("recrutement", "carrières", "carrieres", "nous rejoindre")
GROQ_MODEL = "llama-3.1-8b-instant"  # remplace llama3-8b-8192 (décommissionné)
APIFY_GOOGLE_MAPS_ACTOR = "compass/crawler-google-places"
REQUEST_TIMEOUT = 30
PAGESPEED_TIMEOUT = 90


def _extraire_nom(item: dict, entreprise: str) -> str:
    """Tente d'extraire un nom de contact depuis les champs Apify."""
    for cle in ("ownerName", "contactName", "name"):
        valeur = item.get(cle)
        if valeur and isinstance(valeur, str) and valeur.strip():
            return valeur.strip()

    contacts = item.get("companyContacts") or item.get("contacts") or []
    if contacts and isinstance(contacts[0], dict):
        nom_contact = contacts[0].get("name") or contacts[0].get("fullName")
        if nom_contact:
            return str(nom_contact).strip()

    emails = item.get("emails") or []
    if emails and isinstance(emails[0], str) and "@" in emails[0]:
        return emails[0].split("@")[0].replace(".", " ").title()

    return f"Responsable {entreprise}"


def get_prospects_from_apify(
    search_term: str,
    location: str,
    max_results: int,
) -> list[dict]:
    """
    Sourcing automatique via l'acteur Apify Google Maps (compass/crawler-google-places).
    Retourne une liste de prospects : nom, entreprise, url_site.
    """
    api_key = os.getenv("APIFY_API_KEY")
    if not api_key:
        raise ValueError(
            "APIFY_API_KEY manquante. Ajoutez-la dans .env ou : "
            '$env:APIFY_API_KEY="votre_cle"'
        )

    client = ApifyClient(api_key)
    run_input = {
        "searchStringsArray": [search_term],
        "locationQuery": location,
        "maxCrawledPlacesPerSearch": max_results,
        "scrapeContacts": True,
    }

    print(f"\n🗺️  Lancement Apify : « {search_term} » à {location} (max {max_results})...")
    print("   ⏳ Scraping en cours (peut prendre plusieurs minutes)...")
    started_run = client.actor(APIFY_GOOGLE_MAPS_ACTOR).start(
        run_input=run_input,
        memory_mbytes=2048,
    )
    run = client.run(started_run["id"]).wait_for_finish()

    if run is None:
        raise RuntimeError("Exécution Apify interrompue (timeout ou run introuvable).")
    if run.get("status") != "SUCCEEDED":
        raise RuntimeError(
            f"Exécution Apify échouée — statut : {run.get('status')} | {run.get('statusMessage', '')}"
        )

    print("📥 Récupération des résultats du dataset...")
    items = client.dataset(run["defaultDatasetId"]).list_items().items

    prospects = []
    for item in items:
        entreprise = (item.get("title") or item.get("name") or "").strip()
        url_site = (item.get("website") or "").strip()

        if not entreprise or not url_site:
            continue

        if not url_site.startswith(("http://", "https://")):
            url_site = f"https://{url_site}"

        prospects.append(
            {
                "nom": _extraire_nom(item, entreprise),
                "entreprise": entreprise,
                "url_site": url_site,
            }
        )

    print(f"✅ {len(prospects)} prospect(s) récupéré(s) avec un site web valide.")
    return prospects


def check_vitesse(url: str) -> tuple[bool, float]:
    """
    Analyse la vitesse mobile via Google PageSpeed Insights.
    Retourne (True, temps_s) si le chargement dépasse 4 secondes.
    """
    api_url = PAGESPEED_API
    google_api_key = os.getenv("GOOGLE_API_KEY")
    query = urlencode({"url": url, "strategy": "mobile"})
    request_url = f"{api_url}?{query}"
    if google_api_key:
        request_url = f"{request_url}&key={google_api_key}"

    try:
        response = requests.get(request_url, timeout=PAGESPEED_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        audits = data.get("lighthouseResult", {}).get("audits", {})

        for metric_key in ("speed-index", "interactive", "largest-contentful-paint"):
            audit = audits.get(metric_key, {})
            numeric_ms = audit.get("numericValue")
            if numeric_ms is not None:
                temps_secondes = round(numeric_ms / 1000, 2)
                return temps_secondes > 4, temps_secondes

        return False, 0.0
    except requests.RequestException as exc:
        print(f"   ⚠️  PageSpeed indisponible pour {url} : {exc}")
        return False, 0.0


def check_securite(url: str) -> tuple[bool, str]:
    """
    Vérifie si le site redirige correctement vers HTTPS.
    Retourne (True, probleme_detecte) si le site n'est pas sécurisé.
    """
    parsed = urlparse(url if "://" in url else f"https://{url}")

    if parsed.scheme == "https":
        return False, "Connexion HTTPS déjà active"

    test_url = url if parsed.scheme == "http" else f"http://{parsed.netloc}{parsed.path or '/'}"

    try:
        response = requests.get(
            test_url,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; OutboundBot/1.0)"},
        )
        final_url = response.url.lower()
        if final_url.startswith("https://"):
            return False, "Redirection HTTPS fonctionnelle"

        probleme = f"Accès non sécurisé — URL finale : {response.url}"
        return True, probleme
    except requests.RequestException as exc:
        return True, f"Impossible de vérifier HTTPS : {exc}"


def check_recrutement(url: str) -> tuple[bool, str]:
    """
    Cherche des signaux de recrutement sur la page d'accueil.
    Retourne (True, mot_cle_trouve) si un signal est détecté.
    """
    try:
        response = requests.get(
            url,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; OutboundBot/1.0)"},
        )
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()

        texte = soup.get_text(separator=" ", strip=True).lower()
        texte = re.sub(r"\s+", " ", texte)

        for mot_cle in MOTS_CLES_RECRUTEMENT:
            if mot_cle.lower() in texte:
                return True, mot_cle

        return False, ""
    except requests.RequestException as exc:
        print(f"   ⚠️  Scraping recrutement échoué pour {url} : {exc}")
        return False, ""


def choisir_angle(
    lent: bool,
    temps: float,
    insecure: bool,
    probleme_detecte: str,
    recrute: bool,
) -> tuple[str, str | float]:
    """Sélectionne le meilleur angle selon la priorité : vitesse > sécurité > recrutement > défaut."""
    if lent:
        return "VITESSE", temps
    if insecure:
        return "SECURITE", probleme_detecte
    if recrute:
        return "AUTOMATISATION", "recrutement en cours"
    return "DEFAUT", "optimisation générale"


def generer_email_groq(
    prospect: dict,
    tag: str,
    variable: str | float,
) -> str:
    """Génère un email de prospection via l'API Groq (Llama 3)."""
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise ValueError(
            "GROQ_API_KEY manquante. Définissez la variable d'environnement."
        )

    prompt_system = """Tu es un freelance développeur web ultra-efficace.
    Tu écris des emails de prospection B2B courts, directs, et tutoyants.
    Tu ne te présentes pas comme une "équipe" ou une "agence".
    Tu n'utilises JAMAIS de formules polies lourdes.
    Tu vas droit au but. Ton but est d'obtenir une réponse, pas de faire un discours."""

    prompt_user = f"""
    Rédige un email de prospection de 3 phrases maximum pour {prospect['nom']} de l'entreprise {prospect['entreprise']}.
    Son problème : {tag} ({variable}).
    Ne propose pas un "audit". Propose une action concrète et rapide.
    Ajoute une touche de curiosité : demande-lui s'il a 5 minutes pour régler ça cette semaine.
    Sois très direct, utilise un ton entre collègues.
    """

    client = Groq(api_key=api_key)
    completion = client.chat.completions.create(
        model=GROQ_MODEL,
        messages=[
            {"role": "system", "content": prompt_system},
            {"role": "user", "content": prompt_user},
        ],
        temperature=0.7,
        max_tokens=512,
    )

    return completion.choices[0].message.content.strip()


def traiter_prospect(prospect: dict) -> dict:
    """Pipeline complet pour un prospect."""
    nom = prospect["nom"]
    entreprise = prospect["entreprise"]
    url = prospect["url_site"]

    print(f"\n🔍 Analyse de {nom} ({entreprise})")
    print(f"   🌐 Site : {url}")

    print("   ⏱️  Test vitesse (PageSpeed mobile)...")
    lent, temps = check_vitesse(url)
    print(f"      → Lent (>4s) : {lent} | Temps : {temps}s")

    print("   🔒 Test sécurité HTTPS...")
    insecure, probleme = check_securite(url)
    print(f"      → Non sécurisé : {insecure} | Détail : {probleme}")

    print("   👥 Test signaux recrutement...")
    recrute, mot_cle = check_recrutement(url)
    print(f"      → Recrutement détecté : {recrute} | Mot-clé : {mot_cle or '—'}")

    tag, variable = choisir_angle(lent, temps, insecure, probleme, recrute)
    print(f"   🎯 Angle retenu : {tag} ({variable})")

    print(f"   ✉️  Génération de l'email via Groq ({GROQ_MODEL})...")
    email = generer_email_groq(prospect, tag, variable)
    print("   ✅ Email généré !")

    return {
        **prospect,
        "tag": tag,
        "variable": variable,
        "email": email,
    }


def main() -> None:
    print("=" * 60)
    print("🚀 MACHINE D'OUTBOUND PROGRAMMATIQUE")
    print("=" * 60)

    prospects = get_prospects_from_apify(
        "restaurant à Mulhouse",
        "Mulhouse",
        10,
    )

    if not prospects:
        print("❌ Aucun prospect trouvé. Vérifiez APIFY_API_KEY et les paramètres de recherche.")
        return

    print(f"📋 {len(prospects)} prospect(s) à traiter")

    resultats = []
    for i, prospect in enumerate(prospects, start=1):
        print(f"\n{'─' * 60}")
        print(f"📌 Prospect {i}/{len(prospects)}")
        try:
            resultat = traiter_prospect(prospect)
            resultats.append(resultat)
        except Exception as exc:
            print(f"   ❌ Erreur sur {prospect['nom']} : {exc}")
            resultats.append(
                {
                    **prospect,
                    "tag": "ERREUR",
                    "variable": str(exc),
                    "email": "",
                }
            )

        if i < len(prospects):
            print("   ⏳ Pause de 5 secondes avant le prospect suivant (limite PageSpeed)...")
            time.sleep(5)

    output_path = "resultats_campagne.json"
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(resultats, f, ensure_ascii=False, indent=2)

    print(f"\n{'=' * 60}")
    print(f"💾 Résultats exportés → {output_path}")
    print(f"✨ Campagne terminée : {len(resultats)} prospect(s) traité(s)")
    print("=" * 60)


if __name__ == "__main__":
    main()
