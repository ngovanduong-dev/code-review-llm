def load_orders(cur, cid):
    cur.execute('SELECT * FROM orders WHERE cid=' + str(cid))
    return cur.fetchall()
