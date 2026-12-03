import os, json, datetime
from flask import Flask, request, jsonify, send_from_directory
from google import genai
from google.genai import types
from google.cloud import firestore

MODEL = os.environ.get("MODEL", "gemini-2.5-flash")
client = genai.Client(vertexai=True, project=os.environ.get("GOOGLE_CLOUD_PROJECT"), location="global")
db = firestore.Client()
app = Flask(__name__, static_folder="static")

def norm(n):
    return " ".join(str(n).strip().split()).title()

def balances():
    b = {}
    for d in db.collection("entries").stream():
        e = d.to_dict()
        b[e["name"]] = b.get(e["name"], 0) + e["amount"]
    return b

def find(name):
    n = norm(name).lower()
    return {k: v for k, v in balances().items() if n in k.lower() or k.lower() in n}

def save(name, amount, kind, note=""):
    amt = abs(float(amount))
    signed = amt if kind == "udhaar" else -amt
    db.collection("entries").add({
        "name": norm(name), "amount": signed, "kind": kind, "note": note or "",
        "ts": datetime.datetime.now(datetime.timezone.utc)})
    return signed

# ---------- Agent tools ----------
def get_balance(name: str) -> dict:
    """Get how much a customer currently owes the shop in PKR. Positive means they owe money."""
    m = find(name)
    return {"matches": m} if m else {"error": "No customer found with that name"}

def list_debtors() -> dict:
    """List all customers who owe money, largest amount first, in PKR."""
    b = {k: v for k, v in balances().items() if v > 0}
    return {"debtors": sorted(b.items(), key=lambda x: -x[1]), "total_outstanding": sum(b.values())}

def add_entry(name: str, amount: float, kind: str) -> dict:
    """Record a ledger entry. kind must be 'udhaar' (goods given on credit) or 'payment' (customer paid money back)."""
    if kind not in ("udhaar", "payment"):
        return {"error": "kind must be udhaar or payment"}
    save(name, amount, kind, "added by chat")
    return {"ok": True, "new_balance": find(name)}

def get_customer_history(name: str) -> dict:
    """Get the last few ledger entries and the current balance of a customer, to write a payment reminder."""
    n = norm(name).lower()
    rows = [d.to_dict() for d in db.collection("entries").stream()]
    rows = [r for r in rows if n in r["name"].lower()]
    rows.sort(key=lambda r: r["ts"], reverse=True)
    return {"balance": find(name),
            "recent": [{"name": r["name"], "amount": r["amount"], "kind": r["kind"], "note": r["note"]} for r in rows[:5]]}

SYS = """You are Khata Agent, an assistant for Pakistani shopkeepers who keep a handwritten udhaar khata.
Always use your tools for any balance, list or entry. Never guess numbers. Amounts are in PKR (Rs).
Reply in the same language the user writes in (Urdu script, Roman Urdu or English). Keep replies short and clear.
For payment reminders, call get_customer_history first, then write a polite, respectful message in Urdu that mentions the exact amount."""

SCAN_PROMPT = """You are reading a photo of a handwritten shop ledger (khata) from Pakistan. Text may be Urdu, English or Roman Urdu.
Extract every entry. Return ONLY JSON in this shape:
{"entries":[{"name":"customer name in English letters","amount":number,"kind":"udhaar or payment","note":"short item or note, or empty"}],
"warnings":["short notes about anything unclear, totals that do not add up, or names that look like the same person spelled differently"]}
udhaar = customer took goods on credit. payment = customer paid money back. If unsure, still include the entry and add a warning."""

@app.get("/")
def home():
    return send_from_directory("static", "index.html")

@app.get("/api/ledger")
def ledger():
    b = [{"name": k, "balance": v} for k, v in balances().items() if v != 0]
    return jsonify(sorted(b, key=lambda x: -x["balance"]))

@app.post("/api/scan")
def scan():
    try:
        f = request.files["image"]
        img = types.Part.from_bytes(data=f.read(), mime_type=f.mimetype or "image/jpeg")
        r = client.models.generate_content(
            model=MODEL, contents=[img, SCAN_PROMPT],
            config=types.GenerateContentConfig(response_mime_type="application/json"))
        data = json.loads(r.text)
        saved = []
        for e in data.get("entries", []):
            try:
                kind = "payment" if "pay" in str(e.get("kind", "")).lower() else "udhaar"
                save(e["name"], e["amount"], kind, e.get("note", ""))
                saved.append({"name": norm(e["name"]), "amount": abs(float(e["amount"])), "kind": kind, "note": e.get("note", "")})
            except Exception:
                data.setdefault("warnings", []).append("Skipped an unreadable entry: " + str(e))
        return jsonify(entries=saved, warnings=data.get("warnings", []))
    except Exception as ex:
        return jsonify(error=str(ex)), 500

@app.post("/api/chat")
def chat():
    try:
        msg = request.json["message"]
        r = client.models.generate_content(
            model=MODEL, contents=msg,
            config=types.GenerateContentConfig(
                system_instruction=SYS,
                tools=[get_balance, list_debtors, add_entry, get_customer_history]))
        return jsonify(reply=r.text)
    except Exception as ex:
        return jsonify(error=str(ex)), 500
