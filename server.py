import json
import math
import os
import re
import sqlite3
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import connections


ROOT = Path(__file__).resolve().parent
OUTPUTS = ROOT / "outputs"
USAGE_FILE = ROOT / ".openai-usage.json"
WORKFLOW_DB = ROOT / ".venture-os.sqlite3"
MODEL = "gpt-6.2-astra"
INPUT_USD_PER_MILLION = 8.0
OUTPUT_USD_PER_MILLION = 40.0
MAX_MESSAGE_CHARS = 4000
MAX_OUTPUT_TOKENS = 400
MAX_WORKFLOW_OUTPUT_TOKENS = 500
MAX_WORKFLOW_INPUT_CHARS = 4000
SYSTEM_INSTRUCTIONS = (
    "Ets l'assistent de Venture OS. Respon en català. Distingeix els fets "
    "verificats, el context comunicat per l'usuari i les hipòtesis. No afirmis "
    "que has consultat dades locals ni que has executat accions externes. "
    "No donis assessorament jurídic final. Demana revisió humana per a "
    "despeses, publicacions, contactes o decisions estratègiques."
)
WORKFLOW_ID = "opportunity-validation"
AGENT_FILES = {
    "ai_coo": ROOT / "agents" / "ai-coo" / "AGENT.md",
    "venture_manager": ROOT / "agents" / "venture-manager" / "AGENT.md",
}
VALIDATION_SKILL_FILE = ROOT / "skills" / "business" / "business-validation" / "SKILL.md"
API_LOCK = threading.Lock()
USAGE_LOCK = threading.Lock()

COO_SCHEMA = {
    "type": "object",
    "properties": {
        "delegation": {"type": "string"},
        "provided_context": {"type": "array", "items": {"type": "string"}},
        "missing_evidence": {"type": "array", "items": {"type": "string"}},
        "constraints": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["delegation", "provided_context", "missing_evidence", "constraints"],
    "additionalProperties": False,
}
VALIDATION_SCHEMA = {
    "type": "object",
    "properties": {
        "assessment": {"type": "string"},
        "hypotheses": {"type": "array", "items": {"type": "string"}},
        "evidence_gaps": {"type": "array", "items": {"type": "string"}},
        "next_experiment": {"type": "string"},
        "recommendation": {
            "type": "string",
            "enum": ["run_experiment", "gather_evidence", "revise_brief"],
        },
    },
    "required": [
        "assessment",
        "hypotheses",
        "evidence_gaps",
        "next_experiment",
        "recommendation",
    ],
    "additionalProperties": False,
}


def load_dotenv(path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        key, separator, value = entry.partition("=")
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError("Invalid .env entry.")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def current_month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def read_reserved_usage():
    if not USAGE_FILE.exists():
        return 0.0
    try:
        data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        if data.get("month") != current_month():
            return 0.0
        amount = data.get("reserved_estimate_usd")
        if not isinstance(amount, (int, float)) or not math.isfinite(amount) or amount < 0:
            raise ValueError
        return float(amount)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        raise RuntimeError("The local API budget ledger is invalid.") from error


def write_reserved_usage(amount):
    temporary = USAGE_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(
            {"month": current_month(), "reserved_estimate_usd": amount},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, USAGE_FILE)


def estimated_cost_usd(
    message_bytes,
    instructions=SYSTEM_INSTRUCTIONS,
    output_tokens=MAX_OUTPUT_TOKENS,
):
    input_tokens_upper_bound = (
        message_bytes + len(instructions.encode("utf-8")) + 2048
    )
    base_cost = (
        input_tokens_upper_bound * INPUT_USD_PER_MILLION
        + output_tokens * OUTPUT_USD_PER_MILLION
    ) / 1_000_000
    return base_cost * 1.25


def load_workflow_instructions():
    return {
        "ai_coo": AGENT_FILES["ai_coo"].read_text(encoding="utf-8"),
        "venture_manager": AGENT_FILES["venture_manager"].read_text(encoding="utf-8"),
        "business_validation": VALIDATION_SKILL_FILE.read_text(encoding="utf-8"),
    }


def validation_instructions(workflow_instructions):
    return {
        "ai_coo": (
            SYSTEM_INSTRUCTIONS
            + "\n\n"
            + workflow_instructions["ai_coo"]
            + "\nReturn only the structured delegation requested by the schema."
        ),
        "venture_manager": (
            SYSTEM_INSTRUCTIONS
            + "\n\n"
            + workflow_instructions["venture_manager"]
            + "\n\n"
            + workflow_instructions["business_validation"]
            + "\nReturn only the structured validation requested by the schema."
        ),
    }


def workflow_cost_estimate(input_bytes, instructions):
    max_manager_input_bytes = input_bytes + MAX_WORKFLOW_OUTPUT_TOKENS * 8
    return sum(
        (
            estimated_cost_usd(
                input_bytes,
                instructions["ai_coo"],
                MAX_WORKFLOW_OUTPUT_TOKENS,
            ),
            estimated_cost_usd(
                max_manager_input_bytes,
                instructions["venture_manager"],
                MAX_WORKFLOW_OUTPUT_TOKENS,
            ),
        )
    )


def workflow_status():
    config = settings()
    try:
        instructions = validation_instructions(load_workflow_instructions())
    except OSError:
        return {
            "enabled": False,
            "reason": "Falta la configuració local d’un agent o skill del workflow.",
            "workflow_id": WORKFLOW_ID,
        }
    estimate = workflow_cost_estimate(
        MAX_WORKFLOW_INPUT_CHARS * 4,
        instructions,
    )
    reason = config["reason"]
    enabled = config["enabled"]
    if enabled and config["per_request_limit_usd"] > 0 and estimate > config["per_request_limit_usd"]:
        enabled = False
        reason = "L'estimació màxima d'aquest workflow supera el límit aprovat per crida."
    if enabled and estimate + config["reserved_estimate_usd"] > config["monthly_limit_usd"]:
        enabled = False
        reason = "El pressupost mensual restant no cobreix l'estimació màxima del workflow."
    return {
        "enabled": enabled,
        "reason": reason,
        "workflow_id": WORKFLOW_ID,
        "orchestrator": "AI COO",
        "agent": "Venture Manager",
        "skill": "business-validation",
        "model": MODEL,
        "model_calls": 2,
        "max_input_chars": MAX_WORKFLOW_INPUT_CHARS,
        "max_call_estimate_usd": round(estimate, 6),
        "monthly_limit_usd": config["monthly_limit_usd"],
        "reserved_estimate_usd": config["reserved_estimate_usd"],
    }


def settings():
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    enabled_flag = os.environ.get("OPENAI_CHAT_ENABLED", "").lower() == "true"
    try:
        per_request_limit = float(os.environ.get("OPENAI_MAX_REQUEST_USD", "0"))
        monthly_limit = float(os.environ.get("OPENAI_MONTHLY_BUDGET_USD", "0"))
    except ValueError:
        per_request_limit = 0.0
        monthly_limit = 0.0
    expiry_value = os.environ.get("OPENAI_APPROVAL_EXPIRES_AT", "").strip()
    try:
        expiry = datetime.fromisoformat(expiry_value.replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            expiry = None
    except ValueError:
        expiry = None

    reason = ""
    if not api_key:
        reason = "Falta OPENAI_API_KEY al fitxer local .env."
    elif not enabled_flag:
        reason = "Les crides de pagament estan desactivades fins que s'aprovi un pressupost."
    elif (
        not math.isfinite(per_request_limit)
        or not math.isfinite(monthly_limit)
        or per_request_limit < 0
        or monthly_limit <= 0
    ):
        reason = "Cal definir un pressupost mensual positiu; el límit per crida és opcional."
    elif expiry is None or expiry <= datetime.now(timezone.utc):
        reason = "Cal una aprovació amb data de caducitat futura i zona horària."
    elif os.environ.get("OPENAI_MODEL", MODEL) != MODEL:
        reason = "El model configurat no té un límit de cost validat per aquest prototip."

    try:
        reserved = read_reserved_usage()
    except RuntimeError:
        reserved = 0.0
        reason = "El registre local de pressupost no és vàlid; les crides estan bloquejades."

    maximum_estimate = estimated_cost_usd(MAX_MESSAGE_CHARS * 4)
    enabled = not reason and reserved < monthly_limit
    if not reason and reserved >= monthly_limit:
        reason = "S'ha exhaurit el pressupost mensual aprovat."
    return {
        "enabled": enabled,
        "reason": reason,
        "model": MODEL,
        "max_message_chars": MAX_MESSAGE_CHARS,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "max_call_estimate_usd": round(maximum_estimate, 6),
        "per_request_limit_usd": per_request_limit,
        "monthly_limit_usd": monthly_limit,
        "reserved_estimate_usd": round(reserved, 6),
        "approval_expires_at": expiry_value,
    }


def response_text(payload):
    direct_text = payload.get("output_text")
    if isinstance(direct_text, str) and direct_text.strip():
        return direct_text.strip()
    fragments = []
    for item in payload.get("output", []):
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if (
                isinstance(content, dict)
                and content.get("type") == "output_text"
                and isinstance(content.get("text"), str)
            ):
                fragments.append(content["text"])
    return "\n".join(fragments).strip()


def actual_cost_usd(usage):
    if not isinstance(usage, dict):
        return None
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if not isinstance(input_tokens, int) or not isinstance(output_tokens, int):
        return None
    return round(
        (
            input_tokens * INPUT_USD_PER_MILLION
            + output_tokens * OUTPUT_USD_PER_MILLION
        )
        / 1_000_000,
        6,
    )


class ProviderError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def call_openai(instructions, user_input, schema_name, schema, output_tokens):
    payload = {
        "model": MODEL,
        "instructions": instructions,
        "input": user_input,
        "max_output_tokens": output_tokens,
        "text": {
            "format": {
                "type": "json_schema",
                "name": schema_name,
                "strict": True,
                "schema": schema,
            }
        },
        "store": False,
    }
    request = urllib.request.Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {os.environ['OPENAI_API_KEY'].strip()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as result:
            response = json.loads(result.read())
    except urllib.error.HTTPError as error:
        raise ProviderError(
            HTTPStatus.BAD_GATEWAY,
            f"OpenAI ha rebutjat la petició (HTTP {error.code}).",
        ) from error
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise ProviderError(
            HTTPStatus.BAD_GATEWAY,
            "No s'ha pogut completar la crida a OpenAI.",
        ) from error
    if not isinstance(response, dict):
        raise ProviderError(
            HTTPStatus.BAD_GATEWAY,
            "OpenAI ha retornat una resposta invàlida.",
        )
    return response


def parse_structured_output(response, expected_fields, list_fields):
    text = response_text(response)
    if not text:
        raise ValueError("OpenAI ha retornat una resposta sense text.")
    try:
        result = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError("La resposta estructurada no és JSON vàlid.") from error
    if not isinstance(result, dict) or set(result) != set(expected_fields):
        raise ValueError("La resposta estructurada no té el format esperat.")
    for field in expected_fields:
        if field in list_fields:
            if not isinstance(result[field], list) or not all(
                isinstance(item, str) for item in result[field]
            ):
                raise ValueError("La resposta estructurada conté una llista invàlida.")
        elif not isinstance(result[field], str):
            raise ValueError("La resposta estructurada conté un camp invàlid.")
    return result


def normalize_workflow_inputs(body):
    if not isinstance(body, dict):
        raise ValueError("El cos de la petició ha de ser un objecte JSON.")
    allowed_fields = {
        "title": 180,
        "problem": 1200,
        "target_customer": 500,
        "source_notes": 1500,
        "success_criterion": 500,
    }
    if set(body) - set(allowed_fields):
        raise ValueError("La petició conté camps no admesos.")
    values = {}
    for field, maximum in allowed_fields.items():
        value = body.get(field, "")
        if not isinstance(value, str):
            raise ValueError(f"El camp {field} ha de ser text.")
        value = value.strip()
        if len(value) > maximum:
            raise ValueError(f"El camp {field} supera el límit de {maximum} caràcters.")
        values[field] = value
    if not values["title"] or not values["problem"] or not values["target_customer"]:
        raise ValueError("Cal indicar el títol, el problema i el client objectiu.")
    if sum(map(len, values.values())) > MAX_WORKFLOW_INPUT_CHARS:
        raise ValueError(
            f"El total de camps supera el límit de {MAX_WORKFLOW_INPUT_CHARS} caràcters."
        )
    return values


def init_workflow_store():
    with sqlite3.connect(WORKFLOW_DB, timeout=5) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS workflow_runs (
                run_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL,
                status TEXT NOT NULL,
                inputs_json TEXT NOT NULL,
                agents_json TEXT NOT NULL,
                result_json TEXT,
                error TEXT,
                reserved_estimate_usd REAL NOT NULL DEFAULT 0,
                actual_cost_usd REAL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            UPDATE workflow_runs
            SET status = 'interrupted', error = 'El servidor s''ha aturat durant l''execució.',
                updated_at = ?
            WHERE status IN ('pending', 'running')
            """,
            (datetime.now(timezone.utc).isoformat(),),
        )
    os.chmod(WORKFLOW_DB, 0o600)


def create_workflow_run(run_id, inputs, agents):
    now = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(WORKFLOW_DB, timeout=5) as connection:
        connection.execute(
            """
            INSERT INTO workflow_runs (
                run_id, workflow_id, status, inputs_json, agents_json,
                created_at, updated_at
            ) VALUES (?, ?, 'pending', ?, ?, ?, ?)
            """,
            (
                run_id,
                WORKFLOW_ID,
                json.dumps(inputs, ensure_ascii=False),
                json.dumps(agents, ensure_ascii=False),
                now,
                now,
            ),
        )


def update_workflow_run(
    run_id,
    status,
    agents,
    reserved_estimate_usd=0.0,
    result=None,
    error=None,
    actual_cost=None,
):
    with sqlite3.connect(WORKFLOW_DB, timeout=5) as connection:
        cursor = connection.execute(
            """
            UPDATE workflow_runs
            SET status = ?, agents_json = ?, result_json = ?, error = ?,
                reserved_estimate_usd = ?, actual_cost_usd = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (
                status,
                json.dumps(agents, ensure_ascii=False),
                json.dumps(result, ensure_ascii=False) if result is not None else None,
                error,
                reserved_estimate_usd,
                actual_cost,
                datetime.now(timezone.utc).isoformat(),
                run_id,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("No s'ha trobat l'execució del workflow.")


def list_workflow_runs(limit):
    with sqlite3.connect(WORKFLOW_DB, timeout=5) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT run_id, workflow_id, status, inputs_json, agents_json,
                   result_json, error, reserved_estimate_usd, actual_cost_usd,
                   created_at, updated_at
            FROM workflow_runs
            WHERE workflow_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (WORKFLOW_ID, limit),
        ).fetchall()
    runs = []
    for row in rows:
        run = dict(row)
        run["inputs"] = json.loads(run.pop("inputs_json"))
        run["agents"] = json.loads(run.pop("agents_json"))
        result = run.pop("result_json")
        run["result"] = json.loads(result) if result else None
        runs.append(run)
    return runs


def reserve_budget(estimate, config):
    if not config["enabled"]:
        return HTTPStatus.LOCKED, config["reason"]
    if (
        config["per_request_limit_usd"] > 0
        and estimate > config["per_request_limit_usd"]
    ):
        return (
            HTTPStatus.PAYMENT_REQUIRED,
            "L'estimació de cost supera el límit aprovat per crida.",
        )
    if estimate + config["reserved_estimate_usd"] > config["monthly_limit_usd"]:
        return (
            HTTPStatus.PAYMENT_REQUIRED,
            "La crida supera el pressupost mensual restant.",
        )
    try:
        with USAGE_LOCK:
            write_reserved_usage(config["reserved_estimate_usd"] + estimate)
    except OSError:
        return (
            HTTPStatus.SERVICE_UNAVAILABLE,
            "No s'ha pogut reservar el pressupost local; no s'ha enviat la crida.",
        )
    return None, None


def execute_opportunity_validation(inputs):
    run_id = str(uuid.uuid4())
    agents = {"ai_coo": "pending", "venture_manager": "pending"}
    try:
        workflow_instructions = validation_instructions(load_workflow_instructions())
    except OSError:
        return HTTPStatus.SERVICE_UNAVAILABLE, {
            "error": "Falta la configuració local d’un agent o skill del workflow."
        }
    try:
        create_workflow_run(run_id, inputs, agents)
    except sqlite3.Error:
        return HTTPStatus.SERVICE_UNAVAILABLE, {
            "error": "No s'ha pogut desar l'execució al registre local."
        }

    input_text = json.dumps(inputs, ensure_ascii=False)
    input_bytes = len(input_text.encode("utf-8"))
    estimate = workflow_cost_estimate(input_bytes, workflow_instructions)
    with API_LOCK:
        config = settings()
        status, error = reserve_budget(estimate, config)
        if error:
            update_workflow_run(
                run_id,
                "blocked",
                agents,
                error=error,
            )
            return status, {"error": error, "run_id": run_id}

        reserved = round(estimate, 6)
        agents["ai_coo"] = "running"
        try:
            update_workflow_run(
                run_id,
                "running",
                agents,
                reserved_estimate_usd=reserved,
            )
        except sqlite3.Error:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "error": "No s'ha pogut actualitzar l'execució local; no s'ha enviat la crida.",
                "run_id": run_id,
            }

        coo_response = None
        manager_response = None
        try:
            coo_response = call_openai(
                workflow_instructions["ai_coo"],
                input_text,
                "coo_delegation",
                COO_SCHEMA,
                MAX_WORKFLOW_OUTPUT_TOKENS,
            )
            delegation = parse_structured_output(
                coo_response,
                ("delegation", "provided_context", "missing_evidence", "constraints"),
                {"provided_context", "missing_evidence", "constraints"},
            )
            agents["ai_coo"] = "completed"
            agents["venture_manager"] = "running"
            update_workflow_run(
                run_id,
                "running",
                agents,
                reserved_estimate_usd=reserved,
            )

            manager_input = json.dumps(
                {"inputs": inputs, "coo_delegation": delegation},
                ensure_ascii=False,
            )
            manager_response = call_openai(
                workflow_instructions["venture_manager"],
                manager_input,
                "business_validation",
                VALIDATION_SCHEMA,
                MAX_WORKFLOW_OUTPUT_TOKENS,
            )
            analysis = parse_structured_output(
                manager_response,
                (
                    "assessment",
                    "hypotheses",
                    "evidence_gaps",
                    "next_experiment",
                    "recommendation",
                ),
                {"hypotheses", "evidence_gaps"},
            )
            if analysis["recommendation"] not in {
                "run_experiment",
                "gather_evidence",
                "revise_brief",
            }:
                raise ValueError("La recomanació estructurada no és vàlida.")
        except ProviderError as error:
            failed_agent = (
                "ai_coo" if agents["ai_coo"] == "running" else "venture_manager"
            )
            agents[failed_agent] = "failed"
            update_workflow_run(
                run_id,
                "failed",
                agents,
                reserved_estimate_usd=reserved,
                error=str(error),
            )
            return error.status, {"error": str(error), "run_id": run_id}
        except ValueError as error:
            failed_agent = (
                "ai_coo" if agents["ai_coo"] == "running" else "venture_manager"
            )
            agents[failed_agent] = "failed"
            update_workflow_run(
                run_id,
                "failed",
                agents,
                reserved_estimate_usd=reserved,
                error=str(error),
            )
            return HTTPStatus.BAD_GATEWAY, {"error": str(error), "run_id": run_id}
        except sqlite3.Error:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "error": "No s'ha pogut persistir l'estat de l'execució local.",
                "run_id": run_id,
            }

        agents["venture_manager"] = "completed"
        costs = (
            actual_cost_usd(coo_response.get("usage")),
            actual_cost_usd(manager_response.get("usage")),
        )
        actual_cost = round(sum(costs), 6) if all(cost is not None for cost in costs) else None
        result = {
            "delegation": delegation,
            "analysis": analysis,
            "agent_costs_usd": {
                "ai_coo": costs[0],
                "venture_manager": costs[1],
            },
            "model": MODEL,
            "skill": "business-validation",
            "source_policy": (
                "Les notes i fonts les ha aportat l'usuari; no s'han verificat "
                "independentment ni s'han consultat enllaços."
            ),
        }
        try:
            update_workflow_run(
                run_id,
                "completed",
                agents,
                reserved_estimate_usd=reserved,
                result=result,
                actual_cost=actual_cost,
            )
        except sqlite3.Error:
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "error": (
                    "Les crides s'han completat, però no s'ha pogut desar el resultat "
                    "localment. No les tornis a executar fins a revisar el registre."
                ),
                "run_id": run_id,
            }
    return HTTPStatus.OK, {
        "run_id": run_id,
        "status": "completed",
        "reserved_estimate_usd": reserved,
        "actual_cost_usd": actual_cost,
        "result": result,
    }


class VentureHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(OUTPUTS), **kwargs)

    def local_origin_allowed(self):
        origin = self.headers.get("Origin")
        if origin and origin not in {
            "http://127.0.0.1:4173",
            "http://localhost:4173",
        }:
            self.send_json(HTTPStatus.FORBIDDEN, {"error": "Origen de petició no permès."})
            return False
        return True

    def read_json_body(self, max_length=32_000):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("La petició ha de ser JSON.")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise ValueError("Mida de petició invàlida.") from error
        if length <= 0 or length > max_length:
            raise ValueError("Mida de petició invàlida.")
        try:
            body = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("JSON invàlid.") from error
        if not isinstance(body, dict):
            raise ValueError("El cos de la petició ha de ser un objecte JSON.")
        return body

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/connections":
            try:
                self.send_json(
                    HTTPStatus.OK,
                    {
                        "gmail": connections.gmail_status(),
                        "mcp_servers": connections.mcp_list_servers(),
                    },
                )
            except connections.IntegrationError as error:
                self.send_json(error.status, {"error": str(error)})
            return
        if path == "/api/gmail/oauth/start":
            try:
                authorization_url = connections.begin_gmail_oauth()
            except connections.IntegrationError as error:
                self.send_json(error.status, {"error": str(error)})
                return
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", authorization_url)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if path == "/api/status":
            self.send_json(HTTPStatus.OK, settings())
            return
        if path == "/api/workflows/status":
            self.send_json(HTTPStatus.OK, workflow_status())
            return
        if path == "/api/workflows/runs":
            try:
                limit = int(parse_qs(urlsplit(self.path).query).get("limit", ["20"])[0])
            except ValueError:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Límit invàlid."})
                return
            try:
                self.send_json(
                    HTTPStatus.OK,
                    {"runs": list_workflow_runs(max(1, min(limit, 50)))},
                )
            except (sqlite3.Error, json.JSONDecodeError):
                self.send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "No s'ha pogut llegir el registre local de workflows."},
                )
            return
        super().do_GET()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path.startswith("/api/gmail/") or path.startswith("/api/mcp/"):
            if not self.local_origin_allowed():
                return
            try:
                body = self.read_json_body(32_000)
                if path == "/api/gmail/search":
                    result = connections.gmail_search_messages(
                        body.get("query"),
                        body.get("limit", 10),
                        confirm=body.get("confirm", False),
                    )
                elif path == "/api/gmail/read":
                    result = connections.gmail_read_message(
                        body.get("id"),
                        confirm=body.get("confirm", False),
                    )
                elif path == "/api/gmail/drafts":
                    result = connections.gmail_create_draft(
                        body.get("recipient"),
                        body.get("subject"),
                        body.get("body"),
                        confirm=body.get("confirm", False),
                    )
                elif path == "/api/gmail/disconnect":
                    result = connections.disconnect_gmail(
                        confirm=body.get("confirm", False),
                    )
                elif path == "/api/mcp/servers":
                    result = connections.mcp_add_server(
                        body.get("name"),
                        body.get("url"),
                        body.get("bearer_token", ""),
                    )
                elif re.fullmatch(r"/api/mcp/servers/[0-9a-f-]{36}/discover", path):
                    server_id = path.split("/")[4]
                    result = connections.mcp_discover_tools(server_id)
                elif re.fullmatch(r"/api/mcp/servers/[0-9a-f-]{36}/call", path):
                    server_id = path.split("/")[4]
                    result = connections.mcp_call_tool(
                        server_id,
                        body.get("name"),
                        body.get("arguments"),
                        confirm=body.get("confirm", False),
                    )
                else:
                    self.send_json(HTTPStatus.NOT_FOUND, {"error": "Ruta no trobada."})
                    return
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            except connections.IntegrationError as error:
                self.send_json(error.status, {"error": str(error)})
                return
            self.send_json(HTTPStatus.OK, result)
            return
        if path not in {"/api/chat", "/api/workflows/opportunity-validation"}:
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "Ruta no trobada."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Petici\u00f3 inv\u00e0lida."})
            return
        if length <= 0 or length > 32_000:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Mida de petici\u00f3 inv\u00e0lida."})
            return
        try:
            body = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON inv\u00e0lid."})
            return
        if path == "/api/workflows/opportunity-validation":
            try:
                inputs = normalize_workflow_inputs(body)
            except ValueError as error:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            status, result = execute_opportunity_validation(inputs)
            self.send_json(status, result)
            return

        message = body.get("message") if isinstance(body, dict) else None
        if not isinstance(message, str) or not message.strip():
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Escriu un missatge."})
            return
        if len(message) > MAX_MESSAGE_CHARS:
            self.send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"El missatge supera el límit de {MAX_MESSAGE_CHARS} caràcters."},
            )
            return

        with API_LOCK:
            config = settings()
            estimate = estimated_cost_usd(len(message.encode("utf-8")))
            status, error = reserve_budget(estimate, config)
            if error:
                self.send_json(status, {"error": error, "api_enabled": config["enabled"]})
                return
            try:
                api_result = call_openai(
                    SYSTEM_INSTRUCTIONS,
                    message.strip(),
                    "chat_response",
                    {
                        "type": "object",
                        "properties": {"response": {"type": "string"}},
                        "required": ["response"],
                        "additionalProperties": False,
                    },
                    MAX_OUTPUT_TOKENS,
                )
            except ProviderError as error:
                self.send_json(error.status, {"error": str(error)})
                return

        try:
            text = parse_structured_output(api_result, ("response",), set())["response"]
        except ValueError as error:
            self.send_json(
                HTTPStatus.BAD_GATEWAY,
                {"error": str(error)},
            )
            return
        self.send_json(
            HTTPStatus.OK,
            {
                "text": text,
                "cost_usd": actual_cost_usd(api_result.get("usage")),
                "reserved_estimate_usd": round(estimate, 6),
            },
        )

    def do_DELETE(self):
        path = urlsplit(self.path).path
        match = re.fullmatch(r"/api/mcp/servers/([0-9a-f-]{36})", path)
        if not match:
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "Ruta no trobada."})
            return
        if not self.local_origin_allowed():
            return
        try:
            result = connections.mcp_delete_server(match.group(1))
        except ValueError as error:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        except connections.IntegrationError as error:
            self.send_json(error.status, {"error": str(error)})
            return
        self.send_json(HTTPStatus.OK, result)


def main():
    load_dotenv(ROOT / ".env")
    init_workflow_store()
    server = ThreadingHTTPServer(("127.0.0.1", 4173), VentureHandler)
    print("Venture OS local: http://127.0.0.1:4173/venture-os-mvp.html")
    server.serve_forever()


if __name__ == "__main__":
    main()
