
from __future__ import annotations

import json
import shutil
import subprocess
from urllib.parse import quote


class FrappeClient:
    def __init__(self, cfg: dict):
        self.timeout = int(cfg.get("timeout_seconds", 60))
        self.executable = cfg.get("fr_executable", "fr")

    def request(self, method: str, path: str, *, params=None, payload=None):
        command = [
            self.executable,
            "api",
            path.lstrip("/"),
            "--method",
            method.upper(),
        ]

        for key, value in (params or {}).items():
            if isinstance(value, (dict, list, bool)) or value is None:
                encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                command.extend(["-F", f"{key}:={encoded}"])
            else:
                command.extend(["-F", f"{key}={value}"])

        input_data = None
        if payload is not None:
            command.extend(["--input", "-"])
            input_data = json.dumps(payload)

        if shutil.which(self.executable) is None:
            raise RuntimeError("Frappe CLI `fr` is not installed or not on PATH.")
        try:
            result = subprocess.run(
                command, input=input_data, capture_output=True, text=True,
                timeout=self.timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Frappe API request timed out.") from exc
        except OSError as exc:
            raise RuntimeError("Could not execute Frappe CLI `fr api`.") from exc

        if result.returncode != 0:
            raise RuntimeError(
                f"fr api failed (exit {result.returncode})."
            )

        output = result.stdout.strip()
        if not output:
            return {}

        try:
            body = json.loads(output)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "fr api returned invalid JSON."
            ) from exc

        if isinstance(body, dict):
            if body.get("exc"):
                raise RuntimeError(f"Frappe exception: {body['exc']}")
            return body.get("data", body.get("message", body))

        return body

    def get_doc(self, doctype: str, name: str):
        if doctype == "DocType":
            response = self.request(
                "POST", "method/frappe.desk.form.load.getdoctype",
                params={"doctype": name},
            )
            docs = response.get("docs", []) if isinstance(response, dict) else []
            matches = [doc for doc in docs if doc.get("doctype") == "DocType" and doc.get("name") == name]
            if len(matches) != 1:
                raise RuntimeError(f"Frappe metadata API did not return exactly one DocType definition for {name}.")
            return matches[0]
        path = f"document/{quote(doctype, safe='')}/{quote(name, safe='')}"
        return self.request("GET", path)

    def get_list(self, doctype: str, *, fields=None, filters=None,
                 limit=500, start=0):
        path = f"document/{quote(doctype, safe='')}"
        params = {
            "fields": fields or ["name"],
            "filters": filters or [],
            "limit": limit,
            "start": start,
        }
        result = self.request("GET", path, params=params)
        return result if isinstance(result, list) else result.get("data", [])

    def insert(self, doc: dict):
        doctype = doc.get("doctype")
        if not doctype:
            raise ValueError("Cannot insert a document without doctype.")
        path = f"document/{quote(doctype, safe='')}"
        return self.request("POST", path, payload=doc)

    def update(self, doctype: str, name: str, doc: dict):
        path = f"document/{quote(doctype, safe='')}/{quote(name, safe='')}"
        return self.request("PUT", path, payload=doc)

    def call(self, method: str, **params):
        return self.request("POST", f"method/{method}", params=params)
