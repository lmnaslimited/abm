# CRM-ASS-00290 regression input audit

The regression fixture copies the package from run `20261130T113131.881117Z` and the user-supplied `CRM-ASS-00290-results.json` verbatim. The complete result is 217,353 bytes (SHA-256 `23cde19ad6d3ec685e607cccba26e383c2fbda359e24891396dc09621581f5f9`). Tests read the fixture and assert its hash does not change.

## Prepared assessment

`crm_assessment.json` is a CRM Assessment document with 17 prepared question rows. Its package parent values are territory `Europe`, document type `CRM Organization`, empty document, and template `ASSTP-CRM Organization-01`. The embedded `abm_configuration` is:

- document creation enabled (`disable_document_creation: 0`)
- qualification threshold `50.0`
- maximum qualified results `3`
- `set_0_score_on_unqualified_mandatory_question: 1`
- new source creation enabled

The embedded `master_prompt` is 49,575 characters of HTML-rich text. It supplies the research context, assessment-level and question-level lookup inputs, question-specific instructions, exclusion/configuration context, and directs the AI to follow the accompanying contract for output fields and qualification rules. The current `result_contract` is a JSON object with exactly `assessments` and `assessment_lookup_source`; it describes the five assessment parent fields, 11 question fields, dynamic CRM Organization field metadata, source-master fields, evidence narrative format, and configured score/qualification rules.

The prepared parent contains CRM-managed metadata and calculated fields in addition to the fields emitted by AI. Its question rows also include Frappe tracking fields and human evaluation/scoring fields. The AI output is expected to carry the exact seven configuration fields and only the four permitted AI fields. The package has four header-level lookup-source association rows.

There are two local timestamped packages for this assessment. The earlier run (`20261130T051757.573055Z`) contains a prior rich contract with a `question_manifest`, nested `output_contract`, and research-only fields. The selected run (`20261130T113131.881117Z`) has the current collection contract with exactly the root properties `assessments` and `assessment_lookup_source`; the complete result matches this version. Both runs contain the same 17 prepared questions and configuration.

## Supporting package artifacts

- `organization_exclusion.json` has an `organizations` array of 45 records. Record keys are `name`, `organization_name`, and optional `website`; 45 have an organization name and 38 have a website.
- `assessment_categories.json` has a `categories` array of 8 records. Fields are `name`, `category_name`, optional `description`, and `applicable_document_type`.
- Question-level `additional_lookup_sources` values are JSON text arrays in the prepared rows. Together with the four header associations they provide the supplied-source duplicate check inputs.

## Supplied AI result

The result has exactly two root keys: `assessments` (array of 3) and `assessment_lookup_source` (array of 3). Every candidate has exactly `assessment` and `document`. Each assessment has exactly `territory`, `document_type`, `document`, `assessment_template`, and `assessment_questions`; all use the prepared parent values and keep `document` empty. Each candidate has 17 question rows in prepared order. Their field set is exactly:

`assessment_category`, `question`, `weightage`, `close_ended`, `mandatory`, `additional_lookup_sources`, `ai_prompt_instructions`, `ai_rating`, `ai_evidence_status`, `ai_confidence`, `ai_supporting_evidence`.

All seven configuration values match the prepared rows exactly for all 51 output questions. Organization documents use only these CRM fields: `organization_name`, `website`, `company_description`, `no_of_employees`, `currency`, and `annual_revenue` (some candidates omit optional values). They do not supply a Frappe document name or `doctype`.

The candidates are Zennarotrafo Srl, GBE S.p.A., and LEMI-TRAFO EAD. Their weighted AI scores under the prepared question weights are 71.2, 89.4, and 94.2. None has a zero rating on a mandatory question, so all three are qualification-eligible under the configured threshold and mandatory rule, within the configured limit of three. AI evidence classifications across candidate rows are Supported, Inferred, or Insufficient; each Insufficient row has rating 0, Low confidence, and the `Not assigned` / `Not scored` narrative. Evidence uses four paragraphs: question, finding, combined classification/confidence/rating/weighted score, and sources. One Insufficient source paragraph explicitly says no sufficiently reliable public source was located and contains no URL; other source entries link to URLs.

The three source proposals use the live source-master field names `source_name`, `url`, `disabled`, `applicable_territories` (child key `territory`), and `applicable_assessment_categories` (child key `assessment_category`). Their URLs are not already supplied at assessment or question level.

## Differences from previous collector assumptions

The old collector expected a standard JSON Schema or invented top-level qualification keys. The current prepared contract is a CRM-authored descriptor, not JSON Schema; qualification settings live in `abm_configuration`. AI results also omit the research-only fields from the earlier contract version and carry formatted Text Editor HTML rather than plain evidence. The current validator derives field sets from the prepared contract, compares question configuration against the prepared rows, parses the configured weighted-score narrative, and reads qualification rules from `abm_configuration`.

## Live CRM metadata checked

Read-only `fr doctype show --raw` inspection through the authorized Decker container confirmed the actual `CRM Organization` and `Assessment Lookup Source` DocTypes, plus the `Territories` and `Assessment Categories` child DocTypes. `CRM Organization` uses `organization_name` as its autoname field. Its metadata field order includes `organization_name`, `no_of_employees`, `currency`, `exchange_rate`, `annual_revenue`, `organization_logo`, `website`, `company_description`, `linkedin`, `twitter`, `facebook`, `territory`, `industry`, `address`, `custom_account_manager`, `custom_qualification`, and `custom_assessment_summary`, plus layout breaks. The `custom_assessment_summary` table is CRM-managed. System/tracking and layout fields are excluded from proposals. The source master contains `source_name`, `url`, `disabled`, `applicable_territories`, and `applicable_assessment_categories`; it uses `source_name` for autoname. The two association tables use the child keys `territory` and `assessment_category` respectively. No CRM writes were performed for this inspection or regression.
