"""Phone numbers typed into investigators' names and affiliations are taken out when a trial is served (oxjob #3255)."""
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
    if out == text:
        return text
    out = re.sub(rf"(?i)\b{_LABEL}\b\.?[ \t]*:?[ \t]*(?=[,;]|$)", "", out)   # a label left with no number
    out = re.sub(r"\s{2,}", " ", out)
    out = re.sub(r"([,;])(?:\s*[,;])+", r"\1", out)
    out = re.sub(r"\s+([,;.)])", r"\1", out)
    return re.sub(r"^[\s,;:\-–/]+|[\s,;:\-–/(]+$", "", out)
