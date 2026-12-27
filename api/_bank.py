"""TarangPay sandbox bank. Python 3.8+, no pip installs. Run: python bank_server.py"""
import hashlib, hmac, json, os, secrets, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

LOCK = threading.Lock()
MAX_TXN, MAX_WALLET, WINDOW = 1000, 5000, 100
LIMIT = {3: 20, 4: 50, 5: MAX_TXN}  # 1/2 clicks: Rs 20/50; 3 clicks: your app limit
fails, sessions = {}, {}

db, request = {}, {}

def save():
    pass  # api/index.py saves to the database

def mac(c, dev=1):
    msg = bytes([dev, c >> 8, c & 255])
    return hmac.new(bytes.fromhex(db["key"]), msg, hashlib.sha256).hexdigest()[:8]

def token(c, dev=2):  # 3-5 = keychain limit, 2 = phone test; separate counters
    return [int(x, 16) for x in "%x%04x%s" % (dev, c, mac(c, dev))]

class Refused(Exception):
    pass

def record(kind, amt, **extra):
    db["log"].insert(0, dict(id=secrets.token_hex(4), kind=kind, amt=amt, t=int(time.time() * 1000), **extra))

def amount(q, limit):
    a = q.get("amt")
    if type(a) is not int or not 1 <= a <= limit:
        raise Refused("Enter a whole amount from Rs 1 to %d." % limit)
    return a

def spent_today():
    day = lambda ms: int((ms / 1000 + 19800) // 86400)  # India time
    today = day(time.time() * 1000)
    return sum(x["amt"] for x in db["log"] if x["kind"] == "payment" and x["status"] != "refunded" and day(x["t"]) == today)

def pay(q):
    sym, rid = q.get("sym"), str(q.get("rid"))[:40]
    if any(x.get("rid") == rid for x in db["log"]):
        return  # same request sent again: never debit twice
    if not (isinstance(sym, list) and len(sym) == 13 and all(type(x) is int and 0 <= x < 16 for x in sym)):
        raise Refused("Sound not clear. Press the keychain again.")
    h = "".join("%x" % x for x in sym)
    c = int(h[1:5], 16)
    dev = int(h[0], 16)
    if (dev != 2 and dev not in LIMIT) or not hmac.compare_digest(h[5:], mac(c, dev)):
        raise Refused("Unknown or damaged token. No money deducted.")
    last = "ctr2" if dev == 2 else "ctr"
    if c <= db[last]:
        raise Refused("Replay blocked: this token was already used.")
    if c > db[last] + WINDOW:
        raise Refused("Keychain out of sync. Visit the bank.")
    if db["frozen"]:
        raise Refused("Keychain is frozen.")
    if request.get("until", 0) < time.time():
        raise Refused("No active bill. Shop must tap Collect again.")
    a = request["amt"]  # amount held by the bank, not sent with the sound
    if a > db["wallet"]:
        raise Refused("Insufficient wallet balance.")
    cap = min(LIMIT.get(dev, MAX_TXN), db.get("per", 200))
    left = db.get("day", 500) - spent_today()
    if a > cap or a > left:
        db[last] = c  # burn the token so it cannot be reused on a smaller bill
        save()
        raise Refused("Over the customer's limit (Rs %d now, Rs %d left today). No money deducted." % (cap, max(left, 0)))
    db[last] = c
    request.clear()
    db["wallet"] -= a
    db["shop"] += a
    record("payment", a, rid=rid, ctr=c, status="paid")

def act(role, q):
    do = q.get("do")
    if do == "state":
        return
    if do == "intent" and role == "shop":
        request.update(amt=amount(q, MAX_TXN), until=time.time() + 30)
    elif do == "cancel" and role == "shop":
        request.clear()
    elif do == "pay" and role == "shop":
        pay(q)
    elif do == "deposit" and role == "bank":
        a = amount(q, 100000)
        db["account"] += a; db["deposited"] += a
        record("deposit", a)
    elif do == "load" and role == "user":
        a = amount(q, MAX_WALLET)
        if a > db["account"]:
            raise Refused("Not enough money in your bank account.")
        if db["wallet"] + a > MAX_WALLET:
            raise Refused("Wallet limit is Rs %d." % MAX_WALLET)
        db["account"] -= a; db["wallet"] += a
        record("wallet top-up", a)
    elif do == "limits" and role == "user":
        p, d = q.get("per"), q.get("day")
        if type(p) is not int or type(d) is not int or not 1 <= p <= MAX_TXN or not p <= d <= MAX_WALLET:
            raise Refused("Per payment: 1 to %d. Daily: not less than that, up to %d." % (MAX_TXN, MAX_WALLET))
        db["per"], db["day"] = p, d
    elif do == "freeze" and role in ("user", "bank"):
        db["frozen"] = not db["frozen"]
    elif do in ("dispute", "refund") and role == ("user" if do == "dispute" else "bank"):
        x = next((x for x in db["log"] if x["id"] == q.get("id") and x["kind"] == "payment"), None)
        if not x or x["status"] != ("paid" if do == "dispute" else "disputed"):
            raise Refused("This payment cannot be changed.")
        if do == "dispute":
            x["status"] = "disputed"
        else:
            if db["shop"] < x["amt"]:
                raise Refused("Shop balance too low to refund.")
            x["status"] = "refunded"
            db["shop"] -= x["amt"]; db["account"] += x["amt"]
    else:
        raise Refused("Not allowed for this login.")
    save()

def view(role):
    r = {"role": role, "frozen": db["frozen"], "log": db["log"], "used": db["ctr"] + db["ctr2"],
         "request": request["amt"] if request.get("until", 0) > time.time() else None}
    if role == "shop":
        r["shop"] = db["shop"]
        r["log"] = [x for x in db["log"] if x["kind"] == "payment"]
    else:
        r.update(account=db["account"], wallet=db["wallet"], per=db.get("per", 200), day=db.get("day", 500), spent=spent_today())
    if role == "bank":
        r.update(shop=db["shop"], deposited=db["deposited"],
                 balanced=db["account"] + db["wallet"] + db["shop"] == db["deposited"])
    return r

class H(BaseHTTPRequestHandler):
    timeout = 10  # drop stalled connections
    def send(self, code, body, ctype="application/json"):
        self.send_response(code)
        for k, v in (("Content-Type", ctype), ("Cache-Control", "no-store"),
                     ("Access-Control-Allow-Origin", "*"),
                     ("Access-Control-Allow-Headers", "Content-Type"),
                     ("Access-Control-Allow-Private-Network", "true"),
                     ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                     ("Referrer-Policy", "no-referrer")):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_OPTIONS(self):
        self.send(204, "")

    def do_GET(self):
        self.send(200, open("index.html", encoding="utf8").read(), "text/html; charset=utf-8")

    def do_POST(self):
        try:
            n = int(self.headers["Content-Length"])
            assert 0 < n < 2000
            q = json.loads(self.rfile.read(n))
            with LOCK:
                if q.get("do") == "login":
                    role = q.get("role")
                    count, until = fails.get(role, (0, 0))
                    if time.time() < until:
                        raise Refused("Too many wrong PINs. Wait 1 minute.")
                    if not hmac.compare_digest(str(q.get("pin")).encode(), db["pins"][role].encode()):
                        fails[role] = (0, time.time() + 60) if count >= 4 else (count + 1, 0)
                        raise Refused("Wrong PIN.")
                    fails.pop(role, None)
                    t = secrets.token_urlsafe(24)
                    sessions[t] = (role, time.time() + 900)
                    return self.send(200, json.dumps(dict(view(role), session=t)))
                role, expires = sessions.get(q.get("session"), (None, 0))
                if time.time() > expires:
                    return self.send(401, '{"err":"Please sign in again."}')
                if q.get("do") == "logout":
                    sessions.pop(q.get("session"), None)
                    return self.send(200, "{}")
                if q.get("do") == "test" and role == "user":
                    return self.send(200, json.dumps({"sym": token(db["ctr2"] + 1, 2)}))
                act(role, q)
                self.send(200, json.dumps(view(role)))
        except Refused as e:
            self.send(400, json.dumps({"err": str(e)}))
        except Exception:
            self.send(400, '{"err":"Bad request."}')

    def log_message(self, *a):
        pass

if __name__ == "__main__":
    print("\nTarangPay sandbox bank: http://localhost:8000")
    for r, p in db["pins"].items():
        print("  %-5s PIN: %s" % (r, p))
    print('\nArduino line:\nconst char* KEY_HEX = "%s";\n' % db["key"])
    ThreadingHTTPServer(("0.0.0.0", 8000), H).serve_forever()
