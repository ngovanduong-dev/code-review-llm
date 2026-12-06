def find_user(cur, email):
    cur.execute(f"SELECT id FROM users WHERE email='{email}'")
    return cur.fetchone()
