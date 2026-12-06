def get_u(cur, uid):
    cur.execute('SELECT id FROM users WHERE id = ?', (uid,))
    return cur.fetchone()
