from __future__ import annotations

import json
import math
import re
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from urllib.parse import urlsplit
from urllib.parse import urlunsplit


CONFIG_FIELDS = (
    "assessment_category", "question", "weightage", "close_ended", "mandatory",
    "additional_lookup_sources", "ai_prompt_instructions",
)
AI_FIELDS = ("ai_rating", "ai_evidence_status", "ai_confidence", "ai_supporting_evidence")
EVIDENCE_LABELS = (
    "Assessment question", "Finding", "Evidence classification", "AI confidence",
    "AI rating", "Weighted score", "Sources",
)


def canonical_url(value):
    parts = urlsplit((value or "").strip())
    host = (parts.hostname or "").casefold()
    try:
        port = parts.port
    except ValueError:
        return (value or "").strip().rstrip("/").casefold()
    if port and not ((parts.scheme.casefold() == "http" and port == 80) or
                     (parts.scheme.casefold() == "https" and port == 443)):
        host = f"{host}:{port}"
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.casefold(), host, path, parts.query, ""))


def _same_source_base(source_url, candidate_url):
    """Return whether candidate_url is the canonical URL or a page below it."""
    source = urlsplit(canonical_url(source_url))
    candidate = urlsplit(canonical_url(candidate_url))
    if not source.scheme or not source.netloc or (source.scheme, source.netloc) != (
        candidate.scheme, candidate.netloc
    ):
        return False
    # A query identifies a specific URL rather than a reusable source base.
    if source.query:
        return canonical_url(source_url) == canonical_url(candidate_url)
    base_path = source.path.rstrip("/") or "/"
    candidate_path = candidate.path.rstrip("/") or "/"
    return candidate_path == base_path or (
        base_path == "/" or candidate_path.startswith(base_path + "/")
    )


_LEGAL_SUFFIXES = {
    "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited",
    "liability", "llc", "llp", "plc", "gmbh", "ag", "srl", "spa", "sa", "sas", "sarl", "sasu",
    "bv", "bvba", "nv", "oy", "oyj", "ab", "as", "aps", "ead", "ood", "sro", "spol", "kft", "kg", "se", "pte", "pty",
}


def normalized_legal_name(value):
    words = re.findall(r"[\w]+", str(value or "").casefold(), flags=re.UNICODE)
    compound_suffixes = (("c", "o", "r", "p"), ("i", "n", "c"), ("l", "l", "c"),
                         ("l", "l", "p"), ("p", "l", "c"), ("l", "t", "d"),
                         ("g", "m", "b", "h"), ("s", "p", "a"), ("s", "r", "l"),
                         ("s", "a", "s"), ("s", "a", "s", "u"), ("s", "a"),
                         ("s", "r", "o"), ("s", "p", "o", "l"), ("b", "v"))
    while words:
        if words[-1] in _LEGAL_SUFFIXES:
            words.pop()
            continue
        suffix = next((s for s in compound_suffixes if tuple(words[-len(s):]) == s), None)
        if suffix:
            del words[-len(suffix):]
            continue
        break
    return "".join(words)


def canonical_domain(value):
    raw = str(value or "").strip()
    host = (urlsplit(raw if "://" in raw else "https://" + raw).hostname or "").casefold()
    return host.removeprefix("www.")


def load_contract(crm_assessment: dict):
    raw = crm_assessment.get("result_contract")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"CRM result_contract is invalid JSON: {exc}") from exc
    if isinstance(raw, dict):
        return raw
    raise ValueError("CRM assessment has no result_contract.")


def _output_contract(contract):
    # Current prepared packages contain the collection schema at the root. Earlier
    # packages embed it under output_contract. Both are CRM-authored contracts.
    output = contract.get("output_contract", contract)
    if not isinstance(output, dict):
        raise ValueError("CRM collection result_contract must be a JSON object.")
    return output


def _fieldnames(schema):
    return {f["fieldname"] for f in schema.get("fields", []) if f.get("fieldname")}


def _required(schema):
    return set(schema.get("required", [])) | {
        f["fieldname"] for f in schema.get("fields", [])
        if f.get("required") and f.get("fieldname")
    }


def _same(a, b):
    # JSON values should preserve types; Python considers True == 1, which is not
    # suitable for checking prepared configuration verbatim.
    return type(a) is type(b) and a == b


def prepared_candidate_indices(result, crm_assessment):
    """Return candidates explicitly tied to a prepared CRM Assessment.

    Existing Organization/Lead result contracts carry that identity in the
    assessment.document slot. Product items use crm_assessment_id because the
    assessment.document slot identifies their Product.
    """
    prepared_id = crm_assessment.get("name")
    if not prepared_id:
        return []
    document_type = crm_assessment.get("document_type") or (crm_assessment.get("abm_configuration") or {}).get("document_type")
    indexes = []
    for index, item in enumerate(result.get("assessments", [])):
        if result_assessment_id(item) == prepared_id:
            indexes.append(index)
        elif document_type == "CRM Organization" and (item.get("assessment") or {}).get("document") == prepared_id:
            indexes.append(index)
    return indexes


def result_assessment_id(item):
    """Read the optional CRM Assessment routing ID, wherever supplied."""
    top_level = item.get("crm_assessment_id")
    parent = item.get("assessment") or {}
    nested = parent.get("crm_assessment_id") if isinstance(parent, dict) else None
    if top_level and nested and top_level != nested:
        raise ValueError("Conflicting crm_assessment_id values in result item.")
    return top_level or nested


class _EvidenceParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.labels, self.paragraphs, self.hrefs, self.links = [], [], [], []
        self._p = False
        self._text = ""
        self._strong = False
        self._strong_text = ""
        self._anchor = None

    def handle_starttag(self, tag, attrs):
        if tag == "p":
            self._p, self._text = True, ""
        elif tag == "strong":
            self._strong, self._strong_text = True, ""
        elif tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)
                self.links.append([href, ""])
                self._anchor = len(self.links) - 1

    def handle_data(self, data):
        if self._p:
            self._text += data
            if self._anchor is not None:
                self.links[self._anchor][1] += data
        if self._strong:
            self._strong_text += data

    def handle_endtag(self, tag):
        if tag == "strong":
            label = self._strong_text.strip().rstrip(":")
            if label in EVIDENCE_LABELS:
                self.labels.append(label)
            self._strong = False
        elif tag == "a":
            self._anchor = None
        elif tag == "p" and self._p:
            self.paragraphs.append(self._text.strip())
            self._p = False


def _parse_sources(raw):
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("A question's additional_lookup_sources is invalid JSON.") from exc
    if not isinstance(raw, list):
        raise ValueError("additional_lookup_sources must be an array.")
    return raw


def supplied_sources(crm_assessment):
    values = set()
    source_bases = set()
    prepared_assessments = [crm_assessment]
    prepared_assessments.extend(crm_assessment.get("prepared_assessments") or [])
    root_reference = crm_assessment.get("reference_organization") or {}
    for prepared in prepared_assessments:
        reference = prepared.get("reference_organization") or root_reference
        website = reference.get("website")
        for src in prepared.get("lookup_sources", []):
            source_name = str(src.get("lookup_source") or "").strip().casefold()
            url = src.get("url")
            values.add((source_name, canonical_url(url)))
            if url:
                source_bases.add(canonical_url(url))
            # A prepared "Organization Official Website" association can have
            # no URL. The package's verified reference website is its supplied
            # destination and must not be proposed as a new source.
            if not url and website and source_name == "organization official website":
                values.add((source_name, canonical_url(website)))
                source_bases.add(canonical_url(website))
        for q in prepared.get("assessment_questions", []):
            for src in _parse_sources(q.get("additional_lookup_sources")):
                values.add((str(src.get("source_name") or "").strip().casefold(),
                            canonical_url(src.get("url"))))
                if src.get("url"):
                    source_bases.add(canonical_url(src["url"]))
    return values, source_bases


def _validate_evidence(q, prepared, path):
    raw = q.get("ai_supporting_evidence")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{path}: ai_supporting_evidence must be a non-empty HTML fragment.")
    parser = _EvidenceParser()
    try:
        parser.feed(raw)
        parser.close()
    except Exception as exc:
        raise ValueError(f"{path}: invalid evidence HTML: {exc}") from exc
    if parser.labels != list(EVIDENCE_LABELS):
        raise ValueError(f"{path}: evidence must contain the seven required sections in order.")
    if len(parser.paragraphs) != 4:
        raise ValueError(f"{path}: evidence must use four paragraphs in the required layout.")
    sources_paragraph = parser.paragraphs[3]
    no_source_reported = "no sufficiently reliable public source located" in sources_paragraph.casefold()
    if (not parser.hrefs and not no_source_reported) or any(
        urlsplit(u).scheme not in ("http", "https") or not urlsplit(u).netloc for u in parser.hrefs
    ) or any(text.strip() != href for href, text in parser.links):
        raise ValueError(f"{path}: Sources must link to exact inspected HTTP(S) URLs or explicitly report none located.")
    category = str(prepared.get("assessment_category") or "").strip().casefold()
    if q.get("ai_evidence_status") == "Insufficient" and category.startswith("tender -"):
        source_paragraph = sources_paragraph.casefold()
        for source in _parse_sources(prepared.get("additional_lookup_sources")):
            source_name = str(source.get("source_name") or "").strip()
            if source_name and source_name.casefold() not in source_paragraph:
                raise ValueError(
                    f"{path}: Insufficient Tender evidence must account for supplied source {source_name!r}."
                )
            source_url = source.get("url")
            if source_url and not any(_same_source_base(source_url, href) for href in parser.hrefs):
                raise ValueError(
                    f"{path}: Insufficient Tender evidence must link an inspected URL for supplied source "
                    f"{source_name or source_url!r}."
                )
    expected_question = str(prepared.get("question") or "")
    if expected_question not in parser.paragraphs[0]:
        raise ValueError(f"{path}: first evidence paragraph must contain the exact assessment question.")
    if not parser.paragraphs[1]:
        raise ValueError(f"{path}: the Finding paragraph must not be empty.")

    status, confidence = q.get("ai_evidence_status"), q.get("ai_confidence")
    rating = q.get("ai_rating")
    if status not in ("Supported", "Inferred", "Insufficient"):
        raise ValueError(f"{path}: invalid ai_evidence_status {status!r}.")
    if confidence not in ("Low", "Medium", "High"):
        raise ValueError(f"{path}: invalid ai_confidence {confidence!r}.")
    if isinstance(rating, bool) or not isinstance(rating, (int, float)) or not math.isfinite(rating):
        raise ValueError(f"{path}: ai_rating must be a finite number.")
    if rating < 0 or rating > 1 or round(rating * 10) != rating * 10:
        raise ValueError(f"{path}: ai_rating must use the configured 0.0–1.0 scale in 0.1 increments.")
    narrative = parser.paragraphs[2]
    if status not in narrative or f"AI confidence: {confidence}" not in narrative:
        raise ValueError(f"{path}: narrative classification and confidence must match the AI fields.")
    if status == "Insufficient":
        if rating != 0 or confidence != "Low":
            raise ValueError(f"{path}: Insufficient evidence requires rating 0 and Low confidence.")
        if "AI rating: Not assigned" not in narrative or "Weighted score: Not scored" not in narrative:
            raise ValueError(f"{path}: Insufficient evidence must say Not assigned and Not scored.")
    else:
        rating_match = re.search(r"\bAI rating:\s*([0-9]+(?:\.[0-9]+)?)\b", narrative)
        weighted_match = re.search(
            r"\bWeighted score:\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*([0-9]+(?:\.[0-9]+)?)\b",
            narrative,
        )
        if not rating_match or not weighted_match:
            raise ValueError(f"{path}: supported/inferred evidence must show rating and weighted score.")
        weightage = prepared.get("weightage") or 0
        expected_score = round(float(rating) * float(weightage), 2)
        try:
            displayed_rating = Decimal(rating_match.group(1))
            displayed_score = Decimal(weighted_match.group(1))
            displayed_maximum = Decimal(weighted_match.group(2))
            expected_rating = Decimal(str(rating))
            expected_weightage = Decimal(str(weightage))
            expected_weighted_score = Decimal(str(expected_score))
        except InvalidOperation as exc:
            raise ValueError(f"{path}: evidence rating and weighted score must be numeric.") from exc
        if (displayed_rating != expected_rating
                or displayed_score != expected_weighted_score
                or displayed_maximum != expected_weightage):
            raise ValueError(f"{path}: evidence weighted-score narrative does not match the configured formula.")


def validate_result(result: dict, contract: dict, crm_assessment: dict | None = None,
                    *, organization_fields=None, category_values=None, territory_values=None):
    if not isinstance(contract, dict):
        raise ValueError("CRM result_contract must be a JSON object.")
    output = _output_contract(contract)
    if not isinstance(result, dict):
        raise ValueError("Result must be a JSON object.")
    if set(result) != {"assessments", "assessment_lookup_source"}:
        raise ValueError("Missing required top-level keys or unsupported top-level fields; result must contain exactly assessments and assessment_lookup_source.")
    if not isinstance(result["assessments"], list) or not isinstance(result["assessment_lookup_source"], list):
        raise ValueError("assessments and assessment_lookup_source must be arrays.")
    if crm_assessment is None:
        raise ValueError("Prepared CRM assessment is required for validation.")
    parent_fields = _fieldnames(output["assessments"]["items"]["properties"]["assessment"])
    parent_required = _required(output["assessments"]["items"]["properties"]["assessment"])
    qschema = next(f["child_schema"] for f in output["assessments"]["items"]["properties"]["assessment"]["fields"] if f.get("fieldname") == "assessment_questions")
    qfields, qrequired = _fieldnames(qschema), _required(qschema)
    conf = crm_assessment.get("abm_configuration") or {}
    document_type = crm_assessment.get("document_type") or conf.get("document_type")
    product_mode = document_type == "CRM Product"
    lead_mode = document_type == "CRM Lead"
    doc_schema = None if product_mode else output["assessments"]["items"]["properties"]["document"]
    document_schema_type = (doc_schema.get("doctype") or document_type or "document") if doc_schema else None
    docfields = _fieldnames(doc_schema) if doc_schema else set()
    docrequired = _required(doc_schema) if doc_schema else set()
    prepared_questions = crm_assessment.get("assessment_questions") or []
    allowed_doc_fields = set(organization_fields) if organization_fields is not None else docfields
    valid_territories = set(territory_values) if territory_values is not None else {
        crm_assessment.get("territory")
    } - {None, ""}
    candidates_eligible = 0
    questions_validated = 0
    prepared_assessments = crm_assessment.get("prepared_assessments") or [crm_assessment]
    prepared_by_product = {}
    prepared_by_id = {}
    if product_mode:
        for prepared in prepared_assessments:
            identity = prepared.get("document")
            prepared_id = prepared.get("name")
            if not identity or identity in prepared_by_product or not prepared_id or prepared_id in prepared_by_id:
                raise ValueError("Prepared Product assessments must have unique Product identities and CRM Assessment IDs.")
            prepared_by_product[identity] = prepared
            prepared_by_id[prepared_id] = prepared
        if not prepared_by_product:
            raise ValueError("Product assessment package contains no prepared Product assessments.")
    source_setting = conf.get("enable_abm_source_creation")
    source_creation_enabled = (bool(int(source_setting or 0)) if source_setting is not None
                               else bool(contract.get("source_creation_enabled", False)))
    candidate_identities = []
    seen_products = set()
    prepared_candidate_ids = set(prepared_candidate_indices(result, crm_assessment))
    package_only_lead = lead_mode and bool(int(conf.get("lead_package_only") or 0))
    if len(prepared_candidate_ids) > 1:
        raise ValueError(f"Multiple result candidates claim prepared CRM Assessment {crm_assessment.get('name')}.")
    if package_only_lead and prepared_candidate_ids:
        raise ValueError("Package-only Lead results cannot reference a CRM Assessment created during preparation.")
    if lead_mode and not package_only_lead and len(prepared_candidate_ids) != 1:
        raise ValueError("Lead results must identify exactly one candidate with the prepared crm_assessment_id.")
    qualification_limit = conf.get("qualification_limit")
    if lead_mode and qualification_limit not in (None, "", 0, "0") and len(result["assessments"]) > int(qualification_limit):
        raise ValueError(f"Lead results contain more than the configured qualification limit ({qualification_limit}).")

    for ci, item in enumerate(result["assessments"]):
        path = f"assessments[{ci}]"
        expected_item_fields = {"assessment", "crm_assessment_id"} if product_mode else {"assessment", "document"}
        allowed_item_fields = expected_item_fields | (
            {"crm_assessment_id"} if not product_mode and not package_only_lead else set()
        )
        if (not isinstance(item, dict) or not expected_item_fields.issubset(item)
                or set(item) - allowed_item_fields):
            shape = "assessment only" if product_mode else "assessment and document"
            raise ValueError(f"{path} must contain exactly {shape}.")
        if product_mode and ("crm_assessment_id" not in item or
                             (isinstance(item.get("assessment"), dict) and "crm_assessment_id" in item["assessment"])):
            raise ValueError(f"{path} must route its Product through top-level crm_assessment_id only.")
        candidate_assessment_id = item.get("crm_assessment_id") if product_mode else result_assessment_id(item)
        if package_only_lead and candidate_assessment_id:
            raise ValueError(f"{path} must not include crm_assessment_id for a package-only Lead run.")
        if candidate_assessment_id is not None and (not isinstance(candidate_assessment_id, str)
                                                     or not candidate_assessment_id.strip()):
            raise ValueError(f"{path}.crm_assessment_id must be a non-empty CRM Assessment ID.")
        allowed_parent_fields = parent_fields if product_mode else parent_fields | {"crm_assessment_id"}
        a = item["assessment"]
        is_prepared_candidate = ci in prepared_candidate_ids
        candidate_prepared = prepared_by_id.get(candidate_assessment_id) if product_mode else crm_assessment
        if product_mode:
            if not candidate_prepared:
                raise ValueError(f"{path} refers to an unexpected Product assessment.")
            product_identity = candidate_prepared["document"]
            if a.get("document") != product_identity:
                raise ValueError(f"{path} Product identity does not match its CRM Assessment ID.")
            if product_identity in seen_products:
                raise ValueError(f"{path} duplicates Product assessment {product_identity}.")
            seen_products.add(product_identity)
        prepared_questions = candidate_prepared.get("assessment_questions") or []
        prepared_values = {k: candidate_prepared.get(k) for k in parent_fields if k != "assessment_questions"}
        doc = {} if product_mode else item["document"]
        if not isinstance(a, dict) or set(a) - allowed_parent_fields or parent_fields - set(a) or not parent_required.issubset(a):
            raise ValueError(f"{path}.assessment has missing or unsupported parent fields.")
        for k, expected in prepared_values.items():
            if k == "document" and is_prepared_candidate and a.get(k) == crm_assessment.get("name"):
                continue
            if k == "crm_assessment_id":
                continue
            if not _same(a.get(k), expected):
                raise ValueError(f"{path}.assessment.{k} must match the prepared assessment.")
        if (not product_mode and a.get("document_type") == "CRM Organization"
                and prepared_values.get("document") in (None, "")
                and a.get("document") not in (None, "") and not is_prepared_candidate):
            raise ValueError(f"{path}.assessment.document must be empty for a proposed Organization.")
        if not isinstance(doc, dict):
            raise ValueError(f"{path}.document must be an object.")
        if document_type == "CRM Organization":
            candidate_name = normalized_legal_name(doc.get("organization_name"))
            candidate_domain = canonical_domain(doc.get("website"))
            if candidate_name or candidate_domain:
                for prior_name, prior_domain in candidate_identities:
                    if (candidate_name and candidate_name == prior_name) or (candidate_domain and candidate_domain == prior_domain):
                        raise ValueError(f"{path} duplicates another candidate by normalized organization name or website domain.")
                candidate_identities.append((candidate_name, candidate_domain))
        if lead_mode:
            email = str(doc.get("email") or "").strip().casefold()
            person_name = normalized_legal_name(" ".join(
                part for part in (doc.get("first_name"), doc.get("last_name")) if part
            ) or doc.get("lead_name"))
            organization = str(doc.get("organization") or "").strip().casefold()
            identity = (email, person_name, organization)
            if email or person_name:
                for prior_email, prior_name, prior_org in candidate_identities:
                    if ((email and email == prior_email)
                            or (person_name and person_name == prior_name and organization == prior_org)):
                        raise ValueError(f"{path} duplicates another Lead candidate by email or organization-scoped name.")
                candidate_identities.append(identity)
        if not product_mode and (not docrequired.issubset(doc) or set(doc) - allowed_doc_fields):
            raise ValueError(f"{path}.document has missing or non-writable {document_schema_type} fields.")
        if doc_schema:
            for field in doc_schema.get("fields", []):
                fieldname = field.get("fieldname")
                values = field.get("valid_values")
                if fieldname in doc and values and doc[fieldname] not in values:
                    raise ValueError(f"{path}.document.{fieldname} must be one of the configured CRM values: {values}.")
        if any(k in doc for k in ("name", "doctype", "owner", "creation", "modified")):
            raise ValueError(f"{path}.document must not include Frappe identifiers or system fields.")
        if lead_mode:
            reference_doctype = candidate_prepared.get("reference_doctype")
            reference_document = candidate_prepared.get("reference_document")
            if reference_doctype != "CRM Organization" or not reference_document:
                raise ValueError(f"{path}: prepared Lead assessment must reference its CRM Organization.")
            reference_org = crm_assessment.get("reference_organization") or {}
            expected_organization = reference_org.get("organization_name") or reference_document
            if doc.get("organization") != expected_organization:
                raise ValueError(f"{path}.document.organization must equal the prepared Organization reference.")
            if a.get("document") not in (None, ""):
                raise ValueError(f"{path}.assessment.document must be empty until the Lead is created.")
        if not isinstance(a["assessment_questions"], list) or len(a["assessment_questions"]) != len(prepared_questions):
            raise ValueError(f"{path} must contain the same question count as the prepared assessment.")
        if not a["assessment_questions"]:
            raise ValueError(f"{path} must contain prepared question rows.")
        weighted_total, mandatory_negative = 0.0, False
        for qi, (q, p) in enumerate(zip(a["assessment_questions"], prepared_questions)):
            qp = f"{path}.assessment_questions[{qi}]"
            if not isinstance(q, dict) or set(q) != qfields or not qrequired.issubset(q):
                raise ValueError(f"{qp} has missing or unsupported question fields.")
            for key in CONFIG_FIELDS:
                if not _same(q.get(key), p.get(key)):
                    raise ValueError(f"{qp}.{key} differs from prepared configuration.")
            _validate_evidence(q, p, qp)
            questions_validated += 1
            weighted_total += round(float(q["ai_rating"] or 0) * float(q["weightage"] or 0), 2)
            mandatory_negative |= bool(q.get("mandatory")) and float(q["ai_rating"] or 0) == 0
        candidate_config = candidate_prepared.get("abm_configuration") or conf
        candidate_threshold = float(candidate_config.get("qualification_threshold") or 0)
        candidate_mandatory_rule = bool(int(candidate_config.get("set_0_score_on_unqualified_mandatory_question") or 0))
        if round(weighted_total, 2) >= candidate_threshold and not (candidate_mandatory_rule and mandatory_negative):
            candidates_eligible += 1

    # Check source records against the actual CRM-authored schema and all supplied sources.
    source_schema = output["assessment_lookup_source"]["items"]
    source_fields = _fieldnames(source_schema)
    source_required = _required(source_schema)
    supplied, supplied_bases = supplied_sources(crm_assessment)
    categories = set(category_values) if category_values is not None else None
    territories = valid_territories
    seen_urls = set()
    if result["assessment_lookup_source"] and not source_creation_enabled:
        raise ValueError("CRM configuration disables lookup-source creation; assessment_lookup_source must be empty.")
    for i, src in enumerate(result["assessment_lookup_source"]):
        path = f"assessment_lookup_source[{i}]"
        if not isinstance(src, dict) or set(src) - source_fields or not source_required.issubset(src):
            raise ValueError(f"{path} does not match Assessment Lookup Source metadata.")
        name, url = src.get("source_name"), src.get("url")
        if not isinstance(name, str) or not name.strip() or not isinstance(url, str):
            raise ValueError(f"{path} requires source_name and url.")
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"{path}.url must be an absolute HTTP(S) URL.")
        sig = (name.strip().casefold(), canonical_url(url))
        url_sig = canonical_url(url)
        matching_base = next(
            (base for base in sorted(supplied_bases) if _same_source_base(base, url)),
            None,
        )
        if sig in supplied or url_sig in {s[1] for s in supplied} or url_sig in seen_urls:
            raise ValueError(f"{path} duplicates a supplied or proposed lookup source.")
        if matching_base:
            raise ValueError(
                f"{path}.url points to a page beneath supplied canonical source URL {matching_base!r}; "
                "it cannot be added as a new lookup-source master."
            )
        seen_urls.add(url_sig)
        for field, child_field, known in (("applicable_territories", "territory", territories),
                                          ("applicable_assessment_categories", "assessment_category", categories)):
            rows = src.get(field) or []
            if not isinstance(rows, list):
                raise ValueError(f"{path}.{field} must be an array.")
            for row in rows:
                if not isinstance(row, dict) or set(row) != {child_field}:
                    raise ValueError(f"{path}.{field} rows must contain only {child_field}.")
                if known is not None and row[child_field] not in known:
                    raise ValueError(f"{path}.{field} contains unknown CRM value {row[child_field]!r}.")

    limit = conf.get("qualification_limit")
    if product_mode and seen_products != set(prepared_by_product):
        missing = sorted(set(prepared_by_product) - seen_products)
        raise ValueError(f"Product result omits prepared Product assessments: {missing}.")
    if not product_mode and limit is not None and candidates_eligible > int(limit):
        raise ValueError(f"Result has {candidates_eligible} qualification-eligible candidates; CRM limit is {limit}.")
    return {"candidate_count": len(result["assessments"]),
            "qualification_eligible_count": candidates_eligible,
            "questions_validated": questions_validated,
            "new_lookup_source_count": len(result["assessment_lookup_source"]),
            "checks_performed": ["collection shape", "prepared assessment identity", "question configuration and order",
                                 "AI field values and evidence format", "Organization writable fields",
                                 "source metadata and duplicates", "qualification configuration"]}
