"""Everything that depends on the user's language (English, French, Arabic) in one place.

The phone sends the language code ("en", "fr", "ar"); we never guess the language ourselves.
"""

LANGUAGE_NAMES = {"en": "English", "fr": "French", "ar": "Arabic"}

# Exactly the same sentences as the phone app (mobile/lib/languages.dart).
NOT_SURE = {
    "en": "I'm not sure.",
    "fr": "Je ne suis pas sûr.",
    "ar": "لست متأكداً.",
}

# Short reason added after "I'm not sure", so the user knows what went wrong.
NOT_SURE_REASONS = {
    "no_recent": {
        "en": "I don't have a recent image.",
        "fr": "Je n'ai pas d'image récente.",
        "ar": "ليس لدي صورة حديثة.",
    },
    "no_match": {
        "en": "I didn't see anything about that.",
        "fr": "Je n'ai rien vu à ce sujet.",
        "ar": "لم أرَ شيئاً عن ذلك.",
    },
    "no_text": {
        "en": "I didn't see any text recently.",
        "fr": "Je n'ai pas vu de texte récemment.",
        "ar": "لم أرَ أي نص مؤخراً.",
    },
    "nothing_detected": {
        "en": "I can't make out anything in front of you.",
        "fr": "Je ne distingue rien devant vous.",
        "ar": "لا أستطيع تمييز أي شيء أمامك.",
    },
    "no_model": {
        "en": "I can't analyse the image right now.",
        "fr": "Je ne peux pas analyser l'image pour le moment.",
        "ar": "لا أستطيع تحليل الصورة الآن.",
    },
}

# Unprompted warnings (alerts.py). They only say what was seen: never "safe".
ALERT_TEXTS = {
    "stairs": {
        "en": "Stairs ahead.",
        "fr": "Escalier devant vous.",
        "ar": "درج أمامك.",
    },
    "door": {
        "en": "Door ahead.",
        "fr": "Porte devant vous.",
        "ar": "باب أمامك.",
    },
}

# Fixed openings for "can I move forward?" answers (route "move"). The model must use them, so
# the user always hears the same words: a warning, or "no obstacle seen" — never "it's safe".
MOVE_PHRASES = {
    "careful": {
        "en": "Be careful:",
        "fr": "Attention :",
        "ar": "انتبه:",
    },
    "no_obstacle": {
        "en": "I don't see any obstacle in front of you, but go slowly.",
        "fr": "Je ne vois pas d'obstacle devant vous, mais avancez doucement.",
        "ar": "لا أرى أي عائق أمامك، لكن تقدّم ببطء.",
    },
}

# Example questions for each ROUTE. The question's embedding is compared with these (multilingual
# model), so "what's written here?" lands near "text" and "what's here?" near "now", even though
# both share most words. Add an example here when a question is routed wrongly.
ROUTE_EXAMPLES = {
    "text": [
        "What does the sign say?", "What is written here?", "Read the text for me.",
        "What did that sign say?", "What is written on the door?", "Can you read the label?",
        "What is the name of this shop?", "Which room number is this?",
        "Que dit le panneau ?", "Qu'est-ce qui est écrit ici ?", "Lis-moi le texte.",
        "Quel est le nom de ce magasin ?",
        "ماذا تقول اللافتة؟", "ما المكتوب هنا؟", "اقرأ النص لي.", "ما اسم هذا المحل؟",
    ],
    "now": [
        "What is in front of me?", "What do you see?", "What's here?", "Describe what is around me.",
        "Is there anything ahead of me right now?", "Is there something near me?", "Describe the room.",
        "Qu'est-ce qu'il y a devant moi ?", "Que vois-tu ?", "Qu'est-ce qu'il y a ici ?",
        "Décris la pièce.",
        "ماذا أمامي؟", "ماذا ترى؟", "ما الموجود هنا؟", "صف المكان.",
        # Short questions about one thing in view (they used to fall into "past").
        "Is the door open?", "Is this a door or a window?", "What is that?",
        "Est-ce que la porte est ouverte ?", "Est-ce une porte ou une fenêtre ?", "Qu'est-ce que c'est ?",
        "هل الباب مفتوح؟", "هل هذا باب أم نافذة؟", "ما هذا؟",
        "What color is this?", "De quelle couleur est-ce ?", "ما لون هذا؟",
    ],
    # "Can I move forward?": the live picture, analysed for obstacles in the walking path.
    "move": [
        "Can I go forward?", "Can I move forward?", "Can I keep walking?", "Can I walk straight ahead?",
        "Is there an obstacle in my way?", "Is anything blocking my way?",
        "Est-ce que je peux avancer ?", "Je peux avancer ?", "Est-ce que je peux continuer tout droit ?",
        "Y a-t-il un obstacle devant moi ?", "Est-ce que le chemin est libre ?",
        "هل يمكنني أن أتقدم؟", "هل أستطيع المشي إلى الأمام؟", "هل يوجد عائق أمامي؟",
        "هل الطريق أمامي مفتوح؟",
    ],
    "past": [
        "What did I just pass?", "Was there a door earlier?", "Did I pass any stairs?",
        "Where was the elevator?", "What did I see a minute ago?",
        "Qu'est-ce que je viens de passer ?", "Y avait-il une porte tout à l'heure ?",
        "ماذا مررت للتو؟", "هل كان هناك باب قبل قليل؟", "هل مررت بدرج؟",
    ],
}

# Fallback when the embedding is unclear: words that decide the ROUTE (checked in this order:
# text, then past, then move; else now). English words are always checked too (people often mix languages).
ROUTE_KEYWORDS = {
    "text": {
        "en": ["sign", "say", "says", "said", "written", "write", "text", "read", "label", "plate"],
        "fr": ["panneau", "écrit", "écrite", "dit", "texte", "lire", "affiche", "plaque", "inscription"],
        "ar": ["لافتة", "اللافتة", "مكتوب", "تقول", "يقول", "نص", "اقرأ", "كتب", "لوحة", "اللوحة"],
    },
    # The ONLY way to reach "past": a word about earlier. No cue = "now" (look at the camera).
    # Avoided on purpose: "il y a" (in "qu'est-ce qu'il y a devant moi"), "avant" ("en avant"),
    # "pass" ("can I pass?"), and short Arabic words, which are matched INSIDE words:
    # "كان" is inside "مكان" (place), "قبل" inside "استقبال" (reception).
    "past": {
        "en": ["passed", "earlier", "ago", "was", "were", "did i", "have i", "had",
               "previous", "previously", "before", "already", "last time", "just saw"],
        "fr": ["passé", "passée", "viens de", "tout à l'heure", "plus tôt",
               "était", "étaient", "avait", "ai-je", "j'ai vu", "j'ai passé", "déjà", "précédent"],
        "ar": ["مررت", "مرّرت", "قبل قليل", "منذ", "للتو", "سابقا", "سابقاً", "هل كان",
               "كان هناك", "كانت", "رأيت", "شاهدت"],
    },
    "move": {
        "en": ["go forward", "move forward", "walk forward", "keep walking", "walk straight",
               "obstacle", "in my way", "blocking my way"],
        "fr": ["avancer", "avance", "continuer tout droit", "tout droit", "obstacle", "chemin libre"],
        "ar": ["أتقدم", "اتقدم", "أمشي", "امشي", "عائق", "عوائق", "الطريق أمامي", "أكمل", "اكمل"],
    },
    "now": {
        "en": ["now", "in front of me", "ahead of me", "what do you see", "what can you see", "around me"],
        "fr": ["maintenant", "devant moi", "en face", "que vois-tu", "tu vois", "autour de moi", "actuellement"],
        "ar": ["الآن", "الان", "أمامي", "امامي", "قدامي", "ماذا ترى", "حولي"],
    },
}

# Common short words ignored when we pick keywords to search in the OCR text.
STOPWORDS = {
    "en": {"what", "does", "did", "the", "that", "this", "there", "was", "were", "is", "are", "say",
           "says", "said", "sign", "written", "text", "read", "door", "just", "passed", "with", "have",
           "where", "which", "here", "there's", "what's"},
    "fr": {"quoi", "que", "qu'est-ce", "est", "était", "dit", "panneau", "écrit", "texte", "porte",
           "cette", "celle", "avec", "dans", "pour", "vient", "passé", "passée", "sur", "les", "des"},
    "ar": {"ماذا", "ما", "هل", "هذه", "هذا", "التي", "الذي", "على", "في", "من", "تقول", "اللافتة",
           "لافتة", "مكتوب", "الباب", "أين", "اين", "يقول", "هنا", "كان", "كانت"},
}

# The assistant must NEVER say something is safe. Any sentence matching one of these
# (in any of the three languages, since models sometimes switch language) is removed.
# Note: "pas sûr" (= not sure) is allowed, so "Je ne suis pas sûr" is kept.
SAFE_PATTERNS = [
    r"\bsafe(ly|ty)?\b", r"\bno danger\b", r"\bdanger[- ]free\b", r"\bhazard[- ]free\b",
    r"\bsans danger\b", r"\bsans risque\b", r"\ben sécurité\b", r"\bsécuritaire\b", r"\bsécurisée?s?\b",
    r"(?<!pas )\bsûre?s?\b",
    r"آمن", r"أمان", r"مأمون", r"لا خطر", r"بدون خطر",
]


def normalize_language(code):
    """Return "en", "fr" or "ar". Unknown codes fall back to English (like the phone app)."""
    code = (code or "").lower()[:2]
    return code if code in LANGUAGE_NAMES else "en"


def not_sure(language, reason=None):
    """'I'm not sure.' in the user's language, plus a short reason if given."""
    text = NOT_SURE[language]
    if reason:
        text += " " + NOT_SURE_REASONS[reason][language]
    return text
