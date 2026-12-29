"""Phone numbers typed into a trial's names are taken out when it is served: strip_phones for investigators (oxjob #3255),
strip_sure_phones for sites, sponsors and secondary IDs (oxjob #3326)."""
import re

_SEP = r"(?:[ \t\-/()（）+]|\.(?=\d))"          # a dot only between digits, so "129. 08035" stays two runs
_RUN = rf"[+＋(（]?[ \t]*\d(?:{_SEP}*\d)*"
_LABEL = (r"(?:tel|tél|telephone|téléphone|telefon|telefone|telefono|teléfono|tfno|tlf|phone|ph|fax|mob|mobile|cell|"
          r"cellphone|handy|gsm|telefax)")
_EXT = r"(?:[ \t]*(?:ext|extn|extension|poste|ramal|x|#)\.?[ \t]*:?[ \t]*\d{1,6})?"
_LABELED = re.compile(rf"(?i)\b{_LABEL}\b\.?[ \t]*(?:no\.?|number|nr\.?)?[ \t]*[:：.\-]?[ \t]*({_RUN}){_EXT}")
_BARE = re.compile(rf"(?i)({_RUN}){_EXT}")
_NOT_A_PHONE_BEFORE = re.compile(r"(?i)(?:box|postbus|bus|pmid|doi|nr|no|grant|org|cp|bp|apartado|cep|zip|npi|nip|iorg|irb|cpf|ssn|cs)\W{0,3}$")
_NOT_A_PHONE = re.compile(r"^(?:\d{5}-\d{4}|\d{1,4}[-/]\d{1,4}\s+\d{4,5}|\d{1,4}/\d{1,5}-\d{1,5})$")  # ZIP+4; 17-19 60389; 329/977-986


def _digits(s):
    return sum(c.isdigit() for c in s)


def _bare(m, min_digits):
    run = m.group(1).strip()
    if _digits(run) < min_digits or _NOT_A_PHONE.match(run) or _NOT_A_PHONE_BEFORE.search(m.string[:m.start()]):
        return m.group(0)
    return " "


def strip_phones(text, min_digits=9):
    """text without the phone numbers in it. A labeled number (Tel:, Phone, Fax ...) of 6+ digits goes; so does an
    unlabeled run of min_digits+ digits (7 for a name, where no postcode sits) unless it reads as a ZIP+4, a house
    number before a postcode, pages, or follows Box, PMID, NPI and the like; an entry that is only a number goes whole
    (a phone or a personal ID number such as 46873584K)."""
    if not text or not any(c.isdigit() for c in text):
        return text
    out = _LABELED.sub(lambda m: " " if _digits(m.group(1)) >= 6 else m.group(0), text)
    out = _BARE.sub(lambda m: _bare(m, min_digits), out)
    if _digits(out) >= 7 and sum(c.isalpha() for c in out) < 3:
        out = ""
    return text if out == text else _tidy(out)


def _tidy(out):
    """What is left once a number is out: no label without its number, no doubled or dangling punctuation."""
    out = re.sub(rf"(?i)\b{_LABEL}\b\.?[ \t]*:?[ \t]*(?=[,;]|$)", "", out)
    out = re.sub(r"\s{2,}", " ", out)
    out = re.sub(r"([,;])(?:\s*[,;])+", r"\1", out)
    out = re.sub(r"\s+([,;.)])", r"\1", out)
    return re.sub(r"^[\s,;:\-–/]+|[\s,;:\-–/(]+$", "", out)


# Sites, sponsors and secondary IDs are full of numbers that only look like phones: "1160.25.49012 Boehringer Ingelheim
# Investigational Site" (strip_phones would cut 67,000 site entries, and EudraCT numbers from secondary_ids). So here a
# number goes only when a label says so; in a name, also when it starts with + and a country code, is a French
# 0x xx xx xx xx or a 0xx-xxxxxxx after a word, or runs to 10-15 digits with no other label. Read on every served name.
_SURE_LABELED = re.compile(
    r"(?i)(?<![\w\-])(?:tel|tél|telephone|téléphone|telefon|telefone|telefono|teléfono|tfno|tlf|phone|fax|telefax|ext)\b\.?"
    rf"[ \t]*(?:no\.?|number|nr\.?)?[ \t]*[:：.]?[ \t]*({_RUN}){_EXT}")
_SURE_IN_NAME = re.compile(rf"(?i)(?<![\w/])([+＋][ \t]*\(?\d(?:{_SEP}*\d)*){_EXT}"
                           rf"|(?<![\d.])(0\d(?:[ .]\d\d){{4}})(?![ .]?\d){_EXT}"
                           r"|(?<=[^\W\d] )(0\d\d-\d{7,8})(?!\d)"
                           r"|(?<![\w.\-/#])(\d{10,15})(?![\w.\-/])")
_OTHER_NUMBER_BEFORE = re.compile(r"(?i)\b(?:npi|nip|bpin|regon|nit|number|no|nr)\W{0,3}$")


def _sure(m):
    run = next(g for g in m.groups() if g)
    enough = _digits(run) >= (7 if m.re is _SURE_LABELED else 9)
    return " " if enough and not _OTHER_NUMBER_BEFORE.search(m.string[:m.start()]) else m.group(0)


def strip_sure_phones(text, is_name=True):
    """text without the numbers that are certainly phones; "" when nothing else is left. is_name=False for an
    identifier, where only a labeled number goes."""
    if not text or not any(c.isdigit() for c in text):
        return text
    out = _SURE_LABELED.sub(_sure, text)
    if is_name:
        out = _SURE_IN_NAME.sub(_sure, out)
    return text if out == text else _tidy(out)
