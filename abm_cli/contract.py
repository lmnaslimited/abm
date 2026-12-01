from __future__ import annotations
import json

def load_contract(crm_assessment: dict):
    raw = crm_assessment.get("result_contract")
    if isinstance(raw, str):
        try:
            contract = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"CRM result_contract is invalid JSON: {exc}") from exc
    elif isinstance(raw, dict):
        contract = raw
    else:
        raise ValueError("CRM assessment has no result_contract.")
    return contract

def validate_result(result: dict, contract: dict):
    if isinstance(contract, list):
        raise ValueError(
            "CRM result_contract contains individual typed contracts, not a top-level collection schema; "
            "the result cannot be safely validated for collection."
        )
    if not isinstance(contract, dict):
        raise ValueError("CRM result_contract must be a JSON object or a supported typed-contract list.")
    # Contract layouts can evolve in CRM. Support standard JSON Schema contracts
    # without inventing a parallel local schema.
    schema = contract.get("json_schema") or contract.get("schema")
    if schema:
        try:
            from jsonschema import Draft202012Validator
        except ImportError as exc:
            raise RuntimeError("Result validation requires the 'jsonschema' dependency; install the project with pip install -e .") from exc
        errors = sorted(Draft202012Validator(schema).iter_errors(result),
                        key=lambda e: list(e.path))
        if errors:
            raise ValueError("Result does not match CRM contract:\n" + "\n".join(
                f"- {'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errors
            ))
    required_top = contract.get("required_top_level")
    if required_top:
        missing = [k for k in required_top if k not in result]
        if missing:
            raise ValueError(f"Missing required top-level keys: {missing}")
    if "assessments" not in result or not isinstance(result["assessments"], list):
        raise ValueError("Result must contain an assessments array.")
    if "assessment_lookup_source" in result and not isinstance(result["assessment_lookup_source"], list):
        raise ValueError("assessment_lookup_source must be an array.")
    return result

def enforce_qualification_limit(result: dict, contract: dict):
    limit = contract.get("maximum_qualified_results")
    if limit is None:
        return
    if not isinstance(limit, int) or limit < 0:
        raise ValueError("maximum_qualified_results must be a non-negative integer.")
    # Count only entries explicitly marked qualified by the contract's configured
    # disposition key/value. No implicit inference from scores.
    key = contract.get("qualification_disposition_field", "qualification_status")
    qualified_value = contract.get("qualified_value", "Qualified")
    count = sum(
        1 for item in result["assessments"]
        if isinstance(item, dict)
        and isinstance(item.get("assessment"), dict)
        and item["assessment"].get(key) == qualified_value
    )
    if count > limit:
        raise ValueError(f"Result has {count} qualified entries; CRM limit is {limit}.")
