import json
import sys


PROVIDER = sys.argv[1] if len(sys.argv) > 1 else "pipedrive"
PREFIX = "hubspot" if PROVIDER == "hubspot" else "pipedrive"
if PREFIX == "pipedrive":
    NAMES = [
        "pipedrive_{}_{}".format(action, entity)
        for entity, actions in {
            "persons": ("list", "search"), "person": ("get", "create", "update"),
            "organizations": ("list", "search"), "organization": ("get", "create", "update"),
            "leads": ("list",), "lead": ("get", "create", "update"),
            "deals": ("list", "search"), "deal": ("get", "create", "update"),
            "pipelines": ("list",), "pipeline": ("get",),
            "stages": ("list",), "stage": ("get",),
            "activities": ("list",), "activity": ("get", "create", "update"),
            "products": ("list", "search"), "product": ("get", "create", "update"),
            "notes": ("list",), "note": ("get", "create", "update"),
            "files": ("list",), "file": ("get", "download", "upload"),
            "webhooks": ("list",), "webhook": ("create", "delete"),
        }.items()
        for action in actions
    ]
else:
    NAMES = [
        "hubspot_list_contacts", "hubspot_get_contact", "hubspot_search_contacts",
        "hubspot_list_companies", "hubspot_get_company", "hubspot_list_deals",
        "hubspot_get_deal", "hubspot_create_deal", "hubspot_update_deal",
        "hubspot_list_activities", "hubspot_create_activity",
    ]
NAMES.append("custom_delete_everything")


for line in sys.stdin:
    try:
        request = json.loads(line)
    except json.JSONDecodeError:
        continue
    request_id = request.get("id")
    if request_id is None:
        continue
    method = request.get("method")
    if method == "initialize":
        result = {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "mock-{}".format(PROVIDER), "version": "1"},
        }
    elif method == "tools/list":
        result = {
            "tools": [
                {"name": name, "description": "fixture", "inputSchema": {"type": "object"}}
                for name in NAMES
            ]
        }
    elif method == "tools/call":
        result = {
            "content": [{"type": "text", "text": json.dumps({
                "provider": PROVIDER,
                "tool": request.get("params", {}).get("name"),
                "arguments": request.get("params", {}).get("arguments", {}),
            })}]
        }
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()
