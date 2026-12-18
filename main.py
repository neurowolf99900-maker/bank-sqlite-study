import json
import secrets
import sqlite3
from urllib.request import urlopen

from flask import Flask, flash, get_flashed_messages, redirect
from flask import render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.secret_key = secrets.token_hex(32)
DB_NAME = "bank_full.db"

def connect_db():
    db = sqlite3.connect(DB_NAME)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db

def init_db():
    db = connect_db()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
            balance INTEGER NOT NULL DEFAULT 0 CHECK (typeof(balance) = 'integer' AND balance >= 0)
        );
        CREATE TABLE IF NOT EXISTS cards (
            id INTEGER PRIMARY KEY,
            account_id INTEGER NOT NULL UNIQUE REFERENCES accounts(id),
            provider TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transfers (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('deposit', 'transfer')),
            from_account INTEGER REFERENCES accounts(id),
            to_account INTEGER NOT NULL REFERENCES accounts(id),
            amount INTEGER NOT NULL CHECK (amount > 0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)
    db.close()

def amount_to_cents(value):
    value = value.strip().replace(",", ".")
    whole, dot, fraction = value.partition(".")
    if not whole.isascii() or not whole.isdigit() or len(whole) > 7:
        return None
    if dot and (not fraction.isascii() or not fraction.isdigit() or len(fraction) > 2):
        return None
    cents = int(whole) * 100 + int((fraction + "00")[:2])
    if cents <= 0 or cents > 100_000_000:
        return None
    return cents

def get_rates():
    try:
        with urlopen("https://api.nbrb.by/exrates/rates?periodicity=0", timeout=3) as response:
            data = json.load(response)
    except (OSError, ValueError):
        return {}

    rates = {"BYN": 1}
    for item in data:
        code = item["Cur_Abbreviation"]
        if code in ("USD", "EUR", "RUB"):
            rates[code] = item["Cur_OfficialRate"] / item["Cur_Scale"]
    return rates

@app.get("/")
def home():
    user_id = session.get("user_id")
    account = None
    operations = []
    if user_id:
        db = connect_db()
        account = db.execute("""
            SELECT accounts.id, balance, cards.id AS card_id, provider
            FROM accounts JOIN cards ON cards.account_id = accounts.id
            WHERE user_id = ?
        """, (user_id,)).fetchone()
        if account:
            operations = db.execute("""
                SELECT * FROM transfers WHERE from_account = ? OR to_account = ?
                ORDER BY id DESC LIMIT 20
            """, (account["id"], account["id"])).fetchall()
        db.close()

    rates = get_rates()
    return render_template("index.html", user_id=user_id, account=account,
                           operations=operations, rates=rates,
                           message=" ".join(get_flashed_messages()))

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if "@" not in email or len(password) < 8:
            return render_template("auth.html", mode="register",
                                   message="Проверь почту и пароль (от 8 символов)")
        db = connect_db()
        result = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if result:
            db.close()
            return render_template("auth.html", mode="register", message="Такая почта уже есть")
        password_hash = generate_password_hash(password)
        cursor = db.execute("INSERT INTO users (email, password_hash) VALUES (?, ?)",
                            (email, password_hash))
        user_id = cursor.lastrowid
        cursor = db.execute("INSERT INTO accounts (user_id) VALUES (?)", (user_id,))
        account_id = cursor.lastrowid
        db.execute("INSERT INTO cards (account_id, provider) VALUES (?, ?)",
                   (account_id, "Мой банк"))
        db.commit()
        db.close()
        return render_template("auth.html", mode="login", message="Аккаунт создан. Войди в него.")
    return render_template("auth.html", mode="register")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        db = connect_db()
        user = db.execute("SELECT id, password_hash FROM users WHERE email = ?",
                          (email,)).fetchone()
        db.close()
        if not user or not check_password_hash(user["password_hash"], password):
            return render_template("auth.html", mode="login", message="Неверная почта или пароль")
        session.clear()
        session["user_id"] = user["id"]
        return redirect("/")
    return render_template("auth.html", mode="login")

@app.post("/deposit")
def deposit():
    user_id = session.get("user_id")
    if not user_id:
        return redirect("/login")
    cents = amount_to_cents(request.form.get("amount", ""))
    if cents is None:
        flash("Введи сумму больше нуля с точностью до копейки")
        return redirect("/")
    db = connect_db()
    db.execute("BEGIN IMMEDIATE")
    account = db.execute("SELECT id, balance FROM accounts WHERE user_id = ?",
                         (user_id,)).fetchone()
    if not account:
        db.close()
        flash("Счёт не найден")
        return redirect("/")
    db.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (cents, account["id"]))
    db.execute("INSERT INTO transfers (kind, to_account, amount) VALUES ('deposit', ?, ?)",
               (account["id"], cents))
    db.commit()
    db.close()
    flash("Баланс пополнен")
    return redirect("/")

@app.post("/transfer")
def transfer():
    user_id = session.get("user_id")
    if not user_id:
        return redirect("/login")
    email = request.form.get("recipient_email", "").strip().lower()
    cents = amount_to_cents(request.form.get("amount", ""))
    if cents is None:
        flash("Введи сумму больше нуля с точностью до копейки")
        return redirect("/")
    db = connect_db()
    db.execute("BEGIN IMMEDIATE")
    sender = db.execute("SELECT id, balance FROM accounts WHERE user_id = ?", (user_id,)).fetchone()
    receiver = db.execute("""
        SELECT accounts.id, balance FROM accounts JOIN users ON users.id = accounts.user_id
        WHERE email = ?
    """, (email,)).fetchone()
    if not sender or not receiver:
        db.close()
        flash("Счёт получателя не найден")
        return redirect("/")
    if sender["id"] == receiver["id"] or sender["balance"] < cents:
        db.close()
        flash("Нельзя перевести себе или превысить баланс")
        return redirect("/")
    db.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?", (cents, sender["id"]))
    db.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (cents, receiver["id"]))
    db.execute("""
        INSERT INTO transfers (kind, from_account, to_account, amount)
        VALUES ('transfer', ?, ?, ?)
    """, (sender["id"], receiver["id"], cents))
    db.commit()
    db.close()
    flash("Перевод выполнен")
    return redirect("/")
@app.post("/logout")
def logout():
    session.clear()
    return redirect("/")

init_db()
if __name__ == "__main__":
    app.run(port=5003)
