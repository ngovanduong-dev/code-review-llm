def build_rows(orders, customers_by_id):
    return [(o['id'], customers_by_id[o['cid']]) for o in orders]
