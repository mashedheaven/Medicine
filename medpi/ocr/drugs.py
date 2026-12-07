"""A small offline dictionary of common generic (INN) drug names.

Used to recognise the active ingredient on a pack and to *suggest* tags so that
searching by symptom ("fever", "allergy") works from day one. Suggestions are
deliberately broad household categories, not medical advice — people can edit
them freely.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from ..utils import strip_accents

# (canonical name, synonyms, suggested tags)
GENERICS: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    # Pain, fever, inflammation
    ("Paracetamol", ("acetaminophen", "paracetamolum", "apap"), ("fever", "pain")),
    ("Ibuprofen", (), ("pain", "fever", "inflammation")),
    ("Aspirin", ("acetylsalicylic acid",), ("pain", "fever", "heart")),
    ("Naproxen", (), ("pain", "inflammation")),
    ("Diclofenac", (), ("pain", "inflammation")),
    ("Aceclofenac", (), ("pain", "inflammation")),
    ("Mefenamic acid", (), ("pain", "women's health")),
    ("Nimesulide", (), ("pain", "fever")),
    ("Ketorolac", (), ("pain",)),
    ("Etoricoxib", (), ("pain", "inflammation")),
    ("Celecoxib", (), ("pain", "inflammation")),
    ("Metamizole", ("dipyrone", "metamizol"), ("pain", "fever")),
    ("Tramadol", (), ("pain",)),
    ("Codeine", (), ("pain", "cough")),
    ("Caffeine", (), ("pain",)),
    ("Drotaverine", (), ("pain",)),
    ("Dicyclomine", ("dicycloverine",), ("pain", "acidity")),
    ("Hyoscine butylbromide", ("butylscopolamine",), ("pain",)),
    ("Sumatriptan", (), ("migraine",)),
    ("Rizatriptan", (), ("migraine",)),
    ("Gabapentin", (), ("pain",)),
    ("Pregabalin", (), ("pain",)),
    ("Methyl salicylate", (), ("pain", "muscle")),
    ("Thiocolchicoside", (), ("muscle", "pain")),
    ("Chlorzoxazone", (), ("muscle", "pain")),
    # Allergy
    ("Cetirizine", (), ("allergy",)),
    ("Levocetirizine", (), ("allergy",)),
    ("Loratadine", (), ("allergy",)),
    ("Desloratadine", (), ("allergy",)),
    ("Fexofenadine", (), ("allergy",)),
    ("Bilastine", (), ("allergy",)),
    ("Ebastine", (), ("allergy",)),
    ("Diphenhydramine", (), ("allergy", "sleep")),
    ("Chlorpheniramine", ("chlorphenamine",), ("allergy", "cold & flu")),
    ("Promethazine", (), ("allergy", "nausea")),
    ("Hydroxyzine", (), ("allergy",)),
    ("Cyproheptadine", (), ("allergy",)),
    ("Montelukast", (), ("asthma", "allergy")),
    # Cold, flu, cough
    ("Phenylephrine", (), ("cold & flu",)),
    ("Pseudoephedrine", (), ("cold & flu",)),
    ("Oxymetazoline", (), ("cold & flu",)),
    ("Xylometazoline", (), ("cold & flu",)),
    ("Dextromethorphan", (), ("cough",)),
    ("Guaifenesin", ("guaiphenesin",), ("cough",)),
    ("Ambroxol", (), ("cough",)),
    ("Bromhexine", (), ("cough",)),
    ("Acetylcysteine", ("n-acetylcysteine",), ("cough",)),
    ("Levodropropizine", (), ("cough",)),
    ("Menthol", (), ("cold & flu",)),
    ("Sodium chloride", ("saline",), ("cold & flu",)),
    ("Oseltamivir", (), ("antiviral", "cold & flu")),
    # Acidity, stomach, bowel
    ("Omeprazole", (), ("acidity",)),
    ("Esomeprazole", (), ("acidity",)),
    ("Pantoprazole", (), ("acidity",)),
    ("Rabeprazole", (), ("acidity",)),
    ("Lansoprazole", (), ("acidity",)),
    ("Ranitidine", (), ("acidity",)),
    ("Famotidine", (), ("acidity",)),
    ("Aluminium hydroxide", ("aluminum hydroxide",), ("acidity",)),
    ("Magnesium hydroxide", (), ("acidity", "constipation")),
    ("Magnesium trisilicate", (), ("acidity",)),
    ("Simethicone", ("simeticone", "dimethicone"), ("acidity",)),
    ("Sodium bicarbonate", (), ("acidity",)),
    ("Sodium alginate", (), ("acidity",)),
    ("Sucralfate", (), ("acidity",)),
    ("Domperidone", (), ("nausea",)),
    ("Ondansetron", (), ("nausea",)),
    ("Metoclopramide", (), ("nausea",)),
    ("Meclizine", ("meclozine",), ("motion sickness", "nausea")),
    ("Dimenhydrinate", (), ("motion sickness", "nausea")),
    ("Cinnarizine", (), ("motion sickness",)),
    ("Loperamide", (), ("diarrhea",)),
    ("Racecadotril", (), ("diarrhea",)),
    ("Oral rehydration salts", ("ors", "oral rehydration salt", "electrolytes"), ("dehydration", "diarrhea")),
    ("Zinc sulfate", ("zinc sulphate",), ("diarrhea", "supplement")),
    ("Bisacodyl", (), ("constipation",)),
    ("Lactulose", (), ("constipation",)),
    ("Sennosides", ("senna",), ("constipation",)),
    ("Macrogol", ("polyethylene glycol", "peg 3350"), ("constipation",)),
    ("Ispaghula", ("psyllium", "isabgol"), ("constipation",)),
    ("Docusate", (), ("constipation",)),
    ("Saccharomyces boulardii", (), ("diarrhea",)),
    ("Lactobacillus", ("probiotic",), ("diarrhea",)),
    ("Mebendazole", (), ("worms",)),
    ("Albendazole", (), ("worms",)),
    ("Ivermectin", (), ("worms",)),
    ("Ursodeoxycholic acid", ("ursodiol",), ("liver",)),
    # Antibiotics, antifungals, antivirals
    ("Amoxicillin", ("amoxycillin",), ("antibiotic",)),
    ("Clavulanic acid", ("clavulanate",), ("antibiotic",)),
    ("Azithromycin", (), ("antibiotic",)),
    ("Clarithromycin", (), ("antibiotic",)),
    ("Erythromycin", (), ("antibiotic",)),
    ("Ciprofloxacin", (), ("antibiotic",)),
    ("Levofloxacin", (), ("antibiotic",)),
    ("Ofloxacin", (), ("antibiotic",)),
    ("Norfloxacin", (), ("antibiotic",)),
    ("Moxifloxacin", (), ("antibiotic",)),
    ("Doxycycline", (), ("antibiotic",)),
    ("Cefixime", (), ("antibiotic",)),
    ("Cefuroxime", (), ("antibiotic",)),
    ("Cefpodoxime", (), ("antibiotic",)),
    ("Cephalexin", ("cefalexin",), ("antibiotic",)),
    ("Cefadroxil", (), ("antibiotic",)),
    ("Metronidazole", (), ("antibiotic",)),
    ("Tinidazole", (), ("antibiotic",)),
    ("Nitrofurantoin", (), ("antibiotic",)),
    ("Trimethoprim", (), ("antibiotic",)),
    ("Sulfamethoxazole", ("sulphamethoxazole",), ("antibiotic",)),
    ("Clindamycin", (), ("antibiotic",)),
    ("Linezolid", (), ("antibiotic",)),
    ("Mupirocin", (), ("antibiotic", "skin")),
    ("Fusidic acid", (), ("antibiotic", "skin")),
    ("Neomycin", (), ("antibiotic", "first aid")),
    ("Bacitracin", (), ("antibiotic", "first aid")),
    ("Framycetin", (), ("antibiotic", "first aid")),
    ("Silver sulfadiazine", ("silver sulphadiazine",), ("first aid", "skin")),
    ("Tobramycin", (), ("antibiotic", "eye")),
    ("Fluconazole", (), ("antifungal",)),
    ("Itraconazole", (), ("antifungal",)),
    ("Clotrimazole", (), ("antifungal", "skin")),
    ("Miconazole", (), ("antifungal", "skin")),
    ("Ketoconazole", (), ("antifungal", "skin")),
    ("Terbinafine", (), ("antifungal", "skin")),
    ("Luliconazole", (), ("antifungal", "skin")),
    ("Nystatin", (), ("antifungal",)),
    ("Aciclovir", ("acyclovir",), ("antiviral",)),
    ("Valaciclovir", ("valacyclovir",), ("antiviral",)),
    # Skin, wounds, first aid
    ("Povidone-iodine", ("povidone iodine", "betadine"), ("antiseptic", "first aid")),
    ("Chlorhexidine", (), ("antiseptic", "first aid")),
    ("Hydrogen peroxide", (), ("antiseptic", "first aid")),
    ("Cetrimide", (), ("antiseptic", "first aid")),
    ("Isopropyl alcohol", ("isopropanol",), ("antiseptic", "first aid")),
    ("Hydrocortisone", (), ("skin", "allergy")),
    ("Betamethasone", (), ("skin",)),
    ("Clobetasol", (), ("skin",)),
    ("Mometasone", (), ("skin", "allergy")),
    ("Calamine", (), ("skin", "allergy")),
    ("Zinc oxide", (), ("skin",)),
    ("Benzoyl peroxide", (), ("skin",)),
    ("Adapalene", (), ("skin",)),
    ("Salicylic acid", (), ("skin",)),
    ("Permethrin", (), ("skin",)),
    ("Lidocaine", ("lignocaine",), ("pain", "first aid")),
    ("Benzocaine", (), ("pain", "first aid")),
    ("Petrolatum", ("petroleum jelly", "white soft paraffin"), ("skin",)),
    # Eyes & ears
    ("Carboxymethylcellulose", ("carmellose",), ("eye",)),
    ("Hypromellose", (), ("eye",)),
    ("Olopatadine", (), ("allergy", "eye")),
    ("Ketotifen", (), ("allergy", "eye")),
    ("Timolol", (), ("eye",)),
    ("Chloramphenicol", (), ("antibiotic", "eye")),
    # Sleep & mood
    ("Melatonin", (), ("sleep",)),
    ("Doxylamine", (), ("sleep",)),
    ("Zolpidem", (), ("sleep",)),
    ("Alprazolam", (), ("mental health",)),
    ("Clonazepam", (), ("mental health",)),
    ("Sertraline", (), ("mental health",)),
    ("Escitalopram", (), ("mental health",)),
    ("Fluoxetine", (), ("mental health",)),
    # Vitamins & supplements
    ("Vitamin C", ("ascorbic acid",), ("vitamin",)),
    ("Vitamin D3", ("cholecalciferol", "vitamin d"), ("vitamin",)),
    ("Vitamin B12", ("cyanocobalamin", "methylcobalamin"), ("vitamin",)),
    ("Vitamin B complex", ("b complex", "b-complex"), ("vitamin",)),
    ("Vitamin E", ("tocopherol",), ("vitamin",)),
    ("Vitamin A", ("retinol",), ("vitamin",)),
    ("Folic acid", ("folate",), ("vitamin", "women's health")),
    ("Multivitamin", ("multivitamins", "multi-vitamin"), ("vitamin",)),
    ("Biotin", (), ("vitamin",)),
    ("Calcium carbonate", (), ("supplement", "acidity")),
    ("Calcium citrate", (), ("supplement",)),
    ("Ferrous sulfate", ("ferrous sulphate",), ("supplement",)),
    ("Ferrous fumarate", (), ("supplement",)),
    ("Ferrous ascorbate", (), ("supplement",)),
    ("Magnesium", (), ("supplement",)),
    ("Omega-3", ("fish oil", "omega 3"), ("supplement",)),
    ("Potassium chloride", (), ("supplement",)),
    # Long-term conditions
    ("Metformin", (), ("diabetes",)),
    ("Glimepiride", (), ("diabetes",)),
    ("Gliclazide", (), ("diabetes",)),
    ("Sitagliptin", (), ("diabetes",)),
    ("Vildagliptin", (), ("diabetes",)),
    ("Dapagliflozin", (), ("diabetes",)),
    ("Empagliflozin", (), ("diabetes",)),
    ("Insulin", (), ("diabetes",)),
    ("Amlodipine", (), ("blood pressure",)),
    ("Telmisartan", (), ("blood pressure",)),
    ("Losartan", (), ("blood pressure",)),
    ("Olmesartan", (), ("blood pressure",)),
    ("Valsartan", (), ("blood pressure",)),
    ("Ramipril", (), ("blood pressure",)),
    ("Enalapril", (), ("blood pressure",)),
    ("Lisinopril", (), ("blood pressure",)),
    ("Hydrochlorothiazide", (), ("blood pressure",)),
    ("Chlorthalidone", ("chlortalidone",), ("blood pressure",)),
    ("Metoprolol", (), ("blood pressure", "heart")),
    ("Atenolol", (), ("blood pressure", "heart")),
    ("Bisoprolol", (), ("blood pressure", "heart")),
    ("Carvedilol", (), ("heart",)),
    ("Furosemide", ("frusemide",), ("heart",)),
    ("Spironolactone", (), ("heart",)),
    ("Atorvastatin", (), ("cholesterol",)),
    ("Rosuvastatin", (), ("cholesterol",)),
    ("Simvastatin", (), ("cholesterol",)),
    ("Clopidogrel", (), ("heart",)),
    ("Warfarin", (), ("heart",)),
    ("Apixaban", (), ("heart",)),
    ("Rivaroxaban", (), ("heart",)),
    ("Glyceryl trinitrate", ("nitroglycerin", "nitroglycerine"), ("heart",)),
    ("Isosorbide mononitrate", ("isosorbide",), ("heart",)),
    ("Levothyroxine", ("thyroxine",), ("thyroid",)),
    ("Salbutamol", ("albuterol",), ("asthma",)),
    ("Levosalbutamol", ("levalbuterol",), ("asthma",)),
    ("Budesonide", (), ("asthma",)),
    ("Fluticasone", (), ("asthma", "allergy")),
    ("Formoterol", (), ("asthma",)),
    ("Salmeterol", (), ("asthma",)),
    ("Tiotropium", (), ("asthma",)),
    ("Ipratropium", (), ("asthma",)),
    ("Prednisolone", (), ("inflammation", "allergy")),
    ("Prednisone", (), ("inflammation", "allergy")),
    ("Dexamethasone", (), ("inflammation",)),
    ("Methylprednisolone", (), ("inflammation",)),
    ("Allopurinol", (), ("gout",)),
    ("Febuxostat", (), ("gout",)),
    ("Colchicine", (), ("gout",)),
    ("Tranexamic acid", (), ("women's health",)),
    ("Norethisterone", ("norethindrone",), ("women's health",)),
    ("Levonorgestrel", (), ("women's health",)),
]

TAG_VOCABULARY = sorted({t for _, _, tags in GENERICS for t in tags} | {"first aid", "children", "travel"})


def _norm(text: str) -> str:
    text = strip_accents(text).upper()
    text = re.sub(r"[^A-Z0-9]+", " ", text)
    return f" {' '.join(text.split())} "


# Pre-normalised lookup: normalised phrase -> index into GENERICS
_PHRASES: list[tuple[str, int]] = []
for _i, (_name, _syns, _tags) in enumerate(GENERICS):
    for _phrase in (_name, *_syns):
        _PHRASES.append((_norm(_phrase), _i))
_PHRASES.sort(key=lambda p: len(p[0]), reverse=True)
_SINGLE_WORDS = [(p.strip(), i) for p, i in _PHRASES if " " not in p.strip() and len(p.strip()) >= 6]


@dataclass
class GenericMatch:
    name: str
    tags: tuple[str, ...]
    line: int
    matched: str
    exact: bool


def find_generics(lines: list[str]) -> list[GenericMatch]:
    """Generic names found in OCR lines, in order of first appearance, de-duplicated."""
    found: dict[int, GenericMatch] = {}
    for line_no, text in enumerate(lines):
        norm = _norm(text)
        consumed = norm
        for phrase, idx in _PHRASES:
            if phrase in consumed:
                consumed = consumed.replace(phrase, " " * len(phrase))
                if idx not in found:
                    name, _, tags = GENERICS[idx]
                    found[idx] = GenericMatch(name, tags, line_no, phrase.strip(), True)
        # Fuzzy pass for OCR typos ("PARACETAM0L", "IBUPROFFN").
        for word in consumed.split():
            if len(word) < 6:
                continue
            fixed = word.replace("0", "O").replace("1", "I")
            best_idx, best_ratio = None, 0.0
            for phrase, idx in _SINGLE_WORDS:
                if abs(len(phrase) - len(fixed)) > 2:
                    continue
                ratio = SequenceMatcher(None, fixed, phrase).ratio()
                if ratio > best_ratio:
                    best_idx, best_ratio = idx, ratio
            if best_idx is not None and best_ratio >= 0.86 and best_idx not in found:
                name, _, tags = GENERICS[best_idx]
                found[best_idx] = GenericMatch(name, tags, line_no, word, False)
    return sorted(found.values(), key=lambda g: (g.line, not g.exact))


def suggested_tags(ingredient_text: str) -> list[str]:
    """Tags for an ingredient string like 'Paracetamol + Caffeine'."""
    tags: list[str] = []
    for match in find_generics([ingredient_text]):
        for tag in match.tags:
            if tag not in tags:
                tags.append(tag)
    return tags
