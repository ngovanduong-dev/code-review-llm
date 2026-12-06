def build_rows(orders, db):
    rows = []
    for o in orders:
        cust = db.fetch_customer(o['cid'])
        rows.append((o['id'], cust))
    return rows
