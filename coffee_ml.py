"""ML part ng CoffeeBot: intent classifier + sugar estimate."""
import difflib
import os
import re

import pandas as pd
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.neighbors import KNeighborsRegressor
from sklearn.pipeline import make_pipeline

HERE = os.path.dirname(os.path.abspath(__file__))


def _ngrams(low, high):
    return TfidfVectorizer(analyzer="char_wb", ngram_range=(low, high))


# 1. Intent classifier
_q = pd.read_csv(os.path.join(HERE, "questions.csv"))
intent_model = make_pipeline(_ngrams(2, 4), LogisticRegression(C=10, max_iter=1000))
intent_model.fit(_q["question"], _q["intent"])

# 2. Sugar estimate (Grande/16 oz), batay sa pagkakahawig ng pangalan
sugar_model = None
_path = os.path.join(HERE, "starbucks_drinkMenu_expanded.csv")
if os.path.exists(_path):
    sb = pd.read_csv(_path)
    sb.columns = sb.columns.str.strip()
    sb["Sugars (g)"] = pd.to_numeric(sb["Sugars (g)"], errors="coerce")
    sb = sb[sb["Beverage_prep"].str.contains("Grande")].dropna(subset=["Sugars (g)"])
    sugar_model = make_pipeline(
        _ngrams(3, 5),
        KNeighborsRegressor(n_neighbors=3, weights="distance", metric="cosine"),
    ).fit(sb["Beverage"], sb["Sugars (g)"])


def _name(p):
    return p.get("product_name") or p.get("name")


def find_product(text, products):
    words = re.findall(r"\w+", text.lower())
    best, best_key = None, (0.8, 0)
    for p in products:
        full = _name(p).lower()
        aliases = {full, full.replace("caffe ", "")}
        last = full.split()[-1]
        unique = sum(_name(x).lower().split()[-1] == last for x in products) == 1
        if unique and last not in ("coffee", "cake"):
            aliases.add(last)
        for alias in aliases:
            n = len(alias.split())
            for i in range(len(words) - n + 1):
                score = difflib.SequenceMatcher(None, alias, " ".join(words[i:i + n])).ratio()
                if (score, len(alias)) > best_key:
                    best, best_key = p, (score, len(alias))
    return best


INFO = {
    "hours": "Bukas po kami Lunes hanggang Linggo, 8:00 AM - 9:00 PM.",
    "location": "Nasa 123 Sample Street, Caloocan City po kami.",
    "payment": "Tumatanggap po kami ng Cash at GCash.",
    "greeting": "Hello po! Ano po ang gusto niyong itanong?",
    "thanks": "Walang anuman po!",
}


def answer(message, products, last_product=None):
    """Ibinabalik ang (reply, product_name). reply=None kung hindi sigurado."""
    probs = intent_model.predict_proba([message.lower()])[0]
    intent = intent_model.classes_[probs.argmax()]
    if probs.max() >= 0.35 and intent in INFO:
        return INFO[intent], last_product
    if probs.max() < 0.35 or intent == "other" or not products:
        return "Pasensya na, hindi ko pa masagot iyan. Subukan ang tanong tungkol sa presyo, sugar, ingredients, o menu.", last_product

    if intent == "menu":
        items = ", ".join(f"{_name(p)} (₱{p['price']})" for p in products)
        return f"Ito ang menu namin: {items}", last_product

    if intent == "recommendation":
        known = [p for p in products if p.get("sugar_g") is not None]
        if "matamis" in message.lower() and known:
            p = min(known, key=lambda x: x["sugar_g"])
        else:
            p = next((x for x in products if x.get("bestseller")), products[0])
        return f"Subukan mo ang {_name(p)} (₱{p['price']}).", _name(p)

    p = find_product(message, products)
    if p is None:
        p = next((x for x in products if _name(x) == last_product), None)
    if p is None:
        return "Anong produkto po ang tinutukoy niyo?", None
    name = _name(p)

    if intent == "price":
        return f"Ang {name} ay ₱{p['price']}.", name
    if intent == "sugar":
        if p.get("sugar_g") is not None:
            return f"Ang {name} ay may {float(p['sugar_g']):g} g na sugar.", name
        category = (p.get("category") or "").lower()
        if sugar_model is None or not ("coffee" in category or "frappuccino" in category):
            return f"Wala pa po kaming sugar data para sa {name}.", name
        est = sugar_model.predict([name])[0]
        return (f"Estimated na mga {est:.0f} g ang sugar ng {name} (16 oz). "
                "Estimate lang ito mula sa katulad na inumin."), name

    value = p.get(intent)  # calories o ingredients
    if value is None or value == "":
        return f"Wala pa po kaming {intent} data para sa {name}.", name
    return f"{name}, {intent}: {value}", name
