"""Generate a synthetic example of the website release snapshot in a new directory."""
import argparse
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
CATALOG = ROOT / "docs/vorntekDemo/catalog.json"
COPY = {
    "en": {
        "name": "English", "home": "Modular equipment for production teams",
        "intro": "Explore six workstations for inspection, measurement, assembly and traceability.",
        "catalog": "Equipment", "contact": "Discuss your application", "article": "Planning a vision inspection station",
        "body": "Choose the smallest feature the camera must detect. Test samples at the speed of the line, including parts that should fail.\n\nRecord the lighting position and the rejection delay so the next shift can reproduce the result.",
        "request": "Describe your part, throughput and acceptance criteria. Use fictional contact details on this demonstration site.",
        "names": ["Vision inspection station", "Dimensional measurement bench", "Modular assembly workstation", "Roller transfer module", "Part identification station", "Data acquisition unit"],
        "details": ["Check surface features and sort rejected parts.", "Measure reference dimensions before the next operation.", "Arrange tools and fixtures for repeatable manual assembly.", "Transfer carriers between workstations.", "Mark parts and verify readable identifiers.", "Collect equipment signals for production records."],
    },
    "fr": {
        "name": "Français", "home": "Équipements modulaires pour les ateliers",
        "intro": "Six équipements pour contrôler, mesurer, assembler et suivre vos pièces en production.",
        "catalog": "Équipements", "contact": "Décrire votre projet", "article": "Préparer un poste de contrôle par vision",
        "body": "Définissez le plus petit défaut à détecter. Testez les pièces à la cadence de la ligne, y compris des échantillons à rejeter.\n\nNotez la position de l’éclairage et le délai d’éjection pour que l’équipe suivante puisse reproduire le contrôle.",
        "request": "Précisez la pièce, la cadence et les critères de réception. Sur ce site de démonstration, utilisez des coordonnées fictives.",
        "names": ["Poste de contrôle par vision", "Banc de contrôle dimensionnel", "Poste d’assemblage modulaire", "Module de transfert à rouleaux", "Poste de marquage des pièces", "Unité d’acquisition de données"],
        "details": ["Contrôle de surface et tri des pièces rejetées.", "Mesure des cotes de référence avant l’opération suivante.", "Organisation des outils et gabarits pour un assemblage répétable.", "Transfert des porte-pièces entre les postes.", "Marquage des pièces et vérification de la lisibilité des codes.", "Collecte des signaux des machines pour le suivi de production."],
    },
    "ar": {
        "name": "العربية", "home": "معدات معيارية لخطوط الإنتاج",
        "intro": "ست محطات لفحص القطع وقياسها وتجميعها وتتبعها أثناء الإنتاج.",
        "catalog": "المعدات", "contact": "ناقش مشروعك", "article": "تجهيز محطة للفحص البصري",
        "body": "حدد أصغر عيب يجب أن تكتشفه الكاميرا. اختبر العينات بسرعة الخط الفعلية وأدرج قطعاً معيبة للتحقق من آلية الرفض.\n\nسجل موضع الإضاءة والمدة بين الكشف والاستبعاد حتى يتمكن الفريق التالي من تكرار الاختبار.",
        "request": "صف القطعة ومعدل الإنتاج ومعايير القبول. يرجى استخدام بيانات اتصال افتراضية في هذا الموقع التجريبي.",
        "names": ["محطة فحص بصري", "منضدة قياس الأبعاد", "محطة تجميع معيارية", "وحدة نقل بالبكرات", "محطة ترميز القطع", "وحدة جمع البيانات"],
        "details": ["تفحص سطح القطع وتفرز القطع المعيبة.", "تقيس الأبعاد المرجعية قبل الانتقال إلى العملية التالية.", "تنظم الأدوات ومثبتات القطع لتكرار خطوات التجميع.", "تنقل حوامل القطع بين محطات العمل.", "تضع رموز التعريف على القطع وتتحقق من إمكانية قراءتها.", "تجمع إشارات المعدات لإعداد سجلات الإنتاج."],
    },
}


def build(destination):
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("Choose an empty output directory to preserve existing releases.")
    products = json.loads(CATALOG.read_text(encoding="utf-8"))["productLines"]
    pages, articles, menus, ctas, bindings, assets = [], [], [], [], [], []

    def route(locale, path, kind, title, summary):
        return {"id": len(pages) + len(articles) + 1, "locale": locale, "path": path, "routeType": kind,
                "status": "published", "title": title, "metaDescription": summary, "canonicalUrl": "",
                "ogTitle": title, "ogDescription": summary, "ogImageUrl": "", "robots": "noindex,nofollow", "publishedAt": None}

    def page(locale, path, section, title, summary, **config):
        record = route(locale, path, "free_page", title, summary)
        pages.append({"id": record["id"], "route": record, "templateKey": section, "title": title,
                      "summary": summary, "hero": {}, "body": {"sections": []}, "config": config})

    for index, product in enumerate(products, 1):
        assets.append({"id": index, "type": "image", "title": product["name"], "publicPath": "/assets/vorntek/" + Path(product["asset"]).name})
    for locale, copy in COPY.items():
        home = f"/{locale}/"
        contact = home + "contact/"
        article_path = home + "guides/vision-inspection/"
        page(locale, home, "home", copy["home"], copy["intro"], image="/assets/vorntek/industrial-hero.png")
        page(locale, contact, "contact", copy["contact"], copy["request"], formCode="project-inquiry")
        for product, title, summary, asset in zip(products, copy["names"], copy["details"], assets, strict=True):
            page(locale, home + "equipment/" + product["id"] + "/", "product", title, summary,
                 image=asset["publicPath"], slotCode="product_" + product["id"], model="/assets/vorntek/models/" + product["model"])
        article_route = route(locale, article_path, "article", copy["article"], copy["body"].splitlines()[0])
        articles.append({"id": article_route["id"], "route": article_route, "category": None, "title": copy["article"],
                         "slug": "vision-inspection", "excerpt": article_route["metaDescription"], "bodyMarkdown": copy["body"],
                         "coverImageUrl": "/assets/vorntek/inspect-detail.png", "authorName": "Vorntek", "readingMinutes": 1,
                         "publishedAt": None, "seo": {}, "config": {}, "tags": []})
        items = [(copy["catalog"], home), (copy["article"], article_path), (copy["contact"], contact)]
        menus.append({"id": len(menus)+1, "code": "header-"+locale, "name": "Vorntek", "locale": locale, "region": "header",
                      "sortOrder": 0, "items": [{"id": i, "parentId": None, "label": label, "href": path, "routeId": None,
                                                "sortOrder": i, "config": {}} for i, (label, path) in enumerate(items, 1)]})
        code = "contact-" + locale
        ctas.append({"id": len(ctas)+1, "code": code, "name": copy["contact"], "label": copy["contact"],
                     "targetUrl": contact, "targetType": "link", "businessGoal": "inquiry", "eventCode": "", "config": {}})
        bindings.append({"id": len(bindings)+1, "ctaCode": code, "locale": locale, "scopeType": "locale", "scopeValue": locale,
                         "position": "primary", "priority": 1, "config": {}})
    documents = {"site.json": {"site": {"name": "Vorntek", "defaultLocale": "en", "locales": [
        {"localeCode": key, "label": value["name"], "direction": "rtl" if key == "ar" else "ltr"} for key, value in COPY.items()]}},
        "pages.json": {"freePages": pages}, "articles/index.json": {"articles": articles, "categories": []},
        "navigation.json": {"menus": menus}, "assets.json": {"assets": assets, "threeDProfiles": [], "threeDPlacements": []},
        "ctas.json": {"ctas": ctas, "bindings": bindings}, "components.json": {"bindings": []}}
    for name, data in documents.items():
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schemaVersion": 1, **data}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("destination", type=Path)
    build(parser.parse_args().destination)
