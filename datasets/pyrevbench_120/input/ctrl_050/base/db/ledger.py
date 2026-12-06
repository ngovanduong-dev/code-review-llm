def transfer(conn, src, dst, amt):
    with conn:
        conn.execute('UPDATE acct SET bal=bal-? WHERE id=?', (amt, src))
        conn.execute('UPDATE acct SET bal=bal+? WHERE id=?', (amt, dst))
