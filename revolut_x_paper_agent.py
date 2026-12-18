import urllib.request
import urllib.error
import json
import os
import time
from datetime import datetime

STATE_FILE = "state.json"

# ==========================================
# GRUND-EINSTELLUNGEN
# ==========================================
START_CASH_EUR = 300.0
ORDER_SIZE_EUR = 50.0          # Standardgröße pro Limit-Order
LIMIT_DISCOUNT = 0.0005        # 0,05 % unter/über Kurs (Maker, 0 % Gebühr)

# Coins, die der Agent vergleicht & handeln darf (Symbol: CoinGecko-ID)
COINS = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "XRP": "ripple",
    "ADA": "cardano",
    "LINK": "chainlink",
}

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()


def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "RevolutX-AI-Agent/2.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_market_data():
    """Holt aktuelle Kurse, 24h- und 7d-Trends für alle Coins."""
    ids = ",".join(COINS.values())
    url = (
        f"https://api.coingecko.com/api/v3/coins/markets"
        f"?vs_currency=eur&ids={ids}&price_change_percentage=24h,7d"
    )
    raw = fetch_json(url)
    id_to_sym = {v: k for k, v in COINS.items()}
    market = {}
    for item in raw:
        sym = id_to_sym.get(item["id"])
        if sym:
            market[sym] = {
                "price": float(item["current_price"]),
                "change_24h": float(item.get("price_change_percentage_24h_in_currency") or 0.0),
                "change_7d": float(item.get("price_change_percentage_7d_in_currency") or 0.0),
                "volume_24h": float(item.get("total_volume") or 0.0),
            }
    return market


def get_fear_and_greed():
    """Holt den aktuellen Crypto Fear & Greed Index."""
    try:
        data = fetch_json("https://api.alternative.me/fng/?limit=1")
        item = data["data"][0]
        return {"value": int(item["value"]), "label": item["value_classification"]}
    except Exception:
        return {"value": 50, "label": "Unknown"}


def load_or_init_state(market):
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f), False

    # Benchmark: "einfach halten" (70% BTC / 30% ETH am Starttag gekauft)
    bench_btc = (START_CASH_EUR * 0.70) / market["BTC"]["price"]
    bench_eth = (START_CASH_EUR * 0.30) / market["ETH"]["price"]

    state = {
        "day": 0,
        "start_date": datetime.now().strftime("%Y-%m-%d"),
        "start_eur": START_CASH_EUR,
        "cash_eur": START_CASH_EUR,
        "holdings": {sym: 0.0 for sym in COINS},
        "open_orders": [],
        "benchmark": {"BTC": bench_btc, "ETH": bench_eth},
    }
    return state, True


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def fallback_decision(market, fng, state):
    """Einfache Notfall-Regel, falls die Gemini-API nicht erreichbar ist."""
    reserved_cash = sum(o["eur_amount"] for o in state["open_orders"] if o["side"] == "BUY")
    avail_cash = state["cash_eur"] - reserved_cash

    if avail_cash >= 40.0:
        # Bei extremer Angst antizyklisch BTC kaufen, sonst den stärksten 7d-Trend-Coin
        if fng["value"] <= 25 and "BTC" in market:
            coin = "BTC"
            reason = (
                f"Fallback-Regel (KI nicht erreichbar): Fear & Greed ist bei {fng['value']}/100 "
                f"(Extreme Angst) – antizyklischer Test-Kauf BTC."
            )
        else:
            coin = max(market.items(), key=lambda x: x[1]["change_7d"])[0]
            trend = market[coin]["change_7d"]
            reason = (
                f"Fallback-Regel (KI nicht erreichbar): Stärkster 7-Tage-Trend ist {coin} "
                f"({trend:+.1f}%) – kleiner Trendfolge-Test-Kauf."
            )
        return {
            "action": "BUY",
            "coin": coin,
            "eur_amount": 40.0,
            "reasoning": reason,
        }

    return {
        "action": "HOLD",
        "coin": None,
        "eur_amount": 0.0,
        "reasoning": "Fallback-Regel (KI nicht erreichbar): Nicht genug freies Cash für einen Test-Kauf -> HOLD.",
    }


def ask_gemini_ai(market, fng, state):
    """Fragt die Gemini API (mit 3 Versuchen) nach einer Analyse & Trade-Entscheidung."""
    if not GEMINI_API_KEY:
        return fallback_decision(market, fng, state), "Kein GEMINI_API_KEY hinterlegt."

    prompt = f"""
Du bist ein aktiver, analytischer Krypto-Paper-Trading-Agent (Revolut X, Maker Limit-Orders mit 0 % Gebühr).
Es ist ein Probelauf mit Spielgeld: Ziel ist es, echte Marktchancen (starke Trends oder extreme Marktstimmung) aktiv mit kleinen Test-Orders auszuprobieren, statt nur untätig abzuwarten.

MARKTDATEN (EUR):
{json.dumps(market, indent=2)}

MARKTSTIMMUNG (Fear & Greed Index):
Wert: {fng['value']}/100 ({fng['label']})

AKTUELLES DEPOT:
- Freies Cash: {state['cash_eur']:.2f} EUR
- Bestände: {json.dumps(state['holdings'])}
- Offene Limit-Orders: {json.dumps(state['open_orders'])}

REGELN:
- Maximal 1 neue Aktion pro Tag (BUY, SELL oder HOLD).
- Ordergröße zwischen 30 und 60 EUR (nur wenn genug Cash bei BUY bzw. genug Coin-Wert bei SELL da ist).
- Wenn wir noch viel freies Cash haben und der Fear & Greed Index extrem niedrig ist (< 25) ODER ein Coin einen klaren 7-Tage-Trend zeigt (> +3%), bevorzuge einen kleinen BUY statt nur HOLD.

Antworte AUSSCHLIESSLICH als gültiges JSON-Objekt in diesem Format:
{{
  "action": "BUY" | "SELL" | "HOLD",
  "coin": "BTC" | "ETH" | "SOL" | "XRP" | "ADA" | "LINK" | null,
  "eur_amount": 50.0,
  "reasoning": "Kurze, klare deutsche Begründung (2-3 Sätze), warum diese Entscheidung heute am sinnvollsten ist."
}}
"""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    last_err = None
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                text = res["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(text), None
        except urllib.error.HTTPError as e:
            last_err = f"HTTP-Fehler {e.code}: {e.reason}"
            if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(5 * attempt)
                continue
            break
        except Exception as e:
            last_err = str(e)
            if attempt < 3:
                time.sleep(5 * attempt)
                continue
            break

    # Falls alle 3 Versuche fehlschlagen -> Fallback-Regel nutzen
    return fallback_decision(market, fng, state), f"Gemini-API-Fehler nach 3 Versuchen: {last_err}"


def run():
    today = datetime.now().strftime("%Y-%m-%d")
    market = get_market_data()
    fng = get_fear_and_greed()
    state, is_new = load_or_init_state(market)
    state["day"] += 1
    events = []

    if is_new:
        events.append(f"Probelauf gestartet mit virtuellen {START_CASH_EUR:.2f} EUR".replace(".", ","))

    # 1. Offene Limit-Orders prüfen (Maker: 0 % Gebühr)
    still_open = []
    for o in state["open_orders"]:
        coin, side, limit_p, eur_amt = o["coin"], o["side"], o["limit_price"], o["eur_amount"]
        cur_p = market[coin]["price"]
        if side == "BUY" and cur_p <= limit_p and state["cash_eur"] >= eur_amt:
            state["cash_eur"] -= eur_amt
            state["holdings"][coin] += eur_amt / limit_p
            events.append(f"AUSGEFUEHRT: BUY {coin} fuer {eur_amt:.2f} EUR zu {limit_p:.2f} (0 % Gebuehr)")
        elif side == "SELL" and cur_p >= limit_p:
            qty = min(state["holdings"].get(coin, 0.0), eur_amt / limit_p)
            if qty > 0:
                state["holdings"][coin] -= qty
                state["cash_eur"] += qty * limit_p
                events.append(f"AUSGEFUEHRT: SELL {coin} fuer {qty * limit_p:.2f} EUR zu {limit_p:.2f} (0 % Gebuehr)")
        else:
            still_open.append(o)
    state["open_orders"] = still_open

    # 2. KI-Analyse (oder Fallback) einholen
    decision, ai_err = ask_gemini_ai(market, fng, state)
    reasoning = ""
    if ai_err:
        events.append(f"Hinweis: {ai_err}")

    if decision:
        reasoning = decision.get("reasoning", "")
        action = decision.get("action", "HOLD")
        coin = decision.get("coin")
        eur_amt = float(decision.get("eur_amount") or ORDER_SIZE_EUR)
        eur_amt = max(20.0, min(eur_amt, 60.0))

        reserved_cash = sum(o["eur_amount"] for o in state["open_orders"] if o["side"] == "BUY")
        avail_cash = state["cash_eur"] - reserved_cash

        if action == "BUY" and coin in market and avail_cash >= eur_amt:
            limit_p = round(market[coin]["price"] * (1.0 - LIMIT_DISCOUNT), 4)
            state["open_orders"].append({"side": "BUY", "coin": coin, "eur_amount": eur_amt, "limit_price": limit_p})
            events.append(f"ORDER: BUY {coin} fuer {eur_amt:.2f} EUR zu {limit_p:.2f} (Maker, 0 % Gebuehr)")
        elif action == "SELL" and coin in market:
            coin_val = state["holdings"].get(coin, 0.0) * market[coin]["price"]
            if coin_val >= eur_amt:
                limit_p = round(market[coin]["price"] * (1.0 + LIMIT_DISCOUNT), 4)
                state["open_orders"].append({"side": "SELL", "coin": coin, "eur_amount": eur_amt, "limit_price": limit_p})
                events.append(f"ORDER: SELL {coin} fuer {eur_amt:.2f} EUR zu {limit_p:.2f} (Maker, 0 % Gebuehr)")
            else:
                events.append(f"Wollte {coin} verkaufen, aber Bestand zu gering -> HOLD")
        else:
            events.append("Entscheidung heute: HOLD (abwarten)")
    else:
        reasoning = ai_err or "Keine Antwort erhalten."

    save_state(state)

    # 3. Tagesbericht
    crypto_val = sum(state["holdings"][c] * market[c]["price"] for c in COINS)
    total_val = state["cash_eur"] + crypto_val
    pct_change = ((total_val - state["start_eur"]) / state["start_eur"]) * 100.0
    bench_val = (
        state["benchmark"]["BTC"] * market["BTC"]["price"]
        + state["benchmark"]["ETH"] * market["ETH"]["price"]
    )

    print(f"=== Revolut-X KI-Agent (PROBELAUF, 0 EUR) - {today} (Tag {state['day']}) ===")
    print(f"Marktstimmung (Fear & Greed): {fng['value']}/100 ({fng['label']})\n")

    print("Top-Coins im Vergleich (7-Tage-Trend):")
    for sym, d in sorted(market.items(), key=lambda x: x[1]["change_7d"], reverse=True):
        print(f"  {sym:4s}: {d['price']:>10,.2f} EUR | 24h: {d['change_24h']:+5.1f}% | 7d: {d['change_7d']:+5.1f}%")

    print("\nKI-Analyse & Überlegung:")
    print(f"  {reasoning}\n")

    print("Was heute passiert ist:")
    for ev in events:
        print(f"  - {ev}")

    print(f"\nDepotwert: {total_val:.2f} EUR (Start: {state['start_eur']:.2f} EUR, {pct_change:+.2f} %)")
    print(f"Vergleich 'einfach halten' (70/30 BTC/ETH): {bench_val:.2f} EUR")
    print(f"Freies Cash: {state['cash_eur']:.2f} EUR")
    for c in COINS:
        if state["holdings"][c] > 0:
            val = state["holdings"][c] * market[c]["price"]
            print(f"  {c}: {state['holdings'][c]:.6f} ({val:.2f} EUR)")
    for o in state["open_orders"]:
        print(f"Offene Order: {o['side']} {o['coin']} {o['eur_amount']:.2f} EUR zu {o['limit_price']:.2f}")


if __name__ == "__main__":
    run()
