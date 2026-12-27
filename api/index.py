"""TarangPay sandbox bank on Vercel. State is kept in Upstash Redis."""
import json, os, secrets, sys, time, urllib.request
sys.path.insert(0, os.path.dirname(__file__))
import _bank as bank

def env(*names):
    return next((os.environ[n] for n in names if os.environ.get(n)), "")

def redis(*cmd):
    r = urllib.request.Request(env("KV_REST_API_URL", "UPSTASH_REDIS_REST_URL"), json.dumps(cmd).encode(),
        {"Authorization": "Bearer " + env("KV_REST_API_TOKEN", "UPSTASH_REDIS_REST_TOKEN")})
    with urllib.request.urlopen(r, timeout=4) as f:
        return json.load(f)["result"]

def fill(target, data):
    target.clear()
    target.update(data)

class handler(bank.H):
    def do_GET(self):
        bank.H.send(self, 404, "{}")

    def send(self, code, body, ctype="application/json"):
        self.reply = (code, body, ctype)  # held until the state is saved

    def do_POST(self):
        try:
            pins = {r: os.environ["PIN_" + r.upper()] for r in ("user", "shop", "bank")}
            key = os.environ["KEY_HEX"]
            assert len(bytes.fromhex(key)) == 16 and all(len(p) == 6 for p in pins.values())
            me = secrets.token_hex(8)
            for _ in range(60):
                if redis("SET", "tp:lock", me, "NX", "PX", 15000):
                    break
                time.sleep(0.05)
            else:
                raise TimeoutError
            try:
                old = redis("GET", "tp:state")
                s = json.loads(old) if old else {"db": dict(deposited=0, account=0, wallet=0, shop=0, ctr=0, ctr2=0, frozen=False, log=[])}
                fill(bank.db, dict(s["db"], pins=pins, key=key))
                fill(bank.request, s.get("request", {}))
                fill(bank.sessions, {k: v for k, v in s.get("sessions", {}).items() if v[1] > time.time()})
                fill(bank.fails, s.get("fails", {}))
                bank.H.do_POST(self)
                new = json.dumps({"db": {k: v for k, v in bank.db.items() if k not in ("pins", "key")},
                    "request": bank.request, "sessions": bank.sessions, "fails": bank.fails})
                if new != old:
                    redis("SET", "tp:state", new)
            finally:
                if redis("GET", "tp:lock") == me:
                    redis("DEL", "tp:lock")
        except Exception as e:
            print("bank error:", type(e).__name__)
            self.reply = (503, '{"err":"Bank is not set up or busy. Check Vercel settings."}', "application/json")
        bank.H.send(self, *self.reply)
