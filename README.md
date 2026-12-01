# LMNAs ABM CLI v2 — integration bundle

This bundle implements the **prepare → external research → collect/validate → confirm/import** workflow and includes the existing research master prompt.

## Important integration boundary

The CLI calls Frappe only through the installed `fr api` executable. Site selection and authentication remain configured in `fr`; the CLI has no URL or credential settings.

The CRM-generated `result_contract` remains authoritative. The CLI does not generate or rewrite the contract.

`collect` validates and stages results without CRM writes. `confirm` revalidates the staged result, checks live metadata and previews planned changes by default. CRM writes require the explicit `--apply` flag and are followed by read-back verification. No writeback was performed by the automated regression tests.

## Package layout

`prepare` groups runs by CRM Assessment ID and creates a new UTC timestamped run folder on every invocation. Each run contains the three research artifacts in `package/` and a ZIP beside it:

```text
<output>/<assessment-id>/<UTC timestamp>/
├── package/
│   ├── crm_assessment.json
│   ├── organization_exclusion.json
│   └── assessment_categories.json
└── <assessment-id>.zip
```

The ZIP contains only the three JSON artifacts.

## Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
cp config/abm.example.toml config/abm.toml
```

Configure and authenticate `fr` using the approved environment setup before running the CLI.

## Commands

The finalized command shape is:

```bash
# Organization discovery
abm prepare --org

# Lead discovery for an existing Organization
abm prepare --org "CRM-ORG-00001" --lead

# Product assessment for an existing Organization
abm prepare --org "CRM-ORG-00001" --product "ITEM-CODE-001"

# Any mode can override the CRM default template
abm prepare --org --template "ASSTP-CRM Organization-01"
abm prepare --org "CRM-ORG-00001" --lead --template "LEAD-TEMPLATE"
abm prepare --org "CRM-ORG-00001" --product "ITEM-CODE-001" --template "PRODUCT-TEMPLATE"
```

Collect a JSON result or a ZIP containing exactly one `result.json` or `research_result.json`:

```bash
abm collect --package runs/CRM-ASS-00001 --result result.json
abm collect --package runs/CRM-ASS-00001 --result research-output.zip

# Preview a previously validated result (no writes)
abm confirm --package runs/CRM-ASS-00001/<UTC timestamp>

# Import and verify a previously validated result
abm confirm --package runs/CRM-ASS-00001/<UTC timestamp> --apply
```

## Verified CRM integration notes

Read-only checks were run in the authenticated `lmnas-frappectl` container with `fr api` and `fr doctype show`. `ABM Settings` is Single, its territory is `Europe`, source creation is enabled, and its template rows configure one Organization plus three Product-specific templates. There is no configured Lead default. Product defaults are selected by both `document_type` and `document`.

Verified fields include Organization `organization_name` and `website`; `Assessment Category` `category_name`, `description`, `disabled`, `applicable_document_type`, and `applicable_document`; Lookup Source masters `source_name`, `url`, `disabled`, `applicable_territories`, and `applicable_assessment_categories`; and the child `Assessment Lookup Sources` with `lookup_source` and `url`. `Assessment Questions` and the source association tables are embedded child records.

The live Organization Template's `result_contract` is a JSON array containing separate `ASSESSMENT` v1.1 and `ORGANIZATION` v1.0 contract schemas. It is not a top-level schema for the requested `{assessments, assessment_lookup_source}` collection payload. The collector therefore fails closed on this contract shape and performs no CRM writes. The `prepare_assessment` method's create behavior could not be inspected: the container has the CLI but not the CRM application source, and invoking the mutating method against production would violate the non-destructive verification requirement.

## Current implementation scope

- CLI mode parsing and mutual exclusion.
- Default template resolution from `ABM Settings.assessment_templates`.
- `--template` override.
- CRM `prepare_assessment` invocation.
- Creation and re-read of the run's parent CRM Assessment.
- Three-file package generation.
- CRM organization exclusion projection.
- Assessment category identity projection.
- Collection-level result validation against the CRM-generated contract and prepared CRM assessment, including question configuration, AI-only fields, evidence HTML, metadata fields, supplied-source duplicates, and qualification eligibility.
- Atomic result staging with hash, prepared assessment identity, timestamp, counts, checks, and a status that distinguishes staging from import.
- `confirm` preview and explicit import modes, live metadata checks, duplicate checks, persistent per-candidate import manifest, retry reuse, and read-back verification.
- Unit coverage for `fr` command construction/parsing, config-row matching, projections, package preservation, and fail-closed collection behavior.

`fr api` GET route patterns verified by the existing CRM foundation are `document/<percent-encoded-doctype>/<percent-encoded-name>` and `document/<percent-encoded-doctype>`, with `fields`, `filters`, `limit`, and `start` passed as `-F` arguments. Prepare method behavior and write endpoints still need verification in the configured container.

## Import boundary

The regression suite uses the CRM-ASS-00290 package/result fixture and mocked CRM responses. It does not issue CRM writes. Live DocType metadata was inspected read-only, but a production import, Frappe permission behavior for the integration user, and the live write/read-back API path still require a controlled non-production or explicitly authorized import run before treating writeback as operationally verified.

Run mock tests with `python3 -m unittest discover -s tests -v`. The CLI entry point can be checked with `python3 -m abm_cli.cli --help`.
