from __future__ import annotations
import argparse, json, sys
from pathlib import Path
from urllib.parse import urlsplit
from .config import load_config
from .frappe import FrappeClient
from .crm import CRMService
from .package import build_package, zip_package, safe_id, timestamp_utc
from .collect import collect
from .confirm import confirm


_PRODUCT_PACKAGE_CONTEXT = """PRODUCT FOLLOW-UP PACKAGE CONTEXT
The `reference_organization` object in crm_assessment.json is the available CRM account context for this Product follow-up. Do not claim to have reviewed previous Organization-assessment findings unless those findings are actually included in the package. When detailed prior findings are unavailable, verify facts needed for each Product assessment independently using reliable sources. Distinguish conflicting company facts, check entity and date, and explain which evidence supports the conclusion.

For any header-level lookup source named `Organization Official Website` whose URL is null or empty, use `reference_organization.website` as that supplied source's destination when it contains a usable website. Treat it as already supplied and do not return that website as a new lookup-source proposal. If no usable website is present, do not invent a URL.
"""

_PRODUCT_QUALIFICATION_INSTRUCTIONS = [
    "Each prepared Product CRM Assessment has its own abm_configuration, including qualification_threshold, set_0_score_on_unqualified_mandatory_question, and qualification_limit.",
    "Use each result item's crm_assessment_id to find the matching entry in prepared_assessments when that array is present; for a single-Product package without the array, match it to the root CRM Assessment by name. Apply only that assessment's qualification configuration. Never apply the primary assessment's threshold to every Product.",
    "Return exactly one result for every prepared Product CRM Assessment, regardless of qualification outcome. qualification_limit must not filter, omit, or reduce the prepared Product assessment rows.",
    "CRM and Collect remain responsible for applying each prepared assessment's configured qualification logic. Do not calculate scores or omit Product results based on qualification.",
    "If a supplied header-level source named Organization Official Website has a null URL, use reference_organization.website as its destination when usable; it remains supplied and must not be proposed as new. Do not invent a URL if no usable website is present.",
]


def _product_package_contract(raw_contract):
    """Remove single-template qualification values from a Product batch contract."""
    contract = json.loads(raw_contract) if isinstance(raw_contract, str) else dict(raw_contract)
    output = contract.get("output_contract", contract)
    items = output["assessments"]["items"]
    assessment = items["properties"]["assessment"]
    owners = (items, assessment)
    obsolete = (
        "configured qualification threshold:",
        "configured qualification_limit:",
        "apply set_0_score_on_unqualified_mandatory_question exactly as configured:",
    )
    for owner in owners:
        instructions = owner.get("instructions", [])
        if isinstance(instructions, str):
            instructions = [instructions]
        instructions = [
            instruction for instruction in instructions
            if not any(marker in instruction.casefold() for marker in obsolete)
            and instruction not in _PRODUCT_QUALIFICATION_INSTRUCTIONS
        ]
        instructions.extend(_PRODUCT_QUALIFICATION_INSTRUCTIONS)
        owner["instructions"] = instructions
    return json.dumps(contract, ensure_ascii=False)


def _product_package_prompt(master_prompt, prepared_assessments):
    has_null_official_website = any(
        source.get("lookup_source") == "Organization Official Website"
        and not source.get("url")
        for prepared in prepared_assessments
        for source in (prepared.get("lookup_sources") or [])
    )
    context = _PRODUCT_PACKAGE_CONTEXT
    if not has_null_official_website:
        context = context.split("\n\nFor any header-level lookup source", 1)[0]
    return context + "\n\nPRODUCT-SPECIFIC MASTER PROMPTS\n" + (master_prompt or "")


def _reference_organization(crm, organization, record=None):
    if not organization:
        return None
    record = record or crm.api.get_doc(crm.doctypes["organization"], organization)
    fields = ("name", "organization_name", "website", "linkedin", "company_description", "territory", "industry")
    return {field: record.get(field) for field in fields}


def _prepared_source_rows(parent, reference_organization, territory):
    header = parent.get("lookup_sources") or []
    if not isinstance(header, list):
        raise ValueError("CRM prepared header lookup_sources must be an array.")
    website_rows = [row for row in header if row.get("lookup_source") == "Organization Official Website"]
    if len(website_rows) != 1:
        raise ValueError("CRM prepared assessment must contain exactly one existing Organization Official Website source row.")
    website = reference_organization.get("website")
    if website and not _usable_url(website):
        raise ValueError("reference_organization.website is not a usable HTTP(S) URL.")
    if website:
        website_rows[0]["url"] = website

    header_seen = set()
    for index, row in enumerate(header, 1):
        identity = row.get("lookup_source")
        if not identity:
            raise ValueError(f"CRM prepared header source {index} has no lookup_source identity.")
        if identity in header_seen:
            raise ValueError(f"CRM prepared header sources repeat identity {identity!r}.")
        header_seen.add(identity)
        if row.get("url") and not _usable_url(row["url"]):
            raise ValueError(f"CRM prepared header source {identity!r} has an invalid URL.")
        if identity != "Organization Official Website" and not row.get("url"):
            raise ValueError(f"CRM prepared header source {identity!r} has no URL.")

    question_validation = []
    categories = {}
    for index, question in enumerate(parent.get("assessment_questions") or [], 1):
        category = question.get("assessment_category")
        if not category:
            raise ValueError(f"CRM prepared question {index} has no assessment_category.")
        raw = question.get("additional_lookup_sources") or "[]"
        if isinstance(raw, str):
            try:
                sources = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Question {category!r} additional_lookup_sources is invalid JSON.") from exc
        else:
            sources = raw
        if not isinstance(sources, list):
            raise ValueError(f"Question {category!r} additional_lookup_sources must be an array.")
        categories.setdefault(category, {})
        seen = set()
        identities = []
        for source_index, source in enumerate(sources, 1):
            if not isinstance(source, dict):
                raise ValueError(f"Question {category!r} source {source_index} is not an object.")
            identity = source.get("source_name") or source.get("lookup_source")
            if not identity:
                raise ValueError(f"Question {category!r} source {source_index} has no source identity.")
            if identity in seen:
                raise ValueError(f"Question {category!r} repeats source identity {identity!r}.")
            seen.add(identity)
            if source.get("url") and not _usable_url(source["url"]):
                raise ValueError(f"Question {category!r} source {identity!r} has an invalid URL.")
            if not source.get("url"):
                raise ValueError(f"Question {category!r} source {identity!r} has no URL.")
            identities.append(identity)
            categories.setdefault(category, {})[identity] = source.get("url")
        question_validation.append({
            "idx": index, "assessment_category": category,
            "source_names": identities,
            "source_count": len(identities),
            "source_population_status": "populated" if identities else "no_sources_populated",
        })

    category_validation = []
    for category, source_map in categories.items():
        names = sorted(source_map)
        linked_in = [name for name in names if "linkedin" in name.casefold()]
        category_validation.append({
            "assessment_category": category,
            "sources": [{"source_name": name, "url": source_map[name]} for name in names],
            "status": "populated" if names else "no_sources_populated",
            "linkedin_source_present": bool(linked_in),
            "territory_resolution": territory,
            "validation_message": ("Sources were populated by CRM prepare_assessment for this territory."
                                   if names else "No sources were populated by CRM for this category and territory; inspect Assessment Category mappings and CRM preparation."),
        })
    return {
        "territory": territory,
        "header_sources": header,
        "categories": category_validation,
        "questions": question_validation,
        "website_source": {
            "status": "populated" if website else "missing",
            "field": "CRM Organization.website", "url": website,
            "message": None if website else "No CRM Organization website is available; the source URL was not invented.",
        },
        "company_linkedin": {
            "status": "available_in_crm" if reference_organization.get("linkedin") else "not_set_in_crm",
            "url": reference_organization.get("linkedin"),
            "research_source_mapped": any(row["linkedin_source_present"] for row in category_validation),
        },
        "source_resolution": "CRM prepare_assessment category mappings; no template source reads or standalone lookup-source API calls",
    }


def _usable_url(value):
    try:
        parsed = urlsplit(value.strip())
    except (AttributeError, ValueError):
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _lead_question_validation(parent):
    questions = parent.get("assessment_questions") or []
    if not questions:
        raise ValueError("CRM Lead template returned no assessment questions.")
    total = sum(float(row.get("weightage") or 0) for row in questions)
    if round(total, 6) != 100:
        raise ValueError(f"CRM Lead question weights total {total:g}; expected 100.")
    contact = [row for row in questions if "public engagement" in str(row.get("assessment_category") or "").casefold()]
    if len(contact) != 1:
        raise ValueError("CRM Lead template must have exactly one Public Engagement/contactability question.")
    row = contact[0]
    instructions = str(row.get("ai_prompt_instructions") or "").casefold()
    if not bool(int(row.get("mandatory") or 0)):
        raise ValueError(f"Question {row.get('assessment_category')} must be mandatory for Lead contactability.")
    for required in ("linkedin", "insufficient", "low"):
        if required not in instructions:
            raise ValueError(f"Question {row.get('assessment_category')} instructions omit {required!r} handling.")
    master = str(parent.get("master_prompt") or "").casefold()
    if "linkedin" not in master or "first" not in master:
        raise ValueError("CRM Lead master prompt must retain its LinkedIn-first stakeholder research instruction.")
    evidence_rows = [q for q in questions if "evidence quality" in str(q.get("assessment_category") or "").casefold()]
    return {
        "status": "valid", "question_count": len(questions), "weight_total": total,
        "question_order": [q.get("assessment_category") for q in questions],
        "weights": [q.get("weightage") for q in questions],
        "mandatory_flags": [q.get("mandatory") for q in questions],
        "contactability_question": row.get("assessment_category"),
        "contactability_weight": row.get("weightage"),
        "evidence_quality_weight": evidence_rows[0].get("weightage") if len(evidence_rows) == 1 else None,
        "master_prompt_linkedin_first": True,
    }


def _lead_result_contract(raw_contract, metadata, template_cfg, products, *, package_only):
    contract = json.loads(raw_contract) if isinstance(raw_contract, str) else dict(raw_contract)
    output = contract.get("output_contract", contract)
    try:
        items = output["assessments"]["items"]
        properties = items["properties"]
        assessment_schema = properties["assessment"]
        document_schema = properties["document"]
        assessment_instructions = assessment_schema.setdefault("instructions", [])
        item_instructions = items.setdefault("instructions", [])
        fields = document_schema["fields"]
        required = document_schema.setdefault("required", [])
    except (KeyError, TypeError) as exc:
        raise ValueError("CRM Lead result contract is missing the expected assessments[].document schema.") from exc
    if not isinstance(fields, list) or not isinstance(required, list):
        raise ValueError("CRM Lead document contract fields/required must be arrays.")
    metadata_fields = {field.get("fieldname"): field for field in metadata.get("fields", [])
                       if isinstance(field, dict) and field.get("fieldname")}
    document_fields = {field.get("fieldname"): field for field in fields if isinstance(field, dict)}
    fieldnames = {"organization", "custom_products", "linkedin", "custom_linkedin",
                  "email", "mobile_no", "phone", "job_title"}
    missing_live = fieldnames - set(metadata_fields)
    missing_contract = fieldnames - set(document_fields)
    if missing_live:
        raise ValueError(f"CRM Lead metadata is missing fields required by Lead preparation: {sorted(missing_live)}.")
    if missing_contract:
        raise ValueError(f"CRM result_contract omits live CRM Lead fields: {sorted(missing_contract)}.")
    if metadata_fields["custom_products"].get("fieldtype") != "Data":
        raise ValueError("CRM Lead.custom_products must remain a Data field.")
    if metadata_fields["organization"].get("fieldtype") not in {"Data", "Link"}:
        raise ValueError("CRM Lead.organization must be a Data or Link field.")
    order = [field.get("fieldname") for field in metadata.get("fields", []) if isinstance(field, dict)]
    if not order.index("linkedin") < order.index("email") < order.index("custom_linkedin"):
        raise ValueError("Live CRM Lead metadata does not distinguish Organization linkedin from individual custom_linkedin.")
    document_fields["linkedin"]["description"] = "Organization/company LinkedIn page only; not the individual's profile."
    document_fields["custom_linkedin"]["required"] = True
    document_fields["custom_linkedin"]["description"] = (
        "Verified individual public professional LinkedIn profile URL. Required for a qualified Lead; never put a company page here."
    )
    document_fields["custom_products"]["description"] = (
        "Comma-separated products with positive, evidence-supported individual fit in this configured order: "
        + ", ".join(products) + ". Leave empty only when no product fit is established; such a candidate must not qualify."
    )
    document_fields["email"]["description"] = "Verified official business email only; never infer or guess an address."
    document_fields["mobile_no"]["description"] = "Verified publicly published business mobile only; no private personal number."
    document_fields["phone"]["description"] = "Verified publicly published business telephone only; no private personal number."
    document_fields["job_title"]["description"] = "Current verified job title at the prepared Organization."
    for name in ("custom_products", "custom_linkedin"):
        if name not in required:
            required.append(name)

    obsolete = "include the exact prepared crm assessment id"
    for owner, key in ((items, "instructions"), (assessment_schema, "instructions")):
        instructions = owner.get(key) or []
        if isinstance(instructions, str):
            instructions = [instructions]
        if not isinstance(instructions, list):
            raise ValueError(f"CRM Lead result_contract {key} must be an array of instructions.")
        if package_only:
            owner[key] = [row for row in instructions
                          if obsolete not in str(row).casefold() and "crm_assessment_id" not in str(row).casefold()]
        else:
            owner[key] = instructions
    lead_org_instruction = (
        "Set document.organization to reference_organization.name, the CRM Organization ID."
        if metadata_fields["organization"].get("fieldtype") == "Link"
        else "Set document.organization to reference_organization.organization_name, the CRM Organization name."
    )
    qualification_rules = [
        "For every qualified Lead, document.custom_products must be a comma-separated list of positive evidence-supported product fits in this configured order: " + ", ".join(products) + ". Do not infer fit from job title. A candidate with no established positive product fit must not qualify.",
        "Use custom_linkedin for a verified individual LinkedIn profile. The linkedin field is reserved for an Organization/company profile.",
        "Populate email, mobile_no, phone, and job_title only from verifiable public professional or company sources. Never guess contact details or include private personal contact information.",
        lead_org_instruction,
        "Do not return candidates who fail a configured mandatory question, including the mandatory LinkedIn contactability question.",
        "Preserve every configured question in the supplied order with its exact weightage, mandatory flag and ai_prompt_instructions. Provide evidence for every question and do not write CRM-calculated score fields.",
    ]
    if package_only:
        qualification_rules.extend([
            "This is a package-only Lead preparation; no CRM Assessment was created. Do not return crm_assessment_id.",
            "Each returned qualified Lead receives a new CRM Assessment during Confirm; set assessment.document empty or null and retain reference_doctype/reference_document for the prepared Organization.",
        ])
    else:
        qualification_rules.append(
            "Include the exact prepared CRM Assessment ID in top-level crm_assessment_id for exactly one result item so Confirm updates that prepared Assessment; other qualified Leads create new Assessments."
        )
    for owner in (items, assessment_schema):
        instructions = owner.setdefault("instructions", [])
        if isinstance(instructions, str):
            instructions = [instructions]
            owner["instructions"] = instructions
        for rule in qualification_rules:
            if rule not in instructions:
                instructions.append(rule)
    threshold = template_cfg.get("qualification_threshold")
    limit = template_cfg.get("qualification_limit")
    combined = "\n".join(str(row) for row in items["instructions"] + assessment_schema["instructions"])
    if threshold is None or limit is None or str(float(threshold)) not in combined or str(limit) not in combined:
        raise ValueError("CRM result contract qualification threshold/limit do not match ABM Settings.")
    if package_only:
        properties.pop("crm_assessment_id", None)
    return json.dumps(contract, ensure_ascii=False), {
        "status": "valid", "doctype": "CRM Lead",
        "products_field": "custom_products", "configured_products_order": products,
        "individual_linkedin_field": "custom_linkedin", "company_linkedin_field": "linkedin",
        "contact_fields": ["job_title", "email", "mobile_no", "phone"],
        "qualification_threshold": threshold, "qualification_limit": limit,
        "prepared_assessment_id_required": not package_only,
    }


def _prepare_lead_package(args, cfg, crm, settings, organization, organization_record,
                          template, template_cfg, territory):
    if organization_record.get("name") != organization:
        raise ValueError(f"CRM returned a mismatched Organization for {organization!r}.")
    reference = _reference_organization(crm, organization, organization_record)
    existing_parent = crm.find_prepared_lead_assessment(
        organization, template, getattr(args, "assessment_id", None)
    )
    package_only = existing_parent is None
    if existing_parent:
        parent = existing_parent
        prepared = {"prepared_from_template": parent.get("prepared_from_template") or template}
    else:
        parent, prepared = crm.prepare_assessment(
            template, territory, "lead", organization=organization,
            template_config=template_cfg, persist=False,
        )
    parent = dict(parent)
    if package_only:
        parent.pop("name", None)
    parent["prepared_from_template"] = prepared.get("prepared_from_template") or template
    territory = parent.get("territory") or territory
    parent["reference_organization"] = reference
    parent["abm_configuration"] = {
        key: template_cfg[key] for key in (
            "document_type", "document", "disable_document_creation",
            "qualification_threshold", "set_0_score_on_unqualified_mandatory_question",
            "qualification_limit", "enable_abm_source_creation",
        ) if key in template_cfg
    }
    if package_only:
        parent["abm_configuration"]["lead_package_only"] = 1
    else:
        parent["abm_configuration"].pop("lead_package_only", None)
    parent["abm_configuration"]["document_type"] = crm.doctypes["lead"]
    source_validation = _prepared_source_rows(parent, reference, territory)
    question_validation = _lead_question_validation(parent)
    product_rows = [row for row in settings.get("assessment_templates", [])
                    if row.get("document_type") == crm.doctypes["product"] and row.get("document")]
    products = [row["document"] for row in product_rows]
    if not products or len(products) != len(set(products)):
        raise ValueError("ABM Settings must contain a unique, ordered CRM Product list for Lead product mapping.")
    lead_metadata = crm.api.get_doc("DocType", crm.doctypes["lead"])
    contract, contract_validation = _lead_result_contract(
        parent.get("result_contract"), lead_metadata, template_cfg, products,
        package_only=package_only,
    )
    parent["result_contract"] = contract
    parent["lead_source_validation"] = source_validation
    parent["lead_question_validation"] = question_validation
    parent["lead_contract_validation"] = contract_validation

    organization_rows = [row for row in settings.get("assessment_templates", [])
                         if row.get("document_type") == crm.doctypes["organization"]]
    organization_template = organization_rows[0].get("assessment_template") if len(organization_rows) == 1 else None
    parent["prior_organization_assessment"] = crm.prior_organization_assessment(
        organization, organization_template
    )
    categories = crm.assessment_categories(parent)
    # No CRM document is created or updated in this Lead preparation path.
    assessment_id = safe_id(parent.get("name") or f"LEAD-{organization}")
    output_root = args.out or Path(cfg.get("package", {}).get("output_dir", "runs"))
    run_folder = output_root / assessment_id / timestamp_utc()
    package_dir = run_folder / "package"
    build_package(package_dir, parent, None, categories)
    zip_path = run_folder / f"{assessment_id}.zip"
    zip_package(package_dir, zip_path)
    populated = sum(row["status"] == "populated" for row in source_validation["categories"])
    print(f"Lead target Organization: {organization}")
    print(f"Run folder: {run_folder}")
    print(f"Package directory: {package_dir}")
    print(f"Package ZIP: {zip_path}")
    print(f"Mode: lead; template: {template}; territory: {territory}")
    print(f"Lead question source population: {populated}/{len(source_validation['categories'])} categories")
    print(f"Organization website source: {source_validation['website_source']['status']}")
    print(f"Prior Organization assessment: {parent['prior_organization_assessment']['status']}")
    print("CRM writes during package preparation: none")

def build_parser():
    p = argparse.ArgumentParser(prog="abm", description="LMNAs Account-Based Marketing CLI")
    p.add_argument("--config", help="Path to abm.toml")
    sub = p.add_subparsers(dest="command", required=True)

    prep = sub.add_parser("prepare", help="Create CRM assessment and research package")
    prep.add_argument("--org", nargs="?", const="__DISCOVER__", required=True,
                      help="No value: organization discovery; value: existing Organization")
    mode = prep.add_mutually_exclusive_group()
    mode.add_argument("--lead", action="store_true",
                      help="Lead discovery for the Organization supplied to --org")
    mode.add_argument("--product", nargs="?", const="__ALL__",
                      help="Product assessment for --org: specify a Product name, or omit the name to prepare all configured Products")
    prep.add_argument("--template", help="Override the ABM Settings default template")
    prep.add_argument("--assessment-id", help="Use this existing prepared CRM Lead Assessment")
    prep.add_argument("--out", type=Path, help="Override package output directory")

    col = sub.add_parser("collect", help="Validate a research result against the packaged CRM contract")
    col.add_argument("--package", required=True, type=Path, help="Directory containing the three package JSON files")
    col.add_argument("--result", required=True, type=Path, help="result.json or ZIP containing result.json")
    col.add_argument("--out", type=Path, help="Output directory for validation report")

    con = sub.add_parser("confirm", help="Preview or import a previously validated result")
    con.add_argument("--package", required=True, type=Path, help="Run folder containing package/ and collected/, or the package directory")
    con.add_argument("--apply", action="store_true", help="Perform CRM writes after preview and staged-result checks")

    return p

def run_prepare(args, cfg, crm):
    settings = crm.settings()
    organization_record = None
    if args.org != "__DISCOVER__" and args.lead:
        organization_record = crm.api.get_doc(crm.doctypes["organization"], args.org)
        territory = organization_record.get("territory") or settings.get("default_territory")
    else:
        territory = settings.get("default_territory")
    if not territory:
        raise ValueError("CRM Organization.territory and ABM Settings.default_territory are empty.")

    if args.org == "__DISCOVER__" and args.lead:
        raise ValueError("--lead requires --org <existing CRM Organization>.")
    elif args.org == "__DISCOVER__" and args.product is not None:
        raise ValueError("--product requires --org <existing CRM Organization>.")
    elif args.org == "__DISCOVER__":
        mode, organization, product = "organization", None, None
        target_dt = crm.doctypes["organization"]
    elif args.lead:
        if not args.org or args.org == "__DISCOVER__":
            raise ValueError("--lead requires --org <existing CRM Organization>.")
        mode, organization, product = "lead", args.org, None
        target_dt = crm.doctypes["lead"]
    elif args.product is not None:
        if not args.org or args.org == "__DISCOVER__":
            raise ValueError("--product requires --org <existing CRM Organization>.")
        mode, organization = "product", args.org
        target_dt = crm.doctypes["product"]
        crm.api.get_doc(crm.doctypes["organization"], organization)
    else:
        raise ValueError("Invalid prepare mode.")

    if mode == "product" and args.product == "__ALL__":
        configured = [row for row in settings.get("assessment_templates", [])
                      if row.get("document_type") == target_dt and row.get("document")]
        if not configured:
            raise ValueError("ABM Settings has no configured Product assessments.")
        products = []
        for row in configured:
            product_name = row["document"]
            if any(existing["document"] == product_name for existing in products):
                raise ValueError(f"ABM Settings contains duplicate Product assessment rows for {product_name}.")
            crm.api.get_doc(target_dt, product_name)
            template, resolved = crm.resolve_template(target_dt, args.template, product_name)
            products.append({"document": product_name, "assessment_template": template,
                             "configuration": dict(resolved)})
        assessments = []
        reference_organization = _reference_organization(crm, organization)
        for product_row in products:
            template_cfg = product_row["configuration"]
            template_cfg["enable_abm_source_creation"] = settings.get("enable_abm_source_creation", 0)
            created, _ = crm.prepare_assessment(
                product_row["assessment_template"], territory, "product", organization=organization,
                product=product_row["document"], template_config=template_cfg,
            )
            if not created.get("name"):
                raise RuntimeError(f"CRM did not return a CRM Assessment name for Product {product_row['document']}.")
            parent = crm.api.get_doc(crm.doctypes["crm_assessment"], created["name"])
            if reference_organization:
                parent["reference_organization"] = reference_organization
            parent["abm_configuration"] = {
                key: template_cfg[key] for key in (
                    "document_type", "document", "disable_document_creation",
                    "qualification_threshold", "set_0_score_on_unqualified_mandatory_question",
                    "qualification_limit", "enable_abm_source_creation",
                ) if key in template_cfg
            }
            assessments.append(parent)
        primary = dict(assessments[0])
        primary["prepared_assessments"] = assessments
        primary["master_prompt"] = _product_package_prompt("\n\n".join(
            f"Product assessment for {item.get('document') or 'the configured CRM Product'} "
            f"(prepared CRM Assessment {item.get('name')}):\n{item.get('master_prompt') or ''}"
            for item in assessments
        ), assessments)
        primary["result_contract"] = _product_package_contract(primary["result_contract"])
        exclusions = crm.organization_exclusions()
        categories = []
        seen_categories = set()
        for parent in assessments:
            for category in crm.assessment_categories(parent):
                if category.get("name") not in seen_categories:
                    categories.append(category)
                    seen_categories.add(category.get("name"))
        assessment_id = safe_id(primary["name"])
        output_root = args.out or Path(cfg.get("package", {}).get("output_dir", "runs"))
        run_folder = output_root / assessment_id / timestamp_utc()
        package_dir = run_folder / "package"
        build_package(package_dir, primary, exclusions, categories)
        zip_path = run_folder / f"{assessment_id}.zip"
        zip_package(package_dir, zip_path)
        print(f"CRM Assessments: {', '.join(item['name'] for item in assessments)}")
        print(f"Run folder: {run_folder}")
        print(f"Package directory: {package_dir}")
        print(f"Package ZIP: {zip_path}")
        print(f"Mode: product; Products: {', '.join(item.get('document', '') for item in assessments)}; territory: {territory}")
        return

    product = args.product if mode == "product" else None
    if mode == "product":
        crm.api.get_doc(target_dt, product)
    template_document = product if mode == "product" else None
    template, template_cfg = crm.resolve_template(target_dt, args.template, template_document)
    template_cfg = dict(template_cfg)
    template_cfg["enable_abm_source_creation"] = settings.get("enable_abm_source_creation", 0)
    if mode == "lead":
        _prepare_lead_package(
            args, cfg, crm, settings, organization, organization_record,
            template, template_cfg, territory,
        )
        return
    created, prepared = crm.prepare_assessment(
        template, territory, mode, organization=organization, product=product,
        template_config=template_cfg,
    )
    assessment_name = created.get("name")
    if not assessment_name:
        raise RuntimeError("CRM did not return the created CRM Assessment name.")

    # Re-read the persisted parent so the package reflects the CRM record, not a
    # client-side reconstruction.
    parent = crm.api.get_doc(crm.doctypes["crm_assessment"], assessment_name)
    reference_organization = _reference_organization(crm, organization)
    if reference_organization:
        parent["reference_organization"] = reference_organization
    parent["abm_configuration"] = {
        key: template_cfg[key] for key in (
            "document_type", "document", "disable_document_creation",
            "qualification_threshold", "set_0_score_on_unqualified_mandatory_question",
            "qualification_limit", "enable_abm_source_creation",
        ) if key in template_cfg
    }
    if mode == "product":
        parent["master_prompt"] = _product_package_prompt(parent.get("master_prompt") or "", [parent])
        parent["result_contract"] = _product_package_contract(parent["result_contract"])
    exclusions = crm.organization_exclusions()
    categories = crm.assessment_categories(parent)

    assessment_id = safe_id(assessment_name)
    output_root = args.out or Path(cfg.get("package", {}).get("output_dir", "runs"))
    run_folder = output_root / assessment_id / timestamp_utc()
    package_dir = run_folder / "package"
    build_package(package_dir, parent, exclusions, categories)
    zip_path = run_folder / f"{assessment_id}.zip"
    zip_package(package_dir, zip_path)
    print(f"CRM Assessment: {assessment_name}")
    print(f"Run folder: {run_folder}")
    print(f"Package directory: {package_dir}")
    print(f"Package ZIP: {zip_path}")
    print(f"Mode: {mode}; template: {template}; territory: {territory}")

def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        cfg = load_config(args.config)
        if args.command == "prepare":
            api = FrappeClient(cfg["crm"])
            crm = CRMService(api, cfg["crm"])
            run_prepare(args, cfg, crm)
        elif args.command == "collect":
            report = collect(
                args.result, args.package,
                args.out or (args.package / "collected")
            )
            print(json.dumps(report, indent=2))
        elif args.command == "confirm":
            package_dir = args.package / "package" if (args.package / "package" / "crm_assessment.json").is_file() else args.package
            api = FrappeClient(cfg["crm"])
            report = confirm(package_dir, api, apply=args.apply)
            print(json.dumps(report, indent=2))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
