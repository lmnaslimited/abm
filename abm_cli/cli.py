from __future__ import annotations
import argparse, json, sys
from pathlib import Path
from .config import load_config
from .frappe import FrappeClient
from .crm import CRMService
from .package import build_package, zip_package, safe_id, timestamp_utc
from .collect import collect
from .confirm import confirm


def _reference_organization(crm, organization):
    if not organization:
        return None
    record = crm.api.get_doc(crm.doctypes["organization"], organization)
    fields = ("name", "organization_name", "website", "company_description", "territory", "industry")
    return {field: record.get(field) for field in fields if record.get(field) not in (None, "")}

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
    territory = settings.get("default_territory")
    if not territory:
        raise ValueError("ABM Settings.default_territory is empty.")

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
        crm.api.get_doc(crm.doctypes["organization"], organization)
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
        primary["master_prompt"] = "\n\n".join(
            f"Product assessment for {item.get('document') or 'the configured CRM Product'} "
            f"(prepared CRM Assessment {item.get('name')}):\n{item.get('master_prompt') or ''}"
            for item in assessments
        )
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
